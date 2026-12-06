from dataclasses import replace

import pytest
from test_context_views import initialize, persist, round_messages
from test_model_budget import active, planner, reserve

from coding_harness.config import ContextConfig
from coding_harness.context.tokens import message_tokens
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import Budget, Usage
from coding_harness.models.budget import ModelBudgetPlanner

pytestmark = pytest.mark.contract


async def test_large_write_counts_metered_output_once_and_estimates_only_tool_reply(store):
    settings = planner().settings
    capacity = settings.config.model_copy(
        update={"context_window_tokens": 32768, "max_output_tokens": 8192}
    )
    plan = ModelBudgetPlanner(replace(settings, config=capacity), None)
    run = active(store, plan, Budget(max_total_tokens=131072))
    config = ContextConfig(
        strategy="evidence_summary", max_input_tokens=23552, estimate_mode="provider_usage"
    )
    view = BoundedHistoryContext(store, config, [], "trusted")
    assert await view.build(run.run_id) == store.messages(run.run_id)
    reply, result = round_messages(run.run_id)
    call = reply.tool_calls[0].model_copy(
        update={
            "tool_name": "edit_file",
            "arguments": {"path": "sample.txt", "content": "abc中文" * 4000},
        }
    )
    reply = reply.model_copy(update={"tool_calls": [call]})
    reserve(store, run, plan, reply.model_turn_id)
    store.record_turn(reply, Usage(input_tokens=2004, output_tokens=7671, source="provider"))
    store.append_message(result)
    assert await view.build(run.run_id) == store.messages(run.run_id)
    data = store.events(run.run_id)[-1].payload
    assert data["input_estimate"] == 9675 + message_tokens(result)
    assert data["estimate_source"] == "provider_usage_plus_tail"
    changed = BoundedHistoryContext(store, config, [], "different system prompt")
    await changed.build(run.run_id)
    assert store.events(run.run_id)[-1].payload["estimate_source"] == "token_heuristic"


async def test_unmetered_history_over_window_gets_verified_evidence_digest(store):
    run = initialize(store)
    persist(store, round_messages(run.run_id, "x" * 48000))
    for _ in range(6):
        persist(store, round_messages(run.run_id))
    view = BoundedHistoryContext(
        store,
        ContextConfig(
            strategy="evidence_summary",
            estimate_mode="provider_usage",
            max_input_tokens=6000,
            keep_recent_rounds=1,
        ),
        [],
        "trusted",
    )
    selected = await view.build(run.run_id)
    assert selected[1].message_id.startswith("evidence_view_")
    assert sum(bool(m.tool_calls) for m in selected) == 6
    assert store.events(run.run_id)[-1].payload["input_estimate"] <= view.limit


async def test_evidence_compaction_pins_prefix_across_turns_to_preserve_kv_cache(store):
    plan = planner()
    run = active(store, plan, Budget(max_total_tokens=500000))
    # Build ~20 rounds of ~600 tokens each (~12,000 tokens total) against a 10,000-token limit.
    for i in range(20):
        persist(store, round_messages(run.run_id, f"round-{i} " + ("a" * 2200)))
    view = BoundedHistoryContext(
        store,
        ContextConfig(
            strategy="evidence_summary",
            estimate_mode="provider_usage",
            max_input_tokens=10000,
            keep_recent_rounds=2,
        ),
        [],
        "trusted",
    )
    first = await view.build(run.run_id)
    assert first[1].message_id.startswith("evidence_view_")
    first_events = [e for e in store.events(run.run_id) if e.kind == "context.compacted"]
    assert len(first_events) == 1
    # Hysteresis target leaves meaningful headroom below 10,000 so subsequent turns append cleanly.
    assert view.last_input_tokens is not None and view.last_input_tokens < 7500

    # Settle a provider turn on the compacted prefix, then append another tool round.
    reply, result = round_messages(run.run_id, "new-observation " + ("b" * 1600))
    reserve(store, run, plan, reply.model_turn_id)
    store.record_turn(
        reply, Usage(input_tokens=view.last_input_tokens, output_tokens=100, source="provider")
    )
    store.append_message(result)

    second = await view.build(run.run_id)
    # Exact prefix match preserves the provider KV cache and avoids re-compacting on every turn.
    assert second[: len(first)] == first
    assert second[len(first) :] == [reply, result]
    assert len([e for e in store.events(run.run_id) if e.kind == "context.compacted"]) == 1
    assert store.events(run.run_id)[-1].payload["estimate_source"] == "provider_usage_plus_tail"

    # Once the appended tail pushes the pinned view itself above the limit, re-compaction triggers.
    for i in range(10):
        persist(store, round_messages(run.run_id, f"overflow-{i} " + ("c" * 2400)))
    third = await view.build(run.run_id)
    assert len([e for e in store.events(run.run_id) if e.kind == "context.compacted"]) == 2
    assert third[1].message_id != first[1].message_id
    assert view.last_input_tokens is not None and view.last_input_tokens <= view.limit
