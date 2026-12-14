"""Permanently purging one deleted session must never touch another Docker workspace."""

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest

from coding_harness.contracts.types import Budget, Run, RunStatus, Session
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
RID = "run_" + "1" * 32
OTHER = "run_" + "2" * 32
ATTEMPT = "attempt_" + "3" * 32
CID = "4" * 64
VOLUME = f"harness-{RID}"
PREFIX = "com.coding-harness."


def make_run(
    store: SQLiteStore, rid: str = RID, *, prepared: bool = True, cleaned: bool = False
) -> None:
    store.create_run(
        Run(
            session_id="chat",
            run_id=rid,
            task_text="debug",
            budget=Budget(),
            execution_mode="docker",
            model_config_hash="a" * 64,
            status=RunStatus.COMPLETED if cleaned else RunStatus.RECOVERY_REQUIRED,
        )
    )
    if not prepared:
        return
    volume: dict[str, object] = dict(volume_name=f"harness-{rid}", attempt_id=ATTEMPT)
    store.event(rid, "workspace.prepare_intent", volume)
    store.event(rid, "workspace.volume_created", volume)
    store.event(
        rid,
        "workspace.execution_created",
        dict(
            backend="docker",
            run_id=rid,
            attempt_id=ATTEMPT,
            execution_id=CID,
            container_name="harness-" + ATTEMPT,
        ),
    )
    if cleaned:
        store.record_cleanup(
            store.read_run(rid),
            dict(run_id=rid, volume_name=f"harness-{rid}", status="CLEANED", workspace="REMOVED"),
        )


class FakeDocker:
    def __init__(self) -> None:
        self.removed: list[str] = []
        self.mounts = [CID]
        self.volume: dict[str, Any] = dict(
            Name=VOLUME,
            Scope="local",
            Driver="local",
            Options=None,
            CreatedAt="2026-11-21",
            Labels={
                PREFIX + "run": RID,
                PREFIX + "managed": "true",
                PREFIX + "volume-attempt": ATTEMPT,
                PREFIX + "workspace-layout": "project",
            },
        )
        self.container: dict[str, Any] = dict(
            Name="/harness-" + ATTEMPT,
            Created="2026-11-21",
            Id=CID,
            Image="image",
            Config=dict(
                Image="image",
                Labels={
                    PREFIX + "managed": "true",
                    PREFIX + "attempt": ATTEMPT,
                    PREFIX + "run": RID,
                    PREFIX + "worker-protocol": "1",
                },
            ),
            HostConfig=dict(NetworkMode="none", RestartPolicy={"Name": "no"}),
            State=dict(
                Running=False,
                Paused=False,
                Restarting=False,
                Status="exited",
                StartedAt="",
                FinishedAt="",
            ),
            Mounts=[dict(Type="volume", Name=VOLUME, Destination="/workspace")],
        )

    async def call(self, *args: str) -> str:
        if args[:2] == ("volume", "ls"):
            assert args[-1] == f"name=^{VOLUME}$"
            return "" if VOLUME in self.removed else VOLUME
        if args[:2] == ("volume", "inspect"):
            assert args[2:] == (VOLUME,)
            return json.dumps([self.volume])
        if args[0] == "ps":
            if args[-1] == f"volume={VOLUME}":
                return "\n".join(self.mounts)
            assert args[-1] == f"label={PREFIX}run={RID}"
            return "" if CID in self.removed else CID
        if args == ("inspect", "--type=container", CID):
            return json.dumps([self.container])
        if args == ("rm", CID):
            self.mounts.remove(CID)
        else:
            assert args == ("volume", "rm", VOLUME)
            assert not self.mounts
        self.removed.append(args[-1])
        return args[-1]


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


@pytest.fixture
def api(store: SQLiteStore, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    store.create_session(Session(session_id="chat", project_id="example"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    module = importlib.import_module("desktop_trash_docker")
    monkeypatch.setattr(module.LocalDocker, "connect", AsyncMock())
    monkeypatch.setattr(module.LocalDocker, "call", docker.call)
    return module


async def test_recovery_required_removes_only_owned_resources_and_retries_idempotently(
    store: SQLiteStore, api: ModuleType, docker: FakeDocker
) -> None:
    make_run(store)
    store.delete_session("chat")
    docker.container["Mounts"].append(
        dict(Type="volume", Name=VOLUME, Destination="/coding-agent", RW=False)
    )
    await api.cleanup_session_docker(store, [RID])
    await api.cleanup_session_docker(store, [RID])
    assert docker.removed == [CID, VOLUME]


@pytest.mark.parametrize(
    "fault", ["running", "renamed", "volume_attempt", "mount", "extra_mount", "foreign", "live"]
)
async def test_refuse_unsafe_resources_before_any_removal(
    fault: str, store: SQLiteStore, api: ModuleType, docker: FakeDocker
) -> None:
    make_run(store)
    if fault != "live":
        store.delete_session("chat")
    if fault == "running":
        docker.container["State"]["Running"] = True
    if fault == "renamed":
        docker.container["Name"] = "/some-other-project"
    if fault == "volume_attempt":
        docker.volume["Labels"][PREFIX + "volume-attempt"] = "attempt_" + "b" * 32
    if fault == "mount":
        docker.container["Mounts"][0]["Name"] = "harness-" + OTHER
    if fault == "extra_mount":
        docker.mounts.append("e" * 64)
    if fault == "foreign":
        docker.container["Config"]["Labels"][PREFIX + "run"] = OTHER
    with pytest.raises(ValueError):
        await api.cleanup_session_docker(store, [RID])
    assert not docker.removed


async def test_no_docker_needed_before_provision_or_after_verified_cleanup(
    store: SQLiteStore, api: ModuleType
) -> None:
    make_run(store, prepared=False)
    make_run(store, OTHER, cleaned=True)
    store.delete_session("chat")
    await api.cleanup_session_docker(store, [RID, OTHER])
    api.LocalDocker.connect.assert_not_awaited()


async def test_cannot_assume_absence_while_offline(store: SQLiteStore, api: ModuleType) -> None:
    make_run(store)
    store.delete_session("chat")
    api.LocalDocker.connect.side_effect = OSError("sensitive")
    with pytest.raises(ValueError, match="Docker") as error:
        await api.cleanup_session_docker(store, [RID])
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    "fault", ["other_session", "unknown_container", "changed_before_rm", "old_plan"]
)
async def test_refuse_to_cross_session_or_trust_reused_names(
    fault: str,
    store: SQLiteStore,
    api: ModuleType,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_run(store)
    store.delete_session("chat")
    ids = [RID]
    if fault == "other_session":
        store.create_session(Session(session_id="separate", project_id="example"))
        store.create_run(
            store.read_run(RID).model_copy(update={"run_id": OTHER, "session_id": "separate"})
        )
        store.delete_session("separate")
        ids.append(OTHER)
    elif fault == "unknown_container":
        store.db.execute(
            "DELETE FROM events WHERE run_id=? "
            "AND seq=(SELECT max(seq) FROM events WHERE run_id=?)",
            (RID, RID),
        )
    elif fault == "old_plan":
        store.event(
            RID, "workspace.cleanup_started", {"volume_hash": "0" * 64, "execution_ids": [CID]}
        )
    else:
        original = docker.call

        async def changed(*args: str) -> str:
            result = await original(*args)
            if args[0] == "inspect":
                docker.container["State"]["Running"] = True
            return result

        monkeypatch.setattr(api.LocalDocker, "call", staticmethod(changed))
    with pytest.raises(ValueError):
        await api.cleanup_session_docker(store, ids)
    assert not docker.removed


@pytest.mark.parametrize("fault", ["ok", "foreign", "mounted"])
async def test_detached_implementer_clone_needs_parent_and_helper_proof(
    store: SQLiteStore,
    api: ModuleType,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    make_run(store, cleaned=True)
    store.event(
        RID, "subagent.started", {"helper_id": "helper_" + OTHER[4:], "role": "implementer"}
    )
    store.delete_session("chat")
    name = "harness-" + OTHER
    clone = docker.volume
    clone["Name"] = name
    del clone["Labels"][PREFIX + "volume-attempt"]
    clone["Labels"][PREFIX + "parent"] = OTHER if fault == "foreign" else RID
    clone["Labels"][PREFIX + "run"] = OTHER

    async def call(*args: str) -> str:
        if args[:2] == ("volume", "ls"):
            assert args[-1] == f"name=^{name}$"
            return name
        if args[:2] == ("volume", "inspect"):
            assert args[2:] == (name,)
            return json.dumps([clone])
        if args[0] == "ps":
            return CID if fault == "mounted" else ""
        assert args == ("volume", "rm", name)
        docker.removed.append(name)
        return name

    monkeypatch.setattr(api.LocalDocker, "call", staticmethod(call))
    if fault == "ok":
        await api.cleanup_session_docker(store, [RID])
        assert docker.removed == [name]
    else:
        with pytest.raises(ValueError):
            await api.cleanup_session_docker(store, [RID])
        assert not docker.removed
