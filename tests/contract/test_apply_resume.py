"""Resume interrupted applies with new approval and preservation of prior versions."""

import asyncio
import json
import os
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_apply_execution import approved
from test_apply_recovery_decision import history, interrupted
from test_apply_review import source
from test_windows_apply_execution import approve as approve_apply
from test_windows_apply_execution import windows_host as windows_host
from typer.testing import CliRunner

from coding_harness.applying import execute, recovery_decision
from coding_harness.applying.execute import apply_in_worker, execute_apply, settle_after_exit
from coding_harness.applying.native import AtomicRename
from coding_harness.applying.prepare import prepare_apply, prepare_apply_resume
from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.recovery_decision import (
    record_recovery_decision,
    recovery_decision_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.contracts.apply_operation import ApplyOperation, ResumedApplyPlan
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux atomic apply")


class Interrupted(BaseException):
    pass


async def interrupted_linux(tmp_path, monkeypatch, *, after=True):
    state, run, project, _, apply = await approved(
        tmp_path,
        original={name: f"old {name}\r\n".encode() for name in "abc"},
        proposed={name: f"new {name}\r\n".encode() for name in "abc"},
    )
    move = AtomicRename.move

    def stop(atomic, source, name, destination, target, *, exchange=False):
        if target == "b" and exchange and not after:
            raise Interrupted
        move(atomic, source, name, destination, target, exchange=exchange)
        if target == "b" and exchange:
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(AtomicRename, "move", stop)
        with pytest.raises(Interrupted):
            execute_apply(state, apply.operation_id)
    settle_after_exit(state, apply.operation_id)
    review = await recovery_review_in_worker(state, apply.operation_id, project)
    choice = ApplyRecoveryChoice.ACCEPT_RESULT if after else ApplyRecoveryChoice.ACCEPT_BASELINE
    decision = await recovery_decision_in_worker(
        state, apply.operation_id, project, review.decision_evidence_hash, choice
    )
    return state, run, project, apply, decision


def approve(state, operation):
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(operation.plan.source_run_id, operation.approval_id, True)


@linux
@pytest.mark.parametrize("after", [True, False])
async def test_resume_cli_writes_only_remaining_changes_and_retains_prior_approval(
    tmp_path, monkeypatch, after
):
    state, run, project, apply, decision = await interrupted_linux(
        tmp_path, monkeypatch, after=after
    )
    source_before, run_before, _ = history(state, apply.operation_id, run.run_id)
    untouched = ("a", "b") if after else ("a",)
    untouched_ids = {path: (project / path).stat().st_ino for path in untouched}
    retained = [project / apply.slot_path(index) for index in range(2)]
    retained_before = [(item.stat().st_ino, item.read_bytes()) for item in retained]
    response = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        [
            "--state-dir",
            str(state),
            "prepare-apply-resume",
            apply.operation_id,
            "--project",
            str(project),
            "--recovery-decision-id",
            decision.decision_id,
            "--json",
        ],
    )
    assert response.exit_code == 3, response.output
    operation = ApplyOperation.model_validate_json(
        json.dumps(json.loads(response.output)["operation"])
    )
    assert isinstance(operation.plan, ResumedApplyPlan) and operation.plan.decision == decision
    assert operation.action.arguments["source_apply_id"] == apply.operation_id
    assert operation.action.arguments["source_recovery_decision_id"] == decision.decision_id
    assert operation.approval_id != apply.approval_id
    with pytest.raises(ApplyOperationRejected, match="WAITING_APPROVAL"):
        await apply_in_worker(state, operation.operation_id)
    approve(state, operation)
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "APPLIED" and result.files_written == (1 if after else 2)
    assert [row.state for row in result.file_journal] == ["SKIPPED"] * len(untouched) + [
        "APPLIED"
    ] * result.files_written
    assert all((project / name).read_bytes() == f"new {name}\r\n".encode() for name in "abc")
    assert all((project / path).stat().st_ino == old for path, old in untouched_ids.items())
    assert [(item.stat().st_ino, item.read_bytes()) for item in retained] == retained_before
    source_after, run_after, _ = history(state, apply.operation_id, run.run_id)
    assert (
        source_after == source_before
        and run_after == run_before
        and source_after[0].files_written is None
    )


@linux
@pytest.mark.parametrize("changed", ["version", "retained", "decision"])
async def test_resume_approved_observation_requires_same_versions_and_decision(
    tmp_path, monkeypatch, changed
):
    state, run, project, apply, decision = await interrupted_linux(tmp_path, monkeypatch)
    pending = await prepare_apply_resume(state, apply.operation_id, project, decision.decision_id)
    approve(state, pending.operation)
    if changed == "decision":
        with closing(SQLiteStore(state / "state.sqlite3")) as store, store.transaction():
            entry = next(
                event
                for event in store.events(run.run_id)
                if event.kind == "apply.recovery_decided"
            )
            payload = entry.model_dump(mode="json")
            payload["payload"]["recorded_at"] = "2030-01-01T00:00:00Z"
            store.db.execute(
                "UPDATE events SET data=? WHERE seq=? AND run_id=?",
                (json.dumps(payload), entry.seq, entry.run_id),
            )
    else:
        target = project / ("a" if changed == "version" else apply.slot_path(0))
        replacement = target.with_name("replacement")
        replacement.write_bytes(target.read_bytes())
        replacement.chmod(target.stat().st_mode & 0o777)
        replacement.replace(target)
        with pytest.raises(ApplyReviewRejected, match="APPLY_RESUME_DECISION_EVIDENCE_CHANGED"):
            await prepare_apply_resume(state, apply.operation_id, project, decision.decision_id)
    result = await apply_in_worker(state, pending.operation.operation_id)
    assert result.status == "CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None
    assert (project / "c").read_bytes() == b"old c\r\n"


@linux
async def test_resume_requires_a_remaining_write(tmp_path):
    state, _, project, apply = await interrupted(tmp_path, "after")
    review = await recovery_review_in_worker(state, apply.operation_id, project)
    decision = await recovery_decision_in_worker(
        state,
        apply.operation_id,
        project,
        review.decision_evidence_hash,
        ApplyRecoveryChoice.ACCEPT_RESULT,
    )
    with pytest.raises(ApplyReviewRejected, match="APPLY_RESUME_NO_REMAINING_CHANGES"):
        await prepare_apply_resume(state, apply.operation_id, project, decision.decision_id)


@linux
async def test_resume_preserves_a_late_edit_and_declines_final_success(tmp_path, monkeypatch):
    state, _, project, apply, decision = await interrupted_linux(tmp_path, monkeypatch)
    pending = await prepare_apply_resume(state, apply.operation_id, project, decision.decision_id)
    approve(state, pending.operation)
    stage = execute.stage

    def edit_skipped(*args):
        stage(*args)
        (project / "a").write_bytes(b"late user version\r\n")

    monkeypatch.setattr(execute, "stage", edit_skipped)
    with pytest.raises(ApplyOperationRejected, match="APPLY_FINAL_STATE_CHANGED"):
        execute_apply(state, pending.operation.operation_id)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as reader:
        result = ApplyOperations(reader).view(pending.operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
    assert (project / "a").read_bytes() == b"late user version\r\n"


async def windows_resume(tmp_path, monkeypatch, *, simulate=False):
    state, run, project, _ = source(
        tmp_path,
        original={"b.txt": b"old b\r\n"},
        proposed={"a.txt": b"new a\r\n", "c.txt": b"new c\r\n"},
    )
    prepared = await prepare_apply(state, run.run_id, project)
    apply = prepared.operation
    approve_apply(state, prepared)
    complete = ApplyOperations.file_completed

    def stop(operations, key, status):
        if len(operations.journal(operations.record(key))) == 2:
            raise Interrupted
        complete(operations, key, status)

    with monkeypatch.context() as patch:
        patch.setattr(ApplyOperations, "file_completed", stop)
        with pytest.raises(Interrupted):
            execute_apply(state, apply.operation_id)
    settle_after_exit(state, apply.operation_id)
    checked = await recovery_review_in_worker(state, apply.operation_id, project)
    decision_args = (
        state,
        apply.operation_id,
        project,
        checked.decision_evidence_hash,
        ApplyRecoveryChoice.ACCEPT_RESULT,
    )
    if simulate:
        monkeypatch.setattr(
            recovery_decision, "sys", SimpleNamespace(platform="win32", executable=sys.executable)
        )
        decision = record_recovery_decision(*decision_args)
    else:
        decision = await recovery_decision_in_worker(*decision_args)
    before = history(state, apply.operation_id, run.run_id)[0]
    old = project / apply.slot_path(1)
    retained_ino = old.stat().st_ino
    unchanged_ino = (project / "a.txt").stat().st_ino
    pending = await prepare_apply_resume(state, apply.operation_id, project, decision.decision_id)
    approve(state, pending.operation)
    resumed = await apply_in_worker(state, pending.operation.operation_id)
    assert resumed.status == "APPLIED" and resumed.files_written == 1
    assert [row.state for row in resumed.file_journal] == ["SKIPPED", "SKIPPED", "APPLIED"]
    assert (project / "a.txt").stat().st_ino == unchanged_ino
    assert not (project / "b.txt").exists() and old.stat().st_ino == retained_ino
    assert (project / "c.txt").read_bytes() == b"new c\r\n"
    assert history(state, apply.operation_id, run.run_id)[0] == before


async def test_simulated_windows_resume_after_accepted_delete(tmp_path, windows_host, monkeypatch):
    await windows_resume(tmp_path, monkeypatch, simulate=True)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows resumed apply")
async def test_native_windows_resume_after_accepted_delete(tmp_path, monkeypatch):
    await windows_resume(tmp_path, monkeypatch)
