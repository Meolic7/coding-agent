"""Real trusted host byte operations on temporary projects; no project modules execute."""

import asyncio
import json
import os
import sys
from datetime import timedelta

import pytest
from test_apply_review import source, sql_facts
from typer.testing import CliRunner

from coding_harness.applying.execute import apply_in_worker, execute_apply, operation_lock
from coding_harness.applying.native import AtomicRename, lock_project
from coding_harness.applying.prepare import prepare_apply
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import utc_now
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux atomic writer"),
]


async def approved(tmp_path, **kwargs):
    state, run, project, root = source(tmp_path, **kwargs)
    view = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        ApprovalService(store).decide(run.run_id, view.operation.approval_id, True)
    finally:
        store.close()
    return state, run, project, root, view.operation


async def test_real_worker_applies_create_update_delete_and_retains_actual_old_files(tmp_path):
    state, run, project, _, operation = await approved(tmp_path)
    before = sql_facts(state, run.run_id)
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "APPLIED" and result.files_written == 3
    assert result.approval.approval.consumed_at is not None
    assert (project / "new.txt").read_bytes() == b"create\n"
    assert not (project / "old.txt").exists()
    assert (project / "src/main.py").read_bytes() == b"new\r\n"
    assert (
        project / "src/.harness" / operation.operation_id / "0002.original"
    ).read_bytes() == b"old\r\n"
    assert (
        project / ".harness" / operation.operation_id / "0001.original"
    ).read_bytes() == b"delete\n"
    assert (project / "new.txt").stat().st_mode & 0o777 == 0o600
    after = sql_facts(state, run.run_id)
    assert after[0] == before[0] and after[1] == before[1] and after[3] == before[3]
    assert all(f.state == "APPLIED" for f in result.file_journal)


def inspect(state, operation_id):
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return ApplyOperations(store).view(operation_id)
    finally:
        store.close()


@pytest.mark.parametrize("gate", ["pending", "denied", "expired"])
async def test_no_project_effect_or_consumption_without_a_current_grant(
    tmp_path, monkeypatch, gate
):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    prepared = await prepare_apply(state, run.run_id, project)
    if gate != "pending":
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, gate == "expired")
        store.close()
    if gate == "expired":
        real = ApplyOperations
        monkeypatch.setattr(
            "coding_harness.applying.execute.ApplyOperations",
            lambda store: real(store, lambda: utc_now() + timedelta(hours=2)),
        )
    with pytest.raises(ApprovalRejected):
        execute_apply(state, prepared.operation.operation_id)
    assert (project / "data").read_bytes() == b"old" and not (project / ".harness").exists()
    assert inspect(state, prepared.operation.operation_id).approval.approval.consumed_at is None


@pytest.mark.parametrize("changed", ["content", "mode", "root", "blob", "symlink", "hardlink"])
async def test_changed_scope_is_conflict_before_consumption_or_project_write(tmp_path, changed):
    state, _, project, root, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    canary = tmp_path / "outside"
    canary.write_bytes(b"outside private")
    if changed == "content":
        (project / "data").write_bytes(b"local edit")
    elif changed == "mode":
        (project / "data").chmod(0o640)
    elif changed == "root":
        import shutil

        project.rename(tmp_path / "previous")
        shutil.copytree(tmp_path / "previous", project)
    elif changed == "blob":
        next((root / "changes/blobs").iterdir()).write_bytes(b"tamper")
    else:
        (project / "data").unlink()
        if changed == "symlink":
            (project / "data").symlink_to(canary)
        else:
            os.link(canary, project / "data")
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None and not (project / ".harness").exists()
    assert canary.read_bytes() == b"outside private"


async def test_completed_operation_does_not_reapply_over_later_user_edits(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    first = await apply_in_worker(state, operation.operation_id)
    (project / "data").write_bytes(b"later user edit")
    assert await apply_in_worker(state, operation.operation_id) == first
    assert (project / "data").read_bytes() == b"later user edit"


async def test_matching_result_is_skipped_without_private_project_files(tmp_path):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    (project / "data").write_bytes(b"new")
    prepared = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, True)
    store.close()
    result = await apply_in_worker(state, prepared.operation.operation_id)
    assert result.status == "APPLIED" and result.files_written == 0
    assert result.file_journal[0].state == "SKIPPED" and not (project / ".harness").exists()


@pytest.mark.parametrize("operation_type", ["create", "update", "delete"])
async def test_edit_in_atomic_window_is_preserved_without_a_success_claim(
    tmp_path, monkeypatch, operation_type
):
    original = {} if operation_type == "create" else {"data": b"old"}
    proposed = {} if operation_type == "delete" else {"data": b"new"}
    state, _, project, _, operation = await approved(tmp_path, original=original, proposed=proposed)
    original_move = AtomicRename.move
    injected = []

    def late_edit(self, source_fd, name, destination_fd, target, *, exchange=False):
        if not injected:
            injected.append(True)
            (project / "data").write_bytes(b"concurrent user edit")
        return original_move(self, source_fd, name, destination_fd, target, exchange=exchange)

    monkeypatch.setattr(AtomicRename, "move", late_edit)
    with pytest.raises((OSError, ApplyOperationRejected)):
        execute_apply(state, operation.operation_id)
    result = inspect(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
    assert result.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == b"concurrent user edit"
    with pytest.raises(ApplyOperationRejected, match="REQUIRES_NEW_DECISION"):
        execute_apply(state, operation.operation_id)


async def test_failure_after_first_file_retains_backups_and_stops_later_updates(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    original_move = AtomicRename.move

    def change_later(self, *args, **kwargs):
        result = original_move(self, *args, **kwargs)
        (project / "b").write_bytes(b"later edit")
        return result

    monkeypatch.setattr(AtomicRename, "move", change_later)
    with pytest.raises(ApplyOperationRejected):
        execute_apply(state, operation.operation_id)
    result = inspect(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
    assert result.file_journal[0].state == "APPLIED"
    assert (project / "a").read_bytes() == b"new a" and (
        project / "b"
    ).read_bytes() == b"later edit"
    assert (
        project / ".harness" / operation.operation_id / "0000.original"
    ).read_bytes() == b"old a"


@pytest.mark.parametrize("lock", ["operation", "project"])
async def test_live_controller_prevents_a_second_writer_without_consumption(tmp_path, lock):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if lock == "operation":
        with operation_lock(state, operation.operation_id):
            with pytest.raises(ApplyOperationRejected, match="CONTROLLER_ACTIVE"):
                await apply_in_worker(state, operation.operation_id)
    else:
        with EvaluationDirectory(project) as directory:
            lock_project(directory.descriptor)
            with pytest.raises(ApplyOperationRejected, match="CONTROLLER_ACTIVE"):
                await apply_in_worker(state, operation.operation_id)
    assert (project / "data").read_bytes() == b"old" and not (project / ".harness").exists()
    assert inspect(state, operation.operation_id).approval.approval.consumed_at is None


@pytest.mark.parametrize("failure", ["begin", "intent", "result"])
async def test_sql_failure_keeps_uncommitted_file_effects_explicit(tmp_path, monkeypatch, failure):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if failure == "begin":
        original = ApplyOperations._append

        def broken(self, operation_id, kind, data):
            if kind == "operation.started":
                raise RuntimeError("Synthetic storage failure")
            return original(self, operation_id, kind, data)

        monkeypatch.setattr(ApplyOperations, "_append", broken)
    else:

        def broken(*_, **__):
            raise RuntimeError("Synthetic storage failure")

        monkeypatch.setattr(
            ApplyOperations, "file_intent" if failure == "intent" else "file_completed", broken
        )
    with pytest.raises(RuntimeError):
        execute_apply(state, operation.operation_id)
    result = inspect(state, operation.operation_id)
    assert result.status == ("CONFLICT" if failure == "begin" else "APPLY_INCOMPLETE")
    assert (project / "data").read_bytes() == (b"new" if failure == "result" else b"old")
    if failure != "result":
        assert not (project / ".harness").exists()
    if failure == "begin":
        assert result.approval.approval.consumed_at is None


_CRASH = """
import os, sys
from pathlib import Path
from coding_harness.applying.execute import execute_apply
from coding_harness.state.apply import ApplyOperations
def crash(*args):
    os._exit(91)
ApplyOperations.file_completed = crash
execute_apply(Path(sys.argv[1]), sys.argv[2])
"""


async def test_real_child_crash_after_file_effect_is_settled_without_replay(tmp_path, monkeypatch):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )

    async def crashed_call(self, arguments, **kwargs):
        assert arguments[:3] == ["-I", "-m", "coding_harness.applying.execute"]
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            _CRASH,
            str(state),
            operation.operation_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
        assert process.returncode == 91, stderr
        interrupted = inspect(state, operation.operation_id)
        assert interrupted.status == "APPLYING" and interrupted.files_written is None
        return DockerOutput(process.returncode, stdout, stderr, False)

    monkeypatch.setattr("coding_harness.applying.execute.BoundedProcess.call", crashed_call)
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.file_journal[0].state == "INTENT"
    assert (project / "data").read_bytes() == b"new"
    assert (project / ".harness" / operation.operation_id / "0000.original").read_bytes() == b"old"
    with pytest.raises(ApplyOperationRejected):
        execute_apply(state, operation.operation_id)


@pytest.mark.parametrize("tamper", ["status", "count", "journal", "approval"])
async def test_lifecycle_or_journal_corruption_cannot_become_a_success_claim(tmp_path, tamper):
    state, _, _, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    await apply_in_worker(state, operation.operation_id)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        if tamper in {"status", "count"}:
            current = ApplyOperations(store).record(operation.operation_id)
            changed = current.model_copy(
                update={"status": "WAITING_APPROVAL"}
                if tamper == "status"
                else {"files_written": 0}
            )
            store.db.execute("UPDATE apply_operations SET data=?", (changed.model_dump_json(),))
        elif tamper == "journal":
            store.db.execute("DELETE FROM apply_events WHERE kind='file.completed'")
        else:
            data = json.loads(store.approvals(operation.plan.source_run_id)[0].model_dump_json())
            data["consumed_at"] = None
            store.db.execute("UPDATE approvals SET data=?", (json.dumps(data),))
        with pytest.raises(ApplyOperationRejected):
            ApplyOperations(store).view(operation.operation_id)
    finally:
        store.close()


async def test_cli_apply_and_inspection_report_actual_completion(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cli = CliRunner()
    applied = await asyncio.to_thread(
        cli.invoke, app, ["--state-dir", str(state), "apply", operation.operation_id, "--json"]
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["status"] == "APPLIED"
    inspected = await asyncio.to_thread(
        cli.invoke,
        app,
        ["--state-dir", str(state), "inspect-apply", operation.operation_id, "--json"],
    )
    assert inspected.exit_code == 0 and json.loads(inspected.stdout)["files_written"] == 1
    assert (project / "data").read_bytes() == b"new"


def test_missing_state_apply_creates_no_database(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app, ["--state-dir", str(state), "apply", "apply_" + "0" * 32, "--json"]
    )
    assert result.exit_code == 2 and not state.exists()


async def test_execution_file_budget_is_checked_before_grant_consumption(tmp_path):
    original = {f"file{index:03d}": b"old" for index in range(101)}
    proposed = {name: b"new" for name in original}
    state, _, project, _, operation = await approved(tmp_path, original=original, proposed=proposed)
    with pytest.raises(ApplyOperationRejected, match="FILE_LIMIT"):
        execute_apply(state, operation.operation_id)
    assert inspect(state, operation.operation_id).approval.approval.consumed_at is None
    assert not (project / ".harness").exists() and (project / "file000").read_bytes() == b"old"


async def test_unknown_operation_is_rejected_without_a_controller_lock_file(tmp_path):
    state, _, _, _ = source(tmp_path)
    with pytest.raises(ApplyOperationRejected, match="NOT_FOUND"):
        await apply_in_worker(state, "apply_" + "0" * 32)
    assert not (state / "locks/apply").exists()


async def test_extended_attributes_are_preserved_by_refusing_unsupported_metadata(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    os.setxattr(project / "data", "user.harness_test", b"private metadata")
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "CONFLICT" and result.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"old"
    assert os.getxattr(project / "data", "user.harness_test") == b"private metadata"


async def test_nondefault_file_group_is_rejected_before_consumption(tmp_path, monkeypatch):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    monkeypatch.setattr(
        "coding_harness.applying.filesystem.os.getegid",
        lambda: (project / "data").stat().st_gid + 1,
    )
    with pytest.raises(ApplyOperationRejected, match="METADATA_UNSUPPORTED"):
        execute_apply(state, operation.operation_id)
    assert (project / "data").read_bytes() == b"old"
    assert inspect(state, operation.operation_id).approval.approval.consumed_at is None


async def test_parent_symlink_replacement_does_not_redirect_writes_to_an_outside_project(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await approved(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "main.py").write_bytes(b"OUTSIDE_CANARY")
    real = AtomicRename.move
    changed = []

    def move(self, source_fd, name, target_fd, target, *, exchange=False):
        if target == "main.py" and not changed:
            changed.append(True)
            (project / "src").rename(project / "detached")
            (project / "src").symlink_to(outside)
        return real(self, source_fd, name, target_fd, target, exchange=exchange)

    monkeypatch.setattr(AtomicRename, "move", move)
    with pytest.raises(ApplyOperationRejected, match="PARENT_IDENTITY_CHANGED"):
        execute_apply(state, operation.operation_id)
    result = inspect(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
    assert (outside / "main.py").read_bytes() == b"OUTSIDE_CANARY"
    assert (
        project / "detached/.harness" / operation.operation_id / "0002.original"
    ).read_bytes() == b"old\r\n"
    assert result.file_journal[-1].parent_identity_hash is not None


async def test_edit_after_exchange_is_retained_with_the_actual_original_inode(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    real = AtomicRename.move

    def edited(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        (project / "data").write_bytes(b"user after exchange")
        return result

    monkeypatch.setattr(AtomicRename, "move", edited)
    with pytest.raises(ApplyOperationRejected, match="POSTCONDITION_CHANGED"):
        execute_apply(state, operation.operation_id)
    assert (project / "data").read_bytes() == b"user after exchange"
    assert (project / ".harness" / operation.operation_id / "0000.original").read_bytes() == b"old"
    assert inspect(state, operation.operation_id).files_written is None


@pytest.mark.parametrize("namespace", ["symlink", "insecure", "occupied"])
async def test_private_namespace_refuses_links_permissions_and_existing_operation_data(
    tmp_path, namespace
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "canary").write_bytes(b"private")
    private = project / ".harness"
    if namespace == "symlink":
        private.symlink_to(outside)
    else:
        private.mkdir(mode=0o700)
        if namespace == "insecure":
            private.chmod(0o777)
        else:
            (private / operation.operation_id).mkdir()
            (private / operation.operation_id / "canary").write_bytes(b"private")
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE"
    assert (project / "data").read_bytes() == b"old" and (
        outside / "canary"
    ).read_bytes() == b"private"
    if namespace == "occupied":
        assert (private / operation.operation_id / "canary").read_bytes() == b"private"


async def test_missing_parent_directories_are_conflicts_before_consumption(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"old": b"old"}, proposed={"missing/new": b"new"}
    )
    result = await apply_in_worker(state, operation.operation_id)
    assert result.status == "CONFLICT" and result.approval.approval.consumed_at is None
    assert (project / "old").read_bytes() == b"old" and not (project / "missing").exists()


async def test_atomic_capability_failure_has_no_overwrite_fallback(tmp_path, monkeypatch):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )

    def unavailable():
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")

    monkeypatch.setattr("coding_harness.applying.execute.AtomicRename", unavailable)
    with pytest.raises(ApplyOperationRejected, match="UNSUPPORTED"):
        execute_apply(state, operation.operation_id)
    assert (project / "data").read_bytes() == b"old" and not (project / ".harness").exists()
    assert inspect(state, operation.operation_id).approval.approval.consumed_at is None


async def test_previous_pending_record_without_error_field_keeps_its_identity(tmp_path):
    state, _, _, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        data = json.loads(operation.model_dump_json())
        data.pop("error_code")
        store.db.execute("UPDATE apply_operations SET data=?", (json.dumps(data),))
        assert (
            ApplyOperations(store).record(operation.operation_id).identity_hash
            == operation.identity_hash
        )
    finally:
        store.close()
    assert (await apply_in_worker(state, operation.operation_id)).status == "APPLIED"


@pytest.mark.parametrize("cancel", [False, True])
async def test_deadline_or_cancel_after_reaping_preserves_incomplete_evidence(
    tmp_path, monkeypatch, cancel
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), operation.operation_id
    )
    assert await asyncio.wait_for(process.wait(), 15) == 91

    async def interrupted(*args, **kwargs):
        raise asyncio.CancelledError() if cancel else TimeoutError()

    monkeypatch.setattr("coding_harness.applying.execute.BoundedProcess.call", interrupted)
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await apply_in_worker(state, operation.operation_id)
    result = inspect(state, operation.operation_id)
    assert result.status == "APPLY_INCOMPLETE" and result.files_written is None
    assert (project / "data").read_bytes() == b"new"
    assert result.file_journal[0].state == "INTENT"
