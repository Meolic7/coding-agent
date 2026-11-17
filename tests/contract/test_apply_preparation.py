"""Immutable metadata/approval preparation uses real readers, with synthetic source execution."""

import asyncio
import json
import os
import shutil
import sys
from datetime import timedelta

import pytest
from test_apply_review import source, sql_facts
from typer.testing import CliRunner

from coding_harness.applying.prepare import plan_from_review, prepare_apply
from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.review import inspect_apply
from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import Decision, RunStatus, utc_now
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX proposal reader"),
]


async def test_preparation_atomically_binds_immutable_plan_and_pending_approval(tmp_path):
    state, run, project, _ = source(tmp_path)
    old_run, messages, _, usage = sql_facts(state, run.run_id)
    view = await prepare_apply(state, run.run_id, project)
    operation, approval = view.operation, view.approval.approval
    assert view.status == "WAITING_APPROVAL" and view.execution_available == (
        sys.platform == "linux"
    )
    assert view.files_written == 0 and approval.decision == "PENDING"
    assert approval.binding == operation.binding and approval.action == operation.action
    assert approval.artifact_hash == operation.plan.plan_hash
    assert approval.baseline_hash == operation.plan.current_baseline_hash
    assert operation.plan.target_modes == {
        "new.txt": 0o600,
        "old.txt": None,
        "src/main.py": (project / "src/main.py").stat().st_mode & 0o777,
    }
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
    assert not (project / "new.txt").exists() and (project / "old.txt").exists()
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert ApplyOperations(store).view(operation.operation_id) == view
        assert store.read_run(run.run_id) == old_run
        assert store.messages(run.run_id) == messages and store.usages(run.run_id) == usage
        assert store.model_requests(run.run_id) == []
        assert store.db.execute("SELECT COUNT(*) FROM apply_events").fetchone() == (1,)
    finally:
        store.close()


@pytest.mark.parametrize(
    "approved,expected", [(True, "APPROVED_NOT_APPLIED"), (False, "DENIED_NOT_APPLIED")]
)
async def test_approval_and_denial_do_not_apply_consume_or_change_source_status(
    tmp_path, approved, expected
):
    state, run, project, _ = source(tmp_path)
    prepared = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, approved)
        view = ApplyOperations(store).view(prepared.operation.operation_id)
        assert view.status == expected and view.execution_available == (sys.platform == "linux")
        assert view.approval.approval.consumed_at is None and view.files_written == 0
        assert store.read_run(run.run_id).status == RunStatus.COMPLETED
        assert (project / "src/main.py").read_bytes() == b"old\r\n"
    finally:
        store.close()


async def test_repeated_preparation_creates_distinct_requests_without_extending_existing_approval(
    tmp_path,
):
    state, run, project, _ = source(tmp_path)
    first, second = (
        await prepare_apply(state, run.run_id, project),
        await prepare_apply(state, run.run_id, project),
    )
    assert first.operation.operation_id != second.operation.operation_id
    assert first.operation.plan == second.operation.plan
    assert first.operation.approval_id != second.operation.approval_id
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert ApplyOperations(store).view(first.operation.operation_id) == first
        assert len(store.approvals(run.run_id)) == 2
    finally:
        store.close()


@pytest.mark.parametrize("changed", ["root", "mode"])
async def test_changed_project_identity_or_permissions_cannot_reuse_old_approval(tmp_path, changed):
    state, run, project, _ = source(tmp_path)
    first = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        service = ApprovalService(store)
        service.decide(run.run_id, first.operation.approval_id, True)
        if changed == "root":
            previous = tmp_path / "previous"
            project.rename(previous)
            shutil.copytree(previous, project)
        else:
            (project / "src/main.py").chmod(0o640)
        plan = plan_from_review(inspect_apply(state, run.run_id, project), project)
        assert plan.plan_hash != first.operation.plan.plan_hash
        substituted = first.operation.model_copy(update={"plan": plan})
        decision = Decision(
            effect="ASK",
            reason_code="HOST_WRITE_REQUIRES_USER",
            policy_revision=substituted.binding.policy_revision,
            action_hash=substituted.action.arguments_hash,
        )
        with pytest.raises(ApprovalRejected, match="BINDING_MISMATCH"):
            service.consume(substituted.action, decision, substituted.binding)
        assert (
            ApplyOperations(store).view(first.operation.operation_id).approval.approval.consumed_at
            is None
        )
        assert (project / "src/main.py").read_bytes() == b"old\r\n"
    finally:
        store.close()


@pytest.mark.parametrize("failure", ["approval", "audit"])
def test_any_preparation_transaction_failure_rolls_back_operation_and_request(
    tmp_path, monkeypatch, failure
):
    state, run, project, _ = source(tmp_path)
    plan = plan_from_review(inspect_apply(state, run.run_id, project), project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        before = store.events(run.run_id)
        original = store._event

        def fail(run_id, kind, payload=None):
            if kind == ("approval.required" if failure == "approval" else "apply.prepared"):
                raise RuntimeError("Synthetic persistence failure")
            original(run_id, kind, payload)

        monkeypatch.setattr(store, "_event", fail)
        with pytest.raises(RuntimeError, match="persistence failure"):
            ApplyOperations(store).prepare(plan)
        assert store.db.execute("SELECT COUNT(*) FROM apply_operations").fetchone() == (0,)
        assert store.db.execute("SELECT COUNT(*) FROM apply_events").fetchone() == (0,)
        assert store.approvals(run.run_id) == [] and store.events(run.run_id) == before
    finally:
        store.close()


def test_source_changed_between_read_and_transaction_is_rejected(tmp_path):
    state, run, project, _ = source(tmp_path)
    plan = plan_from_review(inspect_apply(state, run.run_id, project), project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        store._save_run(
            store.read_run(run.run_id).model_copy(update={"status": RunStatus.RECOVERY_REQUIRED})
        )
        with pytest.raises(ApplyOperationRejected, match="SOURCE_CHANGED"):
            ApplyOperations(store).prepare(plan)
        assert store.approvals(run.run_id) == []
        assert store.db.execute("SELECT COUNT(*) FROM apply_operations").fetchone() == (0,)
    finally:
        store.close()


@pytest.mark.parametrize("condition", ["conflict", "empty", "special_mode"])
async def test_inapplicable_current_files_create_no_operation_or_approval(tmp_path, condition):
    if condition == "empty":
        state, run, project, _ = source(
            tmp_path, original={"same": b"same"}, proposed={"same": b"same"}
        )
    else:
        state, run, project, _ = source(tmp_path)
        if condition == "conflict":
            (project / "src/main.py").write_bytes(b"user change")
        else:
            (project / "src/main.py").chmod(0o2644)
    with pytest.raises((ApplyReviewRejected, ValueError)):
        await prepare_apply(state, run.run_id, project)
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert store.approvals(run.run_id) == []
        assert store.db.execute("SELECT COUNT(*) FROM apply_operations").fetchone() == (0,)
    finally:
        store.close()


@pytest.mark.parametrize("tamper", ["plan", "column", "event", "approval"])
async def test_persisted_plan_identity_audit_or_approval_substitution_is_rejected(tmp_path, tamper):
    state, run, project, _ = source(tmp_path)
    view = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    operation = view.operation
    try:
        if tamper == "plan":
            data = json.loads(operation.model_dump_json())
            data["plan"]["entries"][0]["new_hash"] = "0" * 64
            store.db.execute("UPDATE apply_operations SET data=?", (json.dumps(data),))
        elif tamper == "column":
            store.db.execute("UPDATE apply_operations SET plan_hash=?", ("0" * 64,))
        elif tamper == "event":
            store.db.execute("UPDATE apply_events SET data='{}'")
        else:
            data = json.loads(view.approval.approval.model_dump_json())
            data["artifact_hash"] = "0" * 64
            store.db.execute("UPDATE approvals SET data=?", (json.dumps(data),))
        with pytest.raises((ApplyOperationRejected, ApprovalRejected)):
            ApplyOperations(store).view(operation.operation_id)
    finally:
        store.close()


def test_expiration_is_observed_without_consumption_or_renewal(tmp_path):
    state, run, project, _ = source(tmp_path)
    plan = plan_from_review(inspect_apply(state, run.run_id, project), project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        now = [utc_now()]
        operations = ApplyOperations(store, lambda: now[0])
        first = operations.prepare(plan, ttl_seconds=1)
        now[0] += timedelta(seconds=2)
        expired = operations.view(first.operation.operation_id)
        assert expired.status == "EXPIRED" and expired.approval.approval.consumed_at is None
        assert expired.operation == first.operation
    finally:
        store.close()


async def test_concurrent_preparations_have_independent_atomic_records(tmp_path):
    state, run, project, _ = source(tmp_path)
    views = await asyncio.gather(
        prepare_apply(state, run.run_id, project), prepare_apply(state, run.run_id, project)
    )
    assert len({v.operation.operation_id for v in views}) == 2
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        assert len(store.approvals(run.run_id)) == 2
        for view in views:
            assert ApplyOperations(store).view(view.operation.operation_id) == view
    finally:
        store.close()


def test_cli_preparation_approval_and_inspection_never_apply_to_project(tmp_path):
    state, run, project, _ = source(tmp_path)
    cli = CliRunner()
    prepared = cli.invoke(
        app,
        [
            "--state-dir",
            str(state),
            "prepare-apply",
            run.run_id,
            "--project",
            str(project),
            "--json",
        ],
    )
    assert prepared.exit_code == 3, prepared.output
    data = json.loads(prepared.stdout)
    operation_id, approval_id = data["operation"]["operation_id"], data["operation"]["approval_id"]
    approved = cli.invoke(
        app, ["--state-dir", str(state), "approve", run.run_id, approval_id, "--json"]
    )
    assert approved.exit_code == 0, approved.output
    inspected = cli.invoke(
        app, ["--state-dir", str(state), "inspect-apply", operation_id, "--json"]
    )
    assert inspected.exit_code == 0, inspected.output
    result = json.loads(inspected.stdout)
    assert result["status"] == "APPROVED_NOT_APPLIED"
    assert result["approval"]["approval"]["consumed_at"] is None
    assert (project / "src/main.py").read_bytes() == b"old\r\n"


def test_missing_state_inspection_and_preparation_do_not_create_database(tmp_path):
    state = tmp_path / "missing"
    for command in (
        ["inspect-apply", "apply_" + "0" * 32],
        ["prepare-apply", "run_" + "0" * 32, "--project", str(tmp_path)],
    ):
        result = CliRunner().invoke(app, ["--state-dir", str(state), *command, "--json"])
        assert result.exit_code == 2 and not state.exists()


async def test_approval_json_id_must_match_the_selected_record(tmp_path):
    state, run, project, _ = source(tmp_path)
    view = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        data = view.approval.approval.model_dump(mode="json")
        data["approval_id"] = "approval_" + "0" * 32
        store.db.execute("UPDATE approvals SET data=?", (json.dumps(data),))
        with pytest.raises(ApprovalRejected, match="BINDING_MISMATCH"):
            ApplyOperations(store).view(view.operation.operation_id)
    finally:
        store.close()
