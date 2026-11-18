"""Exercise the Windows rollback controller using simulated or native file handles."""

import json
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_windows_apply_execution import windows_host as windows_host
from test_windows_apply_recovery import applied, facts

from coding_harness.applying import rollback_recovery
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import execute_rollback, rollback_in_worker
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import BoundedProcess, DockerOutput
from coding_harness.state import rollback as rollback_state
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.fixture
def windows_rollback(windows_host, monkeypatch):
    monkeypatch.setattr(rollback_state, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        rollback_recovery,
        "sys",
        SimpleNamespace(platform="win32", executable=rollback_recovery.sys.executable),
    )
    apply_worker = BoundedProcess.call

    async def call(process, args, **kwargs):
        if args[2] == "coding_harness.applying.rollback_recovery":
            assert kwargs == {"timeout_seconds": 30, "limit": 1024 * 1024}
            try:
                review = rollback_recovery.inspect_rollback_recovery(
                    Path(args[3]), args[4], Path(args[5])
                )
            except ValueError as exc:
                return DockerOutput(6, json.dumps({"error_code": str(exc)}).encode(), b"")
            payload = {
                "review": review.model_dump(mode="json"),
                "observation_hash": review.observation_hash,
            }
            return DockerOutput(0, json.dumps(payload).encode(), b"")
        if args[2] != "coding_harness.applying.rollback_execute":
            return await apply_worker(process, args, **kwargs)
        assert kwargs["timeout_seconds"] == 60 and kwargs["limit"] == 65536
        try:
            view = execute_rollback(Path(args[3]), args[4])
        except ValueError as exc:
            return DockerOutput(1, json.dumps({"error_code": str(exc)}).encode(), b"")
        payload = {
            "rollback_id": args[4],
            "identity_hash": view.operation.identity_hash,
            "status": view.status,
        }
        return DockerOutput(0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(BoundedProcess, "call", call)
    return windows_host


def view(state, rollback_id):
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return RollbackOperations(store).view(rollback_id)


def approve(state, operation, granted=True):
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(
            operation.plan.source.plan.source_run_id, operation.approval_id, granted
        )


async def prepared(tmp_path, *, grant=True):
    state, project, _, apply_id, original = await applied(tmp_path)
    proposal = await prepare_rollback(state, apply_id, project)
    assert proposal.execution_available
    if grant:
        approve(state, proposal.operation)
    return state, project, apply_id, original, proposal.operation


async def assert_rollback(tmp_path):
    state, project, apply_id, original, operation = await prepared(tmp_path)
    before = facts(state, apply_id)
    restored_id = original.stat().st_ino
    displaced_id = (project / "create.txt").stat().st_ino
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == 2
    assert result.approval.approval.consumed_at is not None
    assert [item.state for item in result.file_journal] == ["RESTORED", "RESTORED"]
    assert not (project / "create.txt").exists() and not original.exists()
    assert (project / "delete.txt").read_bytes() == b"old\r\n"
    assert (project / "delete.txt").stat().st_ino == restored_id
    displaced = project / operation.slot_path(0)
    assert displaced.read_bytes() == b"new\r\n" and displaced.stat().st_ino == displaced_id
    assert not (project / operation.slot_path(1)).exists()
    assert facts(state, apply_id) == before
    (project / "delete.txt").write_bytes(b"later\r\n")
    assert await rollback_in_worker(state, operation.rollback_id) == result
    assert (project / "delete.txt").read_bytes() == b"later\r\n"


async def test_windows_rollback_restores_exact_original_and_preserves_created_version(
    tmp_path, windows_rollback
):
    await assert_rollback(tmp_path)


@pytest.mark.parametrize("granted", [None, False])
async def test_windows_rollback_does_not_dispatch_without_approval(
    tmp_path, windows_rollback, granted
):
    state, project, _, original, operation = await prepared(tmp_path, grant=False)
    if granted is not None:
        approve(state, operation, granted)
    expected = "WAITING_APPROVAL" if granted is None else "APPROVAL_DENIED"
    with pytest.raises(RollbackRejected, match=expected):
        await rollback_in_worker(state, operation.rollback_id)
    assert view(state, operation.rollback_id).approval.approval.consumed_at is None
    assert original.read_bytes() == b"old\r\n"
    assert (project / "create.txt").read_bytes() == b"new\r\n"


@pytest.mark.parametrize("artifact", ["current", "retained", "destination", "counter"])
async def test_windows_rollback_refuses_changed_preconditions_before_consumption(
    tmp_path, windows_rollback, artifact
):
    state, project, _, retained, operation = await prepared(tmp_path)
    if artifact == "destination":
        (project / "delete.txt").write_bytes(b"user file\r\n")
    elif artifact == "counter":
        counter_dir = (project / operation.slot_path(0)).parent
        counter_dir.mkdir()
        (counter_dir / "user.txt").write_bytes(b"user file\r\n")
    else:
        replaced = project / "create.txt" if artifact == "current" else retained
        copy = replaced.with_name("replacement")
        copy.write_bytes(replaced.read_bytes())
        copy.replace(replaced)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None and result.file_journal == []
    assert retained.read_bytes() == b"old\r\n"
    assert (project / "create.txt").read_bytes() == b"new\r\n"
    assert not (project / operation.slot_path(0)).exists()
    if artifact == "counter":
        assert result.operation.error_code == "ROLLBACK_SLOT_ALREADY_EXISTS"
        assert (counter_dir / "user.txt").read_bytes() == b"user file\r\n"


async def test_windows_rollback_never_overwrites_a_late_restore_collision(
    tmp_path, windows_rollback
):
    state, project, _, original, operation = await prepared(tmp_path)
    move = windows_rollback.move_file

    def insert_collision(source, handle, version, target, name):
        if name == "delete.txt":
            (project / name).write_bytes(b"late user data\r\n")
        move(source, handle, version, target, name)

    windows_rollback.move_file = insert_collision
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.operation.error_code == "ROLLBACK_DESTINATION_NAME_COLLISION"
    assert [item.state for item in result.file_journal] == ["RESTORED", "INTENT"]
    assert (project / "delete.txt").read_bytes() == b"late user data\r\n"
    assert original.read_bytes() == b"old\r\n"
    assert (project / operation.slot_path(0)).read_bytes() == b"new\r\n"


async def test_windows_rollback_interruption_after_move_keeps_unknown_effect(
    tmp_path, windows_rollback
):
    state, project, _, original, operation = await prepared(tmp_path)
    move = windows_rollback.move_file

    class ControllerLost(BaseException):
        pass

    def interrupt(*args):
        move(*args)
        raise ControllerLost

    windows_rollback.move_file = interrupt
    with pytest.raises(ControllerLost):
        await rollback_in_worker(state, operation.rollback_id)
    result = view(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert [item.state for item in result.file_journal] == ["INTENT"]
    assert original.read_bytes() == b"old\r\n" and not (project / "create.txt").exists()
    assert (project / operation.slot_path(0)).read_bytes() == b"new\r\n"
    report = await rollback_recovery.rollback_recovery_in_worker(
        state, operation.rollback_id, project
    )
    assert report.confirmed_file_results == 0 and report.recorded_files_written is None
    assert report.entries[0].current_state == "RESTORED"
    assert [entry.assessment for entry in report.entries] == ["UNRESOLVED_INTENT", "NOT_DISPATCHED"]


async def test_windows_rollback_honors_cancellation_between_moves(
    tmp_path, windows_rollback, monkeypatch
):
    state, project, _, original, operation = await prepared(tmp_path)
    restored = RollbackOperations.file_restored

    def cancel_after_first(operations, key, *, moved):
        restored(operations, key, moved=moved)
        cancel_rollback(state, key)

    monkeypatch.setattr(RollbackOperations, "file_restored", cancel_after_first)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CANCELLED" and result.files_written == 1
    assert [item.state for item in result.file_journal] == ["RESTORED"]
    assert original.read_bytes() == b"old\r\n" and not (project / "delete.txt").exists()
    report = await rollback_recovery.rollback_recovery_in_worker(
        state, operation.rollback_id, project
    )
    assert report.status == "REVIEWED_NOT_AUTHORIZED" and report.confirmed_file_results == 1
    assert [entry.assessment for entry in report.entries] == [
        "RECORDED_RESTORE_OBSERVED",
        "NOT_DISPATCHED",
    ]


async def test_windows_rollback_rechecks_the_first_version_after_all_dispatched(
    tmp_path, windows_rollback
):
    state, project, _, _, operation = await prepared(tmp_path)
    move = windows_rollback.move_file

    def edit_first_after_second(source, file, version, target, name):
        move(source, file, version, target, name)
        if name == "delete.txt":
            (project / operation.slot_path(0)).write_bytes(b"later edit\r\n")

    windows_rollback.move_file = edit_first_after_second
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.operation.error_code == "ROLLBACK_FINAL_STATE_CHANGED"
    assert [item.state for item in result.file_journal] == ["RESTORED", "RESTORED"]
    assert (project / operation.slot_path(0)).read_bytes() == b"later edit\r\n"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback handles and worker")
async def test_native_windows_rollback_restores_create_and_delete(tmp_path):
    await assert_rollback(tmp_path)
