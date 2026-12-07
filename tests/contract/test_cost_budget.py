"""Contract tests for cost-first / cache-aware budget planning and feedback."""

from decimal import Decimal

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    Budget,
    Message,
    ModelPrice,
    ModelRequest,
    Run,
    RunStatus,
    Session,
    ToolResult,
    Usage,
    content_hash,
    new_id,
)
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import ResolvedModel
from coding_harness.state.accounting import affordable_output_tokens, maximum_cost
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.executor import _budget_feedback

pytestmark = pytest.mark.contract


def _deepseek_price() -> ModelPrice:
    return ModelPrice(
        model="deepseek-flash",
        input_per_million="0.14",
        cached_input_per_million="0.0028",
        output_per_million="0.56",
        source="https://api-docs.deepseek.com/quick_start/pricing/",
        valid_from="2020-01-01",
        valid_until="2035-01-01",
    )


def _planner(max_output: int = 16384) -> ModelBudgetPlanner:
    cfg = OpenAIModelConfig.model_validate(
        {
            "provider": "openai_compatible",
            "context_window_tokens": 65536,
            "max_input_tokens": 49152,
            "max_output_tokens": max_output,
            "output_token_field": "max_tokens",
            "supports_tools": True,
        }
    )
    resolved = ResolvedModel(cfg, "https://api.example.invalid/v1", "deepseek-flash", "k")
    return ModelBudgetPlanner(resolved, _deepseek_price())


def _seed_store(tmp_path, planner: ModelBudgetPlanner, budget: Budget) -> tuple[SQLiteStore, Run]:
    store = SQLiteStore(tmp_path / "state.sqlite3")
    session = Session(session_id=new_id("session"), project_id=content_hash("proj"))
    store.create_session(session)
    run = Run(
        run_id=new_id("run"),
        session_id=session.session_id,
        task_text="Fix bug",
        execution_mode="docker",
        model_config_hash=planner.profile.identity_hash,
        budget=budget,
    )
    store.create_run(run)
    store.transition(run.run_id, RunStatus.RUNNING)
    store.append_message(Message(run_id=run.run_id, role="user", content="Fix bug"))
    return store, run


def test_affordable_output_tokens_never_exceeds_remaining_cost():
    planner = _planner()
    remaining = Decimal("0.006")
    inputs = 20_000
    affordable = affordable_output_tokens(planner.profile, inputs, remaining)
    assert affordable is not None and affordable > 0
    # 20k * 0.14/1M = $0.0028 -> $0.0032 left -> 5714 output tokens at $0.56/1M.
    assert affordable == 5714
    worst = Decimal(maximum_cost(planner.profile, inputs, affordable) or "0")
    assert worst <= remaining
    over = Decimal(maximum_cost(planner.profile, inputs, affordable + 1) or "0")
    assert over > remaining
    assert affordable_output_tokens(planner.profile, 50_000, Decimal("0.006")) == 0


def test_plan_turn_clamps_output_to_cost_cap_and_benefits_from_cached_settlement(tmp_path):
    planner = _planner(max_output=16384)
    # Tight dollar cap ($0.01) with generous raw token ceiling (10M).
    # Without output clamping, a single 16,384 output reservation alone costs $0.009175
    # and plus 20k input ($0.0028) would immediately fail MODEL_COST_BUDGET!
    budget = Budget(max_total_tokens=10_000_000, max_cost_usd="0.01")
    store, run = _seed_store(tmp_path, planner, budget)
    try:
        req = ModelRequest(
            run_id=run.run_id,
            model_turn_id=new_id("turn"),
            messages=[Message(run_id=run.run_id, role="user", content="Fix bug")],
            tools=[],
        )
        planned, reservation = planner.plan_turn(req, store, estimate=20_000)
        assert planned.output_limit is not None
        assert 12_000 <= planned.output_limit < 16384
        turn_id = new_id("turn")
        store.start_model(run.run_id, turn_id, reservation)
        # Settle with 96% KV cache hit: actual cost is ~$0.00045 (far below $0.01!).
        store.record_turn(
            Message(run_id=run.run_id, role="assistant", content="Working", model_turn_id=turn_id),
            Usage(
                input_tokens=20_000,
                cached_input_tokens=19_200,
                output_tokens=500,
                request_count=1,
                source="provider",
            ),
        )
        rec = store.model_requests(run.run_id)[0]
        assert Decimal(rec.accounted_cost_usd or "0") < Decimal("0.001")

        # Next turn still fits comfortably because settled cached cost was tiny.
        planned2, _ = planner.plan_turn(req, store, estimate=20_000)
        assert planned2.output_limit is not None and planned2.output_limit > 10_000
    finally:
        store.close()

    # Tight budget where input reservation itself exceeds remaining money fails cleanly.
    store2, run2 = _seed_store(
        tmp_path / "tight", planner, Budget(max_total_tokens=10_000_000, max_cost_usd="0.002")
    )
    try:
        req2 = ModelRequest(
            run_id=run2.run_id,
            model_turn_id=new_id("turn"),
            messages=[Message(run_id=run2.run_id, role="user", content="Fix bug")],
            tools=[],
        )
        with pytest.raises(HarnessError) as exc:
            planner.plan_turn(req2, store2, estimate=20_000)
        assert exc.value.error.code == "MODEL_COST_BUDGET"
    finally:
        store2.close()


def test_plan_helper_turn_reserves_parent_cost_headroom(tmp_path):
    planner = _planner(max_output=4096)
    # Enough for 1 small turn, NOT enough for helper + 2 parent follow-up turns.
    store, run = _seed_store(
        tmp_path, planner, Budget(max_total_tokens=10_000_000, max_cost_usd="0.003")
    )
    try:
        req = ModelRequest(
            run_id=run.run_id,
            model_turn_id=new_id("turn"),
            messages=[Message(run_id=run.run_id, role="user", content="Investigate")],
            tools=[],
            purpose="investigation",
        )
        with pytest.raises(HarnessError) as exc:
            planner.plan_helper_turn(req, store)
        assert exc.value.error.code == "MODEL_COST_BUDGET"
    finally:
        store.close()


def test_budget_feedback_reports_remaining_cost_and_half_cost_convergence(tmp_path):
    planner = _planner(max_output=4096)
    budget = Budget(max_total_tokens=10_000_000, max_cost_usd="0.02", max_model_turns=45)
    store, run = _seed_store(tmp_path, planner, budget)
    try:
        req = ModelRequest(
            run_id=run.run_id,
            model_turn_id=new_id("turn"),
            messages=[Message(run_id=run.run_id, role="user", content="Fix bug")],
            tools=[],
        )
        # Spend 6 turns totaling > $0.01 (50% of $0.02) without editing.
        for _ in range(6):
            _, res = planner.plan_turn(req, store, estimate=10_000)
            tid = new_id("turn")
            store.start_model(run.run_id, tid, res)
            store.record_turn(
                Message(run_id=run.run_id, role="assistant", content="read", model_turn_id=tid),
                Usage(
                    input_tokens=10_000,
                    cached_input_tokens=0,
                    output_tokens=1_000,
                    request_count=1,
                    source="provider",
                ),
            )
        feedback = _budget_feedback(
            store, run.run_id, ToolResult(tool_call_id=new_id("call"), status="succeeded")
        )
        rb = feedback.data["run_budget"]
        assert isinstance(rb, dict)
        assert "cost_usd_remaining" in rb
        assert Decimal(str(rb["cost_usd_remaining"])) < Decimal("0.01")
        assert "convergence_guidance" in rb
    finally:
        store.close()


def test_cli_run_rejects_invalid_max_cost_usd(tmp_path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "run",
            "--project",
            str(tmp_path),
            "--task",
            "Fix bug",
            "--max-cost-usd",
            "-0.5",
            "--json",
        ],
    )
    assert result.exit_code == 2
    assert "MODEL_LIMITS_INVALID" in result.stdout
