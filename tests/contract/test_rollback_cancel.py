"""Rollback stop coordination uses real temporary files and paused trusted child processes."""

import asyncio
import json
import sqlite3
import sys

import pytest
from test_rollback_execution import inspect_rollback, prepared
from typer.testing import CliRunner

from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import (
    execute_rollback,
    rollback_in_worker,
    rollback_lock,
)
from coding_harness.cli.main import app
from coding_harness.contracts.types import Decision
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux rollback coordination"),
]


def event_count(state):
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return store.db.execute("SELECT COUNT(*) FROM rollback_events").fetchone()[0]
    finally:
        store.close()


@pytest.mark.parametrize("grant", [False, True])
async def test_idle_cancel_is_persistent_without_consumption_or_restoration(tmp_path, grant):
    state, _, project, source, operation = await prepared(
        tmp_path, grant=grant, original={"data": b"old"}, proposed={"data": b"new"}
    )
    result = cancel_rollback(state, operation.rollback_id)
    assert result.status == "CANCELLED" and result.cancellation_confirmed
    assert result.operation.status == "ROLLBACK_CANCELLED"
    assert result.operation.files_written == 0 and not result.effects_reversed
    assert result.operation.approval.approval.consumed_at is None
    count = event_count(state)
    assert cancel_rollback(state, operation.rollback_id) == result
    assert event_count(state) == count
    assert (await rollback_in_worker(state, operation.rollback_id)).status == "ROLLBACK_CANCELLED"
    assert (project / "data").read_bytes() == b"new"
    assert (project / source.slot_path(0)).read_bytes() == b"old"
    assert not (project / ".harness" / operation.rollback_id).exists()
    store = SQLiteStore.read_only(state / "state.sqlite3")
    assert ApplyOperations(store).record(source.operation_id) == operation.plan.source
    store.close()


async def test_later_approval_cannot_reactivate_cancelled_rollback(tmp_path):
    state, run, project, _, operation = await prepared(
        tmp_path, grant=False, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cancel_rollback(state, operation.rollback_id)
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, operation.approval_id, True)
    store.close()
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CANCELLED" and result.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"new"


async def test_busy_controller_keeps_durable_stop_request_without_confirming_stop(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    with rollback_lock(state, operation.rollback_id):
        result = cancel_rollback(state, operation.rollback_id)
        assert result.status == "CANCEL_PENDING" and not result.cancellation_confirmed
        assert (
            result.operation.status == "CANCEL_PENDING"
            and result.operation.operation.cancel_requested
        )
        assert (project / "data").read_bytes() == b"new"
    assert cancel_rollback(state, operation.rollback_id).cancellation_confirmed


async def test_idle_revocation_needs_neither_project_nor_native_writer(tmp_path, monkeypatch):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    project.rename(tmp_path / "moved")

    def forbidden(*args):
        pytest.fail("Metadata cancellation cannot open the project or initialize native writes")

    monkeypatch.setattr("coding_harness.applying.rollback_execute.AtomicRename", forbidden)
    monkeypatch.setattr("coding_harness.evaluation.files.EvaluationDirectory.__enter__", forbidden)
    assert cancel_rollback(state, operation.rollback_id).cancellation_confirmed
    assert execute_rollback(state, operation.rollback_id).status == "ROLLBACK_CANCELLED"
    assert (tmp_path / "moved/data").read_bytes() == b"new"


@pytest.mark.parametrize("boundary", ["begin", "intent", "finish"])
async def test_stop_wins_dispatch_and_final_completion_transaction_races(
    tmp_path, monkeypatch, boundary
):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if boundary == "begin":
        real = RollbackOperations.begin

        def stop_then_begin(self, rollback_id):
            self.request_cancel(rollback_id)
            return real(self, rollback_id)

        monkeypatch.setattr(RollbackOperations, "begin", stop_then_begin)
    elif boundary == "intent":
        real = RollbackOperations.file_intent

        def stop_then_intent(self, rollback_id, index):
            self.request_cancel(rollback_id)
            return real(self, rollback_id, index)

        monkeypatch.setattr(RollbackOperations, "file_intent", stop_then_intent)
    else:
        real = RollbackOperations.finish

        def stop_then_finish(self, rollback_id, status, code=None):
            if status == "ROLLED_BACK":
                self.request_cancel(rollback_id)
            return real(self, rollback_id, status, code)

        monkeypatch.setattr(RollbackOperations, "finish", stop_then_finish)
    result = execute_rollback(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CANCELLED" and result.operation.cancel_requested
    assert result.files_written == (1 if boundary == "finish" else 0)
    assert (result.approval.approval.consumed_at is None) == (boundary == "begin")
    assert (project / "data").read_bytes() == (b"old" if boundary == "finish" else b"new")


_PAUSED = """
import sys
from pathlib import Path
from coding_harness.applying.rollback_execute import execute_rollback
from coding_harness.applying.native import AtomicRename
from coding_harness.state.rollback import RollbackOperations
state, rollback_id, boundary = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
paused = False
def pause():
    global paused
    if not paused:
        paused = True
        print('READY', flush=True)
        sys.stdin.readline()
if boundary == 'before':
    real = AtomicRename.move
    def moved(self, *args, **kwargs):
        pause()
        return real(self, *args, **kwargs)
    AtomicRename.move = moved
else:
    real = RollbackOperations.file_restored
    def restored(self, *args, **kwargs):
        if boundary == 'after':
            pause()
        result = real(self, *args, **kwargs)
        if boundary == 'committed':
            pause()
        return result
    RollbackOperations.file_restored = restored
print(execute_rollback(state, rollback_id).model_dump_json(), flush=True)
"""


@pytest.mark.parametrize("boundary", ["before", "after", "committed"])
@pytest.mark.parametrize("kill", [False, True])
async def test_real_writer_stops_after_confirmed_file_or_preserves_unknown_effect(
    tmp_path, boundary, kill
):
    state, _, project, source, operation = await prepared(
        tmp_path,
        original={"a": b"old a", "b": b"old b"},
        proposed={"a": b"new a", "b": b"new b"},
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        operation.rollback_id,
        boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 15) == b"READY\n"
        result = await asyncio.to_thread(cancel_rollback, state, operation.rollback_id)
        assert result.status == "CANCEL_PENDING" and not result.cancellation_confirmed
        assert result.operation.files_written == (1 if boundary == "committed" else None)
        if kill:
            child.kill()
            await asyncio.wait_for(child.communicate(), 15)
            result = cancel_rollback(state, operation.rollback_id)
            assert result.cancellation_confirmed == (boundary == "committed")
            assert result.status == (
                "CANCELLED" if boundary == "committed" else "RECOVERY_REQUIRED"
            )
            assert result.operation.files_written == (1 if boundary == "committed" else None)
        else:
            child.stdin.write(b"continue\n")
            await child.stdin.drain()
            stdout, stderr = await asyncio.wait_for(child.communicate(), 15)
            assert child.returncode == 0, stderr
            view = json.loads(stdout)
            assert view["status"] == "ROLLBACK_CANCELLED" and view["files_written"] == 1
            assert view["operation"]["cancel_requested"]
        assert (project / "a").read_bytes() == (
            b"new a" if kill and boundary == "before" else b"old a"
        )
        assert (project / "b").read_bytes() == b"new b"
        assert (project / source.slot_path(0)).read_bytes() == b"old a"
        assert (project / source.slot_path(1)).read_bytes() == b"old b"
        if kill and boundary != "committed":
            with pytest.raises(RollbackRejected, match="REQUIRES_NEW_DECISION"):
                execute_rollback(state, operation.rollback_id)
    finally:
        if child.returncode is None:
            child.kill()
        await child.communicate()


async def test_stop_request_and_audit_roll_back_together_when_storage_fails(tmp_path, monkeypatch):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    count = event_count(state)
    real = SQLiteStore._event

    def fail(self, run_id, kind, payload=None):
        real(self, run_id, kind, payload)
        if kind == "rollback.cancel_requested":
            raise sqlite3.OperationalError("injected stop persistence failure")

    monkeypatch.setattr(SQLiteStore, "_event", fail)
    with pytest.raises(sqlite3.OperationalError):
        cancel_rollback(state, operation.rollback_id)
    view = inspect_rollback(state, operation.rollback_id)
    assert not view.operation.cancel_requested and event_count(state) == count
    assert (project / "data").read_bytes() == b"new"


@pytest.mark.parametrize("tamper", ["erase", "forge"])
async def test_stop_flag_and_unique_audit_cannot_be_changed_independently(tmp_path, tamper):
    state, _, _, _, operation = await prepared(tmp_path)
    if tamper == "erase":
        with rollback_lock(state, operation.rollback_id):
            cancel_rollback(state, operation.rollback_id)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        record = RollbackOperations(store).record(operation.rollback_id)
        data = record.model_copy(update={"cancel_requested": tamper == "forge"}).model_dump_json()
        store.db.execute("UPDATE rollback_operations SET data=?", (data,))
        with pytest.raises(RollbackRejected):
            RollbackOperations(store).view(operation.rollback_id)
    finally:
        store.close()


async def test_forged_new_dispatch_after_stop_is_rejected_by_lifecycle_validation(tmp_path):
    state, _, _, _, operation = await prepared(tmp_path)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        operations = RollbackOperations(store)
        operations.begin(operation.rollback_id)
        operations.file_intent(operation.rollback_id, 0)
        operations.request_cancel(operation.rollback_id)
        store.db.execute("UPDATE rollback_events SET seq=99 WHERE seq=4")
        store.db.execute("UPDATE rollback_events SET seq=4 WHERE seq=3")
        store.db.execute("UPDATE rollback_events SET seq=3 WHERE seq=99")
        with pytest.raises(RollbackRejected, match="LIFECYCLE_INVALID"):
            operations.record(operation.rollback_id)
    finally:
        store.close()


async def test_consumed_grant_without_start_evidence_remains_unknown(tmp_path):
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
    result = cancel_rollback(state, operation.rollback_id)
    assert result.status == "RECOVERY_REQUIRED" and not result.cancellation_confirmed
    assert (
        result.operation.status == "CONSUMED_REQUIRES_ATTENTION"
        and result.operation.files_written is None
    )
    cli = await asyncio.to_thread(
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
    assert cli.exit_code == 6
    assert json.loads(cli.stdout)["error_code"] == "ROLLBACK_CANCELLATION_UNCONFIRMED"
    assert (project / "data").read_bytes() == b"new"


@pytest.mark.parametrize("terminal", ["ROLLED_BACK", "ROLLBACK_CONFLICT", "ROLLBACK_INCOMPLETE"])
async def test_finished_evidence_is_not_relabelled_by_cancel(tmp_path, terminal):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if terminal == "ROLLBACK_INCOMPLETE":
        store = SQLiteStore(state / "state.sqlite3")
        operations = RollbackOperations(store)
        operations.begin(operation.rollback_id)
        operations.file_intent(operation.rollback_id, 0)
        operations.finish(operation.rollback_id, terminal, "SYNTHETIC_UNCONFIRMED_EFFECT")
        store.close()
    else:
        if terminal == "ROLLBACK_CONFLICT":
            (project / "data").write_bytes(b"local edit")
        assert (await rollback_in_worker(state, operation.rollback_id)).status == terminal
    count = event_count(state)
    result = cancel_rollback(state, operation.rollback_id)
    assert not result.cancellation_confirmed
    assert result.status == (
        "RECOVERY_REQUIRED" if terminal == "ROLLBACK_INCOMPLETE" else "ALREADY_FINISHED"
    )
    assert result.operation.status == terminal and not result.operation.operation.cancel_requested
    assert event_count(state) == count


async def test_old_record_without_stop_flag_preserves_approval_identity(tmp_path):
    state, _, _, _, operation = await prepared(tmp_path)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        data = json.loads(operation.model_dump_json())
        data.pop("cancel_requested")
        store.db.execute("UPDATE rollback_operations SET data=?", (json.dumps(data),))
        assert (
            RollbackOperations(store).record(operation.rollback_id).identity_hash
            == operation.identity_hash
        )
    finally:
        store.close()
    assert cancel_rollback(state, operation.rollback_id).cancellation_confirmed


@pytest.mark.parametrize("query", ["record", "view"])
async def test_read_snapshot_is_consistent_during_a_concurrent_stop_request(
    tmp_path, monkeypatch, query
):
    state, _, _, _, operation = await prepared(tmp_path)
    reader, writer = SQLiteStore(state / "state.sqlite3"), SQLiteStore(state / "state.sqlite3")
    real = RollbackOperations._approval
    calls = 0

    def interleave(self, record):
        nonlocal calls
        if self.store is reader:
            calls += 1
            if calls == (1 if query == "record" else 2):
                RollbackOperations(writer).request_cancel(operation.rollback_id)
        return real(self, record)

    monkeypatch.setattr(RollbackOperations, "_approval", interleave)
    try:
        operations = RollbackOperations(reader)
        if query == "record":
            assert not operations.record(operation.rollback_id).cancel_requested
            assert operations.record(operation.rollback_id).cancel_requested
        else:
            assert operations.view(operation.rollback_id).status == "APPROVED_NOT_ROLLED_BACK"
            assert operations.view(operation.rollback_id).status == "CANCEL_PENDING"
    finally:
        reader.close()
        writer.close()


async def test_cli_repeat_cancel_and_rollback_return_confirmed_stop_code(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cli = CliRunner()
    for _ in range(2):
        result = await asyncio.to_thread(
            cli.invoke,
            app,
            [
                "--state-dir",
                str(state),
                "cancel-rollback",
                operation.rollback_id,
                "--json",
            ],
        )
        assert result.exit_code == 130, result.output
        assert json.loads(result.stdout)["cancellation_confirmed"]
    result = await asyncio.to_thread(
        cli.invoke,
        app,
        [
            "--state-dir",
            str(state),
            "rollback",
            operation.rollback_id,
            "--json",
        ],
    )
    assert result.exit_code == 130 and json.loads(result.stdout)["status"] == "ROLLBACK_CANCELLED"
    assert (project / "data").read_bytes() == b"new"


def test_missing_control_does_not_create_database_or_lock(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "cancel-rollback",
            "rollback_" + "0" * 32,
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()


async def test_apply_id_cannot_be_used_as_a_rollback_cancellation_id(tmp_path):
    state, _, _, source, operation = await prepared(tmp_path)
    count = event_count(state)
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "cancel-rollback",
            source.operation_id,
            "--json",
        ],
    )
    assert result.exit_code == 2 and event_count(state) == count
    assert not inspect_rollback(state, operation.rollback_id).operation.cancel_requested
