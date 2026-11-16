import pytest

from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    ErrorInfo,
    PolicyContext,
    RunStatus,
    ToolCall,
    new_id,
)
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway

pytestmark = pytest.mark.contract


class RecordingRunner(InMemoryRunner):
    workspace_guard_required = True

    def __init__(self, observed):
        super().__init__({}, {("test",): (0, "completed", "")})
        self.observed = observed

    async def prepare_execution(self, request):
        self.observed.append("prepare")
        return await super().prepare_execution(request)

    async def execute(self, request):
        self.observed.append("execute")
        return await super().execute(request)

    async def result_committed(self, identity):
        self.observed.append("release")


def test_execution_backend_cannot_be_wired_without_workspace_guard(store):
    with pytest.raises(ValueError, match="workspace guard"):
        Gateway(RecordingRunner([]), WorkspacePolicy(), store)


@pytest.mark.parametrize("fail_stage", [None, "before", "after"])
async def test_guard_stops_scheduling_without_losing_actual_tool_result(
    system,
    store,
    fail_stage,
):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    observed = []
    runner = RecordingRunner(observed)

    class Guard:
        async def check(self, run_id, attempt_id, stage):
            observed.append(stage)
            if stage == "after":
                assert store.attempts(run_id)[0].result.exit_code == 0
            if stage == fail_stage:
                raise HarnessError(
                    ErrorInfo(
                        code="WORKSPACE_SIZE_LIMIT",
                        layer="budget",
                        message="injected soft quota stop",
                    )
                )

    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["test"]},
    )
    gateway = Gateway(runner, WorkspacePolicy(), store, guard=Guard())
    context = PolicyContext(run_id=run.run_id, revision=run.policy_revision)
    if fail_stage:
        with pytest.raises(HarnessError):
            await gateway.execute(call, context)
    else:
        assert (await gateway.execute(call, context)).status == "succeeded"
    if fail_stage == "before":
        assert observed == ["before"]
        assert store.attempts(run.run_id)[0].result.status == "not_executed"
    else:
        assert observed == ["before", "prepare", "execute", "release", "after"]
        assert store.attempts(run.run_id)[0].result.status == "succeeded"
