"""Real frozen Docker export, host review, revocation, conflicts and approved apply."""

import asyncio
import os

import pytest

from coding_harness.applying.cancel import cancel_apply
from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.recovery import recovery_review_in_worker
from coding_harness.applying.review import review_in_worker
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.types import (
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_real_export_is_reviewable_and_subsequent_host_edits_are_conflicts(tmp_path):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = await asyncio.to_thread(docker_report, sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    project, state = tmp_path / "project", tmp_path / "control"
    await asyncio.to_thread(project.mkdir)
    await asyncio.to_thread((project / "main.py").write_text, "# old\n")
    store = SQLiteStore(state / "state.sqlite3")
    workspace = None
    try:
        script = ScriptDefinition(
            turns=[
                _tool(
                    "edit_file",
                    {
                        "path": "main.py",
                        "operation": "update",
                        "expected_hash": content_hash("# old\n"),
                        "content": "# candidate\n",
                    },
                ),
                [TextDelta(text="Prepared inert text"), TurnCompleted(stop_reason=StopReason.END)],
            ]
        )
        application, run, workspace = build_docker_run(
            state,
            Config(sandbox=sandbox),
            script,
            project,
            "Prepare a text edit",
            lambda _: None,
            store,
            report,
        )
        assert (await application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        before = store.read_run(run.run_id), store.events(run.run_id)
        review = await review_in_worker(state, run.run_id, project)
        assert review.status == "REVIEWED_NOT_AUTHORIZED" and review.files_written == 0
        assert review.entries[0].status == "BASELINE_MATCH_AT_REVIEW"
        assert (project / "main.py").read_text() == "# old\n"
        assert (store.read_run(run.run_id), store.events(run.run_id)) == before
        prepared = await prepare_apply(state, run.run_id, project)
        assert prepared.status == "WAITING_APPROVAL"
        ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, True)
        assert (
            ApplyOperations(store).view(prepared.operation.operation_id).status
            == "APPROVED_NOT_APPLIED"
        )
        assert (project / "main.py").read_text() == "# old\n"
        revoked = await prepare_apply(state, run.run_id, project)
        ApprovalService(store).decide(run.run_id, revoked.operation.approval_id, True)
        cancelled = await asyncio.to_thread(cancel_apply, state, revoked.operation.operation_id)
        assert cancelled.cancellation_confirmed and cancelled.operation.files_written == 0
        assert cancelled.operation.approval.approval.consumed_at is None
        assert (await apply_in_worker(state, revoked.operation.operation_id)).status == "CANCELLED"
        await asyncio.to_thread((project / "main.py").write_text, "# local user edit\n")
        review = await review_in_worker(state, run.run_id, project)
        assert review.status == "CONFLICT" and not review.apply_authorized
        assert (project / "main.py").read_text() == "# local user edit\n"
        conflicted = await apply_in_worker(state, prepared.operation.operation_id)
        assert conflicted.status == "CONFLICT" and conflicted.approval.approval.consumed_at is None
        assert (project / "main.py").read_text() == "# local user edit\n"
        await asyncio.to_thread((project / "main.py").write_text, "# old\n")
        replacement = await prepare_apply(state, run.run_id, project)
        ApprovalService(store).decide(run.run_id, replacement.operation.approval_id, True)
        applied = await apply_in_worker(state, replacement.operation.operation_id)
        assert applied.status == "APPLIED" and applied.files_written == 1
        assert (project / "main.py").read_text() == "# candidate\n"
        recovery = await recovery_review_in_worker(
            state, replacement.operation.operation_id, project
        )
        assert recovery.status == "REVIEWED_NOT_AUTHORIZED" and not recovery.restore_authorized
        assert recovery.entries[0].retained_state == "BASELINE"
        assert recovery.entries[0].assessment == "RECORDED_RESULT_OBSERVED"
        rollback = await prepare_rollback(state, replacement.operation.operation_id, project)
        ApprovalService(store).decide(run.run_id, rollback.operation.approval_id, True)
        assert (
            RollbackOperations(store).view(rollback.operation.rollback_id).status
            == "APPROVED_NOT_ROLLED_BACK"
        )
        assert (project / "main.py").read_text() == "# candidate\n"
        assert store.read_run(run.run_id).status == RunStatus.COMPLETED
        revoked_rollback = await prepare_rollback(
            state, replacement.operation.operation_id, project
        )
        ApprovalService(store).decide(run.run_id, revoked_rollback.operation.approval_id, True)
        stopped = await asyncio.to_thread(
            cancel_rollback, state, revoked_rollback.operation.rollback_id
        )
        assert stopped.cancellation_confirmed and stopped.operation.files_written == 0
        assert stopped.operation.approval.approval.consumed_at is None
        assert (
            await rollback_in_worker(state, revoked_rollback.operation.rollback_id)
        ).status == "ROLLBACK_CANCELLED"
        assert (project / "main.py").read_text() == "# candidate\n"
        restored = await rollback_in_worker(state, rollback.operation.rollback_id)
        assert restored.status == "ROLLED_BACK" and restored.files_written == 1
        assert (project / "main.py").read_text() == "# old\n"
        reviewed_rollback = await rollback_recovery_in_worker(
            state, rollback.operation.rollback_id, project
        )
        assert reviewed_rollback.status == "REVIEWED_NOT_AUTHORIZED"
        assert (
            reviewed_rollback.recorded_files_written
            == reviewed_rollback.confirmed_file_results
            == 1
        )
        assert reviewed_rollback.entries[0].original_matches_plan
        assert reviewed_rollback.entries[0].counter_state == "EXPECTED_CANDIDATE"
        assert not reviewed_rollback.continuation_authorized
        assert store.read_run(run.run_id).status == RunStatus.COMPLETED
        assert ApplyOperations(store).record(replacement.operation.operation_id).status == "APPLIED"
        assert store.model_requests(run.run_id) == []
    finally:
        try:
            if workspace is not None and workspace.ready:
                await workspace.cleanup()
        finally:
            store.close()
