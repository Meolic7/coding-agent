import asyncio

import pytest
from test_investigations import RECEIPT
from test_investigations import research as research

from coding_harness.contracts.errors import CancellationRequested
from coding_harness.contracts.types import (
    StopReason,
    TextDelta,
    ToolCall,
    ToolCallDelta,
    ToolResult,
    TurnCompleted,
    new_id,
)
from coding_harness.core.subagents import Subagents
from coding_harness.policy.workspace import WorkspacePolicy

pytestmark = pytest.mark.contract


class ReadAndReport:
    def __init__(self, tool="read_file"):
        self.tool = tool
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        if len(request.messages) == 1:
            yield ToolCallDelta(index=0, tool_name=self.tool, arguments_json='{"path":"a.py"}')
            reason = StopReason.TOOLS
        else:
            yield TextDelta(text="Done.")
            reason = StopReason.END
        yield RECEIPT
        yield TurnCompleted(stop_reason=reason)


class FakeWorkspace:
    def __init__(self):
        self.calls = []
        self.closed = []
        self.started = asyncio.Event()

    async def open(self, helper, role):
        self.started.set()

    async def execute(self, helper, call, action):
        self.calls.append(action.tool_name)
        return ToolResult(
            tool_call_id=call.tool_call_id, status="succeeded", data={"content": "fixture"}
        )

    async def freeze(self, helper):
        return {"patch_ref": "fixture", "files": ["a.py"]}

    async def close(self, helper):
        self.closed.append(helper)


def delegate(role="researcher"):
    return ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="delegate_task",
        arguments={"role": role, "objective": "Read evidence", "expected_output": "Findings"},
    )


@pytest.mark.parametrize("name", ["edit_file", "run_command", "read_file"])
async def test_child_capability_isolation_and_shared_ledger(research, store, name):
    budget, ctx = research
    model = ReadAndReport(tool=name)
    workspace = FakeWorkspace()
    engine = Subagents(model, store, budget, workspace, WorkspacePolicy(), 3)
    result = await engine.execute(delegate(), ctx)
    assert result.status == "succeeded" and len(result.data["report"]) <= 4000
    assert workspace.calls == (["read_file"] if name == "read_file" else [])
    assert len(workspace.closed) == 1
    assert all("Private parent transcript" not in r.messages[0].content for r in model.requests)
    ledger = store.model_requests(ctx.run_id)
    assert len(ledger) == 2 and all(row.helper_id == workspace.closed[0] for row in ledger)
    assert store.read_run(ctx.run_id).tool_calls == 1


async def test_parent_cancellation_joins_child_and_closes_workspace(research, store):
    budget, ctx = research

    class Waiting(FakeWorkspace):
        async def open(self, h, r):
            self.started.set()
            await asyncio.Event().wait()

    space = Waiting()
    engine = Subagents(ReadAndReport(), store, budget, space, WorkspacePolicy(), 2)
    job = asyncio.create_task(engine.execute(delegate("implementer"), ctx))
    await space.started.wait()
    store.request_cancel(ctx.run_id)
    with pytest.raises(CancellationRequested):
        await asyncio.wait_for(job, 4)
    assert len(space.closed) == 1


async def test_parallel_delegations_keep_parent_room(research, store, tmp_path):
    from coding_harness.testing import InMemoryRunner
    from coding_harness.tools.executor import Gateway

    budget, ctx = research

    class Barrier(FakeWorkspace):
        def __init__(self):
            super().__init__()
            self.arrivals = 0
            self.both = asyncio.Event()

        async def open(self, helper, role):
            self.arrivals += 1
            if self.arrivals == 2:
                self.both.set()
            await asyncio.wait_for(self.both.wait(), 3)

    space = Barrier()
    engine = Subagents(ReadAndReport(), store, budget, space, WorkspacePolicy(), 3)
    gateway = Gateway(InMemoryRunner({}, {}), WorkspacePolicy(), store, subagents=engine)
    calls = [delegate(), delegate()]
    assert gateway.can_execute_parallel(calls, ctx)
    results = await gateway.execute_parallel(calls, ctx)
    assert all(r.status == "succeeded" for r in results)
    assert [r.tool_call_id for r in results] == [c.tool_call_id for c in calls]
    records = store.model_requests(ctx.run_id)
    assert len({r.helper_id for r in records}) == 2
    assert sum(r.accounted_tokens for r in records) == 240
    assert store.read_run(ctx.run_id).tool_calls == 4
    from test_otlp_trace import read_spans

    spans = read_spans(tmp_path / "control", ctx.run_id)
    children = {s["spanId"] for s in spans if s["name"] == "subagent"}
    attempts = {s["spanId"] for s in spans if s["name"] == "tool.attempt"}
    assert len(children) == 2
    assert sum(s["name"] == "subagent.tool" for s in spans) == 2
    assert all(s["parentSpanId"] in attempts for s in spans if s["name"] == "subagent")
    assert len([s for s in spans if s.get("parentSpanId") in children]) == 6


async def test_delegation_cannot_consume_parent_follow_up_reserve(research, store):
    from coding_harness.contracts.errors import HarnessError
    from coding_harness.contracts.types import Budget, PolicyContext, RunStatus
    from coding_harness.core.application import Application
    from coding_harness.state.accounting import parent_follow_up_room

    budget, _ = research
    room = sum(parent_follow_up_room(budget.profile, []))
    run = Application.initialize_run(
        store,
        "Keep parent room",
        Budget(max_total_tokens=room),
        budget.profile.identity_hash,
        "project",
        "simulated",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    model = ReadAndReport()
    space = FakeWorkspace()
    engine = Subagents(model, store, budget, space, WorkspacePolicy(), 2)
    ctx = PolicyContext(run_id=run.run_id, revision=run.policy_revision)
    with pytest.raises(HarnessError) as exc:
        await engine.execute(delegate(), ctx)
    assert exc.value.error.code == "MODEL_TOKEN_BUDGET"
    assert not model.requests and not store.model_requests(run.run_id)
    assert len(space.closed) == 1
