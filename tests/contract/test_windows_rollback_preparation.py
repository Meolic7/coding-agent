"""Prepare version-bound Windows rollback approvals and enforce platform boundaries."""

import os
import shutil
from contextlib import closing
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_windows_apply_execution import apply_fixture, approve
from test_windows_apply_execution import windows_host as windows_host
from test_windows_apply_recovery import applied, facts

from coding_harness.applying import prepare, rollback
from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.rollback_execute import execute_rollback, rollback_in_worker
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.rollback import WINDOWS_ROLLBACK_WRITER, RollbackPlan
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state import rollback as rollback_state
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


async def test_windows_rollback_approval_binds_both_versions_without_dispatch(
    tmp_path, windows_host, monkeypatch
):
    monkeypatch.setattr(rollback_state, "sys", SimpleNamespace(platform="linux"))
    state, project, _, source_id, slot = await applied(tmp_path)
    before = facts(state, source_id)
    pending = await rollback.prepare_rollback(state, source_id, project)
    operation = pending.operation
    assert pending.status == "WAITING_APPROVAL" and not pending.execution_available
    assert operation.plan.writer_contract == WINDOWS_ROLLBACK_WRITER
    assert operation.binding.baseline_hash == operation.plan.source_review.observation_hash
    assert operation.action.arguments["writer_contract"] == WINDOWS_ROLLBACK_WRITER
    undo_create, undo_delete = operation.plan.changes
    assert (undo_create.path, undo_create.operation) == ("create.txt", "delete")
    assert (
        isinstance(undo_create.expected, WindowsObservedFile) and undo_create.expected.version_hash
    )
    assert undo_create.retained.content_hash is None
    assert (undo_delete.path, undo_delete.operation) == ("delete.txt", "create")
    assert undo_delete.expected.content_hash is None and undo_delete.retained.version_hash
    assert undo_delete.restore_hash == undo_delete.retained.content_hash
    assert undo_delete.restore_mode is None and project / undo_delete.retained_path == slot

    key = operation.rollback_id
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        run_id = operation.plan.source.plan.source_run_id
        ApprovalService(store).decide(run_id, operation.approval_id, True)
        operations = RollbackOperations(store)
        with pytest.raises(RollbackRejected, match="ROLLBACK_WRITER_PLATFORM_UNSUPPORTED"):
            operations.begin(key)
    with pytest.raises(RollbackRejected, match="ROLLBACK_WRITER_PLATFORM_UNSUPPORTED"):
        await rollback_in_worker(state, key)
    with pytest.raises(RollbackRejected, match="ROLLBACK_WRITER_PLATFORM_UNSUPPORTED"):
        execute_rollback(state, key)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        saved = RollbackOperations(store).view(key)
        assert saved.status == "APPROVED_NOT_ROLLED_BACK" and saved.file_journal == []
        assert saved.approval.approval.consumed_at is None and saved.files_written == 0
    assert facts(state, source_id) == before
    assert (project / "create.txt").read_bytes() == b"new\r\n"
    assert slot.read_bytes() == b"old\r\n" and not (project / "delete.txt").exists()


@pytest.mark.parametrize("fault", ["diverged", "unresolved"])
async def test_windows_rollback_rejects_unconfirmed_or_changed_effects(
    tmp_path, windows_host, fault
):
    if fault == "diverged":
        state, project, _, source_id, slot = await applied(tmp_path)
        slot.write_bytes(b"user edited the retained file\r\n")
    else:
        state, run, project, _ = apply_fixture(tmp_path)
        pending = await prepare.prepare_apply(state, run.run_id, project)
        approve(state, pending)
        move = windows_host.move_file

        class Interrupt(BaseException):
            pass

        def interrupted(*args):
            move(*args)
            raise Interrupt

        windows_host.move_file = interrupted
        source_id = pending.operation.operation_id
        with pytest.raises(Interrupt):
            await apply_in_worker(state, source_id)
    before = facts(state, source_id)
    with pytest.raises(RollbackRejected, match="ROLLBACK_REQUIRES_CONFIRMED_UNCHANGED_FILES"):
        await rollback.prepare_rollback(state, source_id, project)
    assert facts(state, source_id) == before
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        assert store.db.execute("SELECT COUNT(*) FROM rollback_operations").fetchone() == (0,)


async def test_windows_rollback_rejects_root_replacement_after_review(
    tmp_path, windows_host, monkeypatch
):
    state, project, _, source_id, _ = await applied(tmp_path)
    review = rollback.recovery_review_in_worker

    async def replaced(*args):
        result = await review(*args)
        original = project.rename(tmp_path / "displaced")
        shutil.copytree(original, project)
        return result

    monkeypatch.setattr(rollback, "recovery_review_in_worker", replaced)
    with pytest.raises(RollbackRejected, match="ROLLBACK_PREPARATION_TARGET_CHANGED"):
        await rollback.prepare_rollback(state, source_id, project)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        assert store.db.execute("SELECT COUNT(*) FROM rollback_operations").fetchone() == (0,)


async def test_windows_rollback_plan_cannot_be_retagged_as_posix(tmp_path, windows_host):
    state, project, _, source_id, _ = await applied(tmp_path)
    pending = await rollback.prepare_rollback(state, source_id, project)
    payload = pending.operation.plan.model_dump()
    payload["writer_contract"] = "posix-text-rollback-v1"
    with pytest.raises(ValidationError, match="ROLLBACK_REVIEW_WRITER_MISMATCH"):
        RollbackPlan.model_validate(payload)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback proposal from retained files")
async def test_native_windows_prepares_but_does_not_restore_files(tmp_path):
    state, project, _, source_id, slot = await applied(tmp_path)
    result = await rollback.prepare_rollback(state, source_id, project)
    assert result.status == "WAITING_APPROVAL" and result.execution_available
    assert result.operation.plan.writer_contract == WINDOWS_ROLLBACK_WRITER
    assert slot.read_bytes() == b"old\r\n" and not (project / "delete.txt").exists()
