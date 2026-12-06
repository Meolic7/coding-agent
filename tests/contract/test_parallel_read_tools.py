"""Contract tests for parallel read-only tool execution and ordering guarantees."""

import asyncio
import json

import pytest
from test_docker_runner import FakeDocker, report

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.contracts.types import (
    Budget,
    ExecutionRequest,
    ProposedAction,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    action_hash,
)
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


async def test_read_only_batch_runs_concurrently_and_preserves_call_order(system):
    in_flight = 0
    peak = 0
    started = asyncio.Event()
    delays = {"a.py": 0.08, "b.py": 0.04, "c.py": 0.0}

    class ConcurrentRunner(InMemoryRunner):
        async def execute(self, request):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            if peak >= 3:
                started.set()
            try:
                path = request.action.arguments.get("path", "")
                if request.action.tool_name == "read_file" and path in delays:
                    await asyncio.sleep(delays[path])
                else:
                    await asyncio.sleep(0.05)
                return await super().execute(request)
            finally:
                in_flight -= 1

    runner = ConcurrentRunner(
        {"a.py": "alpha\n", "b.py": "beta\n", "c.py": "gamma\n"},
        {},
    )
    batch = [
        ToolCallDelta(index=0, tool_name="read_file", arguments_json='{"path":"a.py"}'),
        ToolCallDelta(index=1, tool_name="read_file", arguments_json='{"path":"b.py"}'),
        ToolCallDelta(index=2, tool_name="read_file", arguments_json='{"path":"c.py"}'),
        ToolCallDelta(index=3, tool_name="search", arguments_json='{"query":"beta"}'),
        ToolCallDelta(index=4, tool_name="list_files", arguments_json="{}"),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]
    app, _, model, run = system(
        [batch, [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)]],
        runner=runner,
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert peak >= 3, f"expected concurrent read execution, observed peak={peak}"
    assert started.is_set()

    # Model receives results in exact original tool_call_id order despite staggered completion.
    messages = model.requests[-1].messages
    assistant = next(m for m in messages if m.tool_calls)
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert [m.tool_result.tool_call_id for m in tool_msgs] == [
        c.tool_call_id for c in assistant.tool_calls
    ]
    assert tool_msgs[0].tool_result.data["content"] == "alpha\n"
    assert tool_msgs[1].tool_result.data["content"] == "beta\n"
    assert tool_msgs[2].tool_result.data["content"] == "gamma\n"
    assert tool_msgs[3].tool_result.data["matches"][0]["path"] == "b.py"
    assert tool_msgs[4].tool_result.data["paths"] == ["a.py", "b.py", "c.py"]


async def test_write_acts_as_barrier_between_read_batches(system):
    in_flight = 0
    max_during_edit = 0

    class BarrierRunner(InMemoryRunner):
        async def execute(self, request):
            nonlocal in_flight, max_during_edit
            in_flight += 1
            if request.action.tool_name == "edit_file":
                max_during_edit = max(max_during_edit, in_flight)
            try:
                await asyncio.sleep(0.02)
                return await super().execute(request)
            finally:
                in_flight -= 1

    runner = BarrierRunner({"a.py": "v1\n", "b.py": "b1\n"}, {})
    turns = [
        [
            ToolCallDelta(index=0, tool_name="read_file", arguments_json='{"path":"a.py"}'),
            ToolCallDelta(index=1, tool_name="read_file", arguments_json='{"path":"b.py"}'),
            ToolCallDelta(
                index=2,
                tool_name="edit_file",
                arguments_json=json.dumps(
                    {
                        "path": "a.py",
                        "operation": "replace",
                        "edits": [{"old_text": "v1", "new_text": "v2"}],
                    }
                ),
            ),
            ToolCallDelta(index=3, tool_name="read_file", arguments_json='{"path":"a.py"}'),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Updated"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, runner=runner)
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert max_during_edit == 1
    tool_msgs = [m for m in model.requests[-1].messages if m.role == "tool"]
    assert tool_msgs[0].tool_result.data["content"] == "v1\n"
    assert tool_msgs[1].tool_result.data["content"] == "b1\n"
    assert tool_msgs[2].tool_result.status == "succeeded"
    assert tool_msgs[3].tool_result.data["content"] == "v2\n"


async def test_parallel_read_batch_respects_tool_call_budget(system):
    runner = InMemoryRunner({"a.py": "a", "b.py": "b", "c.py": "c"}, {})
    turns = [
        [
            ToolCallDelta(index=0, tool_name="read_file", arguments_json='{"path":"a.py"}'),
            ToolCallDelta(index=1, tool_name="read_file", arguments_json='{"path":"b.py"}'),
            ToolCallDelta(index=2, tool_name="read_file", arguments_json='{"path":"c.py"}'),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
    ]
    app, _, _, run = system(turns, runner=runner, budget=Budget(max_tool_calls=2))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "BUDGET_EXCEEDED"
    assert summary.run.error.code == "TOOL_CALL_BUDGET"
    assert [a.status for a in summary.attempts] == ["SUCCEEDED", "SUCCEEDED", "NOT_EXECUTED"]


async def test_docker_runner_task_mode_allows_parallel_reads_but_blocks_concurrent_writes(tmp_path):
    run_id = "run_" + "a" * 32
    transport = FakeDocker(run_id)
    runner = DockerRunner(
        SandboxConfig(),
        report(),
        run_id,
        transport,
        LocalArtifacts(tmp_path, run_id),
    )
    runner.task_mode = True

    def make_req(attempt: str, name: str, args: dict[str, object]) -> ExecutionRequest:
        return ExecutionRequest(
            run_id=run_id,
            attempt_id=attempt,
            tool_call_id="call_" + attempt,
            action=ProposedAction(
                tool_name=name, arguments=args, arguments_hash=action_hash(name, args)
            ),
        )

    read1 = make_req("attempt_" + "1" * 32, "list_files", {"path": ".", "glob": "*", "limit": 200})
    read2 = make_req("attempt_" + "2" * 32, "search", {"query": "x", "path": ".", "limit": 100})
    write = make_req(
        "attempt_" + "3" * 32,
        "edit_file",
        {"path": "a.py", "operation": "create", "content": "x = 1\n", "expected_hash": None},
    )

    id1 = await runner.prepare_execution(read1)
    id2 = await runner.prepare_execution(read2)
    assert id1.execution_id == id2.execution_id
    # Mutating tool cannot share the task container while read-only attempts are still open.
    with pytest.raises(ExecutionUncertain, match="busy"):
        await runner.prepare_execution(write)

    await runner.result_committed(id1)
    await runner.result_committed(id2)
    # Once reads settle, the mutating tool can acquire exclusive access.
    id3 = await runner.prepare_execution(write)
    assert id3.execution_id == id1.execution_id
    await runner.result_committed(id3)


@pytest.mark.parametrize("limit", [1, 2])
async def test_parallel_limit_and_trace(system, limit):
    from coding_harness.runtime.trace_export import _operation_spans

    active = peak = 0

    class Measured(InMemoryRunner):
        async def execute(self, request):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(0.01)
                return await super().execute(request)
            finally:
                active -= 1

    calls = [
        ToolCallDelta(index=i, tool_name="read_file", arguments_json='{"path":"a"}')
        for i in range(4)
    ]
    turns = [
        [*calls, TurnCompleted(stop_reason=StopReason.TOOLS)],
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, _, run = system(
        turns, budget=Budget(max_parallel_reads=limit), runner=Measured({"a": "ok"}, {})
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert peak == limit
    events = app.store.events(run.run_id)
    batches = [e for e in events if e.kind == "tool.parallel_batch"]
    assert [e.payload["size"] for e in batches] == ([] if limit == 1 else [2, 2])
    spans = _operation_spans(
        summary.run, events, app.store.messages(run.run_id), summary.attempts, []
    )
    ids = [
        s.attributes.get("harness.tool.parallel_batch_id")
        for s in spans
        if s.name == "tool.attempt"
    ]
    assert set(ids) == ({e.payload["batch_id"] for e in batches} or {None})


async def test_uncertain_read_joins_sibling_and_keeps_recovery_identity(system):
    started = asyncio.Event()
    joined = asyncio.Event()

    class Uncertain(InMemoryRunner):
        async def execute(self, request):
            if request.action.arguments["path"] == "a":
                await started.wait()
                raise ExecutionUncertain("unconfirmed")
            started.set()
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 2)
            finally:
                joined.set()

    calls = [
        ToolCallDelta(index=i, tool_name="read_file", arguments_json=json.dumps({"path": p}))
        for i, p in enumerate(("a", "b"))
    ]
    app, _, _, run = system(
        [[*calls, TurnCompleted(stop_reason=StopReason.TOOLS)]], runner=Uncertain({}, {})
    )
    summary = await asyncio.wait_for(app.execute(run.run_id), 1.5)
    assert summary.run.status == "RECOVERY_REQUIRED"
    assert joined.is_set()
    assert all(a.execution_identity for a in summary.attempts)
