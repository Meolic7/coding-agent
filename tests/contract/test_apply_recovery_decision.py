"""Explicit recovery decisions use real interruption windows and durable audit evidence."""

import asyncio
import json
import os
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_apply_cancel import _PAUSED
from test_apply_execution import approved
from test_windows_apply_execution import apply_fixture, approve
from test_windows_apply_execution import windows_host as windows_host
from typer.testing import CliRunner

from coding_harness.applying import recovery_decision
from coding_harness.applying.execute import execute_apply, settle_after_exit
from coding_harness.applying.native import lock_project
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.recovery_decision import (
    read_decision,
    record_recovery_decision,
    recovery_decision_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice, WindowsObservedFile
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.apply_recovery import ApplyRecoveryDecisionRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Actual Linux apply interruption")


async def interrupted(tmp_path, boundary):
    state, run, project, _, apply = await approved(
        tmp_path, original={"data": b"old\r\n"}, proposed={"data": b"new\r\n"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        apply.operation_id,
        boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 15) == b"READY\n"
    finally:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(child.communicate(), 15)
    await asyncio.to_thread(settle_after_exit, state, apply.operation_id)
    return state, run, project, apply


def history(state, operation_id, run_id):
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return (
            ApplyOperations(store).evidence(operation_id),
            store.read_run(run_id),
            store.events(run_id),
        )


@linux
@pytest.mark.parametrize(
    "boundary,choice,data",
    [("before", "accept-baseline", b"old\r\n"), ("after", "accept-result", b"new\r\n")],
)
async def test_cli_records_an_independent_decision_and_retries_idempotently(
    tmp_path, boundary, choice, data
):
    state, run, project, apply = await interrupted(tmp_path, boundary)
    before, old_run, old_events = history(state, apply.operation_id, run.run_id)
    slot = project / apply.slot_path(0)
    retained = slot.read_bytes()
    cli = CliRunner()
    base = ["--state-dir", str(state)]
    reviewed = await asyncio.to_thread(
        cli.invoke,
        app,
        [*base, "review-apply-recovery", apply.operation_id, "--project", str(project), "--json"],
    )
    assert reviewed.exit_code == 6
    evidence = json.loads(reviewed.output)["decision_evidence_hash"]
    command = [
        *base,
        "record-apply-recovery",
        apply.operation_id,
        "--project",
        str(project),
        "--decision-evidence-hash",
        evidence,
        "--choice",
        choice,
        "--json",
    ]
    recorded = await asyncio.to_thread(cli.invoke, app, command)
    assert recorded.exit_code == 0, recorded.output
    decision = json.loads(recorded.output)
    assert decision["status"] == "DECISION_RECORDED" and decision["choice"] == choice
    assert decision["decision_evidence_hash"] == evidence and decision["files_written"] == 0
    assert not decision["restore_authorized"] and decision["entry"]["journal_state"] == "INTENT"
    after, new_run, events = history(state, apply.operation_id, run.run_id)
    assert before == after and old_run == new_run and after[0].files_written is None
    assert events[:-1] == old_events and events[-1].kind == "apply.recovery_decided"
    assert events[-1].payload == decision
    assert (project / "data").read_bytes() == data and slot.read_bytes() == retained
    contrary = "accept-result" if choice == "accept-baseline" else "accept-baseline"
    conflicting = await asyncio.to_thread(cli.invoke, app, [*command[:-2], contrary, "--json"])
    assert conflicting.exit_code == 6
    assert (
        json.loads(conflicting.output)["error_code"] == "APPLY_RECOVERY_DECISION_ALREADY_RECORDED"
    )
    (project / "data").write_bytes(b"later edit\r\n")
    retry = await asyncio.to_thread(cli.invoke, app, command)
    assert retry.exit_code == 0 and json.loads(retry.output) == decision
    assert history(state, apply.operation_id, run.run_id)[2] == events
    project.rename(tmp_path / "moved")
    fetched = cli.invoke(
        app, [*base, "inspect-apply-recovery-decision", apply.operation_id, "--json"]
    )
    assert fetched.exit_code == 0 and json.loads(fetched.output) == decision


@linux
@pytest.mark.parametrize("changed", ["stale", "no-backup", "wrong-choice"])
async def test_refuses_stale_or_unsupported_decisions_without_audit_changes(tmp_path, changed):
    state, run, project, apply = await interrupted(tmp_path, "after")
    review = await recovery_review_in_worker(state, apply.operation_id, project)
    choice = ApplyRecoveryChoice.ACCEPT_RESULT
    code = "APPLY_RECOVERY_CHOICE_NOT_SUPPORTED_BY_OBSERVATION"
    if changed == "stale":
        suspect = project / "data"
        replacement = project / "replacement"
        replacement.write_bytes(suspect.read_bytes())
        replacement.chmod(suspect.stat().st_mode & 0o777)
        replacement.replace(suspect)
        code = "APPLY_RECOVERY_DECISION_EVIDENCE_CHANGED"
    elif changed == "no-backup":
        (project / apply.slot_path(0)).unlink()
        review = await recovery_review_in_worker(state, apply.operation_id, project)
    else:
        choice = ApplyRecoveryChoice.ACCEPT_BASELINE
    before = history(state, apply.operation_id, run.run_id)
    with pytest.raises(ApplyRecoveryDecisionRejected, match=code):
        await recovery_decision_in_worker(
            state, apply.operation_id, project, review.decision_evidence_hash, choice
        )
    assert read_decision(state, apply.operation_id) is None
    assert history(state, apply.operation_id, run.run_id) == before


@linux
async def test_live_project_lock_rejects_decision_before_audit_writes(tmp_path):
    state, run, project, apply = await interrupted(tmp_path, "after")
    review = await recovery_review_in_worker(state, apply.operation_id, project)
    before = history(state, apply.operation_id, run.run_id)
    with EvaluationDirectory(project) as directory:
        lock_project(directory.descriptor)
        with pytest.raises(ApplyRecoveryDecisionRejected, match="APPLY_PROJECT_CONTROLLER_ACTIVE"):
            await recovery_decision_in_worker(
                state,
                apply.operation_id,
                project,
                review.decision_evidence_hash,
                ApplyRecoveryChoice.ACCEPT_RESULT,
            )
    assert history(state, apply.operation_id, run.run_id) == before


async def windows_interruption(tmp_path, monkeypatch):
    state, run, project, _ = apply_fixture(tmp_path)
    pending = await prepare_apply(state, run.run_id, project)
    approve(state, pending)
    apply_id = pending.operation.operation_id
    real = ApplyOperations.file_completed

    class Interrupted(BaseException):
        pass

    def stop(operations, key, status):
        if len(operations.journal(operations.record(key))) == 2:
            raise Interrupted
        return real(operations, key, status)

    with monkeypatch.context() as patch:
        patch.setattr(ApplyOperations, "file_completed", stop)
        with pytest.raises(Interrupted):
            execute_apply(state, apply_id)
    settle_after_exit(state, apply_id)
    review = await recovery_review_in_worker(state, apply_id, project)
    assert review.pending_decision is not None
    return state, project, apply_id, review


async def test_windows_simulated_delete_accepts_observed_version(
    tmp_path, windows_host, monkeypatch
):
    monkeypatch.setattr(
        recovery_decision, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
    )
    state, project, apply_id, review = await windows_interruption(tmp_path, monkeypatch)
    version = review.pending_decision.retained
    assert isinstance(version, WindowsObservedFile) and version.content_hash is not None
    decision = record_recovery_decision(
        state, apply_id, project, review.decision_evidence_hash, ApplyRecoveryChoice.ACCEPT_RESULT
    )
    assert decision.entry.retained == version and not decision.restore_authorized
    assert read_decision(state, apply_id) == decision
    assert not (project / "delete.txt").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows recovery-decision worker")
async def test_native_windows_recovery_decision_checks_moved_original(tmp_path, monkeypatch):
    state, project, apply_id, review = await windows_interruption(tmp_path, monkeypatch)
    decision = await recovery_decision_in_worker(
        state, apply_id, project, review.decision_evidence_hash, ApplyRecoveryChoice.ACCEPT_RESULT
    )
    assert decision.entry.retained == review.pending_decision.retained
    assert read_decision(state, apply_id) == decision
