"""ASK lifecycle over memory-only adapters; no project, Docker or model service execution."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest

from coding_harness.context.history import HistoryContext
from coding_harness.contracts.errors import ApprovalRejected, ExecutionUncertain, HarnessError
from coding_harness.contracts.history import message_groups
from coding_harness.contracts.types import (
    ApprovalBinding,
    Budget,
    Decision,
    ErrorInfo,
    ExecutionIdentity,
    ModelBudgetProfile,
    ModelReservation,
    RunStatus,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
    utc_now,
)
from coding_harness.core.application import Application
from coding_harness.core.cancellation import CancellationCoordinator
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway

pytestmark = pytest.mark.contract
ORIGINAL, FIXED = "before\n", "after\n"


class AskWrites:
    effect = "ASK"

    def evaluate(self, action, context):
        return Decision(
            effect=self.effect if action.tool_name in {"edit_file", "run_command"} else "ALLOW",
            reason_code="SYNTHETIC_REVIEW",
            policy_revision=context.revision,
            action_hash=action.arguments_hash,
        )


class MemoryBinding:
    def __init__(self, runner):
        self.runner, self.scope = runner, "memory-test-scope-v1"
        self.callback = None

    async def bind(self, run_id, operation_id, action):
        if self.callback:
            self.callback(run_id)
        return ApprovalBinding(
            run_id=run_id,
            operation_id=operation_id,
            operation=f"tool.{action.tool_name}",
            arguments_hash=action.arguments_hash,
            baseline_hash=content_hash(json.dumps(self.runner.files, sort_keys=True)),
            artifact_hash=content_hash(self.scope),
            policy_revision="m0-workspace-v1",
        )


def application(store, directory, runner, model, policy, binder, service=None):
    gateway = Gateway(runner, policy, store, approval_binder=binder, approval_service=service)
    return Application(
        model,
        HistoryContext(store),
        gateway,
        store,
        lambda run_id: run_lock(directory / "locks", run_id),
        lambda _: None,
    )


def setup(
    store,
    tmp_path,
    *,
    budget=None,
    prefix="file.txt",
    expected_hash=None,
    two_writes=False,
    clock=None,
):
    calls = [
        ("read_file", {"path": prefix}),
        (
            "edit_file",
            {
                "path": "file.txt",
                "operation": "update",
                "expected_hash": expected_hash or content_hash(ORIGINAL),
                "content": FIXED,
            },
        ),
    ]
    if two_writes:
        calls.append(
            (
                "edit_file",
                {
                    "path": "file.txt",
                    "operation": "update",
                    "expected_hash": content_hash(FIXED),
                    "content": "last\n",
                },
            )
        )
    else:
        calls.append(("read_file", {"path": "file.txt"}))
    turns = [
        [
            *(
                ToolCallDelta(index=index, tool_name=name, arguments_json=json.dumps(args))
                for index, (name, args) in enumerate(calls)
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="SYNTHETIC completion"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    model = ScriptedModel(turns)
    runner = InMemoryRunner({"file.txt": ORIGINAL}, {})
    policy, binder = AskWrites(), MemoryBinding(runner)
    service = ApprovalService(store, clock or utc_now)
    app = application(store, tmp_path, runner, model, policy, binder, service)
    run = app.create_demo("SYNTHETIC ASK lifecycle", budget or Budget(), content_hash("script"))
    return app, run, runner, model, policy, binder, service


def approve(service, run_id):
    pending = [gate for gate in service.list(run_id) if gate.status == "WAITING_APPROVAL"]
    assert len(pending) == 1
    return service.decide(run_id, pending[0].approval.approval_id, True)


async def test_pause_and_continue_drains_original_batch_without_replay_or_extra_model_request(
    store, tmp_path
):
    app, run, runner, model, _, _, service = setup(store, tmp_path)
    first = await app.execute(run.run_id)
    assert first.run.status == RunStatus.WAITING_APPROVAL
    assert len(model.requests) == len(runner.executions) == 1
    assert runner.files["file.txt"] == ORIGINAL
    assert len(first.messages) == 3 and first.attempts[1].execution_identity is None
    assert first.attempts[1].status == "PREPARED" and first.run.tool_calls == 2
    with pytest.raises(ValueError, match="transition"):
        await app.execute(run.run_id)
    with pytest.raises(ApprovalRejected, match="WAITING_APPROVAL"):
        await app.continue_approval(run.run_id)
    approve(service, run.run_id)
    assert len(runner.executions) == 1  # Recording a decision never executes a tool.
    result = await app.continue_approval(run.run_id)
    assert result.run.status == RunStatus.COMPLETED and result.run.approval_checkpoint is None
    assert runner.files["file.txt"] == FIXED
    assert [request.action.tool_name for request in runner.executions] == [
        "read_file",
        "edit_file",
        "read_file",
    ]
    assert len(model.requests) == 2 and result.run.tool_calls == 3
    assert service.list(run.run_id)[0].status == "CONSUMED"
    assert result.attempts[1].approval_id is not None
    assert len(message_groups(model.requests[-1].messages, run.run_id)) == 2
    with pytest.raises(ApprovalRejected, match="RUN_NOT_WAITING"):
        await app.continue_approval(run.run_id)
    assert len(runner.executions) == 3


async def test_new_controller_uses_persisted_prefix_and_only_remaining_script_turns(tmp_path):
    path = tmp_path / "control/state.sqlite3"
    store = SQLiteStore(path)
    app, run, runner, model, policy, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    state = dict(runner.files)
    remaining = model.turns[store.read_run(run.run_id).model_turns :]
    store.close()
    reopened = SQLiteStore(path)
    try:
        next_runner, next_model = InMemoryRunner(state, {}), ScriptedModel(remaining)
        continued = application(
            reopened, tmp_path, next_runner, next_model, policy, MemoryBinding(next_runner)
        )
        result = await continued.continue_approval(run.run_id)
        assert result.run.status == RunStatus.COMPLETED
        assert [request.action.tool_name for request in next_runner.executions] == [
            "edit_file",
            "read_file",
        ]
        assert len(next_model.requests) == 1
        assert len(reopened.attempts(run.run_id)) == 3
    finally:
        reopened.close()


@pytest.mark.parametrize("change", ["files", "scope", "policy", "history", "action"])
async def test_changed_scope_or_source_cannot_consume_old_approval(store, tmp_path, change):
    app, run, runner, model, policy, binder, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    if change == "files":
        runner.files["other.txt"] = "changed"
    elif change == "scope":
        binder.scope = "different-image-or-sandbox"
    elif change == "policy":
        value = store.read_run(run.run_id).model_dump(mode="json")
        value["policy_revision"] = "changed-policy"
        store.db.execute("UPDATE runs SET data=? WHERE run_id=?", (json.dumps(value), run.run_id))
    elif change == "history":
        message = store.messages(run.run_id)[1].model_dump(mode="json")
        message["tool_calls"][1]["arguments"]["content"] = "substitution"
        store.db.execute(
            "UPDATE messages SET data=? WHERE message_id=?",
            (json.dumps(message), message["message_id"]),
        )
    else:
        attempt = store.attempts(run.run_id)[1].model_dump(mode="json")
        attempt["action"]["arguments"]["content"] = "substitution"
        store.db.execute(
            "UPDATE tool_attempts SET data=? WHERE attempt_id=?",
            (json.dumps(attempt), attempt["attempt_id"]),
        )
    try:
        result = await app.continue_approval(run.run_id)
        assert result.run.status == RunStatus.WAITING_APPROVAL
    except ApprovalRejected:
        assert store.read_run(run.run_id).status == RunStatus.WAITING_APPROVAL
    assert store.approvals(run.run_id)[0].consumed_at is None
    assert len(runner.executions) == len(model.requests) == 1


@pytest.mark.parametrize("denial", ["user", "current_policy"])
async def test_denial_resolves_call_without_execution_or_consumption(store, tmp_path, denial):
    app, run, runner, _, policy, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    if denial == "user":
        service.decide(run.run_id, service.list(run.run_id)[0].approval.approval_id, False)
    else:
        approve(service, run.run_id)
        policy.effect = "DENY"
    result = await app.continue_approval(run.run_id)
    assert result.attempts[1].result.status == "denied"
    assert result.attempts[1].execution_identity is None
    assert runner.files["file.txt"] == ORIGINAL
    assert len(runner.executions) == 2 and store.approvals(run.run_id)[0].consumed_at is None


async def test_two_asks_checkpoint_distinct_actions_and_new_file_state(store, tmp_path):
    app, run, runner, model, _, _, service = setup(store, tmp_path, two_writes=True)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    second = await app.continue_approval(run.run_id)
    assert second.run.status == RunStatus.WAITING_APPROVAL and len(model.requests) == 1
    assert runner.files["file.txt"] == FIXED
    approvals = store.approvals(run.run_id)
    assert len(approvals) == 2 and approvals[0].baseline_hash != approvals[1].baseline_hash
    approve(service, run.run_id)
    final = await app.continue_approval(run.run_id)
    assert final.run.status == RunStatus.COMPLETED and runner.files["file.txt"] == "last\n"
    assert all(approval.consumed_at is not None for approval in store.approvals(run.run_id))


@pytest.mark.parametrize(
    "budget,expected,executions",
    [
        (Budget(max_model_turns=1), "MODEL_TURN_BUDGET", 3),
        (Budget(max_tool_calls=2), "TOOL_CALL_BUDGET", 2),
    ],
)
async def test_resume_keeps_reserved_attempt_and_existing_turn_tool_budgets(
    store, tmp_path, budget, expected, executions
):
    app, run, runner, model, _, _, service = setup(store, tmp_path, budget=budget)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    result = await app.continue_approval(run.run_id)
    assert result.run.status == RunStatus.BUDGET_EXCEEDED and result.run.error.code == expected
    assert len(runner.executions) == executions and len(model.requests) == 1
    message_groups(result.messages, run.run_id)


async def test_active_budget_is_not_reset_and_unscheduled_approval_does_not_get_consumed(
    store, tmp_path
):
    app, run, runner, model, _, _, service = setup(
        store, tmp_path, budget=Budget(max_active_seconds=1)
    )
    await app.execute(run.run_id)
    approve(service, run.run_id)
    value = store.read_run(run.run_id).model_dump(mode="json")
    value["active_seconds_elapsed"] = 1.0
    store.db.execute("UPDATE runs SET data=? WHERE run_id=?", (json.dumps(value), run.run_id))
    result = await app.continue_approval(run.run_id)
    assert (
        result.run.status == RunStatus.BUDGET_EXCEEDED
        and result.run.error.code == "ACTIVE_TIME_BUDGET"
    )
    assert len(runner.executions) == len(model.requests) == 1
    assert store.approvals(run.run_id)[0].consumed_at is None
    message_groups(result.messages, run.run_id)


async def test_repeated_failure_count_survives_waiting(store, tmp_path):
    app, run, runner, model, _, _, service = setup(
        store,
        tmp_path,
        prefix="missing.txt",
        expected_hash=content_hash("wrong"),
        budget=Budget(max_repeated_failures=2),
    )
    first = await app.execute(run.run_id)
    assert first.run.repeated_tool_failures == 1
    approve(service, run.run_id)
    result = await app.continue_approval(run.run_id)
    assert (
        result.run.status == RunStatus.FAILED and result.run.error.code == "REPEATED_TOOL_FAILURES"
    )
    assert result.run.repeated_tool_failures == 2 and len(model.requests) == 1


@pytest.mark.parametrize("approved", [False, True])
async def test_cancel_waiting_batch_preserves_complete_call_result_order(store, tmp_path, approved):
    app, run, runner, model, _, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    if approved:
        approve(service, run.run_id)
    coordinator = CancellationCoordinator(
        store, None, lambda run_id: run_lock(tmp_path / "locks", run_id)
    )
    result = await coordinator.cancel(run.run_id)
    assert result.status == RunStatus.CANCELLED and result.approval_checkpoint is None
    assert len(runner.executions) == len(model.requests) == 1
    assert store.approvals(run.run_id)[0].consumed_at is None
    message_groups(store.messages(run.run_id), run.run_id)


async def test_cancel_during_recheck_never_consumes_or_dispatches_the_pending_action(
    store, tmp_path
):
    app, run, runner, model, _, binder, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    binder.callback = store.request_cancel
    result = await app.continue_approval(run.run_id)
    assert result.run.status == RunStatus.CANCELLED
    assert store.approvals(run.run_id)[0].consumed_at is None
    assert len(runner.executions) == len(model.requests) == 1
    message_groups(result.messages, run.run_id)


@pytest.mark.parametrize("point", ["run.waiting_approval", "tool.approval_authorized"])
async def test_approval_state_and_events_roll_back_before_dispatch(
    store, tmp_path, monkeypatch, point
):
    app, run, runner, _, _, _, service = setup(store, tmp_path)
    original = store._event

    def fail(run_id, kind, payload=None):
        if kind == point:
            raise sqlite3.OperationalError("injected audit failure")
        return original(run_id, kind, payload)

    if point == "tool.approval_authorized":
        await app.execute(run.run_id)
        approve(service, run.run_id)
    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(sqlite3.OperationalError):
        if point == "run.waiting_approval":
            await app.execute(run.run_id)
        else:
            await app.continue_approval(run.run_id)
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    assert len(runner.executions) == 1
    assert all(approval.consumed_at is None for approval in store.approvals(run.run_id))
    assert store.attempts(run.run_id)[1].decision.effect == "ASK"


async def test_consumed_intent_with_uncertain_prepare_requires_recovery_not_replay(
    store, tmp_path, monkeypatch
):
    app, run, runner, model, _, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)

    async def interrupted(request):
        raise ExecutionUncertain("synthetic interruption after grant consumption")

    monkeypatch.setattr(runner, "prepare_execution", interrupted)
    result = await app.continue_approval(run.run_id)
    assert result.run.status == RunStatus.RECOVERY_REQUIRED
    assert store.approvals(run.run_id)[0].consumed_at is not None
    with pytest.raises(ApprovalRejected, match="RUN_NOT_WAITING"):
        await app.continue_approval(run.run_id)
    assert len(runner.executions) == len(model.requests) == 1


async def test_expired_approval_cannot_extend_itself_on_continue(store, tmp_path):
    old = utc_now() - timedelta(hours=2)
    app, run, runner, model, _, _, service = setup(store, tmp_path, clock=lambda: old)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    with pytest.raises(ApprovalRejected, match="APPROVAL_EXPIRED"):
        await app.continue_approval(run.run_id)
    assert len(runner.executions) == len(model.requests) == 1
    assert store.approvals(run.run_id)[0].consumed_at is None


@pytest.mark.parametrize("invalid", ["missing", "operation", "mutation"])
async def test_unbound_or_mutated_approval_context_cannot_dispatch(store, tmp_path, invalid):
    app, run, runner, _, _, binder, _ = setup(store, tmp_path)
    if invalid == "missing":
        app.loop.tools.approval_binder = None
    else:
        original = binder.bind

        async def changed(run_id, operation_id, action):
            if invalid == "mutation":
                action.arguments["content"] = "unapproved replacement"
            binding = await original(run_id, operation_id, action)
            return (
                binding.model_copy(update={"operation_id": "wrong"})
                if invalid == "operation"
                else binding
            )

        binder.bind = changed
    result = await app.execute(run.run_id)
    assert (
        result.attempts[1].result.status == "denied"
        and result.attempts[1].execution_identity is None
    )
    assert len(runner.executions) == 2 and runner.files["file.txt"] == ORIGINAL
    assert store.approvals(run.run_id) == []


async def test_result_commit_failure_cannot_replay_a_consumed_and_executed_action(
    store, tmp_path, monkeypatch
):
    app, run, runner, model, _, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    pending = store.attempts(run.run_id)[1]
    original = store.finish_attempt

    def fail(attempt_id, result):
        if attempt_id == pending.attempt_id:
            raise sqlite3.OperationalError("synthetic result commit failure")
        return original(attempt_id, result)

    monkeypatch.setattr(store, "finish_attempt", fail)
    with pytest.raises(sqlite3.OperationalError):
        await app.continue_approval(run.run_id)
    assert runner.files["file.txt"] == FIXED
    assert store.attempts(run.run_id)[1].status == "STARTED"
    assert store.approvals(run.run_id)[0].consumed_at is not None
    with pytest.raises(ApprovalRejected, match="RUN_NOT_WAITING"):
        await app.continue_approval(run.run_id)
    assert len(runner.executions) == 2 and len(model.requests) == 1


async def test_concurrent_authorization_consumes_grant_and_intent_only_once(store, tmp_path):
    app, run, _, _, policy, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    store.begin_approval_continuation(run.run_id, utc_now())
    attempt = store.attempts(run.run_id)[1]
    grant = store.approvals(run.run_id)[0]
    barrier = Barrier(2)

    def authorize():
        connection = SQLiteStore(tmp_path / "control/state.sqlite3")
        try:
            barrier.wait(timeout=5)
            connection.authorize_tool_approval(
                run.run_id, attempt.attempt_id, grant.binding, attempt.decision, utc_now()
            )
            return True
        except ApprovalRejected:
            return False
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: authorize(), range(2)))
    assert sorted(outcomes) == [False, True]
    assert sum(event.kind == "approval.consumed" for event in store.events(run.run_id)) == 1
    assert store.attempts(run.run_id)[1].approval_id == grant.approval_id


async def test_model_token_reservation_budget_survives_tool_approval_pause(store, tmp_path):
    profile = ModelBudgetProfile(
        model="synthetic",
        endpoint_hash=content_hash("endpoint"),
        configuration_hash=content_hash("cfg"),
        context_window_tokens=128,
        max_output_tokens=8,
        output_token_field="max_tokens",
    )

    class FixedPlanner:
        def prepare(self, request):
            return ModelReservation(
                profile=profile, prompt_hash=content_hash(request.model_dump_json())
            )

    app, run, runner, model, _, _, service = setup(
        store, tmp_path, budget=Budget(max_total_tokens=140)
    )
    value = run.model_copy(update={"model_config_hash": profile.identity_hash})
    store.db.execute("UPDATE runs SET data=? WHERE run_id=?", (value.model_dump_json(), run.run_id))
    app.loop.model_budget = FixedPlanner()
    await app.execute(run.run_id)
    approve(service, run.run_id)
    result = await app.continue_approval(run.run_id)
    assert (
        result.run.status == RunStatus.BUDGET_EXCEEDED
        and result.run.error.code == "MODEL_TOKEN_BUDGET"
    )
    assert len(model.requests) == len(store.model_requests(run.run_id)) == 1
    assert len(runner.executions) == 3


async def test_authorized_intent_cannot_start_after_controller_stops(store, tmp_path):
    app, run, runner, _, _, _, service = setup(store, tmp_path)
    await app.execute(run.run_id)
    approve(service, run.run_id)
    store.begin_approval_continuation(run.run_id, utc_now())
    attempt, grant = store.attempts(run.run_id)[1], store.approvals(run.run_id)[0]
    store.authorize_tool_approval(
        run.run_id, attempt.attempt_id, grant.binding, attempt.decision, utc_now()
    )
    store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
    with pytest.raises(ValueError, match="Inactive tool controller"):
        store.start_attempt(
            attempt.attempt_id,
            ExecutionIdentity(
                backend="memory",
                execution_id="synthetic",
                run_id=run.run_id,
                attempt_id=attempt.attempt_id,
            ),
        )
    assert store.attempts(run.run_id)[1].status == "PREPARED"
    assert len(runner.executions) == 1


@pytest.mark.parametrize("during_resume", [False, True])
async def test_known_scope_failure_preserves_not_executed_results_and_stops_model_dispatch(
    store, tmp_path, during_resume
):
    app, run, runner, model, _, binder, service = setup(store, tmp_path)
    if during_resume:
        await app.execute(run.run_id)
        approve(service, run.run_id)

    async def failed(*args):
        raise HarnessError(
            ErrorInfo(
                code="WORKSPACE_FINGERPRINT_FAILED",
                layer="environment",
                message="synthetic incomplete scope capture",
            )
        )

    binder.bind = failed
    result = await (app.continue_approval(run.run_id) if during_resume else app.execute(run.run_id))
    assert result.run.status == RunStatus.FAILED
    assert result.attempts[1].result.status == "not_executed"
    assert result.attempts[1].execution_identity is None
    assert len(model.requests) == len(runner.executions) == 1
    assert all(grant.consumed_at is None for grant in store.approvals(run.run_id))
    message_groups(result.messages, run.run_id)
