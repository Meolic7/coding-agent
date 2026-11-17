"""Context views preserve history and complete tool groups, without model API or task execution."""

import asyncio

import pytest

from coding_harness.bootstrap import build_demo
from coding_harness.config import Config, ContextConfig
from coding_harness.context.groups import message_groups
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.types import (
    Budget,
    Message,
    RunStatus,
    ToolCall,
    ToolDefinition,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application

pytestmark = pytest.mark.contract


def initialize(store):
    return Application.initialize_run(
        store,
        "Preserve this user constraint",
        Budget(),
        content_hash("context-test"),
        content_hash("context-project"),
        "simulated",
    )


def round_messages(run_id, content="small tool response", count=1):
    turn = new_id("turn")
    calls = [
        ToolCall(
            tool_call_id=new_id("call"),
            model_turn_id=turn,
            tool_name="read_file",
            arguments={"path": f"file_{index}.py"},
        )
        for index in range(count)
    ]
    return [
        Message(run_id=run_id, role="assistant", model_turn_id=turn, tool_calls=calls),
        *[
            Message(
                run_id=run_id,
                role="tool",
                tool_result=ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="succeeded",
                    data={"content": content},
                ),
            )
            for call in calls
        ],
    ]


def persist(store, messages):
    for message in messages:
        store.append_message(message)


def policy(strategy="recent_only", **changes):
    return ContextConfig(
        strategy=strategy, max_input_tokens=100000, **{"keep_recent_rounds": 1, **changes}
    )


async def test_recent_view_keeps_user_constraints_and_latest_whole_batch_without_rewriting(store):
    run = initialize(store)
    old = round_messages(run.run_id, count=2)
    constraint = Message(run_id=run.run_id, role="user", content="Keep the public API stable")
    middle = round_messages(run.run_id)
    latest = round_messages(run.run_id, count=3)
    persist(store, [*old, constraint, *middle, *latest])
    original = store.messages(run.run_id)
    context = BoundedHistoryContext(store, policy(), [], "Trusted permissions cannot change")
    selected = await context.build(run.run_id)
    assert selected == [original[0], constraint, *latest]
    assert store.messages(run.run_id) == original
    assert message_groups(selected, run.run_id)[-1] == latest
    event = store.events(run.run_id)[-1]
    assert event.kind == "context.view_built"
    assert event.payload["dropped_messages"] == len(old) + len(middle)
    assert event.payload["retained_message_ids"] == [message.message_id for message in selected]
    assert event.payload["estimate_source"] == "utf8_json_bytes_estimated"


async def test_none_preserves_all_messages_and_recent_mode_reduces_the_same_history(store):
    run = initialize(store)
    for _ in range(4):
        persist(store, round_messages(run.run_id))
    original = store.messages(run.run_id)
    full = BoundedHistoryContext(store, policy("none"), [], "trusted")
    recent = BoundedHistoryContext(store, policy(), [], "trusted")
    assert await full.build(run.run_id) == original
    assert recent.estimate(await recent.build(run.run_id)) < full.estimate(original)
    assert store.messages(run.run_id) == original


async def test_latest_round_too_large_stops_instead_of_dropping_critical_evidence(store):
    run = initialize(store)
    persist(store, round_messages(run.run_id, content="SYNTHETIC_PRIVATE" * 100))
    original = store.messages(run.run_id)
    context = BoundedHistoryContext(
        store,
        ContextConfig(strategy="recent_only", max_input_tokens=128),
        [],
        "trusted",
    )
    with pytest.raises(HarnessError, match="CONTEXT_BUDGET_EXCEEDED"):
        await context.build(run.run_id)
    assert store.messages(run.run_id) == original
    assert "SYNTHETIC_PRIVATE" not in str(store.events(run.run_id)[-1].payload)


async def test_budget_selection_preserves_the_latest_round_as_a_whole(store):
    run = initialize(store)
    rounds = [round_messages(run.run_id) for _ in range(3)]
    for group in rounds:
        persist(store, group)
    original = store.messages(run.run_id)
    context = BoundedHistoryContext(store, policy(keep_recent_rounds=3), [], "trusted")
    minimum = [original[0], *rounds[-1]]
    context.limit = context.estimate(minimum) + 10
    selected = await context.build(run.run_id)
    assert selected == minimum
    assert len(message_groups(selected, run.run_id)) == 2


async def test_unresolved_old_result_is_not_hidden_by_truncation(store):
    run = initialize(store)
    missing = round_messages(run.run_id)
    persist(store, [missing[0], *round_messages(run.run_id)])
    with pytest.raises(ExecutionUncertain):
        await BoundedHistoryContext(store, policy(), [], "trusted").build(run.run_id)


@pytest.mark.parametrize(
    "kind",
    [
        "orphan",
        "duplicate_call",
        "wrong_result",
        "other_run",
        "duplicate_message",
        "user_call",
        "assistant_result",
        "reordered_results",
    ],
)
def test_invalid_group_pairing_is_rejected_before_any_view_is_selected(kind):
    run_id = new_id("run")
    initial = Message(run_id=run_id, role="user", content="task")
    batch = round_messages(run_id, count=2)
    messages = [initial, *batch]
    if kind == "orphan":
        messages = [initial, batch[1]]
    elif kind == "duplicate_call":
        batch[0].tool_calls[1] = batch[0].tool_calls[0]
    elif kind == "wrong_result":
        messages[2] = batch[1].model_copy(
            update={
                "tool_result": batch[1].tool_result.model_copy(update={"tool_call_id": "wrong"})
            }
        )
    elif kind == "other_run":
        messages[2] = batch[1].model_copy(update={"run_id": "other"})
    elif kind == "duplicate_message":
        messages = [initial, initial]
    elif kind == "user_call":
        messages[1] = batch[0].model_copy(update={"role": "user"})
    elif kind == "assistant_result":
        messages[2] = batch[1].model_copy(update={"role": "assistant"})
    else:
        messages = [initial, batch[0], batch[2], batch[1]]
    with pytest.raises(ExecutionUncertain):
        message_groups(messages, run_id)


def test_live_capacity_reserves_output_and_next_tool_result_capacity(store):
    context = BoundedHistoryContext(
        store,
        policy(),
        [],
        "trusted",
        context_window_tokens=10000,
        max_output_tokens=1000,
    )
    assert context.limit == 10000 - 1000 - 1024
    with pytest.raises(HarnessError, match="CONTEXT_RESERVE_EXCEEDS_WINDOW"):
        BoundedHistoryContext(
            store,
            policy(),
            [],
            "trusted",
            context_window_tokens=1000,
            max_output_tokens=100,
        )


async def test_bootstrap_uses_recent_views_but_persists_complete_simulated_history(store, tmp_path):
    config = Config(context=policy())
    application, _ = build_demo(tmp_path, config, "success", lambda _: None, store)
    run = application.create_demo("fix simulated project", config.run, content_hash("demo"))
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert len(summary.messages) == 8
    assert len(application.loop.model.requests[-1].messages) == 3
    assert application.loop.model.requests[-1].messages[-2].tool_calls[0].tool_name == "run_command"
    assert [
        event.payload["dropped_messages"]
        for event in store.events(run.run_id)
        if event.kind == "context.view_built"
    ] == [0, 0, 2, 4]


async def test_context_budget_stop_does_not_count_or_dispatch_a_model_request(store, tmp_path):
    config = Config(context=ContextConfig(strategy="none", max_input_tokens=128))
    application, _ = build_demo(tmp_path, config, "success", lambda _: None, store)
    run = application.create_demo("protected task", config.run, content_hash("demo"))
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED
    assert summary.run.error.code == "CONTEXT_BUDGET_EXCEEDED"
    assert not application.loop.model.requests and summary.run.model_turns == 0
    assert not summary.usage and not summary.attempts


async def test_broken_full_history_requires_recovery_without_model_dispatch(system, store):
    application, _, model, run = system([])
    persist(store, round_messages(run.run_id)[:1])
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.RECOVERY_REQUIRED
    assert not model.requests and not summary.usage


@pytest.mark.parametrize("kind", ["empty", "assistant_first"])
def test_taskless_history_cannot_be_sent_to_a_model(kind):
    run_id = new_id("run")
    messages = (
        []
        if kind == "empty"
        else [Message(run_id=run_id, role="assistant", content="prior working notes")]
    )
    with pytest.raises(ExecutionUncertain, match="CONTEXT_TASK_MISSING"):
        message_groups(messages, run_id)


def test_live_window_reserves_output_and_next_tool_result_capacity(store):
    context = BoundedHistoryContext(
        store,
        policy(),
        [],
        "trusted",
        context_window_tokens=10000,
        max_output_tokens=1000,
    )
    assert context.limit == 10000 - 1000 - 1024
    with pytest.raises(HarnessError, match="CONTEXT_RESERVE_EXCEEDS_WINDOW"):
        BoundedHistoryContext(
            store,
            policy(),
            [],
            "trusted",
            context_window_tokens=128,
            max_output_tokens=8,
        )


async def test_cancel_during_context_wait_stops_before_model_dispatch(system, store):
    started, ended = asyncio.Event(), asyncio.Event()

    class WaitingContext:
        async def build(self, run_id):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()
            return []

    application, _, model, run = system([])
    application.loop.context = WaitingContext()
    task = asyncio.create_task(application.execute(run.run_id))
    await asyncio.wait_for(started.wait(), 2)
    store.request_cancel(run.run_id)
    summary = await asyncio.wait_for(task, 2)
    assert ended.is_set() and summary.run.status == RunStatus.CANCELLED
    assert not model.requests and not summary.usage and summary.run.model_turns == 0


@pytest.mark.parametrize("envelope", ["system", "tools"])
async def test_protected_system_and_tool_schema_costs_are_included_in_context_budget(
    store, envelope
):
    run = initialize(store)
    tools = (
        [
            ToolDefinition(
                name="synthetic_tool",
                description="protected schema",
                parameters={
                    "type": "object",
                    "description": "x" * 10000,
                },
            )
        ]
        if envelope == "tools"
        else []
    )
    prompt = "trusted constraint " * 1000 if envelope == "system" else "trusted"
    context = BoundedHistoryContext(
        store,
        ContextConfig(strategy="recent_only", max_input_tokens=4096),
        tools,
        prompt,
    )
    with pytest.raises(HarnessError, match="CONTEXT_BUDGET_EXCEEDED"):
        await context.build(run.run_id)
