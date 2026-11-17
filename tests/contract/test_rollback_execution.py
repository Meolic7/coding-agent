"""Actual approved inverse file operations; synthetic source runs never execute project code."""

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import timedelta

import pytest
from test_apply_recovery_review import completed
from test_apply_review import sql_facts
from typer.testing import CliRunner

from coding_harness.applying.native import AtomicRename, lock_project
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.applying.rollback_execute import (
    execute_rollback,
    rollback_in_worker,
    rollback_lock,
)
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import Decision, utc_now
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux atomic rollback"),
]


async def prepared(tmp_path, *, grant=True, **kwargs):
    state, run, project, root, source = await completed(tmp_path, **kwargs)
    view = await prepare_rollback(state, source.operation_id, project)
    if grant:
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, view.operation.approval_id, True)
        store.close()
    return state, run, project, source, view.operation


def inspect_rollback(state, rollback_id):
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return RollbackOperations(store).view(rollback_id)
    finally:
        store.close()


async def test_real_worker_restores_create_update_delete_and_keeps_both_version_histories(tmp_path):
    state, run, project, source, operation = await prepared(tmp_path)
    before = sql_facts(state, run.run_id)
    originals = {
        c.retained_path: (project / c.retained_path).stat().st_ino
        for c in operation.plan.changes
        if c.restore_hash is not None
    }
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == 3
    assert result.approval.approval.consumed_at is not None
    assert not (project / "new.txt").exists()
    assert (project / "old.txt").read_bytes() == b"delete\n"
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
    assert (project / operation.slot_path(0)).read_bytes() == b"create\n"
    assert not (project / operation.slot_path(1)).exists()
    assert (project / operation.slot_path(2)).read_bytes() == b"new\r\n"
    for rel, inode in originals.items():
        assert (project / rel).stat().st_ino == inode
    assert (project / "src/main.py").stat().st_ino != (project / source.slot_path(2)).stat().st_ino
    for change in operation.plan.changes:
        if change.restore_mode is not None:
            assert (project / change.path).stat().st_mode & 0o777 == change.restore_mode
    store = SQLiteStore.read_only(state / "state.sqlite3")
    assert ApplyOperations(store).record(source.operation_id) == operation.plan.source
    store.close()
    after = sql_facts(state, run.run_id)
    assert [after[i] for i in (0, 1, 3)] == [before[i] for i in (0, 1, 3)]
    assert all(f.state == "RESTORED" for f in result.file_journal)


@pytest.mark.parametrize("gate", ["pending", "denied", "expired"])
async def test_missing_current_approval_causes_no_file_or_counterversion_effect(
    tmp_path, gate, monkeypatch
):
    state, run, project, source, operation = await prepared(
        tmp_path, grant=False, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if gate != "pending":
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, operation.approval_id, gate == "expired")
        store.close()
    if gate == "expired":
        real = RollbackOperations
        monkeypatch.setattr(
            "coding_harness.applying.rollback_execute.RollbackOperations",
            lambda store: real(store, lambda: utc_now() + timedelta(days=1)),
        )
    with pytest.raises(ApprovalRejected):
        execute_rollback(state, operation.rollback_id)
    assert (project / "data").read_bytes() == b"new"
    assert not (project / ".harness" / operation.rollback_id).exists()
    assert inspect_rollback(state, operation.rollback_id).approval.approval.consumed_at is None


@pytest.mark.parametrize(
    "changed",
    [
        "current",
        "mode",
        "retained",
        "retained_mode",
        "root",
        "unselected_version",
        "symlink",
        "hardlink",
    ],
)
async def test_changed_versions_or_scope_reject_before_consuming_approval(tmp_path, changed):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if changed in {"current", "unselected_version"}:
        (project / "data").write_bytes(b"new" if changed == "unselected_version" else b"user edit")
    elif changed == "mode":
        (project / "data").chmod(0o640)
    elif changed == "retained":
        (project / source.slot_path(0)).write_bytes(b"old editor edit")
    elif changed == "retained_mode":
        (project / source.slot_path(0)).chmod(0o640)
    elif changed == "root":
        project.rename(tmp_path / "previous")
        shutil.copytree(tmp_path / "previous", project)
    else:
        target = tmp_path / "external"
        target.write_bytes(b"external private")
        (project / "data").unlink()
        if changed == "symlink":
            (project / "data").symlink_to(target)
        else:
            os.link(target, project / "data")
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None
    assert not (project / ".harness" / operation.rollback_id).exists()


async def test_completed_repeat_returns_history_without_touching_later_user_edit(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    original = await rollback_in_worker(state, operation.rollback_id)
    (project / "data").write_bytes(b"later user edit")
    project.rename(tmp_path / "moved")

    def forbidden(*args, **kwargs):
        pytest.fail("Completed operation must not initialize native writes")

    monkeypatch.setattr("coding_harness.applying.rollback_execute.AtomicRename", forbidden)
    assert execute_rollback(state, operation.rollback_id) == original
    assert (tmp_path / "moved/data").read_bytes() == b"later user edit"


@pytest.mark.parametrize("when", ["before", "after"])
async def test_edit_inside_atomic_window_preserves_actual_candidate_and_user_bytes(
    tmp_path, monkeypatch, when
):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    real = AtomicRename.move
    calls = 0

    def raced(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1 and when == "before":
            (project / "data").write_bytes(b"new user edit")
        result = real(self, *args, **kwargs)
        if calls == 1 and when == "after":
            (project / "data").write_bytes(b"new user edit")
        return result

    monkeypatch.setattr(AtomicRename, "move", raced)
    with pytest.raises(RollbackRejected):
        execute_rollback(state, operation.rollback_id)
    view = inspect_rollback(state, operation.rollback_id)
    assert view.status == "ROLLBACK_INCOMPLETE" and view.files_written is None
    assert view.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == b"new user edit"
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert (project / operation.slot_path(0)).read_bytes() == (
        b"old" if when == "before" else b"new"
    )
    with pytest.raises(RollbackRejected, match="REQUIRES_NEW_DECISION"):
        execute_rollback(state, operation.rollback_id)


async def test_displaced_open_editor_inode_remains_available_after_success(tmp_path):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    with (project / "data").open("r+b") as editor:
        result = await rollback_in_worker(state, operation.rollback_id)
        editor.seek(0)
        editor.write(b"late candidate editor")
        editor.truncate()
        editor.flush()
    assert result.status == "ROLLED_BACK"
    assert (project / "data").read_bytes() == b"old"
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert (project / operation.slot_path(0)).read_bytes() == b"late candidate editor"


@pytest.mark.parametrize("when", ["staged", "effect"])
async def test_retained_source_edit_is_preserved_and_not_reported_as_a_success(
    tmp_path, monkeypatch, when
):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    import coding_harness.applying.rollback_execute as executing

    real_stage, real_move = executing.stage, AtomicRename.move

    def staged(*args):
        result = real_stage(*args)
        if when == "staged":
            (project / source.slot_path(0)).write_bytes(b"late old editor")
        return result

    def moved(self, *args, **kwargs):
        result = real_move(self, *args, **kwargs)
        if when == "effect":
            (project / source.slot_path(0)).write_bytes(b"late old editor")
        return result

    monkeypatch.setattr(executing, "stage", staged)
    monkeypatch.setattr(AtomicRename, "move", moved)
    with pytest.raises(RollbackRejected):
        execute_rollback(state, operation.rollback_id)
    assert inspect_rollback(state, operation.rollback_id).status == "ROLLBACK_INCOMPLETE"
    assert (project / source.slot_path(0)).read_bytes() == b"late old editor"
    assert (project / "data").read_bytes() == (b"new" if when == "staged" else b"old")


async def test_counter_directory_replacement_does_not_follow_new_directory(tmp_path, monkeypatch):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    import coding_harness.applying.rollback_execute as executing

    real = executing.stage

    def moved(*args):
        result = real(*args)
        directory = project / ".harness" / operation.rollback_id
        directory.rename(tmp_path / "saved-stage")
        directory.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(executing, "stage", moved)
    with pytest.raises(RollbackRejected, match="PRIVATE_DIRECTORY_CHANGED"):
        execute_rollback(state, operation.rollback_id)
    assert (project / "data").read_bytes() == b"new"
    assert (tmp_path / "saved-stage/0000.original").read_bytes() == b"old"
    assert inspect_rollback(state, operation.rollback_id).files_written is None


async def test_parent_symlink_replacement_cannot_redirect_writes_to_external_files(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"src/data": b"old"}, proposed={"src/data": b"new"}
    )
    external = tmp_path / "external"
    external.mkdir()
    (external / "data").write_bytes(b"external canary")
    real = AtomicRename.move

    def moved(self, *args, **kwargs):
        (project / "src").rename(tmp_path / "moved-parent")
        (project / "src").symlink_to(external, target_is_directory=True)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AtomicRename, "move", moved)
    with pytest.raises(ValueError):
        execute_rollback(state, operation.rollback_id)
    assert (external / "data").read_bytes() == b"external canary"
    assert inspect_rollback(state, operation.rollback_id).files_written is None


_CRASH = """
import os, sys
from pathlib import Path
from coding_harness.applying.rollback_execute import execute_rollback
from coding_harness.applying.native import AtomicRename
real=AtomicRename.move
def crash(self, *args, **kwargs):
    if sys.argv[3] == 'before':
        os._exit(91)
    real(self, *args, **kwargs)
    os._exit(91)
AtomicRename.move=crash
execute_rollback(Path(sys.argv[1]), sys.argv[2])
"""


@pytest.mark.parametrize("when", ["before", "after"])
async def test_actual_child_exit_preserves_intent_and_forbids_replay(tmp_path, when):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), operation.rollback_id, when
    )
    assert await asyncio.wait_for(child.wait(), 15) == 91
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == (b"new" if when == "before" else b"old")
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert (project / operation.slot_path(0)).read_bytes() == (
        b"old" if when == "before" else b"new"
    )
    with pytest.raises(RollbackRejected, match="REQUIRES_NEW_DECISION"):
        execute_rollback(state, operation.rollback_id)


async def test_result_storage_failure_keeps_unknown_intent_after_actual_effect(
    tmp_path, monkeypatch
):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )

    def failed(*args):
        raise sqlite3.OperationalError("injected result transaction failure")

    monkeypatch.setattr(RollbackOperations, "file_restored", failed)
    with pytest.raises(sqlite3.OperationalError):
        execute_rollback(state, operation.rollback_id)
    result = inspect_rollback(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == b"old"
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert (project / operation.slot_path(0)).read_bytes() == b"new"


@pytest.mark.parametrize("lock", ["operation", "project"])
async def test_existing_controller_prevents_dispatch_and_approval_consumption(tmp_path, lock):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if lock == "operation":
        with rollback_lock(state, operation.rollback_id):
            with pytest.raises(RollbackRejected, match="ACTIVE"):
                await rollback_in_worker(state, operation.rollback_id)
    else:
        with EvaluationDirectory(project) as root:
            lock_project(root.descriptor)
            with pytest.raises(RollbackRejected, match="ACTIVE"):
                await rollback_in_worker(state, operation.rollback_id)
    assert inspect_rollback(state, operation.rollback_id).approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"new"


async def test_cli_executes_only_explicit_approved_rollback(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["--state-dir", str(state), "rollback", operation.rollback_id, "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "ROLLED_BACK"
    assert (project / "data").read_bytes() == b"old"


def test_missing_control_or_bad_id_creates_no_state(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(app, ["--state-dir", str(state), "rollback", "bad", "--json"])
    assert result.exit_code == 2 and not state.exists()


_SLEEP_AFTER_EFFECT = """
import sys, time
from pathlib import Path
from coding_harness.applying.rollback_execute import execute_rollback
from coding_harness.applying.native import AtomicRename
state, operation = Path(sys.argv[1]), sys.argv[2]
real = AtomicRename.move
def paused(self, *args, **kwargs):
    real(self, *args, **kwargs)
    (state / 'rollback.paused').write_text('effect reached')
    time.sleep(60)
AtomicRename.move = paused
execute_rollback(state, operation)
"""


@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
async def test_real_bounded_worker_is_reaped_before_unknown_metadata_settlement(
    tmp_path, monkeypatch, interruption
):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    from coding_harness.runtime.docker_client import BoundedProcess

    real = BoundedProcess.call

    async def redirected(self, arguments, **kwargs):
        assert arguments[:3] == ["-I", "-m", "coding_harness.applying.rollback_execute"]
        kwargs["timeout_seconds"] = 3
        return await real(
            self, ["-I", "-c", _SLEEP_AFTER_EFFECT, str(state), operation.rollback_id], **kwargs
        )

    monkeypatch.setattr(BoundedProcess, "call", redirected)
    if interruption == "timeout":
        with pytest.raises(TimeoutError):
            await rollback_in_worker(state, operation.rollback_id)
    else:
        task = asyncio.create_task(rollback_in_worker(state, operation.rollback_id))
        try:

            def wait_for_effect():
                deadline = time.monotonic() + 5
                while not (state / "rollback.paused").exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Trusted child did not reach the effect")
                    time.sleep(0.01)

            await asyncio.to_thread(wait_for_effect)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert (state / "rollback.paused").exists()
    view = inspect_rollback(state, operation.rollback_id)
    assert view.status == "ROLLBACK_INCOMPLETE" and view.files_written is None
    assert view.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == b"old"
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert (project / operation.slot_path(0)).read_bytes() == b"new"
    with rollback_lock(state, operation.rollback_id):
        pass


@pytest.mark.parametrize("tamper", ["count", "result", "slot", "finish"])
async def test_stored_success_requires_complete_bound_file_results(tmp_path, tamper):
    state, _, _, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    await rollback_in_worker(state, operation.rollback_id)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        if tamper == "count":
            original = RollbackOperations(store).record(operation.rollback_id)
            store.db.execute(
                "UPDATE rollback_operations SET data=?",
                (original.model_copy(update={"files_written": 0}).model_dump_json(),),
            )
        elif tamper == "result":
            store.db.execute("DELETE FROM rollback_events WHERE kind='file.restored'")
        elif tamper == "slot":
            for seq, raw in store.db.execute(
                "SELECT seq, data FROM rollback_events WHERE kind LIKE 'file.%'"
            ).fetchall():
                data = json.loads(raw)
                data["slot_path"] = "../../outside"
                store.db.execute(
                    "UPDATE rollback_events SET data=? WHERE seq=?", (json.dumps(data), seq)
                )
        else:
            data = {"status": "ROLLBACK_CONFLICT", "error_code": None}
            store.db.execute(
                "UPDATE rollback_events SET data=? WHERE kind='rollback.finished'",
                (json.dumps(data),),
            )
        with pytest.raises(RollbackRejected):
            RollbackOperations(store).view(operation.rollback_id)
    finally:
        store.close()


async def test_second_approved_inverse_cannot_replay_a_first_completed_rollback(tmp_path):
    state, run, project, source, first = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    second = (await prepare_rollback(state, source.operation_id, project)).operation
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, second.approval_id, True)
    store.close()
    assert (await rollback_in_worker(state, first.rollback_id)).status == "ROLLED_BACK"
    result = await rollback_in_worker(state, second.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"old"


async def test_unselected_path_changes_during_partial_rollback_remain_user_owned(
    tmp_path, monkeypatch
):
    from test_apply_execution import approved

    from coding_harness.applying.execute import execute_apply

    state, run, project, _, source = await approved(
        tmp_path,
        original={"a": b"old a", "b": b"old b"},
        proposed={"a": b"new a", "b": b"new b"},
    )
    real_completed = ApplyOperations.file_completed

    def stop_after_first(self, operation_id, status):
        real_completed(self, operation_id, status)
        self.request_cancel(operation_id)

    with monkeypatch.context() as patch:
        patch.setattr(ApplyOperations, "file_completed", stop_after_first)
        assert execute_apply(state, source.operation_id).status == "CANCELLED"
    operation = (await prepare_rollback(state, source.operation_id, project)).operation
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, operation.approval_id, True)
    store.close()
    real_move = AtomicRename.move

    def edited(self, *args, **kwargs):
        result = real_move(self, *args, **kwargs)
        (project / "b").write_bytes(b"user b edit")
        return result

    monkeypatch.setattr(AtomicRename, "move", edited)
    with pytest.raises(RollbackRejected, match="UNSELECTED_PATH_CHANGED"):
        execute_rollback(state, operation.rollback_id)
    assert inspect_rollback(state, operation.rollback_id).files_written is None
    assert (project / "a").read_bytes() == b"old a"
    assert (project / "b").read_bytes() == b"user b edit"


async def test_consumed_grant_without_start_is_attention_without_native_writes(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    decision = Decision(
        effect="ASK",
        reason_code="HOST_ROLLBACK_REQUIRES_USER",
        policy_revision=operation.binding.policy_revision,
        action_hash=operation.action.arguments_hash,
    )
    ApprovalService(store).consume(operation.action, decision, operation.binding)
    store.close()

    def forbidden(*args):
        pytest.fail("Unproven consumed operation cannot enter native writer")

    monkeypatch.setattr("coding_harness.applying.rollback_execute.AtomicRename", forbidden)
    assert inspect_rollback(state, operation.rollback_id).files_written is None
    result = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        [
            "--state-dir",
            str(state),
            "rollback",
            operation.rollback_id,
            "--json",
        ],
    )
    assert result.exit_code == 6
    assert (project / "data").read_bytes() == b"new"


async def test_old_pending_operation_defaults_preserve_identity_and_authority(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        data = json.loads(operation.model_dump_json())
        data.pop("files_written")
        data.pop("error_code")
        store.db.execute("UPDATE rollback_operations SET data=?", (json.dumps(data),))
        assert (
            RollbackOperations(store).record(operation.rollback_id).identity_hash
            == operation.identity_hash
        )
    finally:
        store.close()
    assert (await rollback_in_worker(state, operation.rollback_id)).status == "ROLLED_BACK"
    assert (project / "data").read_bytes() == b"old"


async def test_unsupported_native_primitive_is_reported_before_consumption(tmp_path, monkeypatch):
    from coding_harness.state.apply import ApplyOperationRejected

    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )

    def unsupported():
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")

    monkeypatch.setattr("coding_harness.applying.rollback_execute.AtomicRename", unsupported)
    with pytest.raises(ApplyOperationRejected, match="UNSUPPORTED"):
        execute_rollback(state, operation.rollback_id)
    assert inspect_rollback(state, operation.rollback_id).approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"new"


async def test_source_control_is_rechecked_in_approval_consumption_transaction(
    tmp_path, monkeypatch
):
    state, _, project, source, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    real = RollbackOperations.begin

    def changed(self, rollback_id):
        row = self.store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?", (source.approval_id,)
        ).fetchone()
        data = json.loads(row[0])
        data["expires_at"] = "2030-01-01T00:00:00Z"
        self.store.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (json.dumps(data), source.approval_id),
        )
        return real(self, rollback_id)

    monkeypatch.setattr(RollbackOperations, "begin", changed)
    with pytest.raises(RollbackRejected, match="SOURCE_CHANGED"):
        execute_rollback(state, operation.rollback_id)
    view = inspect_rollback(state, operation.rollback_id)
    assert view.status == "ROLLBACK_CONFLICT" and view.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"new"


async def test_case_alias_of_deleted_file_blocks_inverse_creation(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={}
    )
    (project / "DATA").write_bytes(b"user case alias")
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.approval.approval.consumed_at is None
    assert not (project / "data").exists() and (project / "DATA").read_bytes() == b"user case alias"
