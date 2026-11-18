"""A recorded observation can support new rollback approval without rewriting apply history."""

import asyncio
import json
import os
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_apply_execution import approved
from test_apply_recovery_decision import history, interrupted, windows_interruption
from test_rollback_generations import stop_after_one
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback
from typer.testing import CliRunner

from coding_harness.applying import recovery_decision
from coding_harness.applying.execute import execute_apply, settle_after_exit
from coding_harness.applying.native import AtomicRename
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.recovery_decision import (
    record_recovery_decision,
    recovery_decision_in_worker,
)
from coding_harness.applying.rollback import prepare_rollback, prepare_rollback_continuation
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.cli.main import app
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice
from coding_harness.contracts.rollback import DecidedRollbackPlan, RollbackOperation
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.rollback import RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux atomic apply/rollback")


async def decide(state, operation, project, choice):
    checked = await recovery_review_in_worker(state, operation.operation_id, project)
    return await recovery_decision_in_worker(
        state, operation.operation_id, project, checked.decision_evidence_hash, choice
    )


def approve(state, operation):
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(
            operation.plan.source.plan.source_run_id, operation.approval_id, True
        )


@linux
async def test_cli_rollback_accepted_result_uses_separate_approval_and_preserves_intent(tmp_path):
    state, run, project, apply = await interrupted(tmp_path, "after")
    decision = await decide(state, apply, project, ApplyRecoveryChoice.ACCEPT_RESULT)
    before, original_run, _ = history(state, apply.operation_id, run.run_id)
    with pytest.raises(RollbackRejected, match="ROLLBACK_REQUIRES_CONFIRMED_UNCHANGED_FILES"):
        await prepare_rollback(state, apply.operation_id, project)
    prepared = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        [
            "--state-dir",
            str(state),
            "prepare-rollback",
            apply.operation_id,
            "--project",
            str(project),
            "--recovery-decision-id",
            decision.decision_id,
            "--json",
        ],
    )
    assert prepared.exit_code == 3, prepared.output
    pending = json.loads(prepared.output)["operation"]
    assert pending["plan"]["schema_version"] == "rollback-after-decision-plan-v1"
    assert pending["approval_id"] != apply.approval_id
    operation = RollbackOperation.model_validate_json(json.dumps(pending))
    assert isinstance(operation.plan, DecidedRollbackPlan) and operation.plan.decision == decision
    assert operation.action.arguments["source_recovery_decision_id"] == decision.decision_id
    assert operation.binding.artifact_hash == operation.plan.plan_hash
    with pytest.raises(RollbackRejected, match="WAITING_APPROVAL"):
        await rollback_in_worker(state, operation.rollback_id)
    approve(state, operation)
    restored = await rollback_in_worker(state, operation.rollback_id)
    assert restored.status == "ROLLED_BACK" and restored.files_written == 1
    assert (project / "data").read_bytes() == b"old\r\n"
    assert (project / operation.slot_path(0)).read_bytes() == b"new\r\n"
    after, run_after, _ = history(state, apply.operation_id, run.run_id)
    assert after == before and run_after == original_run
    checked = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert checked.status == "REVIEWED_NOT_AUTHORIZED" and checked.source_control_matches_plan


@linux
async def test_accepted_baseline_allows_only_the_confirmed_prefix_to_roll_back(
    tmp_path, monkeypatch
):
    state, run, project, _, apply = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    real = AtomicRename.move

    class Lost(BaseException):
        pass

    def stop(atomic, source, name, destination, target, *, exchange=False):
        if target == "b" and exchange:
            raise Lost
        return real(atomic, source, name, destination, target, exchange=exchange)

    with monkeypatch.context() as patch:
        patch.setattr(AtomicRename, "move", stop)
        with pytest.raises(Lost):
            execute_apply(state, apply.operation_id)
    settle_after_exit(state, apply.operation_id)
    decision = await decide(state, apply, project, ApplyRecoveryChoice.ACCEPT_BASELINE)
    assert decision.entry.path == "b"
    before = history(state, apply.operation_id, run.run_id)[0]
    pending = await prepare_rollback(
        state, apply.operation_id, project, recovery_decision_id=decision.decision_id
    )
    assert [change.path for change in pending.operation.plan.changes] == ["a"]
    approve(state, pending.operation)
    assert (await rollback_in_worker(state, pending.operation.rollback_id)).files_written == 1
    assert (project / "a").read_bytes() == b"old a" and (project / "b").read_bytes() == b"old b"
    assert (project / apply.slot_path(1)).read_bytes() == b"new b"
    assert history(state, apply.operation_id, run.run_id)[0] == before


@linux
@pytest.mark.parametrize("changed", ["before-plan", "after-plan", "receipt"])
async def test_changed_decision_or_version_prevents_an_approved_restore(tmp_path, changed):
    state, run, project, apply = await interrupted(tmp_path, "after")
    decision = await decide(state, apply, project, ApplyRecoveryChoice.ACCEPT_RESULT)
    if changed != "before-plan":
        pending = await prepare_rollback(
            state, apply.operation_id, project, recovery_decision_id=decision.decision_id
        )
        approve(state, pending.operation)
    if changed == "receipt":
        with closing(SQLiteStore(state / "state.sqlite3")) as store, store.transaction():
            row = next(
                event
                for event in store.events(run.run_id)
                if event.kind == "apply.recovery_decided"
            )
            replaced = row.model_dump(mode="json")
            replaced["payload"]["recorded_at"] = "2030-01-01T00:00:00Z"
            store.db.execute(
                "UPDATE events SET data=? WHERE run_id=? AND seq=?",
                (json.dumps(replaced), run.run_id, row.seq),
            )
    else:
        current = project / "data"
        replacement = project / "replacement"
        replacement.write_bytes(current.read_bytes())
        replacement.chmod(current.stat().st_mode & 0o777)
        replacement.replace(current)
    if changed == "before-plan":
        with pytest.raises(RollbackRejected, match="ROLLBACK_RECOVERY_DECISION_EVIDENCE_CHANGED"):
            await prepare_rollback(
                state, apply.operation_id, project, recovery_decision_id=decision.decision_id
            )
    else:
        result = await rollback_in_worker(state, pending.operation.rollback_id)
        assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
        assert result.approval.approval.consumed_at is None
        if changed == "receipt":
            assert result.operation.error_code == "ROLLBACK_RECOVERY_DECISION_CHANGED"
    assert (project / "data").read_bytes() == b"new\r\n"


async def windows_rollback_after_decision(
    tmp_path, monkeypatch, *, simulated=False, continue_after_first=False
):
    state, project, apply_id, review = await windows_interruption(tmp_path, monkeypatch)
    choice = ApplyRecoveryChoice.ACCEPT_RESULT
    if simulated:
        monkeypatch.setattr(
            recovery_decision, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
        )
        decision = record_recovery_decision(
            state, apply_id, project, review.decision_evidence_hash, choice
        )
    else:
        decision = await recovery_decision_in_worker(
            state, apply_id, project, review.decision_evidence_hash, choice
        )
    pending = await prepare_rollback(
        state, apply_id, project, recovery_decision_id=decision.decision_id
    )
    assert pending.operation.plan.source_decision == decision
    assert pending.operation.plan.changes[1].operation == "create"
    approve(state, pending.operation)
    if continue_after_first:
        prior = stop_after_one(state, pending.operation, monkeypatch)
        continued = await prepare_rollback_continuation(state, prior.operation.rollback_id, project)
        assert continued.operation.plan.source_decision == decision
        assert (
            continued.operation.action.arguments["source_recovery_decision_id"]
            == decision.decision_id
        )
        approve(state, continued.operation)
        result = await rollback_in_worker(state, continued.operation.rollback_id)
        assert result.status == "ROLLED_BACK" and result.files_written == 1
    else:
        assert (await rollback_in_worker(state, pending.operation.rollback_id)).files_written == 2
    assert not (project / "create.txt").exists()
    assert (project / "delete.txt").read_bytes() == b"old\r\n"
    assert (project / pending.operation.slot_path(0)).read_bytes() == b"new\r\n"


@pytest.mark.parametrize("continue_after_first", [False, True])
async def test_simulated_windows_rollback_accepts_a_decided_delete(
    tmp_path, windows_rollback, monkeypatch, continue_after_first
):
    await windows_rollback_after_decision(
        tmp_path, monkeypatch, simulated=True, continue_after_first=continue_after_first
    )


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback after apply decision")
async def test_native_windows_rollback_accepts_a_decided_delete(tmp_path, monkeypatch):
    await windows_rollback_after_decision(tmp_path, monkeypatch)
