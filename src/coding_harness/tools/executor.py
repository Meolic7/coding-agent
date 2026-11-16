from pydantic import ValidationError

from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain, HarnessError
from coding_harness.contracts.interfaces import PolicyEngine, Runner, StateStore, WorkspaceGuard
from coding_harness.contracts.types import (
    Decision,
    ErrorInfo,
    ExecutionRequest,
    PolicyContext,
    ProposedAction,
    ToolAttempt,
    ToolCall,
    ToolDefinition,
    ToolResult,
    action_hash,
    new_id,
)
from coding_harness.tools.schema import definitions, normalize


class Gateway:
    def __init__(
        self,
        runner: Runner,
        policy: PolicyEngine,
        store: StateStore,
        guard: WorkspaceGuard | None = None,
    ) -> None:
        if runner.workspace_guard_required and guard is None:
            raise ValueError("Docker execution requires a workspace guard")
        self.runner = runner
        self.policy = policy
        self.store = store
        self.guard = guard

    def definitions(self) -> list[ToolDefinition]:
        return definitions()

    def _raw_action(self, call: ToolCall) -> ProposedAction:
        return ProposedAction(
            tool_name=call.tool_name,
            arguments=call.arguments,
            arguments_hash=action_hash(call.tool_name, call.arguments),
        )

    async def execute(self, call: ToolCall, context: PolicyContext) -> ToolResult:
        error: ErrorInfo | None = None
        try:
            action = normalize(call.tool_name, call.arguments)
        except (ValidationError, ValueError, LookupError) as exc:
            action = self._raw_action(call)
            error = ErrorInfo(
                code="UNKNOWN_TOOL" if isinstance(exc, LookupError) else "INVALID_TOOL_ARGUMENTS",
                message="Tool name or arguments failed gateway validation",
                layer="tool",
            )
        decision = (
            self.policy.evaluate(action, context)
            if error is None
            else Decision(
                effect="DENY",
                reason_code=error.code,
                policy_revision=context.revision,
                action_hash=action.arguments_hash,
            )
        )
        if (
            action_hash(action.tool_name, action.arguments) != action.arguments_hash
            or decision.action_hash != action.arguments_hash
            or decision.policy_revision != context.revision
        ):
            raise ValueError("Policy decision binding mismatch")
        attempt_id = new_id("attempt")
        self.store.prepare_attempt(
            ToolAttempt(
                attempt_id=attempt_id,
                run_id=context.run_id,
                tool_call_id=call.tool_call_id,
                action=action,
                decision=decision,
                status="PREPARED",
            )
        )
        if decision.effect != "ALLOW":
            result = ToolResult(
                tool_call_id=call.tool_call_id,
                status="denied",
                error=error
                or ErrorInfo(
                    code=decision.reason_code,
                    message="Policy did not authorize the action",
                    layer="policy",
                ),
            )
        else:
            request = ExecutionRequest(
                run_id=context.run_id,
                attempt_id=attempt_id,
                tool_call_id=call.tool_call_id,
                action=action,
            )
            try:
                if action.tool_name == "run_command" and self.guard is not None:
                    await self.guard.check(context.run_id, attempt_id, "before")
                identity = await self.runner.prepare_execution(request)
            except HarnessError as exc:
                result = ToolResult(
                    tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                )
                self.store.finish_attempt(attempt_id, result)
                if exc.error.layer == "budget":
                    raise
                return result
            if action_hash(action.tool_name, action.arguments) != action.arguments_hash:
                raise ExecutionUncertain("Tool arguments changed after policy evaluation")
            try:
                self.store.start_attempt(attempt_id, identity)
            except CancellationRequested as exc:
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="not_executed",
                    error=exc.error,
                )
                self.store.finish_attempt(attempt_id, result)
                raise
            try:
                result = await self.runner.execute(request)
            except CancellationRequested as exc:
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="not_executed",
                    error=exc.error,
                )
            except HarnessError as exc:
                result = ToolResult(
                    tool_call_id=call.tool_call_id, status="failed", error=exc.error
                )
            except Exception as exc:
                raise ExecutionUncertain("Runner failed after execution intent") from exc
            if result.tool_call_id != call.tool_call_id:
                raise ExecutionUncertain("Runner returned a mismatched tool result")
        # If this fails, the prepared/started intent survives. Never replay automatically.
        self.store.finish_attempt(attempt_id, result)
        if decision.effect == "ALLOW":
            try:
                await self.runner.result_committed(identity)
            except Exception:
                # A stopped resource can remain for cleanup; the result is already authoritative.
                self.store.event(context.run_id, "cleanup.failed", {"attempt_id": attempt_id})
            if result.error is not None and result.error.layer == "budget":
                raise HarnessError(result.error)
            if action.tool_name == "run_command" and self.guard is not None:
                await self.guard.check(context.run_id, attempt_id, "after")
        return result

    def not_executed(self, call: ToolCall, context: PolicyContext, reason: str) -> None:
        action = self._raw_action(call)
        attempt_id = new_id("attempt")
        self.store.prepare_attempt(
            ToolAttempt(
                attempt_id=attempt_id,
                run_id=context.run_id,
                tool_call_id=call.tool_call_id,
                action=action,
                status="NOT_EXECUTED",
                decision=Decision(
                    effect="DENY",
                    reason_code=reason,
                    policy_revision=context.revision,
                    action_hash=action.arguments_hash,
                ),
            )
        )
        self.store.finish_attempt(
            attempt_id,
            ToolResult(
                tool_call_id=call.tool_call_id,
                status="not_executed",
                error=ErrorInfo(
                    code=reason,
                    message="Call was not scheduled",
                    layer="state" if reason == "CANCEL_REQUESTED" else "budget",
                ),
            ),
        )
