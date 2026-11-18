"""Real continuation writes use new plans/approvals; predecessor history remains immutable."""

import asyncio
import json
import sqlite3
import sys
from unittest.mock import patch

import pytest
from test_apply_recovery_review import database_dump
from test_rollback_cancel import _PAUSED
from test_rollback_execution import _CRASH, inspect_rollback, prepared
from typer.testing import CliRunner

from coding_harness.applying.rollback import prepare_rollback_continuation
from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import (
    execute_rollback,
    rollback_in_worker,
    settle_rollback_after_exit,
)
from coding_harness.applying.rollback_recovery import (
    inspect_rollback_recovery,
    rollback_recovery_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import RollbackContinuationPlan, continuation_changes
from coding_harness.contracts.types import Decision
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux rollback continuation"),
]


async def partial(tmp_path, *, mode="cancelled", count=2):
    original = {chr(97 + i): ("old " + chr(97 + i)).encode() for i in range(count)}
    proposed = {chr(97 + i): ("new " + chr(97 + i)).encode() for i in range(count)}
    state, run, project, source, parent = await prepared(
        tmp_path, original=original, proposed=proposed
    )
    real = RollbackOperations.file_restored

    def stop(self, rollback_id):
        real(self, rollback_id)
        if len(self.journal(self.record(rollback_id))) == (count if mode == "all" else 1):
            if mode == "incomplete":
                raise RuntimeError("injected boundary interruption")
            self.request_cancel(rollback_id)

    with patch.object(RollbackOperations, "file_restored", stop):
        if mode == "incomplete":
            with pytest.raises(RuntimeError):
                execute_rollback(state, parent.rollback_id)
        else:
            assert execute_rollback(state, parent.rollback_id).status == "ROLLBACK_CANCELLED"
    return state, run, project, source, inspect_rollback(state, parent.rollback_id).operation


def approve(state, run_id, operation):
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run_id, operation.approval_id, True)
    store.close()


@pytest.mark.parametrize("mode", ["cancelled", "incomplete"])
async def test_new_approval_restores_only_remaining_files_and_preserves_predecessor_history(
    tmp_path, mode
):
    state, run, project, source, parent = await partial(tmp_path, mode=mode)
    before = inspect_rollback(state, parent.rollback_id)
    first_inode = (project / "a").stat().st_ino
    view = await prepare_rollback_continuation(state, parent.rollback_id, project)
    operation = view.operation
    assert view.status == "WAITING_APPROVAL" and view.files_written == 0
    assert (
        operation.rollback_id != parent.rollback_id and operation.approval_id != parent.approval_id
    )
    assert isinstance(operation.plan, RollbackContinuationPlan)
    assert [change.path for change in operation.plan.changes] == ["b"]
    assert operation.action.tool_name == "host_rollback_continuation"
    assert operation.binding.operation == "host.rollback.continue"
    assert operation.binding.policy_revision == "host-rollback-continue-v1"
    assert operation.binding.baseline_hash == operation.plan.review.observation_hash
    assert view.approval.approval.consumed_at is None
    assert (project / "a").read_bytes() == b"old a" and (project / "b").read_bytes() == b"new b"
    approve(state, run.run_id, operation)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == 1
    assert result.file_journal[0].path == "b"
    assert (project / "a").stat().st_ino == first_inode
    assert (project / "a").read_bytes() == b"old a" and (project / "b").read_bytes() == b"old b"
    assert (project / parent.slot_path(0)).read_bytes() == b"new a"
    assert not (project / parent.slot_path(1)).exists()
    assert (project / operation.slot_path(0)).read_bytes() == b"new b"
    assert (project / source.slot_path(0)).read_bytes() == b"old a"
    assert (project / source.slot_path(1)).read_bytes() == b"old b"
    assert inspect_rollback(state, parent.rollback_id) == before
    reviewed = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert reviewed.status == "REVIEWED_NOT_AUTHORIZED" and reviewed.confirmed_file_results == 1
    assert reviewed.schema_version == "rollback-recovery-review-v2"
    assert all(a.matches_plan for e in reviewed.entries for a in e.ancestor_counters)
    (project / "b").write_bytes(b"later user edit")
    assert (await rollback_in_worker(state, operation.rollback_id)) == result
    assert (project / "b").read_bytes() == b"later user edit"


@pytest.mark.parametrize(
    "changed",
    ["restored", "remaining", "prior_counter", "unlogged_counter", "original", "parent_control"],
)
async def test_changes_after_preparation_reject_before_consuming_new_grant(tmp_path, changed):
    state, run, project, source, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    approve(state, run.run_id, operation)
    if changed == "restored":
        (project / "a").write_bytes(b"user a edit")
    elif changed == "remaining":
        (project / "b").write_bytes(b"user b edit")
    elif changed == "prior_counter":
        (project / parent.slot_path(0)).write_bytes(b"old candidate editor")
    elif changed == "unlogged_counter":
        (project / parent.slot_path(1)).write_bytes(b"unexpected stage")
    elif changed == "original":
        (project / source.slot_path(1)).write_bytes(b"old original editor")
    else:
        store = SQLiteStore(state / "state.sqlite3")
        data = json.loads(
            store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (parent.approval_id,)
            ).fetchone()[0]
        )
        data["expires_at"] = "2030-01-01T00:00:00Z"
        store.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (json.dumps(data), parent.approval_id),
        )
        store.close()
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None
    assert not (project / ".harness" / operation.rollback_id).exists()


@pytest.mark.parametrize("gate", ["pending", "denied", "expired"])
async def test_predecessor_grant_never_substitutes_for_a_new_current_decision(
    tmp_path, gate, monkeypatch
):
    state, run, project, _, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    store = SQLiteStore(state / "state.sqlite3")
    if gate == "denied":
        ApprovalService(store).decide(run.run_id, operation.approval_id, False)
    elif gate == "expired":
        data = json.loads(
            store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (operation.approval_id,)
            ).fetchone()[0]
        )
        # Shift the whole unconsumed grant to a coherent, already expired interval.
        from datetime import datetime, timedelta

        data["created_at"] = (
            datetime.fromisoformat(data["created_at"].replace("Z", "+00:00")) - timedelta(days=2)
        ).isoformat()
        data["expires_at"] = (
            datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")) - timedelta(days=2)
        ).isoformat()
        store.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (json.dumps(data), operation.approval_id),
        )
    decision = Decision(
        effect="ASK",
        reason_code="HOST_ROLLBACK_CONTINUATION_REQUIRES_USER",
        policy_revision=operation.binding.policy_revision,
        action_hash=operation.action.arguments_hash,
    )
    with pytest.raises(ApprovalRejected, match="BINDING_MISMATCH"):
        ApprovalService(store).consume(operation.action, decision, parent.binding)
    store.close()
    with pytest.raises(RollbackRejected):
        await rollback_in_worker(state, operation.rollback_id)
    assert (project / "b").read_bytes() == b"new b"
    assert inspect_rollback(state, operation.rollback_id).approval.approval.consumed_at is None


@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_unknown_predecessor_intent_cannot_be_prepared_even_if_bytes_look_restored(
    tmp_path, boundary
):
    state, _, project, _, parent = await prepared(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), parent.rollback_id, boundary
    )
    assert await asyncio.wait_for(child.wait(), 15) == 91
    settle_rollback_after_exit(state, parent.rollback_id)
    before = database_dump(state)
    with pytest.raises(RollbackRejected, match="UNRESOLVED_INTENT"):
        await prepare_rollback_continuation(state, parent.rollback_id, project)
    assert before == database_dump(state)


@pytest.mark.parametrize("kind", ["no_prefix", "nothing_remaining"])
async def test_empty_or_fully_restored_predecessor_produces_no_request(tmp_path, kind):
    if kind == "no_prefix":
        state, _, project, _, parent = await prepared(tmp_path)
        cancel_rollback(state, parent.rollback_id)
    else:
        state, _, project, _, parent = await partial(tmp_path, mode="all")
    with pytest.raises(RollbackRejected, match="NO_CONFIRMED_PREFIX|NO_REMAINING_CHANGES"):
        await prepare_rollback_continuation(state, parent.rollback_id, project)


@pytest.mark.parametrize("failure", ["approval", "audit"])
async def test_atomic_preparation_failure_leaves_no_new_operation_or_grant(
    tmp_path, monkeypatch, failure
):
    state, _, project, _, parent = await partial(tmp_path)
    before = database_dump(state)
    real_approval, real_event = SQLiteStore._create_approval, SQLiteStore._event

    def fail_approval(self, approval):
        result = real_approval(self, approval)
        if failure == "approval" and approval.action.tool_name == "host_rollback_continuation":
            raise sqlite3.OperationalError("injected continuation approval failure")
        return result

    def fail_event(self, run_id, kind, payload=None):
        real_event(self, run_id, kind, payload)
        if failure == "audit" and kind == "rollback.prepared":
            raise sqlite3.OperationalError("injected continuation audit failure")

    monkeypatch.setattr(SQLiteStore, "_create_approval", fail_approval)
    monkeypatch.setattr(SQLiteStore, "_event", fail_event)
    with pytest.raises(sqlite3.OperationalError):
        await prepare_rollback_continuation(state, parent.rollback_id, project)
    assert before == database_dump(state)


async def test_forged_observation_cannot_skip_a_file_missing_from_the_real_prefix(tmp_path):
    state, _, project, _, parent = await partial(tmp_path, count=3)
    review = inspect_rollback_recovery(state, parent.rollback_id, project)
    entries = list(review.entries)
    change = parent.plan.changes[1]
    entries[1] = entries[1].model_copy(
        update={
            "journal_state": "RESTORED",
            "assessment": "RECORDED_RESTORE_OBSERVED",
            "current": change.retained,
            "current_state": "RESTORED",
            "counter": change.expected,
            "counter_state": "EXPECTED_CANDIDATE",
        }
    )
    forged = review.model_copy(update={"entries": entries, "confirmed_file_results": 2})
    plan = RollbackContinuationPlan(
        parent_plan=parent.plan, review=forged, changes=continuation_changes(parent.plan, forged)
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        with pytest.raises(RollbackRejected, match="JOURNAL_MISMATCH"):
            RollbackOperations(store).prepare(plan)
    finally:
        store.close()


async def test_predecessor_control_is_checked_inside_the_begin_transaction(tmp_path, monkeypatch):
    state, run, project, _, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    approve(state, run.run_id, operation)
    real = RollbackOperations.begin

    def changed(self, rollback_id):
        data = json.loads(
            self.store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (parent.approval_id,)
            ).fetchone()[0]
        )
        data["expires_at"] = "2030-01-01T00:00:00Z"
        self.store.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (json.dumps(data), parent.approval_id),
        )
        return real(self, rollback_id)

    monkeypatch.setattr(RollbackOperations, "begin", changed)
    with pytest.raises(RollbackRejected, match="PARENT_CHANGED"):
        execute_rollback(state, operation.rollback_id)
    assert inspect_rollback(state, operation.rollback_id).approval.approval.consumed_at is None
    assert (project / "b").read_bytes() == b"new b"


@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_continuation_child_crash_keeps_parent_and_new_versions_and_unknown_count(
    tmp_path, boundary
):
    state, run, project, _, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    approve(state, run.run_id, operation)
    before_parent = inspect_rollback(state, parent.rollback_id)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), operation.rollback_id, boundary
    )
    assert await asyncio.wait_for(child.wait(), 15) == 91
    settle_rollback_after_exit(state, operation.rollback_id)
    result = inspect_rollback(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    assert result.file_journal[0].state == "INTENT"
    assert inspect_rollback(state, parent.rollback_id) == before_parent
    assert (project / "a").read_bytes() == b"old a"
    assert (project / "b").read_bytes() == (b"new b" if boundary == "before" else b"old b")
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.entries[1].assessment == "UNRESOLVED_INTENT"
    assert all(a.matches_plan for e in review.entries for a in e.ancestor_counters)
    with pytest.raises(RollbackRejected, match="REQUIRES_NEW_DECISION"):
        execute_rollback(state, operation.rollback_id)


async def test_cancelled_continuation_without_progress_cannot_prepare_another_generation(
    tmp_path,
):
    state, _, project, _, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    assert cancel_rollback(state, operation.rollback_id).cancellation_confirmed
    assert (await rollback_in_worker(state, operation.rollback_id)).status == "ROLLBACK_CANCELLED"
    with pytest.raises(RollbackRejected, match="NO_CONFIRMED_PREFIX"):
        await prepare_rollback_continuation(state, operation.rollback_id, project)
    assert (project / "b").read_bytes() == b"new b"


async def test_second_fresh_approved_continuation_cannot_repeat_completed_remaining_work(tmp_path):
    state, run, project, _, parent = await partial(tmp_path)
    first = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    second = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    approve(state, run.run_id, first)
    approve(state, run.run_id, second)
    assert (await rollback_in_worker(state, first.rollback_id)).status == "ROLLED_BACK"
    result = await rollback_in_worker(state, second.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.approval.approval.consumed_at is None
    assert (project / "b").read_bytes() == b"old b"


async def test_real_paused_predecessor_can_stop_and_then_finish_through_new_cli_request(tmp_path):
    state, run, project, _, parent = await prepared(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        parent.rollback_id,
        "committed",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 15) == b"READY\n"
        assert cancel_rollback(state, parent.rollback_id).status == "CANCEL_PENDING"
        child.stdin.write(b"continue\n")
        await child.stdin.drain()
        _, stderr = await asyncio.wait_for(child.communicate(), 15)
        assert child.returncode == 0, stderr
        cli = CliRunner()
        result = await asyncio.to_thread(
            cli.invoke,
            app,
            [
                "--state-dir",
                str(state),
                "prepare-rollback-continuation",
                parent.rollback_id,
                "--project",
                str(project),
                "--json",
            ],
        )
        assert result.exit_code == 3, result.output
        data = json.loads(result.stdout)["operation"]
        approved = cli.invoke(
            app, ["--state-dir", str(state), "approve", run.run_id, data["approval_id"], "--json"]
        )
        assert approved.exit_code == 0
        executed = await asyncio.to_thread(
            cli.invoke, app, ["--state-dir", str(state), "rollback", data["rollback_id"], "--json"]
        )
        assert executed.exit_code == 0 and json.loads(executed.stdout)["files_written"] == 1
        assert (project / "a").read_bytes() == b"old a" and (project / "b").read_bytes() == b"old b"
    finally:
        if child.returncode is None:
            child.kill()
        await child.communicate()


def test_missing_state_does_not_create_metadata_or_lock(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "prepare-rollback-continuation",
            "rollback_" + "0" * 32,
            "--project",
            str(tmp_path / "project"),
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()


@pytest.mark.parametrize("changed", ["completed_file", "remaining_parent_slot"])
async def test_late_edits_are_preserved_when_the_combined_scope_changes(
    tmp_path, monkeypatch, changed
):
    state, run, project, _, parent = await partial(tmp_path)
    operation = (await prepare_rollback_continuation(state, parent.rollback_id, project)).operation
    approve(state, run.run_id, operation)
    import coding_harness.applying.rollback_execute as executing

    real_stage = executing.stage

    def edited(*args):
        result = real_stage(*args)
        if changed == "completed_file":
            (project / "a").write_bytes(b"late user a edit")
        else:
            (project / parent.slot_path(1)).write_bytes(b"late unlogged candidate")
        return result

    monkeypatch.setattr(executing, "stage", edited)
    with pytest.raises(RollbackRejected):
        execute_rollback(state, operation.rollback_id)
    result = inspect_rollback(state, operation.rollback_id)
    assert result.status == "ROLLBACK_INCOMPLETE" and result.files_written is None
    if changed == "completed_file":
        assert (project / "a").read_bytes() == b"late user a edit"
        assert (project / "b").read_bytes() == b"old b"
    else:
        assert (project / "b").read_bytes() == b"new b"
        assert (project / parent.slot_path(1)).read_bytes() == b"late unlogged candidate"
