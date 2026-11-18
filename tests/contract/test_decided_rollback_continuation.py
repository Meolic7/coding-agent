"""An accepted unresolved rollback can proceed only through a new scoped approval."""

import asyncio
import json
import os
import sys
from contextlib import closing

import pytest
from test_apply_review import source
from test_rollback_execution import _CRASH, inspect_rollback, prepared
from test_windows_apply_execution import approve as approve_apply
from test_windows_apply_execution import simulated_exchange as simulated_exchange
from test_windows_atomic_rollback import _EXIT_AFTER_REVERSE_COMMIT
from test_windows_atomic_rollback import atomic_rollback as atomic_rollback
from test_windows_rollback_execution import approve as approve_rollback
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback
from typer.testing import CliRunner

from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.rollback import prepare_rollback, prepare_rollback_continuation
from coding_harness.applying.rollback_execute import (
    execute_rollback,
    rollback_in_worker,
    settle_rollback_after_exit,
)
from coding_harness.applying.rollback_recovery import inspect_rollback_recovery
from coding_harness.applying.rollback_recovery_decision import (
    record_rollback_decision,
    rollback_decision_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import DecidedRollbackContinuationPlan
from coding_harness.contracts.rollback_recovery import RollbackRecoveryChoice
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux rollback crash windows")


async def decided(tmp_path, boundary):
    state, run, project, _, parent = await prepared(
        tmp_path,
        original={"a": b"old a\r\n", "b": b"old b\r\n"},
        proposed={"a": b"new a\r\n", "b": b"new b\r\n"},
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), parent.rollback_id, boundary
    )
    try:
        assert await asyncio.wait_for(process.wait(), 15) == 91
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    settle_rollback_after_exit(state, parent.rollback_id)
    report = inspect_rollback_recovery(state, parent.rollback_id, project)
    choice = (
        RollbackRecoveryChoice.ACCEPT_RESTORED
        if boundary == "after"
        else RollbackRecoveryChoice.ACCEPT_BEFORE
    )
    decision = record_rollback_decision(
        state, parent.rollback_id, project, report.decision_evidence_hash, choice
    )
    return state, run, project, parent, decision


@pytest.mark.parametrize("boundary", ["before", "after"])
@linux
async def test_fresh_approval_executes_only_the_remaining_scope(tmp_path, boundary):
    state, run, project, parent, decision = await decided(tmp_path, boundary)
    parent_view = inspect_rollback(state, parent.rollback_id)
    with pytest.raises(RollbackRejected, match="ROLLBACK_CONTINUATION_UNRESOLVED_INTENT"):
        await prepare_rollback_continuation(state, parent.rollback_id, project)
    pending = await prepare_rollback_continuation(
        state, parent.rollback_id, project, recovery_decision_id=decision.decision_id
    )
    operation = pending.operation
    former_slot = project / parent.slot_path(0)
    former = former_slot.stat().st_ino, former_slot.read_bytes()
    assert isinstance(operation.plan, DecidedRollbackContinuationPlan)
    assert operation.plan.decision == decision
    assert (
        operation.action.arguments["source_rollback_recovery_decision_id"] == decision.decision_id
    )
    expected = ["b"] if boundary == "after" else ["a", "b"]
    assert [change.path for change in operation.plan.changes] == expected
    assert operation.approval_id != parent.approval_id
    with pytest.raises(ApprovalRejected, match="WAITING_APPROVAL"):
        execute_rollback(state, operation.rollback_id)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(run.run_id, operation.approval_id, True)
    result = execute_rollback(state, operation.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == len(expected)
    assert (project / "a").read_bytes() == b"old a\r\n"
    assert (project / "b").read_bytes() == b"old b\r\n"
    assert (former_slot.stat().st_ino, former_slot.read_bytes()) == former
    assert inspect_rollback(state, parent.rollback_id) == parent_view
    checked = inspect_rollback_recovery(state, operation.rollback_id, project)
    assert checked.source_control_matches_plan and checked.status == "REVIEWED_NOT_AUTHORIZED"


@linux
async def test_preparation_and_approval_recheck_the_decision(tmp_path):
    state, run, project, parent, decision = await decided(tmp_path, "after")
    key = parent.rollback_id
    with pytest.raises(RollbackRejected, match="DECISION_NOT_FOUND"):
        await prepare_rollback_continuation(
            state, key, project, recovery_decision_id="rollback_recovery_" + "a" * 32
        )
    prepared = await prepare_rollback_continuation(
        state, key, project, recovery_decision_id=decision.decision_id
    )
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        operation = prepared.operation
        ApprovalService(store).decide(run.run_id, operation.approval_id, True)
        store.db.execute(
            "DELETE FROM events WHERE run_id=? AND json_extract(data, '$.kind')=?",
            (run.run_id, "rollback.recovery_decided"),
        )
        with pytest.raises(RollbackRejected, match="DECISION_CHANGED"):
            RollbackOperations(store).begin(operation.rollback_id)
        assert (
            RollbackOperations(store).view(operation.rollback_id).approval.approval.consumed_at
            is None
        )
    assert (project / "b").read_bytes() == b"new b\r\n"


@linux
async def test_changed_retained_version_rejects_execution_before_approval_consumption(tmp_path):
    state, run, project, parent, decision = await decided(tmp_path, "before")
    pending = await prepare_rollback_continuation(
        state,
        parent.rollback_id,
        project,
        recovery_decision_id=decision.decision_id,
    )
    operation = pending.operation
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(run.run_id, operation.approval_id, True)
    slot = project / parent.slot_path(0)
    replacement = slot.with_name("replacement")
    replacement.write_bytes(slot.read_bytes())
    replacement.chmod(slot.stat().st_mode & 0o777)
    replacement.replace(slot)
    with pytest.raises(RollbackRejected, match="PRECONDITION_CHANGED"):
        execute_rollback(state, operation.rollback_id)
    after = inspect_rollback(state, operation.rollback_id)
    assert after.status == "ROLLBACK_CONFLICT" and after.approval.approval.consumed_at is None
    assert (project / "a").read_bytes() == b"new a\r\n"


@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_windows_continuation_uses_the_observed_result_without_rewriting_history(
    tmp_path,
    atomic_rollback,
    boundary,
):
    state, run, project, _ = source(
        tmp_path,
        original={"a": b"old a\r\n", "b": b"old b\r\n"},
        proposed={"a": b"new a\r\n", "b": b"new b\r\n"},
    )
    apply = await prepare_apply(state, run.run_id, project)
    approve_apply(state, apply)
    assert (await apply_in_worker(state, apply.operation.operation_id)).status == "APPLIED"
    parent = (await prepare_rollback(state, apply.operation.operation_id, project)).operation
    approve_rollback(state, parent)

    class ControllerLost(BaseException):
        pass

    def interrupted():
        raise ControllerLost

    if boundary == "before":
        atomic_rollback.before_exchange = interrupted
    else:
        atomic_rollback.after_exchange = interrupted
    with pytest.raises(ControllerLost):
        await rollback_in_worker(state, parent.rollback_id)
    atomic_rollback.before_exchange = atomic_rollback.after_exchange = lambda: None
    historic = inspect_rollback(state, parent.rollback_id)
    reviewed = inspect_rollback_recovery(state, parent.rollback_id, project)
    choice = (
        RollbackRecoveryChoice.ACCEPT_RESTORED
        if boundary == "after"
        else RollbackRecoveryChoice.ACCEPT_BEFORE
    )
    decision = record_rollback_decision(
        state, parent.rollback_id, project, reviewed.decision_evidence_hash, choice
    )
    pending = await prepare_rollback_continuation(
        state,
        parent.rollback_id,
        project,
        recovery_decision_id=decision.decision_id,
    )
    operation = pending.operation
    approve_rollback(state, operation)
    outcome = await rollback_in_worker(state, operation.rollback_id)
    assert outcome.status == "ROLLED_BACK" and outcome.files_written == (
        1 if boundary == "after" else 2
    )
    assert (project / "a").read_bytes() == b"old a\r\n"
    assert (project / "b").read_bytes() == b"old b\r\n"
    assert inspect_rollback(state, parent.rollback_id) == historic


@linux
async def test_cli_continues_an_accepted_result_through_its_trusted_worker(tmp_path):
    state, run, project, parent, decision = await decided(tmp_path, "after")
    cli = CliRunner()
    prefix = ["--state-dir", str(state)]
    result = await asyncio.to_thread(
        cli.invoke,
        app,
        [
            *prefix,
            "prepare-rollback-continuation",
            parent.rollback_id,
            "--project",
            str(project),
            "--recovery-decision-id",
            decision.decision_id,
            "--json",
        ],
    )
    assert result.exit_code == 3, result.output
    proposal = json.loads(result.output)["operation"]
    assert [entry["path"] for entry in proposal["plan"]["changes"]] == ["b"]
    approval = await asyncio.to_thread(
        cli.invoke, app, [*prefix, "approve", run.run_id, proposal["approval_id"], "--json"]
    )
    assert approval.exit_code == 0, approval.output
    a = project / "a"
    before = a.stat().st_ino
    output = await asyncio.to_thread(
        cli.invoke, app, [*prefix, "rollback", proposal["rollback_id"], "--json"]
    )
    assert output.exit_code == 0, output.output
    assert json.loads(output.output)["files_written"] == 1 and a.stat().st_ino == before
    assert inspect_rollback(state, parent.rollback_id).files_written is None


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback transaction recovery")
async def test_native_windows_continues_after_transaction_commit_without_replaying_it(tmp_path):
    state, run, project, _ = source(
        tmp_path,
        original={"a.txt": b"old a\r\n", "b.txt": b"old b\r\n"},
        proposed={"a.txt": b"new a\r\n", "b.txt": b"new b\r\n"},
    )
    apply = await prepare_apply(state, run.run_id, project)
    approve_apply(state, apply)
    assert (await apply_in_worker(state, apply.operation.operation_id)).status == "APPLIED"
    parent = (await prepare_rollback(state, apply.operation.operation_id, project)).operation
    approve_rollback(state, parent)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _EXIT_AFTER_REVERSE_COMMIT,
        str(state),
        parent.rollback_id,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, error = await asyncio.wait_for(process.communicate(), timeout=20)
        assert process.returncode == 91, error
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    interrupted = await rollback_in_worker(state, parent.rollback_id)
    assert interrupted.status == "ROLLBACK_INCOMPLETE"
    current = project / "a.txt"
    version = current.stat().st_ino
    report = inspect_rollback_recovery(state, parent.rollback_id, project)
    decision = await rollback_decision_in_worker(
        state,
        parent.rollback_id,
        project,
        report.decision_evidence_hash,
        RollbackRecoveryChoice.ACCEPT_RESTORED,
    )
    pending = await prepare_rollback_continuation(
        state,
        parent.rollback_id,
        project,
        recovery_decision_id=decision.decision_id,
    )
    approve_rollback(state, pending.operation)
    completed = await rollback_in_worker(state, pending.operation.rollback_id)
    assert completed.status == "ROLLED_BACK" and completed.files_written == 1
    assert current.read_bytes() == b"old a\r\n" and current.stat().st_ino == version
    assert (project / "b.txt").read_bytes() == b"old b\r\n"
    assert inspect_rollback(state, parent.rollback_id) == interrupted
