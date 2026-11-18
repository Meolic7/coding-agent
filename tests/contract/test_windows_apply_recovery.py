"""Read-only Windows recovery evidence after applied, interrupted and edited files."""

import os
import shutil
from contextlib import closing

import pytest
from test_windows_apply_execution import apply_fixture, approve
from test_windows_apply_execution import windows_host as windows_host

from coding_harness.applying import prepare, recovery
from coding_harness.applying.execute import apply_in_worker
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.types import content_hash
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def facts(state, operation_id):
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return ApplyOperations(store).evidence(operation_id)


async def applied(tmp_path):
    state, run, project, root = apply_fixture(tmp_path)
    pending = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, pending)
    finished = await apply_in_worker(state, pending.operation.operation_id)
    assert finished.status == "APPLIED"
    slot = finished.file_journal[-1].slot_path
    assert slot is not None
    return state, project, root, finished.operation.operation_id, project / slot


async def test_windows_recovery_uses_journal_and_retained_bytes_after_source_cleanup(
    tmp_path, windows_host
):
    state, project, root, key, slot = await applied(tmp_path)
    shutil.rmtree(root / "snapshot")
    shutil.rmtree(root / "changes")
    before = facts(state, key)
    result = await recovery.recovery_review_in_worker(state, key, project)
    assert result.status == "REVIEWED_NOT_AUTHORIZED" and result.recorded_files_written == 2
    assert not result.restore_authorized and result.files_written == 0
    assert [item.assessment for item in result.entries] == ["RECORDED_RESULT_OBSERVED"] * 2
    created, deleted = result.entries
    assert isinstance(created.current, WindowsObservedFile)
    assert created.current.mode is None and created.current.version_hash is not None
    assert created.retained_state == "MISSING" and deleted.retained_state == "BASELINE"
    assert deleted.current.content_hash is None and deleted.parent_matches_journal
    assert deleted.retained is not None and deleted.retained.content_hash == content_hash("old\r\n")
    assert slot.read_bytes() == b"old\r\n" and not (project / "delete.txt").exists()
    assert facts(state, key) == before


async def test_windows_recovery_distinguishes_unresolved_intent_even_with_expected_bytes(
    tmp_path, windows_host
):
    state, run, project, _ = apply_fixture(tmp_path)
    pending = await prepare.prepare_apply(state, run.run_id, project)
    approve(state, pending)
    move = windows_host.move_file

    class ProcessLost(BaseException):
        pass

    def after_rename(*arguments):
        move(*arguments)
        raise ProcessLost

    windows_host.move_file = after_rename
    key = pending.operation.operation_id
    with pytest.raises(ProcessLost):
        await apply_in_worker(state, key)
    before = facts(state, key)
    checked = await recovery.recovery_review_in_worker(state, key, project)
    assert checked.status == "REQUIRES_ATTENTION" and checked.recorded_files_written is None
    assert checked.entries[0].assessment == "RECORDED_RESULT_OBSERVED"
    last = checked.entries[-1]
    assert last.journal_state == "INTENT" and last.assessment == "UNRESOLVED_INTENT"
    assert last.retained_state == "BASELINE" and last.current_state == "RESULT"
    assert facts(state, key) == before


@pytest.mark.parametrize("changed", ["current", "retained", "missing"])
async def test_windows_recovery_reports_later_edits_without_changing_recorded_success(
    tmp_path, windows_host, changed
):
    state, project, _, key, slot = await applied(tmp_path)
    if changed == "current":
        (project / "create.txt").write_bytes(b"user-content\r\n")
    elif changed == "retained":
        slot.write_bytes(b"user-content\r\n")
    else:
        slot.unlink()
    before = facts(state, key)
    result = recovery.inspect_recovery(state, key, project)
    assert result.operation_status == "APPLIED" and result.status == "REQUIRES_ATTENTION"
    changed_entry = result.entries[0 if changed == "current" else 1]
    assert changed_entry.assessment == "DIVERGED"
    assert facts(state, key) == before


async def test_windows_recovery_rejects_reparse_in_retained_namespace(tmp_path, windows_host):
    state, project, _, key, slot = await applied(tmp_path)
    outside = slot.parent.rename(tmp_path / "moved-outside")
    try:
        slot.parent.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Symlink creation unavailable on this Windows runner")
        raise
    with pytest.raises(recovery.ApplyRecoveryRejected, match="TARGET_TYPE_INVALID"):
        recovery.inspect_recovery(state, key, project)
    assert (outside / slot.name).read_bytes() == b"old\r\n"


async def test_windows_recovery_rechecks_current_parent_after_retained_read(tmp_path, windows_host):
    state, project, _, key, slot = await applied(tmp_path)
    original_read = windows_host.read

    def change_parent(handle, size):
        data = original_read(handle, size)
        if windows_host.paths[handle] == slot and data:
            (project / "delete.txt").write_bytes(b"preserve user data")
        return data

    windows_host.read = change_parent
    with pytest.raises(recovery.ApplyRecoveryRejected, match="FILE_CHANGED_DURING_REVIEW"):
        recovery.inspect_recovery(state, key, project)
    assert (project / "delete.txt").read_bytes() == b"preserve user data"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows recovery worker and retained file")
async def test_native_windows_recovery_observes_original_and_current_bytes(tmp_path):
    state, project, _, key, slot = await applied(tmp_path)
    result = await recovery.recovery_review_in_worker(state, key, project)
    assert result.status == "REVIEWED_NOT_AUTHORIZED" and result.files_written == 0
    assert result.entries[-1].retained_state == "BASELINE" and slot.read_bytes() == b"old\r\n"
