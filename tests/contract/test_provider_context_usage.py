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
