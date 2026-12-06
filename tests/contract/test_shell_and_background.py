import pytest

from coding_harness.contracts.types import PolicyContext, RunStatus, ToolCall, new_id
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


async def test_background_dispatch_scoped_incremental_results(system):
    app, runner, _, run = system([])
    app.store.transition(run.run_id, RunStatus.RUNNING)
    gateway = app.loop.tools
    gateway.background_processes = True
    ctx = PolicyContext(run_id=run.run_id, revision=run.policy_revision)

    async def call(args):
        return await gateway.execute(
            ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=new_id("turn"),
                tool_name="background_process",
                arguments=args,
            ),
            ctx,
        )

    args = {"action": "start", "argv": ["pytest", "-q"]}
    action = normalize("background_process", args, background_processes=True)
    assert WorkspacePolicy(plan_only=True).evaluate(action, ctx).effect == "DENY"
    assert WorkspacePolicy(ask_writes=True).evaluate(action, ctx).effect == "ASK"
    started = await call(args)
    job = started.data["job_id"]
    first = await call({"action": "poll", "job_id": job, "max_bytes": 6})
    second = await call({"action": "stop", "job_id": job})
    assert first.data["output"] + second.data["output"] == "preset passed"
    assert not second.data["running"] and second.data["exit_code"] == 0
    assert len(runner.executions) == 3
