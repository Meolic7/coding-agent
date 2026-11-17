"""Real local stop coordination; synthetic source runs never execute project code."""

import asyncio
import json
import sys

import pytest
from test_apply_execution import approved, inspect
from test_apply_review import source, sql_facts
from typer.testing import CliRunner

from coding_harness.applying.cancel import cancel_apply
from coding_harness.applying.execute import (
    apply_in_worker,
    execute_apply,
    operation_lock,
    settle_after_exit,
)
from coding_harness.applying.prepare import prepare_apply
from coding_harness.cli.main import app
from coding_harness.contracts.types import Decision
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux apply coordination"),
]


@pytest.mark.parametrize("approved_first", [False, True])
async def test_idle_cancel_is_persistent_and_prevents_consumption(tmp_path, approved_first):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    prepared = await prepare_apply(state, run.run_id, project)
    if approved_first:
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, True)
        store.close()
    before = sql_facts(state, run.run_id)
    result = cancel_apply(state, prepared.operation.operation_id)
    assert result.status == "CANCELLED" and result.cancellation_confirmed
    assert not result.rollback_performed and result.operation.files_written == 0
    assert result.operation.operation.cancel_requested
    assert result.operation.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"old" and not (project / ".harness").exists()
    assert (await apply_in_worker(state, prepared.operation.operation_id)).status == "CANCELLED"
    after = sql_facts(state, run.run_id)
    assert after[0] == before[0] and after[1] == before[1] and after[3] == before[3]
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        count = store.db.execute("SELECT COUNT(*) FROM apply_events").fetchone()[0]
        assert cancel_apply(state, prepared.operation.operation_id).operation == result.operation
        assert store.db.execute("SELECT COUNT(*) FROM apply_events").fetchone()[0] == count
    finally:
        store.close()


async def test_approval_cannot_reactivate_cancelled_operation(tmp_path):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    prepared = await prepare_apply(state, run.run_id, project)
    cancel_apply(state, prepared.operation.operation_id)
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, True)
    store.close()
    result = await apply_in_worker(state, prepared.operation.operation_id)
    assert result.status == "CANCELLED" and result.approval.approval.consumed_at is None
    assert (project / "data").read_bytes() == b"old"


async def test_stop_request_survives_busy_controller_without_claiming_stop(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    with operation_lock(state, operation.operation_id):
        result = cancel_apply(state, operation.operation_id)
        assert result.status == "CANCEL_PENDING" and not result.cancellation_confirmed
        assert result.operation.status == "CANCEL_PENDING"
        assert result.operation.operation.cancel_requested
        assert (project / "data").read_bytes() == b"old"
    confirmed = cancel_apply(state, operation.operation_id)
    assert confirmed.cancellation_confirmed and confirmed.operation.files_written == 0


@pytest.mark.parametrize("boundary", ["begin", "intent", "finish"])
async def test_cancel_wins_dispatch_and_completion_transaction_races(
    tmp_path, monkeypatch, boundary
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if boundary == "begin":
        original = ApplyOperations.begin

        def cancel_then_begin(self, operation_id):
            self.request_cancel(operation_id)
            return original(self, operation_id)

        monkeypatch.setattr(ApplyOperations, "begin", cancel_then_begin)
    elif boundary == "intent":
        original = ApplyOperations.file_intent

        def cancel_then_intent(self, operation_id, record):
            self.request_cancel(operation_id)
            return original(self, operation_id, record)

        monkeypatch.setattr(ApplyOperations, "file_intent", cancel_then_intent)
    else:
        original = ApplyOperations.finish

        def cancel_then_finish(self, operation_id, status, code=None):
            if status == "APPLIED":
                self.request_cancel(operation_id)
            return original(self, operation_id, status, code)

        monkeypatch.setattr(ApplyOperations, "finish", cancel_then_finish)
    result = execute_apply(state, operation.operation_id)
    assert result.status == "CANCELLED" and result.operation.cancel_requested
    assert result.files_written == (1 if boundary == "finish" else 0)
    assert (project / "data").read_bytes() == (b"new" if boundary == "finish" else b"old")
    assert (result.approval.approval.consumed_at is None) == (boundary == "begin")


_PAUSED = """
import sys
from pathlib import Path
from coding_harness.applying.execute import execute_apply
from coding_harness.applying.native import AtomicRename
from coding_harness.state.apply import ApplyOperations
state, operation_id, boundary = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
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
    real = ApplyOperations.file_completed
    def completed(self, *args, **kwargs):
        if boundary == 'after':
            pause()
        result = real(self, *args, **kwargs)
        if boundary == 'committed':
            pause()
        return result
    ApplyOperations.file_completed = completed
print(execute_apply(state, operation_id).model_dump_json(), flush=True)
"""


@pytest.mark.parametrize("boundary", ["before", "after", "committed"])
@pytest.mark.parametrize("kill", [False, True])
async def test_real_writer_stops_at_boundary_or_retains_unknown_effects(tmp_path, boundary, kill):
    state, _, project, _, operation = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        operation.operation_id,
        boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 15) == b"READY\n"
        pending = await asyncio.to_thread(cancel_apply, state, operation.operation_id)
        assert pending.status == "CANCEL_PENDING" and not pending.cancellation_confirmed
        assert pending.operation.files_written == (1 if boundary == "committed" else None)
        if kill:
            process.kill()
            await asyncio.wait_for(process.communicate(), 15)
            if boundary in {"after", "committed"}:
                await asyncio.to_thread(settle_after_exit, state, operation.operation_id)
            result = await asyncio.to_thread(cancel_apply, state, operation.operation_id)
            assert result.cancellation_confirmed == (boundary == "committed")
            assert result.status == (
                "CANCELLED" if boundary == "committed" else "RECOVERY_REQUIRED"
            )
            assert result.operation.files_written == (1 if boundary == "committed" else None)
        else:
            process.stdin.write(b"continue\n")
            await process.stdin.drain()
            stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
            assert process.returncode == 0, stderr
            result = json.loads(stdout)
            assert result["status"] == "CANCELLED" and result["files_written"] == 1
            assert result["operation"]["cancel_requested"]
        assert (project / "b").read_bytes() == b"old b"
        assert (project / "a").read_bytes() == (
            b"old a" if kill and boundary == "before" else b"new a"
        )
        if kill and boundary != "committed":
            with pytest.raises(ApplyOperationRejected, match="REQUIRES_NEW_DECISION"):
                execute_apply(state, operation.operation_id)
        else:
            assert (await apply_in_worker(state, operation.operation_id)).status == "CANCELLED"
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()


async def test_stop_intent_and_audit_roll_back_together_on_storage_failure(tmp_path, monkeypatch):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    original = SQLiteStore._event

    def fail(self, run_id, kind, payload=None):
        if kind == "apply.cancel_requested":
            raise RuntimeError("Synthetic cancel persistence failure")
        return original(self, run_id, kind, payload)

    monkeypatch.setattr(SQLiteStore, "_event", fail)
    with pytest.raises(RuntimeError, match="persistence failure"):
        cancel_apply(state, operation.operation_id)
    current = inspect(state, operation.operation_id)
    assert not current.operation.cancel_requested and current.status == "APPROVED_NOT_APPLIED"
    assert (project / "data").read_bytes() == b"old"


@pytest.mark.parametrize("tamper", ["flag", "event", "forged"])
async def test_stop_flag_and_audit_cannot_be_changed_independently(tmp_path, tamper):
    state, _, _, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if tamper != "forged":
        cancel_apply(state, operation.operation_id)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        if tamper == "event":
            store.db.execute("DELETE FROM apply_events WHERE kind='operation.cancel_requested'")
        else:
            current = ApplyOperations(store).record(operation.operation_id)
            store.db.execute(
                "UPDATE apply_operations SET data=?",
                (
                    current.model_copy(
                        update={"cancel_requested": tamper == "forged"}
                    ).model_dump_json(),
                ),
            )
        with pytest.raises(ApplyOperationRejected):
            ApplyOperations(store).view(operation.operation_id)
    finally:
        store.close()


async def test_consumed_grant_without_start_proof_is_not_declared_cancelled(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    decision = Decision(
        effect="ASK",
        reason_code="HOST_WRITE_REQUIRES_USER",
        policy_revision=operation.binding.policy_revision,
        action_hash=operation.action.arguments_hash,
    )
    ApprovalService(store).consume(operation.action, decision, operation.binding)
    store.close()
    result = cancel_apply(state, operation.operation_id)
    assert result.status == "RECOVERY_REQUIRED" and not result.cancellation_confirmed
    assert result.operation.status == "CONSUMED_REQUIRES_ATTENTION"
    assert result.operation.files_written is None and (project / "data").read_bytes() == b"old"
    applied = await asyncio.to_thread(
        CliRunner().invoke,
        app,
        ["--state-dir", str(state), "apply", operation.operation_id, "--json"],
    )
    assert applied.exit_code == 6
    assert json.loads(applied.stdout)["error_code"] == "APPLY_CANCELLATION_UNCONFIRMED"


async def test_completed_apply_is_not_relabelled_cancelled(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    await apply_in_worker(state, operation.operation_id)
    result = cancel_apply(state, operation.operation_id)
    assert result.status == "ALREADY_FINISHED" and not result.cancellation_confirmed
    assert result.operation.status == "APPLIED" and not result.operation.operation.cancel_requested
    assert (project / "data").read_bytes() == b"new"


async def test_cli_cancel_is_idempotent_and_apply_returns_confirmed_cancel(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cli = CliRunner()
    for _ in range(2):
        cancelled = await asyncio.to_thread(
            cli.invoke,
            app,
            ["--state-dir", str(state), "cancel-apply", operation.operation_id, "--json"],
        )
        assert cancelled.exit_code == 130, cancelled.output
        assert json.loads(cancelled.stdout)["cancellation_confirmed"]
    applied = await asyncio.to_thread(
        cli.invoke, app, ["--state-dir", str(state), "apply", operation.operation_id, "--json"]
    )
    assert applied.exit_code == 130 and json.loads(applied.stdout)["status"] == "CANCELLED"
    assert (project / "data").read_bytes() == b"old"


def test_missing_state_cancel_creates_no_database_or_lock(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app, ["--state-dir", str(state), "cancel-apply", "apply_" + "0" * 32, "--json"]
    )
    assert result.exit_code == 2 and not state.exists()


async def test_old_record_without_stop_flag_keeps_approval_identity(tmp_path):
    state, _, _, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        data = json.loads(operation.model_dump_json())
        data.pop("cancel_requested")
        store.db.execute("UPDATE apply_operations SET data=?", (json.dumps(data),))
        assert (
            ApplyOperations(store).record(operation.operation_id).identity_hash
            == operation.identity_hash
        )
    finally:
        store.close()
    assert cancel_apply(state, operation.operation_id).cancellation_confirmed


async def test_idle_cancel_does_not_need_project_or_native_write_capabilities(
    tmp_path, monkeypatch
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    project.rename(tmp_path / "moved")

    def forbidden(*args, **kwargs):
        pytest.fail("Metadata cancellation must not open the project or initialize native writes")

    monkeypatch.setattr("coding_harness.applying.execute.AtomicRename", forbidden)
    monkeypatch.setattr("coding_harness.evaluation.files.EvaluationDirectory.__enter__", forbidden)
    result = cancel_apply(state, operation.operation_id)
    assert result.cancellation_confirmed and result.operation.files_written == 0
    assert (tmp_path / "moved/data").read_bytes() == b"old"


@pytest.mark.parametrize("query", ["record", "view"])
async def test_concurrent_control_updates_are_read_from_one_snapshot(tmp_path, monkeypatch, query):
    state, _, _, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    reader = SQLiteStore(state / "state.sqlite3")
    writer = SQLiteStore(state / "state.sqlite3")
    real_approval = ApplyOperations.approval
    calls = 0

    def interleave(self, record):
        nonlocal calls
        if self.store is reader:
            calls += 1
            if calls == (1 if query == "record" else 2):
                control = ApplyOperations(writer)
                if query == "record":
                    control.request_cancel(operation.operation_id)
                else:
                    control.begin(operation.operation_id)
        return real_approval(self, record)

    monkeypatch.setattr(ApplyOperations, "approval", interleave)
    try:
        operations = ApplyOperations(reader)
        if query == "record":
            assert not operations.record(operation.operation_id).cancel_requested
            assert operations.record(operation.operation_id).cancel_requested
        else:
            view = operations.view(operation.operation_id)
            assert view.status == "APPROVED_NOT_APPLIED"
            assert view.approval.approval.consumed_at is None
            assert operations.view(operation.operation_id).status == "APPLYING"
    finally:
        reader.close()
        writer.close()
