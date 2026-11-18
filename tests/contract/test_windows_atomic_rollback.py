"""The inverse atomic write retains both exact Windows versions for recovery."""

import asyncio
import os
import sys

import pytest
from test_apply_review import source
from test_windows_apply_execution import approve as approve_apply
from test_windows_apply_execution import simulated_exchange as simulated_exchange
from test_windows_apply_execution import update_fixture
from test_windows_rollback_execution import approve as approve_rollback
from test_windows_rollback_execution import view as inspect_rollback
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback

from coding_harness.applying import prepare
from coding_harness.applying import windows_rollback as rollback_controller
from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.rollback import prepare_rollback, prepare_rollback_continuation
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.applying.rollback_recovery_decision import (
    record_rollback_decision,
    rollback_decision_in_worker,
)
from coding_harness.applying.version_cleanup import review_version_cleanup
from coding_harness.contracts.rollback import WindowsRollbackExchangeResult
from coding_harness.contracts.rollback_recovery import RollbackRecoveryChoice
from coding_harness.state.rollback import RollbackOperations, RollbackRejected

pytestmark = pytest.mark.contract


@pytest.fixture
def atomic_rollback(windows_rollback, simulated_exchange, monkeypatch):
    monkeypatch.setattr(
        rollback_controller, "WindowsAtomicReplace", lambda files: simulated_exchange
    )
    return simulated_exchange


async def approved_update(tmp_path):
    state, run, project, _ = update_fixture(tmp_path)
    planned = await prepare.prepare_apply(state, run.run_id, project)
    approve_apply(state, planned)
    assert (await apply_in_worker(state, planned.operation.operation_id)).status == "APPLIED"
    return state, project, planned.operation


async def assert_restore(tmp_path):
    state, project, original = await approved_update(tmp_path)
    retained = project / original.slot_path(0)
    before = retained.stat()
    target = project / "src/数据.txt"
    current = target.stat()
    pending = await prepare_rollback(state, original.operation_id, project)
    rollback = pending.operation
    assert pending.status == "WAITING_APPROVAL" and rollback.plan.changes[0].operation == "update"
    with pytest.raises(RollbackRejected, match="WAITING_APPROVAL"):
        await rollback_in_worker(state, rollback.rollback_id)
    approve_rollback(state, rollback)
    result = await rollback_in_worker(state, rollback.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == 1
    assert isinstance(result.file_journal[0], WindowsRollbackExchangeResult)
    assert "windows_displaced" in result.model_dump(mode="json")["file_journal"][0]
    assert target.stat().st_ino == before.st_ino and target.read_bytes() == b"old\r\n"
    counter = project / rollback.slot_path(0)
    assert counter.stat().st_ino == current.st_ino and counter.read_bytes() == b"new\r\n"
    assert not retained.exists()
    review = await rollback_recovery_in_worker(state, rollback.rollback_id, project)
    assert review.entries[0].assessment == "RECORDED_RESTORE_OBSERVED"
    cleanup = await review_version_cleanup(state, rollback.rollback_id, project)
    assert cleanup.versions[0].status == "ELIGIBLE"
    return state, project, rollback, target, counter


@pytest.mark.parametrize("replace_path", ["target", "counter"])
async def test_windows_rollback_detects_same_byte_replacement_of_either_version(
    tmp_path, atomic_rollback, replace_path
):
    state, project, rollback, target, counter = await assert_restore(tmp_path)
    path = target if replace_path == "target" else counter
    alternative = path.with_name("replacement")
    alternative.write_bytes(path.read_bytes())
    alternative.replace(path)
    result = await rollback_recovery_in_worker(state, rollback.rollback_id, project)
    assert result.entries[0].assessment == "DIVERGED"
    if replace_path == "counter":
        cleanup = await review_version_cleanup(state, rollback.rollback_id, project)
        assert cleanup.versions[0].status == "VERSION_CHANGED"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows atomic inverse write")
async def test_native_windows_rolls_back_an_approved_update(tmp_path):
    await assert_restore(tmp_path)


_EXIT_AFTER_REVERSE_COMMIT = """
import os
import sys
from pathlib import Path
from coding_harness.applying.rollback_execute import execute_rollback
from coding_harness.runtime.windows_atomic import WindowsAtomicReplace

original = WindowsAtomicReplace.exchange
def exchange(self, *args):
    original(self, *args)
    os._exit(91)
WindowsAtomicReplace.exchange = exchange
execute_rollback(Path(sys.argv[1]), sys.argv[2])
"""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback controller interruption")
async def test_native_windows_keeps_both_versions_after_exit_before_journal(tmp_path):
    state, project, original = await approved_update(tmp_path)
    pending = await prepare_rollback(state, original.operation_id, project)
    rollback = pending.operation
    approve_rollback(state, rollback)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _EXIT_AFTER_REVERSE_COMMIT,
        str(state),
        rollback.rollback_id,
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
    interrupted = await rollback_in_worker(state, rollback.rollback_id)
    assert interrupted.status == "ROLLBACK_INCOMPLETE" and interrupted.files_written is None
    assert [item.state for item in interrupted.file_journal] == ["INTENT"]
    assert (project / "src/数据.txt").read_bytes() == b"old\r\n"
    assert (project / rollback.slot_path(0)).read_bytes() == b"new\r\n"
    assert not (project / original.slot_path(0)).exists()
    review = await rollback_recovery_in_worker(state, rollback.rollback_id, project)
    assert review.entries[0].assessment == "UNRESOLVED_INTENT"
    decision = await rollback_decision_in_worker(
        state,
        rollback.rollback_id,
        project,
        review.decision_evidence_hash,
        RollbackRecoveryChoice.ACCEPT_RESTORED,
    )
    assert decision.entry == review.entries[0] and decision.files_written == 0
    assert inspect_rollback(state, rollback.rollback_id) == interrupted


async def test_windows_replacement_rollback_checks_capability_before_approval(
    tmp_path, atomic_rollback
):
    state, project, original = await approved_update(tmp_path)
    pending = await prepare_rollback(state, original.operation_id, project)
    rollback = pending.operation
    approve_rollback(state, rollback)
    atomic_rollback.available = False
    with pytest.raises(RollbackRejected, match="ROLLBACK_WINDOWS_REPLACEMENT_UNSUPPORTED"):
        await rollback_in_worker(state, rollback.rollback_id)
    approved = inspect_rollback(state, rollback.rollback_id)
    assert approved.status == "APPROVED_NOT_ROLLED_BACK"
    assert approved.approval.approval.consumed_at is None and not approved.file_journal
    assert (project / original.slot_path(0)).read_bytes() == b"old\r\n"
    assert (project / "src/数据.txt").read_bytes() == b"new\r\n"
    assert not (project / rollback.slot_path(0)).exists()


async def test_atomic_rollback_controller_loss_keeps_the_two_versions_and_unknown_result(
    tmp_path, atomic_rollback
):
    state, project, original = await approved_update(tmp_path)
    rollback = (await prepare_rollback(state, original.operation_id, project)).operation
    approve_rollback(state, rollback)

    class ControllerLost(BaseException):
        pass

    def lose_controller():
        raise ControllerLost

    atomic_rollback.after_exchange = lose_controller
    with pytest.raises(ControllerLost):
        await rollback_in_worker(state, rollback.rollback_id)
    result = inspect_rollback(state, rollback.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert [entry.state for entry in result.file_journal] == ["INTENT"]
    assert (project / "src/数据.txt").read_bytes() == b"old\r\n"
    assert (project / rollback.slot_path(0)).read_bytes() == b"new\r\n"
    assert not (project / original.slot_path(0)).exists()
    report = await rollback_recovery_in_worker(state, rollback.rollback_id, project)
    assert report.entries[0].assessment == "UNRESOLVED_INTENT"
    decision = record_rollback_decision(
        state,
        rollback.rollback_id,
        project,
        report.decision_evidence_hash,
        RollbackRecoveryChoice.ACCEPT_RESTORED,
    )
    assert (
        decision.entry == report.entries[0]
        and inspect_rollback(state, rollback.rollback_id) == result
    )


async def test_windows_records_a_decision_before_a_transaction_commits(tmp_path, atomic_rollback):
    state, project, original = await approved_update(tmp_path)
    rollback = (await prepare_rollback(state, original.operation_id, project)).operation
    approve_rollback(state, rollback)

    class ControllerLost(BaseException):
        pass

    def lose_controller():
        raise ControllerLost

    atomic_rollback.before_exchange = lose_controller
    with pytest.raises(ControllerLost):
        await rollback_in_worker(state, rollback.rollback_id)
    report = await rollback_recovery_in_worker(state, rollback.rollback_id, project)
    decision = record_rollback_decision(
        state,
        rollback.rollback_id,
        project,
        report.decision_evidence_hash,
        RollbackRecoveryChoice.ACCEPT_BEFORE,
    )
    assert decision.entry == report.entries[0]
    assert (project / "src/数据.txt").read_bytes() == b"new\r\n"
    assert (project / original.slot_path(0)).read_bytes() == b"old\r\n"
    assert not (project / rollback.slot_path(0)).exists()


async def test_late_edit_during_atomic_rollback_is_preserved(tmp_path, atomic_rollback):
    state, project, original = await approved_update(tmp_path)
    rollback = (await prepare_rollback(state, original.operation_id, project)).operation
    approve_rollback(state, rollback)
    target = project / "src/数据.txt"
    atomic_rollback.before_exchange = lambda: target.write_bytes(b"local edit\r\n")
    result = await rollback_in_worker(state, rollback.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.operation.error_code == "WINDOWS_REPLACEMENT_VERSION_CHANGED"
    assert [entry.state for entry in result.file_journal] == ["INTENT"]
    assert target.read_bytes() == b"local edit\r\n"
    assert (project / original.slot_path(0)).read_bytes() == b"old\r\n"
    assert not (project / rollback.slot_path(0)).exists()


async def test_later_rollback_uses_a_fresh_approval_and_keeps_the_first_atomic_result(
    tmp_path, atomic_rollback, monkeypatch
):
    state, run, project, _ = source(
        tmp_path,
        original={"a.txt": b"old a\r\n", "b.txt": b"old b\r\n"},
        proposed={"a.txt": b"new a\r\n", "b.txt": b"new b\r\n"},
    )
    apply = await prepare.prepare_apply(state, run.run_id, project)
    approve_apply(state, apply)
    assert (await apply_in_worker(state, apply.operation.operation_id)).status == "APPLIED"
    first = (await prepare_rollback(state, apply.operation.operation_id, project)).operation
    approve_rollback(state, first)
    complete = RollbackOperations.file_restored

    def cancel_after_first(operations, key, *, moved, displaced):
        complete(operations, key, moved=moved, displaced=displaced)
        operations.request_cancel(key)

    with monkeypatch.context() as stops:
        stops.setattr(RollbackOperations, "file_restored", cancel_after_first)
        partial = await rollback_in_worker(state, first.rollback_id)
    assert partial.status == "ROLLBACK_CANCELLED" and partial.files_written == 1
    first_counter = project / first.slot_path(0)
    inode = first_counter.stat().st_ino
    continuation = (
        await prepare_rollback_continuation(state, first.rollback_id, project)
    ).operation
    assert [change.path for change in continuation.plan.changes] == ["b.txt"]
    assert continuation.approval_id != first.approval_id
    approve_rollback(state, continuation)
    finished = await rollback_in_worker(state, continuation.rollback_id)
    assert finished.status == "ROLLED_BACK" and finished.files_written == 1
    assert (project / "a.txt").read_bytes() == b"old a\r\n"
    assert (project / "b.txt").read_bytes() == b"old b\r\n"
    assert first_counter.stat().st_ino == inode and first_counter.read_bytes() == b"new a\r\n"
    assert (project / continuation.slot_path(0)).read_bytes() == b"new b\r\n"
