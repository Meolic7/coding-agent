from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest
from test_model_budget import active, complete, planner, price
from test_otlp_trace import attributes, read_spans

from coding_harness.contracts.errors import CancellationRequested, HarnessError
from coding_harness.contracts.recovery import observation_hash
from coding_harness.contracts.types import (
    Budget,
    Message,
    ModelRequest,
    RecoveryReport,
    RunStatus,
    ToolCall,
    ToolResult,
    Usage,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.state.recovered_runs import RecoveredRunRejected, RecoveredRuns, _parent_ledger
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def plan(*, strict=False, priced=False):
    settings = planner().settings
    model = settings.config.model_copy(
        update=dict(
            context_window_tokens=1000000,
            max_input_tokens=500000,
            max_output_tokens=192000,
            conservative_balance_guard=strict,
        )
    )
    return ModelBudgetPlanner(replace(settings, config=model), price() if priced else None)


def request(store, rid, turn):
    return ModelRequest(run_id=rid, model_turn_id=turn, messages=store.messages(rid), tools=[])


def test_helpers_share_ledger_settle_out_of_order_and_leave_parent_slots(store):
    p = plan()
    run = active(store, p, Budget(max_total_tokens=100000, max_tool_calls=3, max_model_turns=5))
    rid = run.run_id
    primary, reserved = p.plan_turn(request(store, rid, "main"), store, 1024)
    store.start_model(rid, primary.model_turn_id, reserved)
    complete(store, run, "main")
    initial = store.messages(rid)
    for worker in ["a", "b"]:
        bounded, reserved = p.plan_helper_turn(request(store, rid, worker), store)
        assert bounded.output_limit == 2048 and reserved.input_upper_bound > reserved.inputs
        store.start_helper_model(rid, worker, worker, reserved)
    with pytest.raises(HarnessError, match="MODEL_TURN_BUDGET"):
        store.start_helper_model(rid, "c", "c", reserved)
    for worker, inputs in [("b", 31), ("a", 30)]:
        store.finish_helper_model(
            rid, worker, worker, Usage(source="provider", input_tokens=inputs, output_tokens=20)
        )
    assert store.read_run(rid).model_turns == 3
    records = store.model_requests(rid)
    assert [(r.helper_id, r.accounted_tokens) for r in records] == [
        (None, 12),
        ("a", 50),
        ("b", 51),
    ]
    assert store.messages(rid) == initial
    main, uses = _parent_ledger(store.events(rid), records, store.usages(rid), rid, p.profile)
    assert main == records[:1] and uses == store.usages(rid)[:1]
    with pytest.raises(RecoveredRunRejected):
        _parent_ledger(store.events(rid), records, [r.usage for r in records], rid, p.profile)
    tool = ToolCall(
        tool_call_id="lookup", model_turn_id="a", tool_name="search", arguments={"query": "x"}
    )
    with pytest.raises(ValueError):
        store.start_helper_tool(rid, "b", tool)
    store.start_helper_tool(rid, "a", tool)
    with pytest.raises(ValueError):
        store.start_helper_tool(rid, "a", tool)
    with pytest.raises(HarnessError, match="TOOL_CALL_BUDGET"):
        store.start_helper_tool(rid, "a", tool.model_copy(update={"tool_call_id": "lookup2"}))
    assert store.read_run(rid).tool_calls == 1
    # The parent's next reservation can use the unused helper allocation.
    final, reserved = p.plan_turn(request(store, rid, "final"), store, 1500)
    assert reserved.tokens == 100000 - 113
    store.start_model(rid, final.model_turn_id, reserved)


def test_two_simultaneous_reservations_cannot_take_parents_token_room(tmp_path):
    p = plan(strict=True)
    path = tmp_path / "ledger.db"
    with closing(SQLiteStore(path)) as store:
        run = active(store, p, Budget(max_total_tokens=20000))
        _, res = p.plan_helper_turn(request(store, run.run_id, "request"), store)
    barrier = Barrier(2)

    def reserve(helper):
        with closing(SQLiteStore(path)) as store:
            barrier.wait(timeout=5)
            try:
                store.start_helper_model(run.run_id, helper, helper, res)
            except HarnessError as exc:
                return exc.error.code
            return "RESERVED"

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(reserve, ["a", "b"])) == ["MODEL_TOKEN_BUDGET", "RESERVED"]
    with closing(SQLiteStore(path)) as store:
        (record,) = store.model_requests(run.run_id)
        assert record.status == "RESERVED"
        with pytest.raises(RecoveredRunRejected):
            _parent_ledger(store.events(run.run_id), [record], [], run.run_id, p.profile)
        store.finish_helper_model(
            run.run_id, record.helper_id, record.model_turn_id, None, error_code="CANCEL_REQUESTED"
        )
        assert store.model_requests(run.run_id)[0].accounted_tokens == res.tokens


def test_helper_truncation_refunds_actual_tokens_and_cancellation_blocks_new_dispatch(store):
    p = plan()
    run = active(store, p, Budget(max_total_tokens=100000))
    rid = run.run_id
    _, res = p.plan_helper_turn(request(store, rid, "a"), store)
    store.start_helper_model(rid, "a", "a", res)
    usage = Usage(source="provider", input_tokens=45, output_tokens=2048)
    store.finish_helper_model(rid, "a", "a", usage, error_code="MODEL_STOP_LENGTH")
    assert store.model_requests(rid)[0].accounted_tokens == 2093
    store.request_cancel(rid)
    with pytest.raises(CancellationRequested):
        store.start_helper_model(rid, "b", "b", res)


def test_conservative_guard_bounds_wire_and_retains_unknown_usage(store):
    p = plan(strict=True, priced=True)
    rid = active(store, p, Budget(max_total_tokens=30000)).run_id
    req, res = p.plan_turn(request(store, rid, "main"), store, 500)
    assert res.reserved_inputs > 500 and req.output_limit == 30000 - res.reserved_inputs
    store.start_model(rid, "main", res)
    store.record_model_failure(rid, "main", "MODEL_CONNECTION_ERROR")
    assert store.model_requests(rid)[0].accounted_tokens == 30000
    with pytest.raises(HarnessError, match="MODEL_TOKEN_BUDGET") as stopped:
        p.plan_turn(request(store, rid, "retry"), store, 1)
    assert "conservative wire bound" in stopped.value.error.message


def test_conservative_guard_anchors_to_settled_provider_prefix_for_long_history(store):
    p = plan(strict=True)
    # Simulate a long ~120 KB task history where the last settled provider receipt was 28,000 input
    # + 250 output tokens and 100,000 tokens remain in the budget. Previously the byte-length guard
    # reserved >124,000 tokens and aborted prematurely.
    run = active(store, p, Budget(max_total_tokens=128250))
    rid = run.run_id
    big_text = "x" * 115000
    call = ToolCall(
        tool_call_id="call_big",
        model_turn_id="turn_1",
        tool_name="read_file",
        arguments={"path": "big.py"},
    )
    _, res1 = p.plan_turn(request(store, rid, "turn_1"), store, 1000)
    store.start_model(rid, "turn_1", res1)
    store.record_turn(
        Message(run_id=rid, role="assistant", model_turn_id="turn_1", tool_calls=[call]),
        Usage(source="provider", input_tokens=28000, output_tokens=250),
    )
    # Next turn adds a ~4 KB tool result (unmetered tail).
    tail_msg = Message(
        run_id=rid,
        role="tool",
        content="y" * 4000,
        tool_result=ToolResult(tool_call_id="call_big", status="succeeded"),
    )
    # Pretend the anchored prefix itself was huge (115 KB) by injecting a prior user message and
    # recording a matching context.view_built for turn_1.
    big_prefix_msg = Message(run_id=rid, role="user", content=big_text)
    assistant_msg = store.messages(rid)[-1]
    store.event(
        rid,
        "context.view_built",
        {"retained_message_ids": [big_prefix_msg.message_id]},
    )
    # Place context.view_built before turn_1's model.started by recording a second settled turn.
    turn2_req = ModelRequest(
        run_id=rid,
        model_turn_id="turn_2",
        messages=[big_prefix_msg],
        tools=[],
    )
    _, res2 = p.plan_turn(turn2_req, store, 28000)
    assert res2.reserved_inputs < 65000  # Unanchored fallback uses ~bytes/2, not 1x bytes.
    # Now verify anchored mode with a settled provider receipt on a 115 KB prefix + 4 KB tail:
    run2 = active(store, p, Budget(max_total_tokens=128250))
    rid2 = run2.run_id
    base_user = store.messages(rid2)[0]
    padded_user = base_user.model_copy(update={"content": big_text})
    store.event(rid2, "context.view_built", {"retained_message_ids": [padded_user.message_id]})
    _, first_res = p.plan_turn(
        ModelRequest(run_id=rid2, model_turn_id="t1", messages=[padded_user], tools=[]),
        store,
        28000,
    )
    store.start_model(rid2, "t1", first_res)
    store.record_turn(
        Message(
            run_id=rid2,
            role="assistant",
            model_turn_id="t1",
            tool_calls=[call.model_copy(update={"model_turn_id": "t1"})],
        ),
        Usage(source="provider", input_tokens=28000, output_tokens=250),
    )
    t1_assistant = store.messages(rid2)[-1]
    next_req = ModelRequest(
        run_id=rid2,
        model_turn_id="t2",
        messages=[padded_user, t1_assistant, tail_msg.model_copy(update={"run_id": rid2})],
        tools=[],
    )
    planned, res_next = p.plan_turn(next_req, store, 29300)
    # Remaining is exactly 100,000 tokens; anchored bound is ~28250 + ~2000 + 2048 + 32 ≈ 32,400.
    assert 29300 < res_next.reserved_inputs < 36000
    assert planned.output_limit == 100000 - res_next.reserved_inputs
    assert assistant_msg.role == "assistant"


def test_cli_traces_and_recovery_use_the_same_helper_receipts(tmp_path, store):
    p = plan()
    run = Application.initialize_run(
        store, "task", Budget(max_total_tokens=100000), p.profile.identity_hash, "project", "docker"
    )
    rid = run.run_id
    store.transition(rid, RunStatus.RUNNING)
    helper = new_id("helper")
    turn = new_id("turn")
    _, res = p.plan_helper_turn(request(store, rid, turn), store)
    store.start_helper_model(rid, helper, turn, res)
    store.finish_helper_model(
        rid, helper, turn, Usage(source="provider", input_tokens=11, output_tokens=7)
    )
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=turn,
        tool_name="read_file",
        arguments={"path": "private.py"},
    )
    store.start_helper_tool(rid, helper, call)
    store.event(
        rid,
        "investigation.tool",
        {
            "helper_id": helper,
            "tool_call_id": call.tool_call_id,
            "tool_name": call.tool_name,
            "status": "succeeded",
            "preview": "private source",
        },
    )
    final = new_id("turn")
    _, res = p.plan_turn(request(store, rid, final), store, 500)
    store.start_model(rid, final, res)
    complete(store, run, final)
    store.record_recovery(
        RecoveryReport(run_id=rid, observations=[], workspace="AVAILABLE", blockers=[])
    )
    observed = next(e for e in reversed(store.events(rid)) if e.kind == "recovery.observed")
    recovered = RecoveredRuns(store, p.profile).inspect(rid, observation_hash(observed))
    assert recovered.final_message_id == store.messages(rid)[-1].message_id
    assert [m.content for m in store.messages(rid)] == ["task", "done"]
    assert recovered.run.model_turns == 2 and recovered.run.tool_calls == 1
    root, inquiry, read, main = read_spans(tmp_path / "control", rid)
    assert attributes(root)["harness.run.model_turns"] == "2"
    assert attributes(inquiry)["harness.model.purpose"] == "investigation"
    assert attributes(inquiry)["harness.model.accounted_tokens"] == "18"
    assert attributes(inquiry)["harness.observation.incomplete"] is False
    assert read["links"][0]["spanId"] == inquiry["spanId"]
    assert attributes(read)["harness.helper.id"] == helper
    assert "private" not in str(read)
    assert attributes(main)["harness.model.accounted_tokens"] == "12"
