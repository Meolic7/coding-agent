import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from coding_harness.bootstrap import _tool
from coding_harness.config import OpenAIModelConfig
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.errors import CancellationRequested, HarnessError
from coding_harness.contracts.types import (
    Budget,
    Message,
    ModelPrice,
    ModelRequest,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import resolve_model
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway

pytestmark = pytest.mark.contract


def price(**changes):
    # Synthetic rates, not an assertion about any commercial provider.
    return ModelPrice.model_validate(
        {
            "model": "budget-fixture",
            "input_per_million": "2",
            "cached_input_per_million": "1",
            "output_per_million": "4",
            "source": "synthetic-test-only",
            "valid_from": "2020-01-01",
            "valid_until": "2099-12-31",
            **changes,
        }
    )


def planner(pricing=None):
    settings = resolve_model(
        OpenAIModelConfig(
            provider="openai_compatible",
            context_window_tokens=128,
            max_output_tokens=8,
            output_token_field="max_tokens",
            supports_tools=True,
        ),
        {
            "HARNESS_MODEL_BASE_URL": "https://fixture.invalid/v1",
            "HARNESS_MODEL_ID": "budget-fixture",
            "HARNESS_MODEL_API_KEY": "synthetic-secret",
        },
    )
    return ModelBudgetPlanner(settings, pricing)


def active(store, plan, budget=None):
    run = Application.initialize_run(
        store,
        "test",
        budget or Budget(max_total_tokens=150),
        plan.profile.identity_hash,
        content_hash("test"),
        "simulated",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    return run


def reserve(store, run, plan, turn="turn_1"):
    request = ModelRequest(
        run_id=run.run_id,
        model_turn_id=turn,
        messages=store.messages(run.run_id),
        tools=[],
    )
    store.start_model(run.run_id, turn, plan.prepare(request))


def complete(store, run, turn="turn_1", usage=None):
    store.record_turn(
        Message(run_id=run.run_id, model_turn_id=turn, role="assistant", content="done"),
        usage
        if usage is not None
        else Usage(input_tokens=10, output_tokens=2, cached_input_tokens=3, source="provider"),
    )


def test_known_receipt_releases_reservation_then_next_request_is_denied_atomically(store):
    plan = planner()
    run = active(store, plan)
    reserve(store, run, plan)
    complete(store, run)
    reserve(store, run, plan, "turn_2")  # 12 used + 136 reserved <= 150.
    complete(store, run, "turn_2")
    before = store.events(run.run_id)
    with pytest.raises(HarnessError, match="MODEL_TOKEN_BUDGET"):
        reserve(store, run, plan, "turn_3")  # 24 + 136 > 150.
    assert store.events(run.run_id) == before
    assert [r.accounted_tokens for r in store.model_requests(run.run_id)] == [12, 12]
    assert store.read_run(run.run_id).model_turns == 2


def test_per_turn_reservation_caps_wire_output_and_refunds_metered_truncation(store):
    settings = planner().settings
    model = settings.config.model_copy(
        update={
            "context_window_tokens": 1000000,
            "max_input_tokens": 500000,
            "max_output_tokens": 192000,
        }
    )
    plan = ModelBudgetPlanner(replace(settings, config=model), None)
    budget = Budget(max_total_tokens=200000)
    plan.validate_budget(budget)
    run = active(store, plan, budget)
    request = ModelRequest(
        run_id=run.run_id, model_turn_id="turn_1", messages=store.messages(run.run_id), tools=[]
    )
    first, reserved = plan.plan_turn(request, store, 1000)
    assert first.output_limit == 192000
    assert reserved.tokens == 193000
    store.start_model(run.run_id, first.model_turn_id, reserved)
    store.record_model_failure(
        run.run_id,
        first.model_turn_id,
        "MODEL_STOP_LENGTH",
        Usage(source="provider", input_tokens=1010, output_tokens=100000),
    )
    assert store.model_requests(run.run_id)[0].accounted_tokens == 101010
    next_request = request.model_copy(update={"model_turn_id": "turn_2"})
    retry, reserved = plan.plan_turn(next_request, store, 10000)
    assert retry.output_limit == 88990
    assert plan.prepare(retry).prompt_hash == reserved.prompt_hash
    store.start_model(run.run_id, retry.model_turn_id, reserved)
    store.record_model_failure(run.run_id, retry.model_turn_id, "MODEL_STOP_LENGTH")
    assert store.model_requests(run.run_id)[1].accounted_tokens == 98990
    with pytest.raises(HarnessError, match="MODEL_TOKEN_BUDGET"):
        plan.plan_turn(next_request, store, 10000)


@pytest.mark.parametrize("failed", [False, True])
def test_unknown_usage_is_not_free_and_survives_reopening(tmp_path, failed):
    path = tmp_path / "ledger.sqlite3"
    plan = planner(price())
    store = SQLiteStore(path)
    run = active(store, plan, Budget(max_total_tokens=1000, max_cost_usd="0.00032"))
    reserve(store, run, plan)
    if failed:
        store.record_model_failure(run.run_id, "turn_1", "DISCONNECTED")
    else:
        complete(store, run, usage=Usage())
    record = store.model_requests(run.run_id)[0]
    assert record.accounted_tokens == 136 and record.accounted_cost_usd == "0.000288"
    assert record.usage.cost_usd is None and record.usage.cost is None
    store.close()
    reopened = SQLiteStore(path)
    try:
        assert reopened.model_requests(run.run_id)[0] == record
        with pytest.raises(HarnessError, match="MODEL_COST_BUDGET"):
            reserve(reopened, run, plan, "turn_2")
    finally:
        reopened.close()


def test_crash_with_only_reserved_intent_retains_full_charge(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    store = SQLiteStore(path)
    plan = planner()
    run = active(store, plan)
    reserve(store, run, plan)
    store.close()  # No receipt or failure record; never assume the request was free.
    store = SQLiteStore(path)
    try:
        assert store.model_requests(run.run_id)[0].status == "RESERVED"
        with pytest.raises(HarnessError, match="MODEL_TOKEN_BUDGET"):
            reserve(store, run, plan, "turn_2")
    finally:
        store.close()


def test_concurrent_connections_cannot_reserve_the_same_remaining_budget(tmp_path):
    path = tmp_path / "shared-ledger.sqlite3"
    plan = planner()
    store = SQLiteStore(path)
    run = active(store, plan)
    barrier = Barrier(2)

    def try_reserve(turn):
        connection = SQLiteStore(path)
        try:
            barrier.wait(timeout=5)
            try:
                reserve(connection, run, plan, turn)
                return "RESERVED"
            except HarnessError as exc:
                return exc.error.code
        finally:
            connection.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(try_reserve, ["turn_a", "turn_b"]))
        assert sorted(results) == ["MODEL_TOKEN_BUDGET", "RESERVED"]
        assert len(store.model_requests(run.run_id)) == 1
        assert sum(e.kind == "model.started" for e in store.events(run.run_id)) == 1
    finally:
        store.close()


def test_exact_decimal_price_counts_cached_input_as_subset_and_refunds_unused_money(store):
    plan = planner(price())
    run = active(store, plan, Budget(max_total_tokens=1000, max_cost_usd="0.00032"))
    reserve(store, run, plan)
    complete(store, run)
    record = store.model_requests(run.run_id)[0]
    assert record.accounted_tokens == 12
    assert record.accounted_cost_usd == record.usage.cost_usd == "0.000025"
    assert record.usage.cost_source == "configured_price"
    assert record.usage.price_revision == price().revision
    reserve(store, run, plan, "turn_2")  # 0.000025 + 0.000288 <= 0.00032
    complete(store, run, "turn_2")
    with pytest.raises(HarnessError, match="MODEL_COST_BUDGET"):
        reserve(store, run, plan, "turn_3")


def test_discount_without_cached_count_keeps_money_reservation_but_uses_known_tokens(store):
    plan = planner(price())
    run = active(store, plan)
    reserve(store, run, plan)
    complete(store, run, usage=Usage(input_tokens=10, output_tokens=2, source="provider"))
    record = store.model_requests(run.run_id)[0]
    assert record.accounted_tokens == 12
    assert record.accounted_cost_usd == "0.000288"
    assert record.usage.cost_usd is None


def test_profile_without_cache_discount_can_price_missing_cached_count(store):
    plan = planner(price(cached_input_per_million=None))
    run = active(store, plan)
    reserve(store, run, plan)
    complete(store, run, usage=Usage(input_tokens=10, output_tokens=2, source="provider"))
    assert store.model_requests(run.run_id)[0].accounted_cost_usd == "0.000028"


def test_unknown_http_retries_release_inflight_slots_and_keep_usage_unknown(store):
    from coding_harness.runtime.desktop_trace import TokenBreakdown

    plan = planner()
    run = active(store, plan, Budget(max_total_tokens=160))
    for index, estimate in enumerate([0, 7, 9]):
        key = f"turn_{index}"
        reserve(store, run, plan, key)
        store.record_model_failure(
            run.run_id, key, "MODEL_REQUEST_TIMEOUT", Usage(unconfirmed_estimate=estimate)
        )
    reserve(store, run, plan, "turn_next")
    records = store.model_requests(run.run_id)
    totals = TokenBreakdown()
    for record in records:
        totals.include(record)
    assert (totals.confirmed, totals.uncertain, totals.pending) == (0, 16, 136)
    assert totals.missing_receipts == 3
    assert all(r.usage.input_tokens is None and r.usage.output_tokens is None for r in records[:-1])
    complete(store, run, "turn_next")
    assert sum(r.accounted_tokens for r in store.model_requests(run.run_id)) == 28


def test_failed_request_keeps_reservation_even_if_partial_usage_is_known(store):
    plan = planner(price())
    run = active(store, plan)
    reserve(store, run, plan)
    store.record_model_failure(
        run.run_id,
        "turn_1",
        "STREAM_INTERRUPTED",
        Usage(input_tokens=10, output_tokens=2, cached_input_tokens=3),
    )
    record = store.model_requests(run.run_id)[0]
    assert record.status == "FAILED" and record.usage.cost_usd == "0.000025"
    assert record.accounted_tokens == 136 and record.accounted_cost_usd == "0.000288"
    assert store.usages(run.run_id)[0] == record.usage


@pytest.mark.parametrize(
    "reported",
    [
        Usage(input_tokens=200, source="provider"),
        Usage(input_tokens=200, output_tokens=2, source="estimated"),
    ],
)
def test_partial_or_estimated_usage_cannot_release_or_hide_excess_tokens(store, reported):
    plan = planner()
    run = active(store, plan)
    reserve(store, run, plan)
    complete(store, run, usage=reported)
    assert store.model_requests(run.run_id)[0].accounted_tokens >= 200
    with pytest.raises(HarnessError, match="MODEL_TOKEN_BUDGET"):
        store.check_model_budget(run.run_id)


@pytest.mark.parametrize("kind", ["model.started", "model.completed"])
def test_model_ledger_and_audit_commit_together(store, monkeypatch, kind):
    plan = planner(price())
    run = active(store, plan)
    if kind == "model.completed":
        reserve(store, run, plan)
    before = store.model_requests(run.run_id), store.events(run.run_id), store.messages(run.run_id)
    original = store._event

    def fail(run_id, event, payload=None):
        if event == kind:
            raise RuntimeError("injected audit failure")
        original(run_id, event, payload)

    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(RuntimeError):
        reserve(store, run, plan) if kind == "model.started" else complete(store, run)
    assert (
        store.model_requests(run.run_id),
        store.events(run.run_id),
        store.messages(run.run_id),
    ) == before
    assert store.usages(run.run_id) == [] and store.read_run(run.run_id).model_turns == 0


def test_receipt_cannot_settle_twice_or_change_bound_configuration(store):
    plan = planner()
    run = active(store, plan)
    reserve(store, run, plan)
    complete(store, run)
    before = store.events(run.run_id)
    with pytest.raises(ValueError, match="settled"):
        complete(store, run)
    with pytest.raises(ValueError, match="configuration"):
        reserve(store, run, planner(price()), "turn_2")
    with pytest.raises(ValueError, match="omit"):
        store.start_model(run.run_id, "turn_2")
    assert store.events(run.run_id) == before


def test_cancel_intent_prevents_reservation(store):
    plan = planner()
    run = active(store, plan)
    store.request_cancel(run.run_id)
    with pytest.raises(CancellationRequested):
        reserve(store, run, plan)
    assert store.model_requests(run.run_id) == []


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"model": "other-model"}, "MODEL_PRICE_MISMATCH"),
        ({"valid_until": "2020-01-02"}, "MODEL_PRICE_NOT_CURRENT"),
        ({"valid_from": "2099-01-01"}, "MODEL_PRICE_NOT_CURRENT"),
    ],
)
def test_model_price_requires_exact_model_and_current_dates(changes, code):
    with pytest.raises(HarnessError, match=code):
        planner(price(**changes))


@pytest.mark.parametrize(
    "budget,pricing,code",
    [
        (Budget(), None, "MODEL_TOKEN_BUDGET_REQUIRED"),
        (Budget(max_total_tokens=135), None, "MODEL_TOKEN_BUDGET"),
        (Budget(max_total_tokens=150, max_cost_usd="1"), None, "MODEL_PRICE_REQUIRED"),
        (
            Budget(max_total_tokens=150, max_cost_usd="0.000287999999999999"),
            price(),
            "MODEL_COST_BUDGET",
        ),
    ],
)
def test_invalid_initial_budget_is_rejected_without_model_dispatch(budget, pricing, code):
    with pytest.raises(HarnessError, match=code):
        planner(pricing).validate_budget(budget)


@pytest.mark.parametrize("overshoot", [False, True])
def test_core_budget_stops_before_provider_or_tools_and_pairs_proposed_calls(
    store,
    tmp_path,
    overshoot,
):
    plan = planner()
    receipt = UsageEvent(usage=Usage(input_tokens=200, output_tokens=2, source="provider"))
    model = ScriptedModel([[receipt, *_tool("read_file", {"path": "code.py"})]])
    runner = InMemoryRunner({"code.py": "unchanged"}, {})
    app = Application(
        model,
        HistoryContext(store),
        Gateway(runner, WorkspacePolicy(), store),
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
        model_budget=plan,
    )
    run = app.create_demo(
        "budget",
        Budget(max_total_tokens=150 if overshoot else 135),
        plan.profile.identity_hash,
    )
    summary = asyncio.run(app.execute(run.run_id))
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED
    assert summary.run.error.code == "MODEL_TOKEN_BUDGET"
    if overshoot:
        assert len(summary.usage) == 1
        assert summary.attempts[0].status == "NOT_EXECUTED"
        assert summary.messages[-1].tool_result.status == "not_executed"
        assert summary.model_requests[0].accounted_tokens == 202
    else:
        assert not summary.usage and not summary.attempts and not model.requests
        assert summary.run.model_turns == 0 and not summary.model_requests


def test_known_final_receipt_is_visible_in_application_summary(store, tmp_path):
    plan = planner(price())
    model = ScriptedModel(
        [
            [
                TextDelta(text="done"),
                UsageEvent(
                    usage=Usage(
                        input_tokens=10,
                        output_tokens=2,
                        cached_input_tokens=0,
                        source="provider",
                    )
                ),
                TurnCompleted(stop_reason=StopReason.END),
            ]
        ]
    )
    app = Application(
        model,
        HistoryContext(store),
        Gateway(InMemoryRunner({}, {}), WorkspacePolicy(), store),
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
        model_budget=plan,
    )
    run = app.create_demo("budget", Budget(max_total_tokens=150), plan.profile.identity_hash)
    summary = asyncio.run(app.execute(run.run_id))
    assert summary.run.status == RunStatus.COMPLETED
    assert summary.usage[0].cost_usd == "0.000028"
    assert summary.model_requests[0].status == "SETTLED"


async def test_cancel_preserves_received_usage_and_full_reservation(store, tmp_path):
    started, ended = asyncio.Event(), asyncio.Event()

    class WaitingModel:
        async def stream(self, request):
            yield UsageEvent(
                usage=Usage(
                    input_tokens=10,
                    output_tokens=2,
                    cached_input_tokens=0,
                    source="provider",
                )
            )
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

    plan = planner(price())
    app = Application(
        WaitingModel(),
        HistoryContext(store),
        Gateway(InMemoryRunner({}, {}), WorkspacePolicy(), store),
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
        model_budget=plan,
    )
    run = app.create_demo("cancel", Budget(max_total_tokens=150), plan.profile.identity_hash)
    task = asyncio.create_task(app.execute(run.run_id))
    await asyncio.wait_for(started.wait(), 2)
    store.request_cancel(run.run_id)
    summary = await asyncio.wait_for(task, 2)
    assert ended.is_set() and summary.run.status == RunStatus.CANCELLED
    assert summary.usage[0].cost_usd == "0.000028"
    assert summary.model_requests[0].accounted_tokens == 136
    assert summary.model_requests[0].accounted_cost_usd == "0.000288"
    assert summary.model_requests[0].status == "FAILED"
