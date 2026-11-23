import pytest
from test_context_views import persist, round_messages
from test_model_budget import active, planner, reserve

from coding_harness.config import ContextConfig
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import Budget, Usage

pytestmark = pytest.mark.contract


async def test_evidence_view_shrinks_to_settled_run_balance(store):
    plan = planner()
    run = active(store, plan, Budget(max_total_tokens=3000))
    persist(store, round_messages(run.run_id, "x" * 16000))
    reply, result = round_messages(run.run_id)
    reserve(store, run, plan, reply.model_turn_id)
    store.record_turn(reply, Usage(input_tokens=100, output_tokens=8, source="provider"))
    store.append_message(result)
    context = BoundedHistoryContext(
        store,
        ContextConfig(
            strategy="evidence_summary", estimate_mode="provider_usage", max_input_tokens=8000
        ),
        [],
        "trusted",
    )
    selected = await context.build(run.run_id)
    audit = store.events(run.run_id)[-1].payload
    assert audit["input_limit"] == 3000 - 108 - 8
    assert audit["input_estimate"] <= audit["input_limit"]
    assert selected[-1] == result
    assert any(m.message_id.startswith("evidence_view_") for m in selected)
