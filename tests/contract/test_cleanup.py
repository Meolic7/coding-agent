"""Exercise explicit cleanup with real SQLite and an independent Docker inventory."""

import json
import sqlite3

import pytest
from test_recovery import RecoveryDocker
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.types import (
    Budget,
    ExecutionIdentity,
    RunCancellation,
    RunStatus,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.runtime.docker_client import DockerOutput, DockerRPCError
from coding_harness.runtime.docker_recovery import VOLUME_ATTEMPT_LABEL
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


class CleanupDocker(RecoveryDocker):
    missing_volume: bool

    def __init__(self, run_id):
        super().__init__(run_id, [])
        self.created_at = "2026-11-18T00:00:00Z"
        self.foreign_mount = False
        self.lose_reply = None
        self.volume_attempt = None
        self.leave_volume = False

    async def call(self, arguments, **kwargs):
        action = arguments[:2]
        if action == ["volume", "inspect"] and "{{json .}}" in arguments:
            self.calls.append(arguments)
            if self.missing_volume:
                return DockerOutput(1, b"", b"")
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "Name": f"harness-{self.run_id}",
                        "Driver": "local",
                        "Scope": "local",
                        "Options": None,
                        "CreatedAt": self.created_at,
                        "Labels": {
                            "com.coding-harness.managed": "true",
                            "com.coding-harness.run": self.run_id,
                            **(
                                {
                                    VOLUME_ATTEMPT_LABEL: self.volume_attempt,
                                    "com.coding-harness.workspace-layout": "project",
                                }
                                if self.volume_attempt
                                else {}
                            ),
                        },
                    }
                ).encode(),
                b"",
            )
        if arguments[0] == "ps" and f"volume=harness-{self.run_id}" in arguments:
            self.calls.append(arguments)
            ids = [item["id"] for item in self.containers.values()]
            if self.foreign_mount:
                ids.append("f" * 64)
            return DockerOutput(0, "\n".join(ids).encode(), b"")
        if arguments[0] == "rm" or action == ["volume", "rm"]:
            self.calls.append(arguments)
            assert "--force" not in arguments
            if arguments[0] == "rm":
                (name,) = [
                    name for name, item in self.containers.items() if item["id"] == arguments[1]
                ]
                assert self.containers[name]["state"]["Status"] in {"created", "exited", "dead"}
                del self.containers[name]
            else:
                assert not self.containers and not self.foreign_mount
                self.missing_volume = not self.leave_volume
            if self.lose_reply == arguments[0]:
                self.lose_reply = None
                raise DockerRPCError("synthetic lost reply after removal")
            return DockerOutput(0, arguments[-1].encode(), b"")
        assert arguments[0] in {"ps", "inspect", "volume"}
        return await super().call(arguments, **kwargs)


def terminal_run(
    store, monkeypatch, *, state=RunStatus.COMPLETED, provenance="prepared", record=True
):
    run = Application.initialize_run(
        store, "synthetic terminal run", Budget(), "script", "src", "docker"
    )
    key = run.run_id
    client = CleanupDocker(key)
    store.transition(key, RunStatus.RUNNING)
    attempt = new_id("attempt")
    volume = f"harness-{key}"
    if provenance is not None:
        store.event(
            key,
            "workspace.prepare_intent",
            {
                "volume_name": volume,
                "attempt_id": attempt,
                "image_id": "sha256:" + "a" * 64,
            },
        )
    if provenance == "prepared":
        store.event(
            key, "workspace.prepared", {"volume_name": volume, "image_id": "sha256:" + "a" * 64}
        )
    if provenance == "created":
        client.volume_attempt = attempt
        store.event(key, "workspace.volume_created", {"volume_name": volume, "attempt_id": attempt})
    client.add(attempt)
    name = f"harness-{attempt}"
    if record:
        identity = ExecutionIdentity(
            backend="docker",
            execution_id=client.containers[name]["id"],
            run_id=key,
            attempt_id=attempt,
            container_name=name,
        )
        store.event(key, "workspace.execution_created", identity.model_dump(mode="json"))
    if state == RunStatus.CANCELLED:
        store.request_cancel(key)
        store.record_cancel(
            RunCancellation(run_id=key, stopped=True, cleanup_status="WORKSPACE_RETAINED")
        )
    elif state != RunStatus.RUNNING:
        store.transition(key, state)
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    return key, client, name


def invoke(tmp_path, run):
    return CliRunner().invoke(
        app, ["--state-dir", str(tmp_path / "control"), "cleanup", "--run", run, "--json"]
    )


def removals(client):
    return [a for a in client.calls if a[0] == "rm" or a[:2] == ["volume", "rm"]]


@pytest.mark.parametrize(
    ("state", "provenance", "execution_state"),
    [
        (RunStatus.COMPLETED, "prepared", "exited"),
        (RunStatus.CANCELLED, "created", "created"),
        (RunStatus.FAILED, "prepared", "dead"),
        (RunStatus.BUDGET_EXCEEDED, "prepared", "exited"),
    ],
)
def test_cleanup_preserves_history_and_repeats_without_docker(
    store, tmp_path, monkeypatch, state, provenance, execution_state
):
    run, client, name = terminal_run(store, monkeypatch, state=state, provenance=provenance)
    client.containers[name]["state"]["Status"] = execution_state
    execution_id = client.containers[name]["id"]
    saved = tmp_path / "control" / "runs" / run / "changes"
    saved.mkdir(parents=True)
    (saved / "changes.patch").write_bytes(b"frozen patch")
    (tmp_path / "source.txt").write_bytes(b"original")
    before, messages = store.read_run(run), store.messages(run)
    result = invoke(tmp_path, run)
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.stdout) == {
        "run_id": run,
        "status": "CLEANED",
        "removed_executions": [execution_id],
        "workspace": "REMOVED",
    }
    assert removals(client) == [["rm", execution_id], ["volume", "rm", f"harness-{run}"]]
    assert store.read_run(run) == before.model_copy(update={"cleanup_status": "CLEANED"})
    assert store.messages(run) == messages
    assert (saved / "changes.patch").read_bytes() == b"frozen patch"
    assert (tmp_path / "source.txt").read_bytes() == b"original"
    events = [
        e.kind
        for e in store.events(run)
        if e.kind.startswith("workspace.cleanup") or e.kind == "workspace.cleaned"
    ]
    assert events == [
        "workspace.cleanup_started",
        "workspace.cleanup_removed_execution",
        "workspace.cleaned",
    ]
    calls = list(client.calls)
    client.unavailable = True
    repeated = invoke(tmp_path, run)
    assert repeated.exit_code == 0 and json.loads(repeated.stdout)["workspace"] == "ALREADY_CLEANED"
    assert client.calls == calls


@pytest.mark.parametrize(
    "fault",
    ["active", "foreign_mount", "unrecorded_container", "unrecorded_volume", "daemon", "lock"],
)
def test_cleanup_refuses_without_deleting(store, tmp_path, monkeypatch, fault):
    provenance = None if fault == "unrecorded_volume" else "prepared"
    run, client, name = terminal_run(
        store, monkeypatch, provenance=provenance, record=fault != "unrecorded_container"
    )
    before = store.read_run(run)
    if fault == "active":
        client.containers[name]["state"].update(Status="running", Running=True)
    if fault == "foreign_mount":
        client.foreign_mount = True
    if fault == "daemon":
        client.unavailable = True
    if fault == "lock":
        with run_lock(tmp_path / "control" / "locks", run):
            result = invoke(tmp_path, run)
        assert not client.calls
    else:
        result = invoke(tmp_path, run)
    assert result.exit_code == 6 and json.loads(result.stdout)["status"] == "CLEANUP_BLOCKED"
    assert store.read_run(run) == before and not removals(client)
    assert not any(
        e.kind in {"workspace.cleanup_started", "workspace.cleaned"} for e in store.events(run)
    )


@pytest.mark.parametrize("lost_reply", ["rm", "volume"])
def test_interrupted_cleanup_rechecks_absence_and_finishes_once(
    store, tmp_path, monkeypatch, lost_reply
):
    run, client, _ = terminal_run(store, monkeypatch)
    client.lose_reply = lost_reply
    result = invoke(tmp_path, run)
    assert result.exit_code == 6 and store.read_run(run).cleanup_status == "NOT_RECORDED"
    second = invoke(tmp_path, run)
    assert second.exit_code == 0, (second.output, second.exception)
    assert json.loads(second.stdout)["workspace"] == (
        "ABSENT" if lost_reply == "volume" else "REMOVED"
    )
    assert len(removals(client)) == 2
    events = store.events(run)
    assert sum(e.kind == "workspace.cleanup_started" for e in events) == 1
    assert sum(e.kind == "workspace.cleaned" for e in events) == 1


def test_cleanup_binds_volume_generation_across_retries(store, tmp_path, monkeypatch):
    run, client, _ = terminal_run(store, monkeypatch)
    client.lose_reply = "rm"
    assert invoke(tmp_path, run).exit_code == 6
    client.created_at = "2026-11-18T00:00:01Z"
    before = len(removals(client))
    result = invoke(tmp_path, run)
    assert (
        result.exit_code == 6
        and json.loads(result.stdout)["error_code"] == "CLEANUP_RESOURCES_CHANGED"
    )
    assert len(removals(client)) == before


def test_cleanup_rejects_unsettled_run_and_reports_absent_run(store, tmp_path, monkeypatch):
    run, client, _ = terminal_run(store, monkeypatch, state=RunStatus.RUNNING)
    assert invoke(tmp_path, run).exit_code == 6 and not client.calls
    assert invoke(tmp_path, new_id("run")).exit_code == 2 and not client.calls
    assert invoke(tmp_path, "../../outside").exit_code == 2 and not client.calls


def test_cleanup_rejects_wrong_creation_attempt_before_first_deletion(store, tmp_path, monkeypatch):
    run, client, _ = terminal_run(store, monkeypatch, provenance="created")
    client.volume_attempt = new_id("attempt")
    result = invoke(tmp_path, run)
    assert (
        result.exit_code == 6
        and json.loads(result.stdout)["error_code"] == "CLEANUP_VOLUME_UNVERIFIED"
    )
    assert not removals(client)


def test_success_reply_without_volume_absence_does_not_confirm_cleanup(
    store, tmp_path, monkeypatch
):
    run, client, _ = terminal_run(store, monkeypatch)
    client.leave_volume = True
    result = invoke(tmp_path, run)
    assert result.exit_code == 6
    assert json.loads(result.stdout)["error_code"] == "CLEANUP_VOLUME_REMOVAL_UNCONFIRMED"
    assert store.read_run(run).cleanup_status == "NOT_RECORDED"
    assert not any(e.kind == "workspace.cleaned" for e in store.events(run))


def test_cleanup_retries_after_completion_transaction_failure(store, tmp_path, monkeypatch):
    run, client, _ = terminal_run(store, monkeypatch)

    def lost_commit(self, expected, evidence):
        raise sqlite3.OperationalError("synthetic commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "record_cleanup", lost_commit)
        assert invoke(tmp_path, run).exit_code == 6
    assert client.missing_volume and not client.containers
    assert store.read_run(run).cleanup_status == "NOT_RECORDED"
    result = invoke(tmp_path, run)
    assert result.exit_code == 0 and json.loads(result.stdout)["workspace"] == "ABSENT"
    assert len(removals(client)) == 2
    assert sum(e.kind == "workspace.cleaned" for e in store.events(run)) == 1
