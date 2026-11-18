"""Exercise approval consumption, protected versions, and interrupted durable cleanup."""

import asyncio
import json
import os
import sys
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest
from test_apply_recovery_review import completed
from test_rollback_execution import prepared as prepared_linux
from test_windows_rollback_execution import prepared as prepared_windows
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback
from typer.testing import CliRunner

from coding_harness.applying.native import AtomicRename
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.version_cleanup import (
    inspect_version_cleanup,
    prepare_version_cleanup,
    review_version_cleanup,
)
from coding_harness.applying.version_cleanup_execute import (
    cleanup_version_in_worker,
    execute_version_cleanup,
)
from coding_harness.cli.main import app
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state import version_cleanup as cleanup_state
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.version_cleanup import VersionCleanupRejected

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux retained-version cleanup")


async def proposal(state, operation_id, project):
    review = await review_version_cleanup(state, operation_id, project)
    index = next(item.index for item in review.versions if item.status == "ELIGIBLE")
    return (
        await prepare_version_cleanup(state, operation_id, project, index, review.review_hash)
    ).operation


def approve(state, cleanup, *, granted=True):
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(
            cleanup.plan.review.source_run_id, cleanup.approval_id, granted
        )


@linux
async def test_cli_cleans_only_exact_approved_slot_and_reopening_does_not_repeat(tmp_path):
    state, run, project, _, source = await completed(tmp_path)
    cleanup = await proposal(state, source.operation_id, project)
    selected = project / cleanup.plan.version.slot_path
    other = project / source.slot_path(2)
    other_before = (other.stat().st_ino, other.read_bytes())
    sources = {p.name: p.read_bytes() for p in project.iterdir() if p.is_file()}
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        before = ApplyOperations(store).evidence(source.operation_id)

    cli = CliRunner()
    command = [
        "--state-dir",
        str(state),
        "execute-version-cleanup",
        run.run_id,
        cleanup.cleanup_id,
        "--json",
    ]
    waiting = await asyncio.to_thread(cli.invoke, app, command)
    assert waiting.exit_code == 3 and json.loads(waiting.output)["error_code"] == "WAITING_APPROVAL"
    assert selected.exists()
    approve(state, cleanup)
    executed = await asyncio.to_thread(cli.invoke, app, command)
    assert executed.exit_code == 0, executed.output
    result = json.loads(executed.output)
    assert result["status"] == "CLEANED" and result["files_removed"] == 1
    assert result["approval"]["approval"]["consumed_at"] is not None
    assert result["quarantine_path"] is None and not selected.exists()
    assert not (project / cleanup.quarantine_path).exists()
    assert (other.stat().st_ino, other.read_bytes()) == other_before
    assert {p.name: p.read_bytes() for p in project.iterdir() if p.is_file()} == sources
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        assert ApplyOperations(store).evidence(source.operation_id) == before
    fresh = await review_version_cleanup(state, source.operation_id, project)
    assert fresh.versions[cleanup.plan.index].status == "MISSING"
    selected.write_bytes(b"new file at the same name")
    reopened = await asyncio.to_thread(cli.invoke, app, command)
    assert reopened.exit_code == 0 and json.loads(reopened.output) == result
    assert selected.read_bytes() == b"new file at the same name"


@linux
async def test_cleanup_removes_linux_rollback_counter_and_preserves_original(tmp_path):
    state, run, project, source, rollback = await prepared_linux(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    assert (await rollback_in_worker(state, rollback.rollback_id)).status == "ROLLED_BACK"
    cleanup = await proposal(state, rollback.rollback_id, project)
    counter = project / cleanup.plan.version.slot_path
    assert counter.read_bytes() == b"new"
    approve(state, cleanup)
    result = await cleanup_version_in_worker(state, run.run_id, cleanup.cleanup_id)
    assert result.status == "CLEANED" and result.files_removed == 1
    assert not counter.exists()
    assert (project / "data").read_bytes() == b"old"
    assert (project / source.slot_path(0)).read_bytes() == b"old"


@linux
@pytest.mark.parametrize("change", ["same_bytes", "editor", "rollback", "denied"])
async def test_refused_cleanup_preserves_approval_and_bytes(tmp_path, change):
    state, run, project, _, source = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cleanup = await proposal(state, source.operation_id, project)
    approve(state, cleanup, granted=change != "denied")
    slot = project / cleanup.plan.version.slot_path
    if change == "same_bytes":
        replacement = slot.with_name("replacement")
        replacement.write_bytes(slot.read_bytes())
        replacement.chmod(slot.stat().st_mode & 0o777)
        replacement.replace(slot)
    if change == "rollback":
        await prepare_rollback(state, source.operation_id, project)
    code = {
        "same_bytes": "VERSION_CLEANUP_OBSERVATION_CHANGED",
        "editor": "VERSION_CLEANUP_FILE_BUSY",
        "rollback": "VERSION_CLEANUP_OBSERVATION_CHANGED",
        "denied": "APPROVAL_DENIED",
    }[change]
    editor = slot.open("r+b") if change == "editor" else nullcontext()
    with editor:
        with pytest.raises(VersionCleanupRejected, match=f"^{code}$"):
            await cleanup_version_in_worker(state, run.run_id, cleanup.cleanup_id)
    found = inspect_version_cleanup(state, run.run_id, cleanup.cleanup_id)
    assert found.status == "NOT_STARTED" and found.files_removed == 0
    assert found.approval.approval.consumed_at is None
    assert slot.read_bytes() == b"old" and (project / "data").read_bytes() == b"new"


_EXIT_AFTER_MOVE = """
import os
import sys
from pathlib import Path
from coding_harness.applying.native import AtomicRename
from coding_harness.applying.version_cleanup_execute import execute_version_cleanup

move = AtomicRename.move
def crash(self, *args, **kwargs):
    move(self, *args, **kwargs)
    os._exit(91)
AtomicRename.move = crash
execute_version_cleanup(Path(sys.argv[1]), *sys.argv[2:])
"""


@linux
async def test_killed_worker_retains_quarantine_and_fences_preexisting_rollback_plan(tmp_path):
    state, run, project, _, source = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cleanup = await proposal(state, source.operation_id, project)
    pending_rollback = await prepare_rollback(state, source.operation_id, project)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        ApprovalService(store).decide(run.run_id, pending_rollback.operation.approval_id, False)
    approve(state, cleanup)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _EXIT_AFTER_MOVE, str(state), run.run_id, cleanup.cleanup_id
    )
    try:
        assert await asyncio.wait_for(process.wait(), 15) == 91
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    active = inspect_version_cleanup(state, run.run_id, cleanup.cleanup_id)
    assert active.status == "CLEANING" and active.files_removed is None
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        with pytest.raises(RollbackRejected, match="VERSION_CLEANUP_ALREADY_STARTED_FOR_SLOT"):
            RollbackOperations(store).prepare(pending_rollback.operation.plan)
    result = await cleanup_version_in_worker(state, run.run_id, cleanup.cleanup_id)
    assert result.status == "CLEANUP_INCOMPLETE" and result.files_removed is None
    assert result.error_code == "VERSION_CLEANUP_CONTROLLER_EXITED"
    assert result.approval.approval.consumed_at is not None
    assert result.quarantine_path == cleanup.quarantine_path
    assert (project / result.quarantine_path).read_bytes() == b"old"
    assert not (project / cleanup.plan.version.slot_path).exists()
    assert await cleanup_version_in_worker(state, run.run_id, cleanup.cleanup_id) == result


@linux
@pytest.mark.parametrize("restore_blocked", [False, True])
async def test_unapproved_inode_at_capture_is_preserved(tmp_path, monkeypatch, restore_blocked):
    state, run, project, _, source = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cleanup = await proposal(state, source.operation_id, project)
    approve(state, cleanup)
    slot = project / cleanup.plan.version.slot_path
    saved = slot.with_name("saved")
    move = AtomicRename.move
    replaced = False

    def replace_at_capture(self, src, name, dst, target):
        nonlocal replaced
        if replaced:
            return move(self, src, name, dst, target)
        replaced = True
        slot.rename(saved)
        slot.write_bytes(b"user data")
        move(self, src, name, dst, target)
        if restore_blocked:
            slot.write_bytes(b"other user data")

    monkeypatch.setattr(AtomicRename, "move", replace_at_capture)
    result = execute_version_cleanup(state, run.run_id, cleanup.cleanup_id)
    assert result.status == "CLEANUP_INCOMPLETE" and result.files_removed is None
    assert result.error_code == "VERSION_CLEANUP_CAPTURED_VERSION_CHANGED"
    assert saved.read_bytes() == b"old" and (project / "data").read_bytes() == b"new"
    quarantine = project / result.quarantine_path
    if restore_blocked:
        assert slot.read_bytes() == b"other user data" and quarantine.read_bytes() == b"user data"
    else:
        assert slot.read_bytes() == b"user data" and not quarantine.exists()


async def assert_windows_cleanup(tmp_path, *, in_worker):
    state, project, _, _, rollback = await prepared_windows(tmp_path)
    assert (await rollback_in_worker(state, rollback.rollback_id)).status == "ROLLED_BACK"
    cleanup = await proposal(state, rollback.rollback_id, project)
    approve(state, cleanup)
    run_id = cleanup.plan.review.source_run_id
    selected = project / cleanup.plan.version.slot_path
    assert selected.read_bytes() == b"new\r\n"
    result = (
        await cleanup_version_in_worker(state, run_id, cleanup.cleanup_id)
        if in_worker
        else execute_version_cleanup(state, run_id, cleanup.cleanup_id)
    )
    assert result.status == "CLEANED" and result.files_removed == 1
    assert result.approval.approval.consumed_at is not None
    assert not selected.exists() and (project / "delete.txt").read_bytes() == b"old\r\n"


async def test_windows_simulated_cleanup_uses_verified_handle(
    tmp_path, windows_rollback, monkeypatch
):
    files = windows_rollback

    def remove(parent, handle, expected):
        assert files.locked and files.paths[handle].parent == files.paths[parent]
        assert files.version(handle) == expected
        files.paths[handle].unlink()

    monkeypatch.setattr(files, "remove_open_file", remove, raising=False)
    monkeypatch.setattr(cleanup_state, "sys", SimpleNamespace(platform="win32"))
    await assert_windows_cleanup(tmp_path, in_worker=False)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows retained-version cleanup")
async def test_native_windows_cleanup_uses_verified_handle(tmp_path):
    await assert_windows_cleanup(tmp_path, in_worker=True)
