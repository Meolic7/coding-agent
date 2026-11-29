import asyncio
import json

import pytest

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain
from coding_harness.contracts.types import (
    Budget,
    PolicyContext,
    RunStatus,
    StopReason,
    TextDelta,
    ToolCall,
    ToolCallDelta,
    ToolResult,
    TurnCompleted,
    Usage,
    UsageEvent,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.core.investigations import READ_TOOLS, Investigations
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import resolve_model
from coding_harness.models.openai_compatible import INVESTIGATION_PROMPT, request_body

pytestmark = pytest.mark.contract
RECEIPT = UsageEvent(usage=Usage(input_tokens=50, output_tokens=10, source="provider"))


@pytest.fixture
def research(store):
    settings = resolve_model(
        OpenAIModelConfig(
            provider="openai_compatible",
            context_window_tokens=65000,
            max_input_tokens=32000,
            max_output_tokens=2048,
            output_token_field="max_tokens",
            supports_tools=True,
        ),
        {
            "HARNESS_MODEL_BASE_URL": "https://fixture.invalid/v1",
            "HARNESS_MODEL_ID": "test",
            "HARNESS_MODEL_API_KEY": "fixture",
        },
    )
    budget = ModelBudgetPlanner(settings, None)
    run = Application.initialize_run(
        store,
        "Private parent transcript",
        Budget(max_total_tokens=200000),
        budget.profile.identity_hash,
        content_hash("repo"),
        "simulated",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    return budget, PolicyContext(run_id=run.run_id, revision=run.policy_revision)


def delegate(*questions):
    return ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="investigate",
        arguments={"questions": list(questions)},
    )


class ReadAndReport:
    def __init__(self, tool="read_file"):
        self.tool = tool
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        question = request.messages[0].content
        if len(request.messages) == 1:
            yield ToolCallDelta(
                index=0, tool_name=self.tool, arguments_json=json.dumps({"path": question})
            )
            reason = StopReason.TOOLS
        else:
            result = request.messages[-1].tool_result
            yield TextDelta(text=result.data["content"] if not result.error else result.error.code)
            reason = StopReason.END
        yield RECEIPT
        yield TurnCompleted(stop_reason=reason)


async def test_parallel_reads_have_independent_contexts_and_one_shared_ledger(store, research):
    budget, ctx = research
    waiting = []
    both_reading = asyncio.Event()

    async def read(run_id, call):
        assert run_id == ctx.run_id
        waiting.append(call.arguments["path"])
        if len(waiting) == 2:
            both_reading.set()
        await asyncio.wait_for(both_reading.wait(), timeout=3)
        return ToolResult(
            tool_call_id=call.tool_call_id,
            status="succeeded",
            data={"content": call.arguments["path"] + ":1: current line"},
        )

    model = ReadAndReport()
    workers = Investigations(model, store, budget, read)
    call = delegate("first.py", "second.py")
    result = await workers.execute(call, ctx)
    reports = result.data["investigations"]
    assert [r["report"] for r in reports] == [
        "first.py:1: current line",
        "second.py:1: current line",
    ]
    assert all(r["status"] == "completed" for r in reports)
    helper_ids = {r["helper_id"] for r in reports}
    assert len(helper_ids) == 2
    for request in model.requests:
        wire = json.loads(request_body(request, budget.settings))
        assert wire["messages"][0]["content"] == INVESTIGATION_PROMPT
        assert {t.name for t in request.tools} == READ_TOOLS
        own = request.messages[0].content
        assert all(
            s not in str(wire["messages"])
            for s in ("Private parent transcript", *set(waiting) - {own})
        )
    assert [m.content for m in store.messages(ctx.run_id)] == ["Private parent transcript"]
    records = store.model_requests(ctx.run_id)
    assert {r.helper_id for r in records} == helper_ids and len(records) == 4
    assert sum(r.accounted_tokens for r in records) == 240
    run = store.read_run(ctx.run_id)
    assert (run.model_turns, run.tool_calls) == (4, 2)
    events = store.events(ctx.run_id)
    done = [e.payload for e in events if e.kind == "investigation.completed"]
    assert {e["parent_call_id"] for e in done} == {call.tool_call_id}
    for report in reports:
        tools = [
            e.payload
            for e in events
            if e.kind == "investigation.tool" and e.payload["helper_id"] == report["helper_id"]
        ]
        assert len(tools) == 1 and tools[0]["arguments"]["path"] == report["question"]
        assert tools[0]["preview"] == report["report"]
    refused = await workers.execute(delegate("third.py"), ctx)
    assert refused.error.code == "HELPER_LIMIT"
    assert len(store.model_requests(ctx.run_id)) == 4


@pytest.mark.parametrize("tool", ["edit_file", "run_command", "investigate"])
async def test_helpers_cannot_dispatch_unadvertised_tools(store, research, tool):
    budget, ctx = research

    async def unexpected_read(*_):
        pytest.fail("Untrusted tool reached workspace")

    workers = Investigations(ReadAndReport(tool), store, budget, unexpected_read)
    for _ in range(2):
        result = await workers.execute(delegate("file.py"), ctx)
        assert result.data["investigations"][0]["report"] == "READ_ONLY_HELPER"
    assert (await workers.execute(delegate("again"), ctx)).error.code == "HELPER_LIMIT"


async def test_cancel_joins_both_helpers_and_settles_received_usage(store, research):
    budget, ctx = research
    both = asyncio.Event()

    class Blocked:
        def __init__(self):
            self.started = self.closed = 0

        async def stream(self, request):
            yield RECEIPT
            self.started += 1
            if self.started == 2:
                both.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.closed += 1

    async def unexpected_read(*_):
        pytest.fail("Cancelled helpers should have issued no reads")

    model = Blocked()
    call = asyncio.create_task(
        Investigations(model, store, budget, unexpected_read).execute(delegate("a", "b"), ctx)
    )
    try:
        await asyncio.wait_for(both.wait(), 3)
        store.request_cancel(ctx.run_id)
        with pytest.raises(CancellationRequested):
            await asyncio.wait_for(call, 3)
    finally:
        if not call.done():
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
    assert model.closed == 2
    records = store.model_requests(ctx.run_id)
    assert len(records) == 2
    for row in records:
        assert row.status == "FAILED" and row.usage.input_tokens == 50
        assert row.usage.output_tokens == 10 and row.accounted_tokens == row.reservation.tokens
    assert all(
        e.payload["status"] == "cancelled"
        for e in store.events(ctx.run_id)
        if e.kind == "investigation.completed"
    )


async def test_one_failed_investigation_preserves_evidence_from_its_sibling(store, research):
    budget, ctx = research

    class Model:
        async def stream(self, request):
            yield RECEIPT
            if request.messages[0].content == "broken":
                yield TurnCompleted(stop_reason=StopReason.LENGTH)
            else:
                yield TextDelta(text="Observed in src/a.py:1")
                yield TurnCompleted(stop_reason=StopReason.END)

    async def unexpected_read(*_):
        pytest.fail("Unexpected read")

    result = await Investigations(Model(), store, budget, unexpected_read).execute(
        delegate("broken", "working"), ctx
    )
    fail, ok = result.data["investigations"]
    assert (fail["status"], fail["error_code"]) == ("incomplete", "MODEL_STOP_LENGTH")
    assert (ok["status"], ok["report"]) == ("completed", "Observed in src/a.py:1")


async def test_transient_read_error_is_returned_only_to_its_helper(store, research):
    budget, ctx = research

    async def read(run_id, call):
        if call.arguments["path"] == "broken":
            raise OSError("Temporary read failure")
        return ToolResult(
            tool_call_id=call.tool_call_id,
            status="succeeded",
            data={"content": "Evidence from sibling."},
        )

    result = await Investigations(ReadAndReport(), store, budget, read).execute(
        delegate("broken", "working"), ctx
    )
    assert [r["report"] for r in result.data["investigations"]] == [
        "INVESTIGATION_READ_FAILED",
        "Evidence from sibling.",
    ]


@pytest.mark.parametrize("uncertain", [False, True])
async def test_parent_interrupt_joins_reads_and_surfaces_unconfirmed_stop(
    store, research, uncertain
):
    budget, ctx = research
    scheduled = []
    both = asyncio.Event()

    async def read(run_id, call):
        path = call.arguments["path"]
        scheduled.append(path)
        if len(scheduled) == 2:
            both.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            if uncertain and path == "second":
                raise ExecutionUncertain("Read stop not confirmed") from exc
            raise

    parent = asyncio.create_task(
        Investigations(ReadAndReport(), store, budget, read).execute(
            delegate("first", "second"), ctx
        )
    )
    try:
        await asyncio.wait_for(both.wait(), 3)
        parent.cancel()
        with pytest.raises(ExecutionUncertain if uncertain else asyncio.CancelledError):
            await parent
    finally:
        if not parent.done():
            parent.cancel()
            await asyncio.gather(parent, return_exceptions=True)
    trace = [e.payload for e in store.events(ctx.run_id) if e.kind == "investigation.tool"]
    assert len(trace) == 2
    assert {e["status"] for e in trace} == (
        {"cancelled", "uncertain"} if uncertain else {"cancelled"}
    )
    assert all(r.status == "SETTLED" for r in store.model_requests(ctx.run_id))
