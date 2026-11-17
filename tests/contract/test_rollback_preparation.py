"""Real recovery observations produce metadata-only proposals; source execution is synthetic."""

import asyncio
import json
import sqlite3
import sys
from datetime import timedelta

import pytest
from test_apply_cancel import _PAUSED
from test_apply_execution import approved, inspect
from test_apply_recovery_review import completed
from test_apply_review import sql_facts
from typer.testing import CliRunner

from coding_harness.applying.cancel import cancel_apply
from coding_harness.applying.execute import settle_after_exit
from coding_harness.applying.recovery import ApplyRecoveryRejected, inspect_recovery, read_control
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import RollbackPlan, changes_from_review
from coding_harness.contracts.types import Decision, utc_now
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux rollback preparation observations"),
]


def plan_for(state, operation_id, project):
    source, _, _ = read_control(state, operation_id)
    review = inspect_recovery(state, operation_id, project)
    return RollbackPlan(source=source, review=review, changes=changes_from_review(source, review))


def physical_files(project):
    return {str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()}


async def test_independent_inverse_plan_and_approval_are_prepared_without_restoration(tmp_path):
    state, run, project, _, source = await completed(tmp_path)
    before_source = inspect(state, source.operation_id)
    before_sql = sql_facts(state, run.run_id)
    files = physical_files(project)
    result = await prepare_rollback(state, source.operation_id, project)
    operation, approval = result.operation, result.approval.approval
    assert result.status == "WAITING_APPROVAL" and not result.execution_available
    assert result.files_written == 0 and approval.consumed_at is None
    assert (
        operation.rollback_id.startswith("rollback_")
        and operation.rollback_id != source.operation_id
    )
    assert approval.binding == operation.binding and approval.action == operation.action
    assert approval.operation == "host.rollback" and approval.policy_revision == "host-rollback-v1"
    assert approval.artifact_hash == operation.plan.plan_hash
    assert approval.baseline_hash == operation.plan.review.observation_hash
    assert [
        (c.path, c.operation, c.restore_hash, c.restore_mode) for c in operation.plan.changes
    ] == [
        (
            e.path,
            "delete" if e.current_hash is None else "create" if e.new_hash is None else "update",
            e.current_hash,
            e.current_mode,
        )
        for e in source.plan.entries
    ]
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert RollbackOperations(store).view(operation.rollback_id) == result
        assert store.db.execute("SELECT COUNT(*) FROM rollback_events").fetchone() == (1,)
        assert len(store.approvals(run.run_id)) == 2
    finally:
        store.close()
    assert inspect(state, source.operation_id) == before_source
    after = sql_facts(state, run.run_id)
    assert [after[i] for i in (0, 1, 3)] == [before_sql[i] for i in (0, 1, 3)]
    assert files == physical_files(project)


@pytest.mark.parametrize("approve", [True, False])
async def test_generic_decision_never_consumes_approval_or_restores_files(tmp_path, approve):
    state, run, project, _, source = await completed(tmp_path)
    result = await prepare_rollback(state, source.operation_id, project)
    files = physical_files(project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        ApprovalService(store).decide(run.run_id, result.operation.approval_id, approve)
        view = RollbackOperations(store).view(result.operation.rollback_id)
        assert view.status == ("APPROVED_NOT_ROLLED_BACK" if approve else "DENIED_NOT_ROLLED_BACK")
        assert view.approval.approval.consumed_at is None
        assert view.files_written == 0 and not view.execution_available
    finally:
        store.close()
    assert (
        files == physical_files(project) and inspect(state, source.operation_id).status == "APPLIED"
    )


async def test_concurrent_preparation_preserves_old_request_identity_and_expiry(tmp_path):
    state, _, project, _, source = await completed(tmp_path)
    first, second = await asyncio.gather(
        prepare_rollback(state, source.operation_id, project),
        prepare_rollback(state, source.operation_id, project),
    )
    assert first.operation.rollback_id != second.operation.rollback_id
    assert first.operation.approval_id != second.operation.approval_id
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert RollbackOperations(store).view(first.operation.rollback_id) == first
        assert RollbackOperations(store).view(second.operation.rollback_id) == second
    finally:
        store.close()


@pytest.mark.parametrize("changed", ["current", "retained", "missing", "mode"])
async def test_diverged_files_or_retained_versions_cannot_generate_a_request(tmp_path, changed):
    state, _, project, _, source = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if changed == "current":
        (project / "data").write_bytes(b"user edit")
    elif changed == "retained":
        (project / source.slot_path(0)).write_bytes(b"old inode edit")
    elif changed == "missing":
        (project / source.slot_path(0)).unlink()
    else:
        (project / "data").chmod(0o640)
    with pytest.raises(RollbackRejected, match="CONFIRMED_UNCHANGED"):
        await prepare_rollback(state, source.operation_id, project)
    store = SQLiteStore.read_only(state / "state.sqlite3")
    assert store.db.execute("SELECT COUNT(*) FROM rollback_operations").fetchone() == (0,)
    assert len(store.approvals(source.plan.source_run_id)) == 1
    store.close()


@pytest.mark.parametrize("boundary", ["before", "after", "committed"])
async def test_crash_intents_are_rejected_but_confirmed_partial_changes_can_be_planned(
    tmp_path, boundary
):
    state, _, project, _, source = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        source.operation_id,
        boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 15) == b"READY\n"
        child.kill()
        await asyncio.wait_for(child.communicate(), 15)
        await asyncio.to_thread(settle_after_exit, state, source.operation_id)
        if boundary != "committed":
            with pytest.raises(RollbackRejected, match="CONFIRMED_UNCHANGED"):
                await prepare_rollback(state, source.operation_id, project)
        else:
            result = await prepare_rollback(state, source.operation_id, project)
            assert [c.path for c in result.operation.plan.changes] == ["a"]
            assert result.operation.plan.source.files_written is None
            assert result.operation.plan.source.status == "APPLY_INCOMPLETE"
        assert inspect(state, source.operation_id).files_written is None
        assert (project / "b").read_bytes() == b"old b"
    finally:
        if child.returncode is None:
            child.kill()
        await child.communicate()


async def test_cancelled_unstarted_operation_has_nothing_to_rollback(tmp_path):
    state, _, project, _, source = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cancel_apply(state, source.operation_id)
    with pytest.raises(RollbackRejected, match="NO_CONFIRMED_CHANGES"):
        await prepare_rollback(state, source.operation_id, project)


async def test_unsettled_operation_is_rejected_before_request_creation(tmp_path):
    state, _, project, _, source = await approved(tmp_path)
    with pytest.raises(ApplyRecoveryRejected, match="NOT_SETTLED"):
        await prepare_rollback(state, source.operation_id, project)


@pytest.mark.parametrize("failure", ["approval", "audit"])
async def test_storage_failure_rolls_back_plan_approval_audit_and_source_event(
    tmp_path, monkeypatch, failure
):
    state, run, project, _, source = await completed(tmp_path)
    plan = plan_for(state, source.operation_id, project)
    before = sql_facts(state, run.run_id)
    real_approval, real_event = SQLiteStore._create_approval, SQLiteStore._event

    def fail_approval(self, approval):
        result = real_approval(self, approval)
        if approval.action.tool_name == "host_rollback" and failure == "approval":
            raise RuntimeError("injected approval persistence failure")
        return result

    def fail_event(self, run_id, kind, payload=None):
        real_event(self, run_id, kind, payload)
        if kind == "rollback.prepared" and failure == "audit":
            raise RuntimeError("injected audit persistence failure")

    monkeypatch.setattr(SQLiteStore, "_create_approval", fail_approval)
    monkeypatch.setattr(SQLiteStore, "_event", fail_event)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        with pytest.raises(RuntimeError):
            RollbackOperations(store).prepare(plan)
        for table in ("rollback_operations", "rollback_events"):
            assert store.db.execute("SELECT COUNT(*) FROM " + table).fetchone() == (0,)
        assert len(store.approvals(run.run_id)) == 1
    finally:
        store.close()
    assert sql_facts(state, run.run_id) == before


async def test_changed_source_control_cannot_use_an_earlier_observation(tmp_path):
    state, _, project, _, source = await completed(tmp_path)
    plan = plan_for(state, source.operation_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        raw = store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?", (source.approval_id,)
        ).fetchone()[0]
        from coding_harness.contracts.types import Approval

        approval = Approval.model_validate_json(raw)
        changed = approval.model_copy(
            update={"expires_at": approval.expires_at + timedelta(seconds=1)}
        )
        store.db.execute(
            "UPDATE approvals SET data=? WHERE approval_id=?",
            (changed.model_dump_json(), source.approval_id),
        )
        with pytest.raises(RollbackRejected, match="SOURCE_CHANGED"):
            RollbackOperations(store).prepare(plan)
        assert store.db.execute("SELECT COUNT(*) FROM rollback_operations").fetchone() == (0,)
    finally:
        store.close()


async def test_omitting_a_recorded_result_from_review_is_rejected_against_durable_journal(tmp_path):
    state, _, project, _, source = await completed(tmp_path)
    plan = plan_for(state, source.operation_id, project)
    entries = list(plan.review.entries)
    entries[0] = entries[0].model_copy(
        update={"journal_state": "NOT_DISPATCHED", "assessment": "NOT_DISPATCHED"}
    )
    review = plan.review.model_copy(update={"entries": entries})
    forged = RollbackPlan(
        source=plan.source, review=review, changes=changes_from_review(plan.source, review)
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        with pytest.raises(RollbackRejected, match="JOURNAL_MISMATCH"):
            RollbackOperations(store).prepare(forged)
    finally:
        store.close()


@pytest.mark.parametrize("tamper", ["data", "column", "event", "approval", "approval_id"])
async def test_stored_plan_identity_columns_audit_and_grant_are_bound(tmp_path, tamper):
    state, _, project, _, source = await completed(tmp_path)
    result = await prepare_rollback(state, source.operation_id, project)
    operation = result.operation
    store = SQLiteStore(state / "state.sqlite3")
    try:
        if tamper == "data":
            altered = operation.model_copy(
                update={"created_at": operation.created_at + timedelta(seconds=1)}
            )
            store.db.execute("UPDATE rollback_operations SET data=?", (altered.model_dump_json(),))
        elif tamper == "column":
            store.db.execute("UPDATE rollback_operations SET plan_hash=?", ("0" * 64,))
        elif tamper == "event":
            store.db.execute("UPDATE rollback_events SET data='{}'")
        elif tamper == "approval_id":
            data = result.approval.approval.model_dump(mode="json")
            data["approval_id"] = "approval_" + "0" * 32
            store.db.execute(
                "UPDATE approvals SET data=? WHERE approval_id=?",
                (json.dumps(data), operation.approval_id),
            )
        else:
            raw = store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (source.approval_id,)
            ).fetchone()[0]
            store.db.execute(
                "UPDATE approvals SET data=? WHERE approval_id=?", (raw, operation.approval_id)
            )
        with pytest.raises((RollbackRejected, ApprovalRejected)):
            RollbackOperations(store).view(operation.rollback_id)
    finally:
        store.close()


async def test_apply_grant_cannot_authorize_rollback_and_changed_plan_cannot_reuse_grant(tmp_path):
    state, _, project, _, source = await completed(tmp_path)
    result = await prepare_rollback(state, source.operation_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        operation = result.operation
        decision = Decision(
            effect="ASK",
            reason_code="HOST_ROLLBACK_REQUIRES_USER",
            policy_revision="host-rollback-v1",
            action_hash=operation.action.arguments_hash,
        )
        with pytest.raises(ApprovalRejected, match="BINDING_MISMATCH"):
            ApprovalService(store).consume(operation.action, decision, source.binding)
        changes = list(operation.plan.changes)
        changes[0] = changes[0].model_copy(update={"restore_mode": 0o777})
        altered = operation.plan.model_copy(update={"changes": changes})
        with pytest.raises(ValueError):
            RollbackOperations(store).prepare(altered)
    finally:
        store.close()


async def test_metadata_inspection_needs_no_project_and_preserves_expired_request(
    tmp_path, monkeypatch
):
    state, _, project, _, source = await completed(tmp_path)
    result = await prepare_rollback(state, source.operation_id, project)
    project.rename(tmp_path / "moved")
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:

        def later():
            return utc_now() + timedelta(days=2)

        view = RollbackOperations(store, later).view(result.operation.rollback_id)
        assert view.status == "EXPIRED" and view.operation == result.operation
        assert view.approval.approval == result.approval.approval
    finally:
        store.close()


async def test_view_reads_plan_and_approval_from_one_snapshot_during_a_decision(
    tmp_path, monkeypatch
):
    state, run, project, _, source = await completed(tmp_path)
    result = await prepare_rollback(state, source.operation_id, project)
    reader, writer = SQLiteStore(state / "state.sqlite3"), SQLiteStore(state / "state.sqlite3")
    real = RollbackOperations._approval
    calls = 0

    def interleave(self, operation):
        nonlocal calls
        if self.store is reader:
            calls += 1
            if calls == 2:
                ApprovalService(writer).decide(run.run_id, operation.approval_id, True)
        return real(self, operation)

    monkeypatch.setattr(RollbackOperations, "_approval", interleave)
    try:
        service = RollbackOperations(reader)
        assert service.view(result.operation.rollback_id).status == "WAITING_APPROVAL"
        assert service.view(result.operation.rollback_id).status == "APPROVED_NOT_ROLLED_BACK"
    finally:
        reader.close()
        writer.close()


async def test_cli_preparation_and_approval_keep_execution_unavailable(tmp_path):
    state, run, project, _, source = await completed(tmp_path)
    cli = CliRunner()
    result = await asyncio.to_thread(
        cli.invoke,
        app,
        [
            "--state-dir",
            str(state),
            "prepare-rollback",
            source.operation_id,
            "--project",
            str(project),
            "--json",
        ],
    )
    assert result.exit_code == 3, result.output
    data = json.loads(result.stdout)
    decided = cli.invoke(
        app,
        [
            "--state-dir",
            str(state),
            "approve",
            run.run_id,
            data["operation"]["approval_id"],
            "--json",
        ],
    )
    assert decided.exit_code == 0 and not json.loads(decided.stdout)["operation_executed"]
    viewed = cli.invoke(
        app,
        ["--state-dir", str(state), "inspect-rollback", data["operation"]["rollback_id"], "--json"],
    )
    assert viewed.exit_code == 0
    assert json.loads(viewed.stdout)["status"] == "APPROVED_NOT_ROLLED_BACK"
    assert not json.loads(viewed.stdout)["execution_available"]


async def test_version_six_inspection_stays_readonly_and_preparation_upgrades_preserving_apply(
    tmp_path,
):
    state, _, project, _, source = await completed(tmp_path)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        for table in ("rollback_events", "rollback_operations"):
            store.db.execute("DROP TABLE " + table)
        store.db.execute("DELETE FROM schema_migrations WHERE version=7")
        original = store.db.execute("SELECT data FROM apply_operations").fetchone()[0]
    finally:
        store.close()
    missing = CliRunner().invoke(
        app, ["--state-dir", str(state), "inspect-rollback", "rollback_" + "0" * 32, "--json"]
    )
    assert missing.exit_code == 2
    with sqlite3.connect(state / "state.sqlite3") as db:
        assert db.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (6,)
        assert (
            db.execute("SELECT name FROM sqlite_master WHERE name='rollback_operations'").fetchall()
            == []
        )
    result = await prepare_rollback(state, source.operation_id, project)
    assert result.status == "WAITING_APPROVAL"
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert store.db.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (7,)
        assert store.db.execute("SELECT data FROM apply_operations").fetchone()[0] == original
    finally:
        store.close()


@pytest.mark.parametrize("command", ["prepare-rollback", "inspect-rollback"])
def test_missing_state_creates_no_database_or_lock(tmp_path, command):
    state = tmp_path / "missing"
    args = ["--state-dir", str(state), command, "rollback_" + "0" * 32, "--json"]
    if command == "prepare-rollback":
        args += ["--project", str(tmp_path / "project")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and not state.exists()
