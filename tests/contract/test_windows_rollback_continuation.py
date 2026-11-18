"""Exercise Windows continuation approvals and retained predecessor versions."""

import os
from contextlib import closing

import pytest
from test_apply_review import source
from test_windows_apply_execution import approve as approve_apply
from test_windows_rollback_execution import approve, prepared, view
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback

from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.rollback import (
    _persist_continuation,
    prepare_rollback,
    prepare_rollback_continuation,
)
from coding_harness.applying.rollback_execute import execute_rollback, rollback_in_worker
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.contracts.rollback import WINDOWS_CONTINUATION_WRITER, WindowsRollbackResult
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


async def partial(tmp_path, monkeypatch, *, delete_first=False):
    if delete_first:
        state, run, project, _ = source(
            tmp_path,
            original={"a-original.txt": b"old\r\n"},
            proposed={"z-candidate.txt": b"new\r\n"},
        )
        apply = await prepare_apply(state, run.run_id, project)
        approve_apply(state, apply)
        applied = await apply_in_worker(state, apply.operation.operation_id)
        assert applied.status == "APPLIED"
        pending = await prepare_rollback(state, applied.operation.operation_id, project)
        parent = pending.operation
        approve(state, parent)
    else:
        state, project, _, _, parent = await prepared(tmp_path)
    real = RollbackOperations.file_restored

    def stop(operations, key, *, moved):
        real(operations, key, moved=moved)
        operations.request_cancel(key)

    with monkeypatch.context() as patch:
        patch.setattr(RollbackOperations, "file_restored", stop)
        prior = execute_rollback(state, parent.rollback_id)
    assert prior.status == "ROLLBACK_CANCELLED" and prior.files_written == 1
    return state, project, prior


async def assert_continuation(tmp_path, monkeypatch, delete_first=False):
    state, project, prior = await partial(tmp_path, monkeypatch, delete_first=delete_first)
    parent = prior.operation
    first, remaining = parent.plan.changes
    first_moved = project / (first.path if delete_first else parent.slot_path(0))
    first_identity = first_moved.stat().st_ino
    candidate = await prepare_rollback_continuation(state, parent.rollback_id, project)
    operation = candidate.operation
    assert candidate.status == "WAITING_APPROVAL" and candidate.execution_available
    assert operation.plan.writer_contract == WINDOWS_CONTINUATION_WRITER
    assert operation.plan.changes == [remaining]
    assert operation.binding.operation == "host.rollback.continue"
    assert (
        operation.approval_id != parent.approval_id and operation.rollback_id != parent.rollback_id
    )
    with pytest.raises(RollbackRejected, match="WAITING_APPROVAL"):
        await rollback_in_worker(state, operation.rollback_id)
    approve(state, operation)
    finished = await rollback_in_worker(state, operation.rollback_id)
    assert finished.status == "ROLLED_BACK" and finished.files_written == 1
    assert isinstance(finished.file_journal[0], WindowsRollbackResult)
    assert view(state, parent.rollback_id) == prior and first_moved.stat().st_ino == first_identity
    original_path = first.path if delete_first else remaining.path
    candidate_path = remaining.path if delete_first else first.path
    assert (project / original_path).read_bytes() == b"old\r\n"
    assert not (project / candidate_path).exists()
    checked = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    restored, continued = checked.entries
    assert checked.status == "REVIEWED_NOT_AUTHORIZED" and checked.confirmed_file_results == 1
    assert restored.assessment == "UNCHANGED_UNSELECTED"
    assert (
        restored.ancestor_counters[0].matches_plan and continued.ancestor_counters[0].matches_plan
    )
    assert continued.assessment == "RECORDED_RESTORE_OBSERVED"
    with pytest.raises(RollbackRejected, match="ROLLBACK_CONTINUATION_CHAIN_UNSUPPORTED"):
        await prepare_rollback_continuation(state, operation.rollback_id, project)


@pytest.mark.parametrize("delete_first", [False, True])
async def test_windows_continuation_moves_only_remaining_files(
    tmp_path, windows_rollback, monkeypatch, delete_first
):
    await assert_continuation(tmp_path, monkeypatch, delete_first)


async def test_windows_continuation_rejects_same_bytes_in_a_replaced_predecessor_slot(
    tmp_path, windows_rollback, monkeypatch
):
    state, project, prior = await partial(tmp_path, monkeypatch)
    parent = prior.operation
    proposal = await prepare_rollback_continuation(state, parent.rollback_id, project)
    operation = proposal.operation
    approve(state, operation)
    counter = project / parent.slot_path(0)
    copy = counter.with_name("replacement")
    copy.write_bytes(counter.read_bytes())
    copy.replace(counter)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None
    assert not (project / "delete.txt").exists()
    assert (project / parent.plan.changes[1].retained_path).read_bytes() == b"old\r\n"
    assert view(state, parent.rollback_id) == prior


async def test_windows_continuation_rechecks_a_late_predecessor_slot_before_moving(
    tmp_path, windows_rollback, monkeypatch
):
    state, project, prior = await partial(tmp_path, monkeypatch)
    parent = prior.operation
    proposal = await prepare_rollback_continuation(state, parent.rollback_id, project)
    operation = proposal.operation
    approve(state, operation)
    real = RollbackOperations.file_intent
    late = project / parent.slot_path(1)

    def occupy(operations, key, index):
        real(operations, key, index)
        late.write_bytes(b"late user version\r\n")

    monkeypatch.setattr(RollbackOperations, "file_intent", occupy)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.operation.error_code == "ROLLBACK_ANCESTOR_COUNTER_CHANGED"
    assert [record.state for record in result.file_journal] == ["INTENT"]
    assert not (project / "delete.txt").exists()
    assert late.read_bytes() == b"late user version\r\n"
    assert view(state, parent.rollback_id) == prior


async def test_windows_continuation_binds_the_durable_predecessor_result(
    tmp_path, windows_rollback, monkeypatch
):
    state, project, prior = await partial(tmp_path, monkeypatch)
    review = await rollback_recovery_in_worker(state, prior.operation.rollback_id, project)
    first, remaining = review.entries
    assert first.counter is not None
    forged = first.counter.model_copy(update={"version_hash": "f" * 64})
    review = review.model_copy(
        update={"entries": [first.model_copy(update={"counter": forged}), remaining]}
    )
    with pytest.raises(RollbackRejected, match="ROLLBACK_CONTINUATION_JOURNAL_MISMATCH"):
        _persist_continuation(state, project, review, 900)
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        assert store.db.execute("SELECT COUNT(*) FROM rollback_operations").fetchone() == (1,)


async def test_windows_continuation_rejects_an_unconfirmed_move(
    tmp_path, windows_rollback, monkeypatch
):
    state, project, _, original, parent = await prepared(tmp_path)
    move = windows_rollback.move_file

    class Interrupted(BaseException):
        pass

    def lose_controller(source, file, version, target, name):
        move(source, file, version, target, name)
        if name == "delete.txt":
            raise Interrupted

    monkeypatch.setattr(windows_rollback, "move_file", lose_controller)
    with pytest.raises(Interrupted):
        await rollback_in_worker(state, parent.rollback_id)
    assert not original.exists() and (project / "delete.txt").read_bytes() == b"old\r\n"
    with pytest.raises(RollbackRejected, match="ROLLBACK_CONTINUATION_UNRESOLVED_INTENT"):
        await prepare_rollback_continuation(state, parent.rollback_id, project)
    assert view(state, parent.rollback_id).files_written is None


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows continuation worker and file moves")
async def test_native_windows_rollback_continuation_preserves_predecessor(tmp_path, monkeypatch):
    await assert_continuation(tmp_path, monkeypatch)
