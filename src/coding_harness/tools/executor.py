import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from coding_harness.contracts.dependencies import RequestDependency
from coding_harness.contracts.errors import (
    ApprovalRejected,
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
    ToolApprovalRequired,
)
from coding_harness.contracts.interfaces import (
    ExternalTools,
    PolicyEngine,
    ResultCapture,
    Runner,
    StateStore,
    ToolApprovalBinder,
    WorkspaceGuard,
)
from coding_harness.contracts.recovery import CapturedResult
from coding_harness.contracts.types import (
    Decision,
    ErrorInfo,
    ExecutionIdentity,
    ExecutionRequest,
    PolicyContext,
    ProposedAction,
    ToolAttempt,
    ToolCall,
    ToolDefinition,
    ToolResult,
    action_hash,
    approval_operation,
    new_id,
    tool_operation_id,
)
from coding_harness.policy.approvals import ApprovalService
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.hooks import PostToolUseHook, PreToolDecision, PreToolUseHook
from coding_harness.tools.progress import ToolProgress
from coding_harness.tools.ptc import read_program
from coding_harness.tools.schema import (
    ReadProgram,
    RequestedEdit,
    definitions,
    normalize,
    validation_feedback,
)
from coding_harness.tools.verification import (
    GUIDANCE,
    command_failed,
    command_label,
    failed_executions,
    limit_reason,
    missing_dependency,
)

if TYPE_CHECKING:
    from coding_harness.core.investigations import Investigations
    from coding_harness.core.subagents import Subagents
    from coding_harness.runtime.dependency_approval import DependencyApproval
    from coding_harness.runtime.vision import VisualReviewer


def _diagnostic(result: ToolResult) -> str:
    if result.status != "failed":
        return ""
    if result.error:
        return result.error.code
    output = result.stderr_preview.strip() or result.stdout_preview.strip()
    return next(
        (
            line.strip()
            for line in reversed(output.splitlines())
            if any(ch.isalpha() for ch in line)
        ),
        "",
    )


def _budget_feedback(store: StateStore, run_id: str, result: ToolResult) -> ToolResult:
    run = store.read_run(run_id)
    if run.tool_calls == 1:
        result = result.model_copy(
            update={"data": {**result.data, "verification_guidance": GUIDANCE}}
        )
    turns = run.budget.max_model_turns - run.model_turns
    calls = run.budget.max_tool_calls - run.tool_calls
    available: dict[str, JsonValue] = {
        "model_turns_remaining": turns,
        "tool_calls_remaining": calls,
    }
    near_limit = turns <= 3 or calls <= 3
    past_half_budget = run.model_turns >= 6 and run.model_turns * 2 >= run.budget.max_model_turns
    records = (
        store.model_requests(run_id)
        if run.budget.max_total_tokens is not None or run.budget.max_cost_usd is not None
        else []
    )
    if run.budget.max_total_tokens is not None and records:
        used_tokens = sum(r.accounted_tokens for r in records)
        balance = run.budget.max_total_tokens - used_tokens
        available["tokens_remaining"] = max(0, balance)
        near_limit |= balance <= 3 * records[-1].accounted_tokens
        past_half_budget |= run.model_turns >= 6 and used_tokens * 2 >= run.budget.max_total_tokens
    if run.budget.max_cost_usd is not None and records:
        with localcontext() as context:
            context.prec = 60
            spent_cost = sum((Decimal(r.accounted_cost_usd or "0") for r in records), Decimal(0))
            cap_cost = Decimal(run.budget.max_cost_usd)
            remaining_cost = max(Decimal(0), cap_cost - spent_cost)
            last_cost = Decimal(records[-1].accounted_cost_usd or "0")
            formatted = format(remaining_cost, "f")
            available["cost_usd_remaining"] = (
                formatted.rstrip("0").rstrip(".") if "." in formatted else formatted
            )
            if last_cost > 0:
                near_limit |= remaining_cost <= 3 * last_cost
            past_half_budget |= run.model_turns >= 6 and spent_cost * 2 >= cap_cost
    convergence_nudge = False
    if past_half_budget and not near_limit:
        attempts = store.attempts(run_id)
        edited = any(
            a.action.tool_name == "edit_file" and a.status == "SUCCEEDED" for a in attempts
        )
        already_nudged = any(
            a.result is not None
            and isinstance(prior_budget := a.result.data.get("run_budget"), dict)
            and "convergence_guidance" in prior_budget
            for a in attempts
        )
        if not edited and not already_nudged:
            convergence_nudge = True
            available["convergence_guidance"] = (
                "Half of the run budget has been used without modifying any workspace files. "
                "If the task requires code changes, settle on your strongest hypothesis, make the "
                "targeted edit now, and verify it before the remaining budget runs out. "
                "If the task is read-only, answer concisely now."
            )
    if not near_limit and not convergence_nudge and "progress_hint" not in result.data:
        return result
    if near_limit:
        available["guidance"] = (
            "Prioritize the smallest check that demonstrates the requested behavior. "
            "When the result is supported, finish. "
            "Report any incomplete work or blocked verification."
        )
    return result.model_copy(update={"data": {**result.data, "run_budget": available}})


def _repeated_command_feedback(
    action: ProposedAction, result: ToolResult, attempts: list[ToolAttempt]
) -> ToolResult:
    diagnostic = _diagnostic(result)
    if not diagnostic:
        return result
    for attempt in reversed(attempts):
        previous = attempt.action
        if previous.tool_name == "edit_file" and attempt.status == "SUCCEEDED":
            break
        if previous.tool_name != "run_command" or attempt.result is None:
            continue
        if previous.arguments.get("cwd") != action.arguments.get("cwd"):
            continue
        if attempt.status == "SUCCEEDED" and previous.arguments == action.arguments:
            break
        if (
            attempt.result.exit_code == result.exit_code
            and _diagnostic(attempt.result) == diagnostic
        ):
            return result.model_copy(
                update={
                    "data": {
                        **result.data,
                        "repeated_diagnostic": {
                            "previous_tool_call_id": attempt.tool_call_id,
                            "diagnostic_excerpt": diagnostic[:240],
                            "guidance": (
                                "Retry only after a relevant change or to test a new hypothesis. "
                                "Otherwise report the changes made and the blocked check."
                            ),
                        },
                    }
                }
            )
    return result


class FileReadRequired(ValueError):
    """The call omitted a version and the model has no matching read in its history."""


PARALLEL_READ_TOOLS = frozenset({"list_files", "read_file", "search", "repo_map", "workspace_diff"})


@dataclass
class _ParallelSlot:
    call: ToolCall
    attempt_id: str
    action: ProposedAction
    request: ExecutionRequest | None = None
    identity: ExecutionIdentity | None = None
    result: ToolResult | None = None


class Gateway:
    def __init__(
        self,
        runner: Runner,
        policy: PolicyEngine,
        store: StateStore,
        guard: WorkspaceGuard | None = None,
        approval_binder: ToolApprovalBinder | None = None,
        approval_service: ApprovalService | None = None,
        result_capture: ResultCapture | None = None,
        dependency_approval: "DependencyApproval | None" = None,
        investigations: "Investigations | None" = None,
        compact_results: CompactResults | None = None,
        external: ExternalTools | None = None,
        subagents: "Subagents | None" = None,
        background_processes: bool = False,
        persistent_shell: bool = False,
        code_intelligence: bool = False,
        command_timeout_limit: int = 60,
        pre_tool_hooks: Sequence[PreToolUseHook] = (),
        planning: bool = False,
        post_tool_hooks: Sequence[PostToolUseHook] = (),
        read_only_ptc: bool = False,
        request_dependency: bool = False,
        visual_tools: tuple[str, ...] = (),
        reviewer: "VisualReviewer | None" = None,
    ) -> None:
        if runner.workspace_guard_required and guard is None:
            raise ValueError("Docker execution requires a workspace guard")
        self.runner = runner
        self.policy = policy
        self.store = store
        self.compact_results = compact_results
        self.planning = planning
        self.code_intelligence = code_intelligence
        self.read_only_ptc = read_only_ptc
        self.background_processes = background_processes
        self.persistent_shell = persistent_shell
        self.command_timeout_limit = command_timeout_limit
        self.external = external
        self.subagents = subagents
        self.pre_tool_hooks = tuple(pre_tool_hooks)
        self._warnings: dict[str, list[str]] = {}
        self.post_tool_hooks = tuple(post_tool_hooks)
        self.progress = ToolProgress()
        self.guard = guard
        self.approval_binder = approval_binder
        self.result_capture = result_capture
        self.dependency_approval = dependency_approval
        self.request_dependency = request_dependency and dependency_approval is not None
        self.visual_tools = visual_tools
        self.reviewer = reviewer
        if dependency_approval is not None:
            dependency_approval.explicit_enabled = self.request_dependency
        self.investigations = investigations
        self.approvals = approval_service or ApprovalService(store)
        if self.approvals.store is not store:
            raise ValueError("Approval state must use the gateway store")

    def _finish(
        self, call: ToolCall, attempt_id: str, result: ToolResult, *, batch_reads: int = 1
    ) -> None:
        if warnings := self._warnings.pop(attempt_id, None):
            result = result.model_copy(update={"data": {**result.data, "hook_warnings": warnings}})
        if self.compact_results is None:
            self.store.finish_attempt(attempt_id, result)
        else:
            self.store.finish_attempt(
                attempt_id,
                result,
                observation=self.compact_results.present(call, result, batch_reads=batch_reads),
            )

    def definitions(self) -> list[ToolDefinition]:
        tools = definitions(
            persistent_shell=self.persistent_shell,
            command_timeout_limit=self.command_timeout_limit,
            background_processes=self.background_processes,
            code_intelligence=self.code_intelligence,
            read_only_ptc=self.read_only_ptc,
            subagents=self.subagents is not None,
            desktop_checks=self.dependency_approval is not None,
            visual_tools=self.visual_tools,
            vision=self.reviewer is not None,
            request_dependency=self.request_dependency,
            investigations=self.investigations is not None,
            planning=self.planning,
        )

        return tools + (self.external.definitions() if self.external else [])

    def _raw_action(self, call: ToolCall) -> ProposedAction:
        return ProposedAction(
            tool_name=call.tool_name,
            arguments=call.arguments,
            arguments_hash=action_hash(call.tool_name, call.arguments),
        )

    def _resolve_action(
        self, call: ToolCall, context: PolicyContext, *, approved: ProposedAction | None = None
    ) -> ProposedAction:
        args = call.arguments
        if self.external and (
            call.tool_name.startswith("mcp__") or call.tool_name == "search_tools"
        ):
            try:
                return self.external.normalize(call.tool_name, args)
            except ValueError:
                raise LookupError("Invalid MCP arguments") from None
        if context.revision == "plan-only-v1" and call.tool_name in {"edit_file", "run_command"}:
            return self._raw_action(call)
        if call.tool_name == "edit_file" and args.get("operation", "replace") == "replace":
            edit = RequestedEdit.model_validate(args)
            version: JsonValue = edit.expected_hash
            if version is None:
                # Resume against the reviewed version, even if newer evidence has arrived.
                version = (
                    approved.arguments.get("expected_hash")
                    if approved
                    else self.store.latest_file_hash(context.run_id, edit.path)
                )
                if not isinstance(version, str):
                    raise FileReadRequired(edit.path)
            args = {**args, "operation": "replace", "expected_hash": version}
        return normalize(
            call.tool_name,
            args,
            visual_tools=self.visual_tools,
            request_dependency=self.request_dependency,
            background_processes=self.background_processes,
            code_intelligence=self.code_intelligence,
            read_only_ptc=self.read_only_ptc,
            subagents=self.subagents is not None,
            investigations=self.investigations is not None,
            planning=self.planning,
        )

    async def execute(self, call: ToolCall, context: PolicyContext) -> ToolResult:
        error: ErrorInfo | None = None
        try:
            action = self._resolve_action(call, context)
        except FileReadRequired as exc:
            action = self._raw_action(call)
            error = ErrorInfo(
                code="EDIT_REQUIRES_READ",
                layer="tool",
                retryable=True,
                message=f"Read {exc} with read_file, then retry the edits.",
            )
        except (ValidationError, LookupError) as exc:
            action = self._raw_action(call)
            error = ErrorInfo(
                code="UNKNOWN_TOOL" if isinstance(exc, LookupError) else "INVALID_TOOL_ARGUMENTS",
                message=(
                    validation_feedback(call.tool_name, exc)
                    if isinstance(exc, ValidationError)
                    else "Choose an available tool: "
                    + ", ".join(t.name for t in self.definitions())
                ),
                retryable=True,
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
        if decision.effect == "ASK" and self.approval_binder is not None:
            operation_id = tool_operation_id(context.run_id, call.tool_call_id)
            try:
                binding = await self.approval_binder.bind(context.run_id, operation_id, action)
                if (
                    binding.run_id != context.run_id
                    or binding.operation_id != operation_id
                    or binding.operation != approval_operation(action.tool_name)
                ):
                    raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
                approval = self.approvals.new_request(action, decision, binding)
            except HarnessError as exc:
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(
                        tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                    ),
                )
                raise
            except (ApprovalRejected, ValueError):
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="denied",
                    error=ErrorInfo(
                        code="APPROVAL_BINDING_REJECTED",
                        layer="policy",
                        message="Approval scope could not be bound",
                    ),
                )
                self._finish(call, attempt_id, result)
                return result
            raise ToolApprovalRequired(attempt_id, approval)
        if decision.effect != "ALLOW":
            result = ToolResult(
                tool_call_id=call.tool_call_id,
                status="denied",
                data={"validation_turn_id": call.model_turn_id} if error is not None else {},
                error=error
                or ErrorInfo(
                    code="APPROVAL_CONTEXT_REQUIRED"
                    if decision.effect == "ASK"
                    else decision.reason_code,
                    message="当前处于只读规划模式，请完成调研并输出结构化实施计划后结束"
                    if decision.reason_code == "PLAN_MODE_READONLY"
                    else "Policy did not authorize the action",
                    layer="policy",
                ),
            )
            self._finish(call, attempt_id, result)
            return result
        if denial := await self._before_tool(attempt_id, action, call, context):
            return denial
        if action.tool_name == "update_plan" and self.planning:
            try:
                self.store.start_attempt(attempt_id)
            except CancellationRequested as exc:
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(
                        tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                    ),
                )
                raise
            result = ToolResult(
                tool_call_id=call.tool_call_id, status="succeeded", data=action.arguments
            )
            self._finish(call, attempt_id, result)
            return result
        if action.tool_name == "investigate" and self.investigations is not None:
            try:
                self.store.start_attempt(attempt_id)
            except CancellationRequested as exc:
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(
                        tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                    ),
                )
                raise
            try:
                result = await self.investigations.execute(
                    call.model_copy(update={"arguments": action.arguments}), context
                )
            except asyncio.CancelledError:
                # All readers have joined. Unconfirmed Docker cleanup raises ExecutionUncertain.
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(
                        tool_call_id=call.tool_call_id,
                        status="cancelled",
                        error=ErrorInfo(
                            code="INVESTIGATION_INTERRUPTED",
                            layer="tool",
                            message="The read-only investigation was interrupted.",
                        ),
                    ),
                )
                raise
            except CancellationRequested as exc:
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(tool_call_id=call.tool_call_id, status="cancelled", error=exc.error),
                )
                raise
            self._finish(call, attempt_id, result)
            return result
        return await self._execute_allowed(attempt_id, action, call, context)

    def can_execute_parallel(self, calls: Sequence[ToolCall], context: PolicyContext) -> bool:
        if self.pre_tool_hooks:
            return False
        delegates = (
            self.subagents is not None
            and len(calls) == 2
            and all(c.tool_name == "delegate_task" for c in calls)
        )
        if (
            len(calls) < 2
            or not delegates
            and any(call.tool_name not in PARALLEL_READ_TOOLS for call in calls)
        ):
            return False
        for call in calls:
            try:
                action = self._resolve_action(call, context)
            except (ValidationError, FileReadRequired, LookupError):
                continue
            if self.policy.evaluate(action, context).effect == "ASK":
                return False
        return True

    async def execute_parallel(
        self, calls: Sequence[ToolCall], context: PolicyContext
    ) -> list[ToolResult]:
        if self.pre_tool_hooks:
            return [await self.execute(call, context) for call in calls]
        if len(calls) <= 1:
            return [await self.execute(calls[0], context)] if calls else []
        self.store.event(
            context.run_id,
            "tool.parallel_batch",
            {
                "batch_id": new_id("batch"),
                "model_turn_id": calls[0].model_turn_id,
                "tool_call_ids": [call.tool_call_id for call in calls],
                "size": len(calls),
            },
        )
        slots: list[_ParallelSlot] = []
        runnable: list[_ParallelSlot] = []
        for call in calls:
            error: ErrorInfo | None = None
            try:
                action = self._resolve_action(call, context)
            except FileReadRequired as exc:
                action = self._raw_action(call)
                error = ErrorInfo(
                    code="EDIT_REQUIRES_READ",
                    layer="tool",
                    retryable=True,
                    message=f"Read {exc} with read_file, then retry the edits.",
                )
            except (ValidationError, LookupError) as exc:
                action = self._raw_action(call)
                error = ErrorInfo(
                    code="UNKNOWN_TOOL"
                    if isinstance(exc, LookupError)
                    else "INVALID_TOOL_ARGUMENTS",
                    message=(
                        validation_feedback(call.tool_name, exc)
                        if isinstance(exc, ValidationError)
                        else "Choose an available tool: "
                        + ", ".join(t.name for t in self.definitions())
                    ),
                    retryable=True,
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
                slots.append(
                    _ParallelSlot(
                        call=call,
                        attempt_id=attempt_id,
                        action=action,
                        result=ToolResult(
                            tool_call_id=call.tool_call_id,
                            status="denied",
                            data={"validation_turn_id": call.model_turn_id}
                            if error is not None
                            else {},
                            error=error
                            or ErrorInfo(
                                code="APPROVAL_CONTEXT_REQUIRED"
                                if decision.effect == "ASK"
                                else decision.reason_code,
                                message="Policy did not authorize the action",
                                layer="policy",
                            ),
                        ),
                    )
                )
                continue
            request = ExecutionRequest(
                run_id=context.run_id,
                attempt_id=attempt_id,
                tool_call_id=call.tool_call_id,
                action=action,
            )
            try:
                if self.subagents and action.tool_name == "delegate_task":
                    self.store.start_attempt(attempt_id)
                    slot = _ParallelSlot(
                        call=call, attempt_id=attempt_id, action=action, request=request
                    )
                    slots.append(slot)
                    runnable.append(slot)
                    continue
                identity = await self.runner.prepare_execution(request)
            except HarnessError as exc:
                not_exec = ToolResult(
                    tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                )
                slots.append(
                    _ParallelSlot(
                        call=call,
                        attempt_id=attempt_id,
                        action=action,
                        result=not_exec,
                    )
                )
                if exc.error.layer == "budget":
                    self._finish(call, attempt_id, not_exec)
                    raise
                continue
            if action_hash(action.tool_name, action.arguments) != action.arguments_hash:
                raise ExecutionUncertain("Tool arguments changed after policy evaluation")
            try:
                self.store.start_attempt(attempt_id, identity)
            except CancellationRequested as exc:
                self._finish(
                    call,
                    attempt_id,
                    ToolResult(
                        tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                    ),
                )
                raise
            slot = _ParallelSlot(
                call=call,
                attempt_id=attempt_id,
                action=action,
                request=request,
                identity=identity,
            )
            slots.append(slot)
            runnable.append(slot)

        async def _run_slot(slot: _ParallelSlot) -> ToolResult:
            assert slot.request is not None
            try:
                if self.store.read_run(context.run_id).cancel_requested:
                    raise CancellationRequested()
                if self.subagents and slot.action.tool_name == "delegate_task":
                    res = await self._delegate(slot.call, context)
                else:
                    res = await self.runner.execute(slot.request)
                if self.store.read_run(context.run_id).cancel_requested:
                    raise CancellationRequested()
            except (CancellationRequested, ExecutionUncertain):
                raise
            except HarnessError as exc:
                return ToolResult(
                    tool_call_id=slot.call.tool_call_id, status="failed", error=exc.error
                )
            except Exception as exc:
                raise ExecutionUncertain("Runner failed after execution intent") from exc
            if res.tool_call_id != slot.call.tool_call_id:
                raise ExecutionUncertain("Runner returned a mismatched tool result")
            return res

        tasks = [asyncio.create_task(_run_slot(slot)) for slot in runnable]
        try:
            outcomes = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        for slot, outcome in zip(runnable, outcomes, strict=True):
            assert isinstance(outcome, ToolResult)
            slot.result = outcome

        final_results: list[ToolResult] = []
        budget_error: ErrorInfo | None = None
        batch_reads = sum(
            slot.action.tool_name == "read_file"
            and not slot.action.arguments.get("read_ref")
            and slot.result is not None
            and slot.result.status == "succeeded"
            for slot in runnable
        )
        for slot in slots:
            assert slot.result is not None
            result = slot.result
            if slot.identity is None:
                self._finish(slot.call, slot.attempt_id, result)
                final_results.append(result)
                continue
            for hook in self.post_tool_hooks:
                try:
                    async with asyncio.timeout(10):
                        updated = await hook.after_tool(slot.action, result, context)
                except Exception:
                    continue
                if updated is not result:
                    payload: dict[str, object] = {
                        "hook": hook.name,
                        "attempt_id": slot.attempt_id,
                        "tool_call_id": slot.call.tool_call_id,
                        "tool_name": slot.action.tool_name,
                    }
                    if isinstance(diagnostic := updated.data.get("syntax_check"), dict):
                        payload["syntax_check"] = {
                            k: diagnostic[k] for k in ("status", "line") if k in diagnostic
                        }
                    self.store.event(context.run_id, "hook.post_tool", payload)
                    result = updated
            result = self.progress.observe(
                context.run_id, slot.call.model_turn_id, slot.action, result
            )
            result = _budget_feedback(self.store, context.run_id, result)
            capture = self.result_capture
            captured = (
                capture is not None
                and slot.identity.backend == "docker"
                and result.status in {"succeeded", "failed"}
                and result.error is None
                and not result.truncated
                and capture.save(
                    CapturedResult(
                        identity=slot.identity,
                        arguments_hash=slot.action.arguments_hash,
                        result=result,
                    )
                )
            )
            self._finish(slot.call, slot.attempt_id, result, batch_reads=batch_reads)
            if captured and capture is not None:
                capture.discard(slot.identity)
            try:
                await self.runner.result_committed(slot.identity)
            except Exception:
                self.store.event(context.run_id, "cleanup.failed", {"attempt_id": slot.attempt_id})
            final_results.append(result)
            if budget_error is None and result.error is not None and result.error.layer == "budget":
                budget_error = result.error
        if budget_error is not None:
            raise HarnessError(budget_error)
        return final_results

    async def continue_approval(self, call: ToolCall, context: PolicyContext) -> ToolResult:
        run = self.store.read_run(context.run_id)
        checkpoint = run.approval_checkpoint
        if (
            checkpoint is None
            or checkpoint.tool_call_id != call.tool_call_id
            or run.status.value != "RUNNING"
        ):
            raise ApprovalRejected("APPROVAL_CHECKPOINT_MISMATCH")
        attempts = [
            attempt
            for attempt in self.store.attempts(context.run_id)
            if attempt.attempt_id == checkpoint.attempt_id
        ]
        grants = [
            grant
            for grant in self.store.approvals(context.run_id)
            if grant.approval_id == checkpoint.approval_id
        ]
        if len(attempts) != 1 or len(grants) != 1:
            raise ApprovalRejected("APPROVAL_CHECKPOINT_MISSING")
        attempt, grant = attempts[0], grants[0]
        try:
            action = self._resolve_action(call, context, approved=attempt.action)
        except (ValidationError, FileReadRequired, LookupError) as exc:
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH") from exc
        if (
            action != attempt.action
            or attempt.status != "PREPARED"
            or attempt.execution_identity is not None
            or attempt.approval_id is not None
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        decision = self.policy.evaluate(action, context)
        if (
            decision.action_hash != action.arguments_hash
            or decision.policy_revision != context.revision
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        self.store.event(context.run_id, "policy.revalidated", decision.model_dump())
        if grant.decision == "DENIED" or decision.effect == "DENY":
            result = ToolResult(
                tool_call_id=call.tool_call_id,
                status="denied",
                error=ErrorInfo(
                    code="APPROVAL_DENIED" if grant.decision == "DENIED" else "POLICY_DENIED",
                    layer="policy",
                    message="The pending action was not authorized",
                ),
            )
            self._finish(call, attempt.attempt_id, result)
            return result
        if self.approval_binder is None:
            raise ApprovalRejected("APPROVAL_CONTEXT_REQUIRED")
        try:
            binding = await self.approval_binder.bind(context.run_id, grant.operation_id, action)
        except HarnessError as exc:
            self._finish(
                call,
                attempt.attempt_id,
                ToolResult(tool_call_id=call.tool_call_id, status="not_executed", error=exc.error),
            )
            raise
        if action_hash(action.tool_name, action.arguments) != action.arguments_hash:
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        self.store.authorize_tool_approval(
            context.run_id, attempt.attempt_id, binding, decision, self.approvals.clock()
        )
        if denial := await self._before_tool(attempt.attempt_id, action, call, context):
            return denial
        return await self._execute_allowed(attempt.attempt_id, action, call, context)

    async def _before_tool(
        self,
        attempt_id: str,
        action: ProposedAction,
        call: ToolCall,
        context: PolicyContext,
        *,
        parent: str | None = None,
    ) -> ToolResult | None:
        for hook in self.pre_tool_hooks:
            try:
                async with asyncio.timeout(5):
                    decision = await hook.before_tool(
                        action.model_copy(deep=True), context.model_copy(deep=True)
                    )
            except Exception:
                decision = PreToolDecision(
                    effect="deny", code="HOOK_FAILED", reason="Pre-tool check unavailable"
                )
            self.store.event(
                context.run_id,
                "hook.pre_tool",
                {"attempt_id": attempt_id, "hook": hook.name[:64], "decision": decision.effect},
            )
            if decision.effect == "deny":
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="denied",
                    error=ErrorInfo(
                        code=decision.code,
                        layer="policy",
                        message=decision.reason or "Blocked by pre-tool hook",
                    ),
                )
                if parent is None:
                    self._finish(call, attempt_id, result)
                return result
            if decision.effect == "warn":
                self._warnings.setdefault(parent or attempt_id, []).append(
                    decision.reason or decision.code
                )
                self.store.event(
                    context.run_id,
                    "hook.warning",
                    {"attempt_id": attempt_id, "code": decision.code},
                )
        return None

    async def _after_tool(
        self, attempt_id: str, action: ProposedAction, result: ToolResult, context: PolicyContext
    ) -> ToolResult:
        for hook in self.post_tool_hooks:
            try:
                async with asyncio.timeout(10):
                    updated = await hook.after_tool(action, result, context)
            except Exception:
                continue
            if updated is not result:
                payload: dict[str, object] = {
                    "hook": hook.name,
                    "attempt_id": attempt_id,
                    "tool_call_id": result.tool_call_id,
                    "tool_name": action.tool_name,
                }
                if isinstance(diagnostic := updated.data.get("syntax_check"), dict):
                    payload["syntax_check"] = {
                        k: diagnostic[k] for k in ("status", "line") if k in diagnostic
                    }
                self.store.event(context.run_id, "hook.post_tool", payload)
                result = updated
        return result

    async def _ptc_step(
        self, parent: str, turn_id: str, action: ProposedAction, context: PolicyContext
    ) -> ToolResult:
        # No recursion, external tools or command runner. Validate even derived paths.
        if action.tool_name not in {"search", "read_file"}:
            raise ValueError("Unsupported read operation")
        call = ToolCall(
            tool_call_id=new_id("call"),
            model_turn_id=turn_id,
            tool_name=action.tool_name,
            arguments=action.arguments,
        )
        child = new_id("attempt")
        decision = self.policy.evaluate(action, context)
        if decision.effect != "ALLOW":
            self.store.event(
                context.run_id,
                "ptc.denied",
                {
                    "parent_attempt_id": parent,
                    "tool_name": action.tool_name,
                    "decision": decision.model_dump(),
                },
            )
            raise HarnessError(
                ErrorInfo(
                    code=decision.reason_code,
                    layer="policy",
                    message="The read step was not authorized.",
                )
            )
        denial = await self._before_tool(child, action, call, context, parent=parent)
        if denial is not None:
            assert denial.error is not None
            raise HarnessError(denial.error)
        self.store.start_ptc_tool(parent, child, action, decision)
        request = ExecutionRequest(
            run_id=context.run_id, attempt_id=child, tool_call_id=call.tool_call_id, action=action
        )
        event: dict[str, object] = {
            "parent_attempt_id": parent,
            "attempt_id": child,
            "tool_name": action.tool_name,
            "status": "uncertain",
        }
        try:
            identity = await self.runner.prepare_execution(request)
            self.store.event(context.run_id, "workspace.execution_created", identity.model_dump())
            try:
                if self.store.read_run(context.run_id).cancel_requested:
                    raise CancellationRequested()
                if action_hash(action.tool_name, action.arguments) != decision.action_hash:
                    raise ExecutionUncertain("Read step changed after authorization")
                result = await self.runner.execute(request)
            finally:
                await self.runner.result_committed(identity)
            if result.tool_call_id != call.tool_call_id:
                raise ExecutionUncertain("Mismatched read result")
            result = await self._after_tool(child, action, result, context)
            event.update(status=result.status, artifact_refs=result.artifact_refs)
            if result.status == "cancelled":
                raise CancellationRequested()
            if result.status != "succeeded" or result.error is not None:
                raise HarnessError(
                    result.error
                    or ErrorInfo(
                        code="PTC_READ_FAILED", message="Workspace read failed.", layer="tool"
                    )
                )
            return result
        except HarnessError as exc:
            event.update(
                status="cancelled" if isinstance(exc, CancellationRequested) else "failed",
                error_code=exc.error.code,
            )
            raise
        except ExecutionUncertain:
            raise
        except Exception as exc:
            raise ExecutionUncertain("Could not confirm read execution or cleanup") from exc
        finally:
            self.store.event(context.run_id, "ptc.finished", event)

    async def _read_ptc(
        self, attempt_id: str, action: ProposedAction, call: ToolCall, context: PolicyContext
    ) -> ToolResult:
        readonly = context.model_copy(update={"profile": "readonly"})

        async def read(step: ProposedAction) -> ToolResult:
            return await self._ptc_step(attempt_id, call.model_turn_id, step, readonly)

        try:
            self.store.start_attempt(attempt_id)
        except CancellationRequested as exc:
            self._finish(
                call,
                attempt_id,
                ToolResult(tool_call_id=call.tool_call_id, status="not_executed", error=exc.error),
            )
            raise
        try:
            result = await read_program(
                call.tool_call_id, ReadProgram.model_validate(action.arguments), read
            )
        except HarnessError as exc:
            result = ToolResult(
                tool_call_id=call.tool_call_id,
                error=exc.error,
                status="cancelled" if isinstance(exc, CancellationRequested) else "failed",
            )
            self._finish(call, attempt_id, result)
            if isinstance(exc, CancellationRequested) or exc.error.layer == "budget":
                raise
            return result
        result = await self._after_tool(attempt_id, action, result, context)
        result = _budget_feedback(self.store, context.run_id, result)
        self._finish(call, attempt_id, result)
        return result

    async def _delegate(self, call: ToolCall, context: PolicyContext) -> ToolResult:
        assert self.subagents is not None
        try:
            result = await self.subagents.execute(call, context)
        except (CancellationRequested, ExecutionUncertain):
            raise
        except (ValueError, OSError):
            result = ToolResult(
                tool_call_id=call.tool_call_id,
                status="failed",
                error=ErrorInfo(
                    code="SUBAGENT_FAILED",
                    layer="tool",
                    message="Subagent workspace or candidate unavailable.",
                ),
            )
        except HarnessError as exc:
            result = ToolResult(tool_call_id=call.tool_call_id, status="failed", error=exc.error)
        return result

    async def _request_dependency(
        self, attempt_id: str, action: ProposedAction, call: ToolCall, context: PolicyContext
    ) -> ToolResult:
        # The control plane owns the approval and build. Never send this to a task worker.
        assert self.request_dependency and self.dependency_approval is not None
        params = RequestDependency.model_validate(action.arguments)
        try:
            self.store.start_attempt(attempt_id)
        except CancellationRequested as exc:
            self._finish(
                call,
                attempt_id,
                ToolResult(tool_call_id=call.tool_call_id, status="not_executed", error=exc.error),
            )
            raise
        try:
            data = await self.dependency_approval.request_packages(
                list(params.packages), params.reason
            )
        except (asyncio.CancelledError, CancellationRequested) as exc:
            self._finish(
                call,
                attempt_id,
                ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="cancelled",
                    error=exc.error
                    if isinstance(exc, CancellationRequested)
                    else ErrorInfo(
                        code="DEPENDENCY_INTERRUPTED",
                        layer="environment",
                        message="Sandbox dependency request interrupted.",
                    ),
                ),
            )
            raise
        status = data["status"]
        result = ToolResult(
            tool_call_id=call.tool_call_id,
            status="succeeded"
            if status == "ready"
            else "denied"
            if status == "skipped"
            else "failed",
            data=data,
            error=None
            if status == "ready"
            else ErrorInfo(
                code=f"DEPENDENCY_{str(status).upper()}",
                layer="environment",
                message=str(data["message"]),
            ),
        )
        result = await self._after_tool(attempt_id, action, result, context)
        self._finish(call, attempt_id, result)
        return result

    async def _execute_allowed(
        self, attempt_id: str, action: ProposedAction, call: ToolCall, context: PolicyContext
    ) -> ToolResult:
        if action.tool_name == "request_dependency":
            return await self._request_dependency(attempt_id, action, call, context)
        if self.read_only_ptc and action.tool_name == "read_ptc":
            return await self._read_ptc(attempt_id, action, call, context)
        if self.subagents and action.tool_name in {"delegate_task", "apply_subagent_patch"}:
            self.store.start_attempt(attempt_id)
            result = await self._delegate(call, context)
            self._finish(call, attempt_id, result)
            return result
        if self.external and (
            action.tool_name.startswith("mcp__") or action.tool_name == "search_tools"
        ):
            self.store.start_attempt(attempt_id)
            try:
                result = await self.external.invoke(action, call.tool_call_id)
            except ValueError:
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="failed",
                    error=ErrorInfo(
                        code="MCP_TOOL_FAILED",
                        layer="tool",
                        message="MCP service reported a failure",
                    ),
                )
            self._finish(call, attempt_id, result)
            return result
        dependencies = self.dependency_approval
        if dependencies is not None:
            await dependencies.initialize()
            if action.tool_name == "browser" or (
                action.tool_name == "background_process"
                and action.arguments.get("action") == "start"
            ):
                try:
                    await dependencies.before_retry(action, [])
                except CancellationRequested as exc:
                    self._finish(
                        call,
                        attempt_id,
                        ToolResult(
                            tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                        ),
                    )
                    raise
        failures = 0
        if action.tool_name == "run_command":
            limit = self.store.read_run(context.run_id).budget.max_repeated_failures
            attempts = self.store.attempts(context.run_id)
            failures = failed_executions(action, attempts)
            if dependencies is not None and failures < limit:
                try:
                    note = await dependencies.before_retry(action, attempts)
                except CancellationRequested as exc:
                    self._finish(
                        call,
                        attempt_id,
                        ToolResult(
                            tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
                        ),
                    )
                    raise
                if note:
                    result = ToolResult(
                        tool_call_id=call.tool_call_id,
                        status="not_executed",
                        data={"verification_stop": note, "verification_guidance": GUIDANCE},
                    )
                    self._finish(call, attempt_id, result)
                    return result
            if failures >= limit:
                blocked = limit_reason(action, failures)
                result = ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="not_executed",
                    error=ErrorInfo(code="VERIFICATION_RETRY_LIMIT", layer="tool", message=blocked),
                    data={"verification_stop": blocked, "verification_guidance": GUIDANCE},
                )
                self._finish(call, attempt_id, result)
                return result
        request = ExecutionRequest(
            run_id=context.run_id,
            attempt_id=attempt_id,
            tool_call_id=call.tool_call_id,
            action=action,
        )
        try:
            if action.tool_name in {"run_command", "browser"} and self.guard is not None:
                await self.guard.check(context.run_id, attempt_id, "before")
            identity = await self.runner.prepare_execution(request)
        except HarnessError as exc:
            result = ToolResult(
                tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
            )
            self._finish(call, attempt_id, result)
            if exc.error.layer == "budget":
                raise
            return result
        if action_hash(action.tool_name, action.arguments) != action.arguments_hash:
            raise ExecutionUncertain("Tool arguments changed after policy evaluation")
        try:
            self.store.start_attempt(attempt_id, identity)
        except CancellationRequested as exc:
            result = ToolResult(
                tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
            )
            self._finish(call, attempt_id, result)
            raise
        try:
            result = await self.runner.execute(request)
        except CancellationRequested as exc:
            result = ToolResult(
                tool_call_id=call.tool_call_id, status="not_executed", error=exc.error
            )
        except HarnessError as exc:
            result = ToolResult(tool_call_id=call.tool_call_id, status="failed", error=exc.error)
        except Exception as exc:
            raise ExecutionUncertain("Runner failed after execution intent") from exc
        if result.tool_call_id != call.tool_call_id:
            raise ExecutionUncertain("Runner returned a mismatched tool result")
        if (
            action.tool_name == "edit_file"
            and action.arguments.get("operation") == "replace"
            and result.error
            and result.error.code == "FILE_CONFLICT"
        ):
            result = result.model_copy(
                update={
                    "error": result.error.model_copy(
                        update={
                            "retryable": True,
                            "message": (
                                "File version changed. Use read_file on the current path, "
                                "then retry the edits."
                            ),
                        }
                    )
                }
            )
        if action.tool_name == "run_command" and result.status == "failed":
            result = _repeated_command_feedback(action, result, attempts)
            dependency = missing_dependency(action, result)
            reason: str | None = None
            # A configured one-failure budget is fail-fast, including after recovery.
            streak_after = failed_executions(action, attempts, current=result)
            if failures and streak_after >= limit and command_failed(result):
                reason = limit_reason(action, streak_after)
            elif dependency:
                reason = (
                    f"缺少依赖 {dependency}，依赖它的检查尚未验证。命令：{command_label(action)}"
                )
            if reason:
                result = result.model_copy(
                    update={
                        "data": {
                            **result.data,
                            "verification_stop": reason,
                            "verification_guidance": GUIDANCE,
                        }
                    }
                )
        if (
            action.tool_name == "edit_file"
            and result.status == "succeeded"
            and action.arguments.get("operation") in ("replace", "update")
            and result.data.get("content_hash") == action.arguments["expected_hash"]
        ):
            result = result.model_copy(
                update={
                    "data": {
                        **result.data,
                        "changed": False,
                        "guidance": "File content is unchanged. If the intended change is already "
                        "present, verify it. Otherwise supply a different replacement.",
                    }
                }
            )
        result = await self._after_tool(attempt_id, action, result, context)
        if (
            action.tool_name in self.visual_tools
            and self.reviewer
            and result.status == "succeeded"
            and result.artifact_refs
            and not self.store.read_run(context.run_id).cancel_requested
        ):
            result = await self.reviewer.review(
                context.run_id, str(action.arguments.get("question", "")), result
            )
        result = self.progress.observe(context.run_id, call.model_turn_id, action, result)
        result = _budget_feedback(self.store, context.run_id, result)
        if dependencies is not None:
            result = dependencies.feedback(action, result)
        capture = self.result_capture
        captured = (
            capture is not None
            and identity.backend == "docker"
            and result.status in {"succeeded", "failed"}
            and result.error is None
            and not result.truncated
            and capture.save(
                CapturedResult(
                    identity=identity, arguments_hash=action.arguments_hash, result=result
                )
            )
        )
        self._finish(call, attempt_id, result)
        if captured and capture is not None:
            capture.discard(identity)
        try:
            await self.runner.result_committed(identity)
        except Exception:
            self.store.event(context.run_id, "cleanup.failed", {"attempt_id": attempt_id})
        if result.error is not None and result.error.layer == "budget":
            raise HarnessError(result.error)
        if action.tool_name in {"run_command", "browser"} and self.guard is not None:
            await self.guard.check(context.run_id, attempt_id, "after")
        if dependencies is not None:
            dependencies.finished(result)
        return result

    def not_executed(self, call: ToolCall, context: PolicyContext, reason: str) -> None:
        existing = [
            attempt
            for attempt in self.store.attempts(context.run_id)
            if attempt.tool_call_id == call.tool_call_id
        ]
        if existing:
            attempt = existing[0]
            if (
                attempt.status != "PREPARED"
                or attempt.decision.effect != "ASK"
                or attempt.execution_identity is not None
                or attempt.result is not None
                or attempt.approval_id is not None
            ):
                raise ExecutionUncertain("Cannot replace a possibly executed tool result")
            self._finish(
                call,
                attempt.attempt_id,
                ToolResult(
                    tool_call_id=call.tool_call_id,
                    status="not_executed",
                    error=ErrorInfo(
                        code=reason,
                        message="Pending approval action was not scheduled",
                        layer="state" if reason == "CANCEL_REQUESTED" else "budget",
                    ),
                ),
            )
            return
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
        self._finish(
            call,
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
