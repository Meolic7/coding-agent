"""Desktop expiry must preserve live tasks and frozen patches. No real Docker calls."""

import importlib
import io
import sqlite3
import tarfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from coding_harness.applying.execute import execute_apply
from coding_harness.applying.prepare import prepare_apply
from coding_harness.contracts.types import (
    Budget,
    ExecutionIdentity,
    RunStatus,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.core.application import Application
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import DockerCLI, DockerOutput
from coding_harness.runtime.workspaces import create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
ENDPOINT = "npipe:////./pipe/test-only"


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    module = importlib.import_module("desktop_retention")
    monkeypatch.setattr(module, "utc_now", lambda: utc_now() + timedelta(days=8))
    return module


def seed(
    tmp: Path, *, changed: bool = False, status: RunStatus = RunStatus.COMPLETED
) -> tuple[Path, str, str]:
    project, state = tmp / "project", tmp / "state"
    project.mkdir()
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        run = Application.initialize_run(
            store, "test", Budget(), content_hash("model"), content_hash(str(project)), "docker"
        )
        rid, attempt = run.run_id, new_id("attempt")
        store.transition(rid, RunStatus.RUNNING)
        volume = {"volume_name": f"harness-{rid}", "attempt_id": attempt}
        image = "sha256:" + "1" * 64
        store.event(rid, "workspace.prepare_intent", {**volume, "image_id": image})
        store.event(rid, "workspace.volume_created", dict(volume))
        root = state / "runs" / rid
        snapshot = create_snapshot(project, root / "snapshot")
        store.event(
            rid,
            "workspace.prepared",
            {
                "volume_name": volume["volume_name"],
                "snapshot_id": snapshot.snapshot_id,
                "manifest_hash": snapshot.manifest_hash,
                "image_id": image,
            },
        )
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as archive:
            if changed:
                entry = tarfile.TarInfo("pending.txt")
                entry.size = 3
                archive.addfile(entry, io.BytesIO(b"new"))
        raw.seek(0)
        changes = export_archive(raw, root / "snapshot", root / "changes")
        store.event(
            rid,
            "workspace.exported",
            {"complete": True, "changeset_hash": changes.changeset_hash, "reasons": []},
        )
        if status != RunStatus.RUNNING:
            store.transition(rid, status)
    return state, rid, attempt


def test_retention_distinguishes_unknown_from_broken_and_never_creates_database(
    policy: ModuleType, tmp_path: Path
) -> None:
    foreign = new_id("run")
    assert policy.retention(tmp_path, {foreign}) == {}
    assert not (tmp_path / "state.sqlite3").exists()
    state, rid, _ = seed(tmp_path)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        store.db.execute("UPDATE runs SET data='{}' WHERE run_id=?", (rid,))
    result = policy.retention(state, {foreign, rid})
    assert set(result) == {rid}
    assert not result[rid].volume and not result[rid].containers
    (tmp_path / "state.sqlite3").write_bytes(b"bad")
    with pytest.raises(sqlite3.DatabaseError):
        policy.retention(tmp_path, {foreign})


@pytest.mark.parametrize(
    ("status", "settled"),
    [
        (RunStatus.RUNNING, False),
        (RunStatus.RECOVERY_REQUIRED, False),
        (RunStatus.FAILED, True),
        (RunStatus.BUDGET_EXCEEDED, True),
    ],
)
def test_preserve_recoverable_tasks(
    policy: ModuleType, tmp_path: Path, status: RunStatus, settled: bool
) -> None:
    state, rid, attempt = seed(tmp_path, status=status)
    row = policy.retention(state, {rid})[rid]
    assert row.containers is settled and row.attempt == attempt and not row.volume


def test_expiry_starts_at_completion(
    policy: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, rid, attempt = seed(tmp_path)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        expiry = store.events(rid)[-1].timestamp + timedelta(days=7)
    monkeypatch.setattr(policy, "utc_now", lambda: expiry - timedelta(microseconds=1))
    row = policy.retention(state, {rid})[rid]
    assert row.containers and row.attempt == attempt and not row.volume
    monkeypatch.setattr(policy, "utc_now", lambda: expiry)
    assert policy.retention(state, {rid})[rid].volume


async def test_pending_patch_needs_a_matching_successful_host_journal(
    policy: ModuleType, tmp_path: Path
) -> None:
    state, rid, _ = seed(tmp_path, changed=True)
    assert not policy.retention(state, {rid})[rid].volume
    view = await prepare_apply(state, rid, tmp_path / "project")
    assert not policy.retention(state, {rid})[rid].volume
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(rid, view.operation.approval_id, True)
    applied = execute_apply(state, view.operation.operation_id)
    assert applied.status == "APPLIED"
    assert policy.retention(state, {rid})[rid].volume
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        store.db.execute("DELETE FROM apply_events WHERE kind='file.completed'")
    assert not policy.retention(state, {rid})[rid].volume


@pytest.mark.parametrize("fault", ["ok", "foreign_mount", "attempt", "late_container", "tamper"])
async def test_only_the_selected_unmounted_volume_can_be_removed(
    policy: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    state, rid, attempt = seed(tmp_path)
    assert policy.retention(state, {rid})[rid].volume
    docker = importlib.import_module("test_cleanup").CleanupDocker(rid)
    docker.volume_attempt = new_id("attempt") if fault == "attempt" else attempt
    docker.foreign_mount = fault == "foreign_mount"
    if fault == "late_container":
        docker.add(attempt)
        name = f"harness-{attempt}"
        identity = ExecutionIdentity(
            backend="docker",
            execution_id=docker.containers[name]["id"],
            run_id=rid,
            attempt_id=attempt,
            container_name=name,
        )
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            store.event(rid, "workspace.execution_created", identity.model_dump(mode="json"))
    if fault == "tamper":
        (state / "runs" / rid / "changes" / "changes.patch").write_bytes(b"late change")

    async def invoke(_: Any, args: list[str], **kwargs: Any) -> DockerOutput:
        assert args[:2] == ["--host", ENDPOINT]
        reply: DockerOutput = await docker.call(args[2:], **kwargs)
        return reply

    monkeypatch.setattr(DockerCLI, "call", invoke)
    assert await policy.retire_volume(state, rid, ENDPOINT) is (fault == "ok")
    removed = [c for c in docker.calls if c[0] == "rm" or c[:2] == ["volume", "rm"]]
    assert removed == ([["volume", "rm", f"harness-{rid}"]] if fault == "ok" else [])
    if fault == "ok":
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
            assert store.read_run(rid).cleanup_status == "CLEANED"
        assert not await policy.retire_volume(state, rid, ENDPOINT)
