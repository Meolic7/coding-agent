"""Read delegated evidence from the active task volume using a read-only Docker mount."""

import asyncio

from pydantic import ValidationError

from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import ErrorInfo, ExecutionRequest, ToolCall, ToolResult, new_id
from coding_harness.core.investigations import READ_TOOLS
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.tools.schema import normalize, validation_feedback


class DockerInvestigationReads:
    def __init__(self, parent: DockerRunner, store: StateStore) -> None:
        self.parent, self.store = parent, store

    async def __call__(self, run_id: str, call: ToolCall) -> ToolResult:
        if run_id != self.parent.run_id or call.tool_name not in READ_TOOLS:
            raise ValueError("Invalid investigation workspace or read operation")
        if self.store.read_run(run_id).cancel_requested:
            raise CancellationRequested()
        try:
            action = normalize(call.tool_name, call.arguments)
        except ValidationError as exc:
            return ToolResult(
                tool_call_id=call.tool_call_id,
                status="failed",
                error=ErrorInfo(
                    code="INVALID_TOOL_ARGUMENTS",
                    layer="tool",
                    message=validation_feedback(call.tool_name, exc),
                ),
            )
        request = ExecutionRequest(
            run_id=run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=call.tool_call_id,
            action=action,
        )
        # One shot: no shared mutable task-container identity or exec state between readers.
        reader = DockerRunner(
            self.parent.config,
            self.parent.report,
            run_id,
            self.parent.client,
            self.parent.artifacts,
            readonly=True,
        )
        self.store.event(
            run_id,
            "investigation.read_intent",
            {
                "attempt_id": request.attempt_id,
                "tool_call_id": call.tool_call_id,
            },
        )
        try:
            identity = await reader.prepare_execution(request)
        except BaseException as exc:
            if reader.uncertain_launches:
                self.parent.uncertain_launches = True
                raise ExecutionUncertain("Read-only container creation was not confirmed") from exc
            raise
        try:
            self.store.event(run_id, "workspace.execution_created", identity.model_dump())
            if self.store.read_run(run_id).cancel_requested:
                raise CancellationRequested()
            return await reader.execute(request)
        except ExecutionUncertain as exc:
            if isinstance(exc.__cause__, asyncio.CancelledError):
                # DockerRunner reconciles an interrupted attach. Propagate cancellation only
                # if the final independent stop, identity check and removal below also succeed.
                raise exc.__cause__ from None
            raise
        finally:
            # Verify ownership and stop state even when Docker or the model is interrupted.
            try:
                await reader.result_committed(identity)
            except (Exception, asyncio.CancelledError) as exc:
                self.parent.uncertain_launches = True
                raise ExecutionUncertain(
                    "Read-only investigation cleanup was not confirmed"
                ) from exc
