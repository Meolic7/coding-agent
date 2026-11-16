import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import (
    ApprovalBinding,
    Decision,
    ProposedAction,
    RunStatus,
    action_hash,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def proposal(system, store):
    _, _, _, run = system([])
    arguments = {"path": "candidate.py", "mode": "synthetic"}
    action = ProposedAction(
        tool_name="synthetic_operation",
        arguments=arguments,
        arguments_hash=action_hash("synthetic_operation", arguments),
    )
    decision = Decision(
        effect="ASK",
        reason_code="SYNTHETIC_REVIEW",
        policy_revision=run.policy_revision,
        action_hash=action.arguments_hash,
    )
    binding = ApprovalBinding(
        run_id=run.run_id,
        operation_id=new_id("operation"),
        operation="synthetic",
        arguments_hash=action.arguments_hash,
        artifact_hash=content_hash("patch"),
        baseline_hash=content_hash("baseline"),
        policy_revision=decision.policy_revision,
    )
    clock = [utc_now()]
    service = ApprovalService(store, lambda: clock[0])
    return service, action, decision, binding, clock


def test_noninteractive_ask_waits_without_execution_and_request_does_not_extend_grant(
    system, store
):
    service, action, decision, binding, clock = proposal(system, store)
    gate = service.request(action, decision, binding)
    assert gate.status == "WAITING_APPROVAL" and gate.approval.decision == "PENDING"
    clock[0] += timedelta(seconds=10)
    repeated = service.request(action, decision, binding)
    assert repeated == gate
    assert store.attempts(binding.run_id) == []
    assert sum(event.kind == "approval.required" for event in store.events(binding.run_id)) == 1


def test_approval_only_records_decision_then_exact_operation_can_consume_once(
    system, store, tmp_path
):
    service, action, decision, binding, clock = proposal(system, store)
    gate = service.request(action, decision, binding)
    approved = service.decide(binding.run_id, gate.approval.approval_id, True)
    assert approved.consumed_at is None and store.attempts(binding.run_id) == []
    executed = []
    consumed = service.consume(action, decision, binding)
    executed.append(consumed.operation_id)  # Pure synthetic operation; no project I/O.
    with pytest.raises(ApprovalRejected, match="ALREADY_CONSUMED"):
        service.consume(action, decision, binding)
    assert executed == [binding.operation_id]
    reopened = SQLiteStore(tmp_path / "control" / "state.sqlite3")
    try:
        assert reopened.approvals(binding.run_id)[0].consumed_at == clock[0]
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "field",
    [
        "arguments",
        "operation",
        "artifact_hash",
        "baseline_hash",
        "policy_revision",
        "run_id",
        "operation_id",
    ],
)
def test_changed_inputs_cannot_consume_a_previous_approval(system, store, field):
    service, action, decision, binding, _ = proposal(system, store)
    gate = service.request(action, decision, binding)
    service.decide(binding.run_id, gate.approval.approval_id, True)
    if field == "arguments":
        arguments = {**action.arguments, "path": "different.py"}
        action = action.model_copy(
            update={
                "arguments": arguments,
                "arguments_hash": action_hash(action.tool_name, arguments),
            }
        )
        decision = decision.model_copy(update={"action_hash": action.arguments_hash})
        changed = binding.model_copy(update={"arguments_hash": action.arguments_hash})
    elif field == "policy_revision":
        changed = binding.model_copy(update={field: "new-policy"})
        decision = decision.model_copy(update={field: "new-policy"})
    else:
        value = (
            new_id("run")
            if field == "run_id"
            else new_id("operation")
            if field == "operation_id"
            else "different_operation"
            if field == "operation"
            else content_hash("different-content")
        )
        changed = binding.model_copy(update={field: value})
    with pytest.raises(ApprovalRejected):
        service.consume(action, decision, changed)
    assert store.approvals(binding.run_id)[0].consumed_at is None


@pytest.mark.parametrize("approved", [False, True])
def test_expiry_is_rechecked_at_decision_and_consumption(system, store, approved):
    service, action, decision, binding, clock = proposal(system, store)
    gate = service.request(action, decision, binding, ttl_seconds=1)
    if approved:
        service.decide(binding.run_id, gate.approval.approval_id, True)
    clock[0] += timedelta(seconds=1)
    with pytest.raises(ApprovalRejected, match="EXPIRED"):
        service.decide(binding.run_id, gate.approval.approval_id, True)
    with pytest.raises(ApprovalRejected, match="EXPIRED"):
        service.consume(action, decision, binding)
    assert service.request(action, decision, binding).status == "EXPIRED"
    assert service.list(binding.run_id)[0].status == "EXPIRED"


@pytest.mark.parametrize("denied", [False, True])
def test_pending_or_denied_approval_does_not_authorize_execution(system, store, denied):
    service, action, decision, binding, _ = proposal(system, store)
    gate = service.request(action, decision, binding)
    if denied:
        service.decide(binding.run_id, gate.approval.approval_id, False)
    with pytest.raises(ApprovalRejected, match="APPROVAL_DENIED" if denied else "WAITING_APPROVAL"):
        service.consume(action, decision, binding)
    assert store.approvals(binding.run_id)[0].consumed_at is None


def test_current_policy_denial_cannot_be_overridden_by_old_approval(system, store):
    service, action, decision, binding, _ = proposal(system, store)
    gate = service.request(action, decision, binding)
    service.decide(binding.run_id, gate.approval.approval_id, True)
    denied = decision.model_copy(update={"effect": "DENY"})
    with pytest.raises(ApprovalRejected, match="POLICY_DENIED"):
        service.consume(action, denied, binding)
    assert store.approvals(binding.run_id)[0].consumed_at is None


def test_user_decision_is_bound_to_run_and_cannot_be_reversed_or_renewed(system, store):
    service, action, decision, binding, _ = proposal(system, store)
    gate = service.request(action, decision, binding)
    with pytest.raises(ApprovalRejected, match="RUN_MISMATCH"):
        service.decide(new_id("run"), gate.approval.approval_id, True)
    service.decide(binding.run_id, gate.approval.approval_id, True)
    service.decide(binding.run_id, gate.approval.approval_id, True)
    with pytest.raises(ApprovalRejected, match="ALREADY_DECIDED"):
        service.decide(binding.run_id, gate.approval.approval_id, False)
    assert sum(event.kind == "approval.decided" for event in store.events(binding.run_id)) == 1
    assert service.request(action, decision, binding).status == "APPROVED"


def test_operation_id_cannot_be_rebound_to_a_different_candidate(system, store):
    service, action, decision, binding, _ = proposal(system, store)
    service.request(action, decision, binding)
    with pytest.raises(ApprovalRejected, match="OPERATION_REUSED"):
        service.request(
            action, decision, binding.model_copy(update={"artifact_hash": content_hash("replaced")})
        )
    assert len(store.approvals(binding.run_id)) == 1


@pytest.mark.parametrize("ttl", [0, 86401, True])
def test_invalid_ttl_cannot_create_an_approval(system, store, ttl):
    service, action, decision, binding, _ = proposal(system, store)
    with pytest.raises(ValueError):
        service.request(action, decision, binding, ttl_seconds=ttl)
    assert store.approvals(binding.run_id) == []


@pytest.mark.parametrize("phase", ["request", "decide", "consume"])
def test_approval_record_and_audit_event_commit_or_roll_back_together(
    system, store, monkeypatch, phase
):
    service, action, decision, binding, _ = proposal(system, store)
    gate = service.request(action, decision, binding) if phase != "request" else None
    if phase == "consume":
        service.decide(binding.run_id, gate.approval.approval_id, True)
    before = store.approvals(binding.run_id), store.events(binding.run_id)

    def fail(*_):
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(RuntimeError):
        if phase == "request":
            service.request(action, decision, binding)
        elif phase == "decide":
            service.decide(binding.run_id, gate.approval.approval_id, True)
        else:
            service.consume(action, decision, binding)
    assert (store.approvals(binding.run_id), store.events(binding.run_id)) == before


def test_two_connections_cannot_consume_the_same_approval(system, store, tmp_path):
    service, action, decision, binding, clock = proposal(system, store)
    gate = service.request(action, decision, binding)
    service.decide(binding.run_id, gate.approval.approval_id, True)
    barrier = Barrier(2)

    def consume():
        connection = SQLiteStore(tmp_path / "control" / "state.sqlite3")
        try:
            contender = ApprovalService(connection, lambda: clock[0])
            barrier.wait(timeout=5)
            try:
                contender.consume(action, decision, binding)
                return "consumed"
            except ApprovalRejected as exc:
                return exc.code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: consume(), range(2)))
    assert sorted(outcomes) == ["APPROVAL_ALREADY_CONSUMED", "consumed"]
    assert sum(event.kind == "approval.consumed" for event in store.events(binding.run_id)) == 1


@pytest.mark.parametrize("deny", [False, True])
def test_cli_decision_is_reviewable_and_never_changes_terminal_source_run(
    system, store, tmp_path, deny
):
    service, action, decision, binding, _ = proposal(system, store)
    store.transition(binding.run_id, RunStatus.RUNNING)
    store.transition(binding.run_id, RunStatus.COMPLETED)
    gate = service.request(action, decision, binding)
    cli = CliRunner()
    prefix = ["--state-dir", str(tmp_path / "control")]
    listed = cli.invoke(app, [*prefix, "approvals", binding.run_id, "--json"])
    assert listed.exit_code == 0, listed.output
    record = json.loads(listed.stdout)["approvals"][0]
    assert record["action"]["arguments"] == action.arguments
    result = cli.invoke(
        app,
        [
            *prefix,
            "approve",
            binding.run_id,
            gate.approval.approval_id,
            *(["--deny"] if deny else []),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["approval"]["decision"] == ("DENIED" if deny else "APPROVED")
    assert output["operation_executed"] is False
    assert store.read_run(binding.run_id).status == RunStatus.COMPLETED
    assert store.attempts(binding.run_id) == []
