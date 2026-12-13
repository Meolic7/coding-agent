"""PTC crash boundaries with a local SQLite ledger and fake Docker transports."""

import asyncio

import pytest
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_ptc_state import allowed, prepare
from test_recovery import RecoveryDocker, controller

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import (
    Budget,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.models.scripts import ScriptDefinition

pytestmark = pytest.mark.contract


async def test_ptc_crash_before_identity_commit_does_not_infer_completion(store, tmp_path):
    run = Application.initialize_run(store, "read", Budget(), "script", "project", "docker")
    store.transition(run.run_id, RunStatus.RUNNING)
    parent = prepare(store, run, steps=[{"query": "target"}])
    child = new_id("attempt")
    store.start_ptc_tool(parent.attempt_id, child, *allowed(run, "search", query="target"))
    client = RecoveryDocker(run.run_id, [])
    client.add(child, status="created")
    coordinator = controller(store, client, tmp_path)
    first = await coordinator.reconcile(run.run_id)
    assert "UNRECORDED_EXECUTION_RESOURCE" not in first.blockers
    found = next(item for item in first.observations if item.attempt_id == child)
    assert found.state == "STOPPED" and not found.result_persisted
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    client.containers[f"harness-{child}"]["id"] = "b" * 64
    second = await coordinator.reconcile(run.run_id)
    assert (
        next(item for item in second.observations if item.attempt_id == child).state == "UNTRUSTED"
    )
    assert not any(call[0] in {"create", "start", "exec", "rm"} for call in client.calls)


def interrupted_ptc(store, tmp_path, monkeypatch):
    state, project = tmp_path / "control", tmp_path / "project"
    project.mkdir()
    (project / "code.py").write_bytes(b"target\n")
    script = ScriptDefinition(
        turns=[
            _tool("read_ptc", {"steps": [{"query": "target"}]}),
            [TextDelta(text="done"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    client = ReopenDocker()
    base = report().model_copy(update={"workspace_fingerprint_version": "1"})
    app, run, _ = build_docker_run(
        state,
        Config(read_only_ptc=True),
        script,
        project,
        "ptc",
        lambda _: None,
        store,
        base,
        client=client,
    )
    finish = store.finish_attempt

    def crash(*args, **kwargs):
        finish(*args, **kwargs)
        raise OSError("interrupt after commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "finish_attempt", crash)
        with pytest.raises(OSError, match="interrupt after commit"):
            asyncio.run(app.execute(run.run_id))
    assert store.attempts(run.run_id)[0].result.status == "succeeded"
    assert store.read_run(run.run_id).tool_calls == 3
    assert client.status == "running"
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": base.model_copy(update={"image_reference": sandbox.image}).model_dump()
        },
    )
    return state, run.run_id, client


def test_completed_ptc_can_continue_without_replay(store, tmp_path, monkeypatch):
    state, rid, _ = interrupted_ptc(store, tmp_path, monkeypatch)
    observed = reconcile(state, rid)
    result = continue_run(state, rid, observed["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert store.read_run(rid).status == RunStatus.COMPLETED
    assert store.read_run(rid).tool_calls == 3
    assert len(store.attempts(rid)) == 1
    assert sum(e.kind == "ptc.started" for e in store.events(rid)) == 2


@pytest.mark.parametrize("fault", ["unknown", "foreign_parent", "missing_finish", "identity"])
def test_reopen_requires_matching_finished_ptc_receipt(store, tmp_path, monkeypatch, fault):
    state, rid, client = interrupted_ptc(store, tmp_path, monkeypatch)
    observed = reconcile(state, rid)
    events = store.events(rid)
    children = {e.payload["attempt_id"] for e in events if e.kind == "ptc.started"}
    kind = "workspace.execution_created" if fault == "identity" else "ptc.finished"
    for event in events:
        if event.kind != kind or event.payload.get("attempt_id") not in children:
            continue
        if fault == "unknown":
            event.payload["status"] = "uncertain"
        elif fault == "identity":
            event.payload["execution_id"] = "b" * 64
        elif fault == "foreign_parent":
            event.payload["parent_attempt_id"] = new_id("attempt")
        else:
            event = event.model_copy(update={"kind": "missing"})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (event.model_dump_json(), rid, event.seq),
        )
    before = len(client.calls)
    result = continue_run(state, rid, observed["observation_hash"])
    assert result.exit_code == 6, (result.output, result.exception)
    assert store.read_run(rid).status == RunStatus.RECOVERY_REQUIRED
    assert not any(call[0] in {"rm", "create", "start", "exec"} for call in client.calls[before:])
