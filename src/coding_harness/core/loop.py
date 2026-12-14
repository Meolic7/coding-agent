import asyncio
import time
from collections.abc import Callable
from decimal import Decimal, localcontext

from coding_harness.contracts.errors import (
    MODEL_REPAIR_HINTS,
    ApprovalRejected,
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
    ToolApprovalRequired,
    model_failure_usage,
)
from coding_harness.contracts.history import partition_history, pending_tool_calls
from coding_harness.contracts.interfaces import (
    ContextManager,
    ModelBudget,
    ModelProvider,
    RunFinalizer,
    StateStore,
    TextSink,
    ToolExecutor,
)
from coding_harness.contracts.tool_failures import ToolFailureStreak
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelRequest,
    PolicyContext,
    Run,
    RunStatus,
    StopReason,
    ToolCall,
    new_id,
)
from coding_harness.core.active_clock import ActiveClock, active_timeout
from coding_harness.core.stream import InvalidToolJSON, collect_turn
from coding_harness.tools.hooks import StopHook

PARALLEL_READ_TOOLS = frozenset({"list_files", "read_file", "search", "repo_map", "workspace_diff"})


class AgentLoop:
    def __init__(
        self,
        model: ModelProvider,
        context: ContextManager,
        tools: ToolExecutor,
        store: StateStore,
        sink: TextSink,
        finalizer: RunFinalizer | None = None,
        model_budget: ModelBudget | None = None,
    ) -> None:
        self.model, self.context, self.tools = model, context, tools
        self.store, self.sink = store, sink
        self.finalizer = finalizer
        self.model_budget = model_budget
        self.stop_hooks: tuple[StopHook, ...] = ()
        self.max_stop_hook_retries = 2

    async def execute(
        self,
        run_id: str,
        *,
        approval_continuation: bool = False,
        recovery_continuation: bool = False,
    ) -> Run:
        run = self.store.read_run(run_id)
        if run.status != RunStatus.RUNNING:
            raise ValueError("AgentLoop requires an active run controller")
        policy = PolicyContext(run_id=run_id, revision=run.policy_revision)
        pending: list[ToolCall] = []
        failures = run.repeated_tool_failures
        streak = ToolFailureStreak()
        if failures:
            for attempt in reversed(self.store.attempts(run_id)):
                if attempt.result is not None:
                    streak.record(attempt.action, attempt.result)
                    break
            streak.count = failures
        base_elapsed = run.active_seconds_elapsed
        started = time.monotonic()
        waiting_call_id = run.approval_checkpoint.tool_call_id if run.approval_checkpoint else None

        clock: ActiveClock | None = None

        def elapsed() -> float:
            return base_elapsed + time.monotonic() - started - (clock.excluded if clock else 0)

        active_tool = False
        active_model: str | None = None
        active_call: ToolCall | None = None
        saved_final: str | None = None
        model_failures = 0
        try:
            if approval_continuation:
                _, pending = pending_tool_calls(self.store.messages(run_id), run_id)
            elif recovery_continuation:
                history = self.store.messages(run_id)
                groups, pending = partition_history(history, run_id)
                for previous in reversed(history):
                    if previous.role != "user" or previous.model_turn_id is None:
                        break
                    model_failures += 1
                last = groups[-1][0]
                if last.role == "assistant" and not last.tool_calls:
                    saved_final = last.content
            remaining = run.budget.max_active_seconds - base_elapsed
            if remaining <= 0:
                raise self._budget("ACTIVE_TIME_BUDGET")
            async with active_timeout(remaining) as clock:
                if saved_final is not None:
                    self.store.check_model_budget(run_id)
                    if not await self._retry_before_stop(
                        run_id, saved_final
                    ) and not self.store.take_instructions(run_id, finishing=True):
                        return await self._complete(run_id, saved_final, elapsed, failures)
                while True:
                    run = self.store.read_run(run_id)
                    if run.cancel_requested:
                        raise CancellationRequested()
                    if not pending:
                        if run.model_turns >= run.budget.max_model_turns:
                            raise self._budget("MODEL_TURN_BUDGET")
                        self.store.set_phase(run_id, "model")
                        self.store.take_instructions(run_id)
                        messages = await self.context.build(run_id)
                        # Synchronous context work can finish before asyncio delivers a timeout.
                        if elapsed() >= run.budget.max_active_seconds:
                            raise self._budget("ACTIVE_TIME_BUDGET")
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        request = ModelRequest(
                            run_id=run_id,
                            model_turn_id=new_id("turn"),
                            messages=messages,
                            tools=self.tools.definitions(),
                        )
                        output_cap = 0
                        if self.model_budget is None:
                            self.store.start_model(run_id, request.model_turn_id)
                        else:
                            plan_turn = getattr(self.model_budget, "plan_turn", None)
                            if plan_turn is None:
                                reservation = self.model_budget.prepare(request)
                            else:
                                request, reservation = plan_turn(
                                    request,
                                    self.store,
                                    getattr(self.context, "last_input_tokens", None),
                                )
                            output_cap = reservation.outputs
                            self.store.start_model(run_id, request.model_turn_id, reservation)
                        try:
                            active_model = request.model_turn_id
                            message, usage, reason = await collect_turn(
                                self.model, request, self.sink, max_output_tokens=output_cap
                            )
                        except HarnessError as exc:
                            correction = None
                            if isinstance(exc, InvalidToolJSON) or (
                                exc.error.code in MODEL_REPAIR_HINTS
                                and (
                                    exc.error.retryable
                                    or exc.error.code == "PROVIDER_STREAM_INTERRUPTED"
                                )
                            ):
                                model_failures += 1
                                if model_failures < run.budget.max_repeated_failures:
                                    if isinstance(exc, InvalidToolJSON):
                                        correction = exc.feedback(request)
                                    else:
                                        hint = MODEL_REPAIR_HINTS[exc.error.code]
                                        correction = Message(
                                            run_id=run_id,
                                            role="user",
                                            model_turn_id=request.model_turn_id,
                                            content=f"运行反馈（{exc.error.code}）：{hint}\n"
                                            "上一轮的工具调用均未执行。保留更早已完成的工作。",
                                        )
                            self.store.record_model_failure(
                                run_id,
                                request.model_turn_id,
                                exc.error.code,
                                exc.usage,
                                correction=correction,
                            )
                            active_model = None
                            if correction is not None:
                                if exc.error.layer == "model":
                                    await asyncio.sleep(min(2 ** (model_failures - 1), 8))
                                continue
                            raise
                        active_model = None
                        model_failures = 0
                        self.store.record_turn(message, usage)
                        pending = list(message.tool_calls)
                        self.store.check_model_budget(run_id)
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        if reason == StopReason.END:
                            if await self._retry_before_stop(run_id, message.content):
                                continue
                            if self.store.take_instructions(run_id, finishing=True):
                                continue
                            return await self._complete(run_id, message.content, elapsed, failures)
                    self.store.set_phase(run_id, "tools")
                    while pending:
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        resuming_call = pending[0].tool_call_id == waiting_call_id
                        used_calls = self.store.read_run(run_id).tool_calls
                        if not resuming_call and used_calls >= run.budget.max_tool_calls:
                            raise self._budget("TOOL_CALL_BUDGET")
                        execute_parallel = getattr(self.tools, "execute_parallel", None)
                        can_parallel = getattr(self.tools, "can_execute_parallel", None)
                        if (
                            not resuming_call
                            and execute_parallel is not None
                            and can_parallel is not None
                            and failures < run.budget.max_repeated_failures - 1
                        ):
                            limit = min(
                                run.budget.max_tool_calls - used_calls,
                                run.budget.max_parallel_reads,
                            )
                            batch: list[ToolCall] = []
                            batch_tools = PARALLEL_READ_TOOLS
                            if pending[0].tool_name == "delegate_task":
                                batch_tools = frozenset({"delegate_task"})
                                limit = min(2, limit)
                            for candidate in pending[:limit]:
                                if (
                                    candidate.tool_name not in batch_tools
                                    or candidate.tool_call_id == waiting_call_id
                                ):
                                    break
                                batch.append(candidate)
                            if len(batch) >= 2 and can_parallel(batch, policy):
                                del pending[: len(batch)]
                                active_tool = True
                                results = await execute_parallel(batch, policy)
                                active_tool = False
                                if self.store.read_run(run_id).cancel_requested:
                                    raise CancellationRequested()
                                for batch_call, batch_result in zip(batch, results, strict=True):
                                    failures = streak.record(batch_call, batch_result)
                                    if failures >= run.budget.max_repeated_failures:
                                        raise HarnessError(
                                            ErrorInfo(
                                                code="REPEATED_TOOL_FAILURES",
                                                layer="tool",
                                                message="Repeated failures exceeded limit",
                                            )
                                        )
                                continue
                        # Remove the active call before awaiting: failures must never replay it.
                        call = pending.pop(0)
                        active_call = call
                        active_tool = True
                        if resuming_call:
                            result = await self.tools.continue_approval(call, policy)
                            waiting_call_id = None
                        else:
                            result = await self.tools.execute(call, policy)
                        active_tool = False
                        active_call = None
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        failures = streak.record(call, result)
                        if failures >= run.budget.max_repeated_failures:
                            raise HarnessError(
                                ErrorInfo(
                                    code="REPEATED_TOOL_FAILURES",
                                    layer="tool",
                                    message="Repeated failures exceeded limit",
                                )
                            )
        except ToolApprovalRequired as exc:
            try:
                return self.store.pause_tool_approval(
                    run_id, exc.attempt_id, exc.approval, elapsed(), failures
                )
            except CancellationRequested as cancelled:
                if active_call is not None:
                    self.tools.not_executed(active_call, policy, cancelled.error.code)
                return self._stop(
                    run_id,
                    policy,
                    pending,
                    cancelled.error,
                    RunStatus.RECOVERY_REQUIRED,
                    elapsed(),
                    failures,
                )
        except ApprovalRejected as exc:
            self.store.event(run_id, "approval.continuation_refused", {"error_code": exc.code})
            return self.store.return_to_approval_wait(run_id, elapsed())
        except TimeoutError as exc:
            if active_model is not None:
                self.store.record_model_failure(
                    run_id, active_model, "ACTIVE_TIME_BUDGET", model_failure_usage(exc)
                )
            if active_call is not None and active_call.tool_name in {
                "investigate",
                "request_dependency",
            }:
                active_tool = not any(
                    a.tool_call_id == active_call.tool_call_id and a.result is not None
                    for a in self.store.attempts(run_id)
                )
            return self._stop(
                run_id,
                policy,
                pending,
                ErrorInfo(
                    code="EXECUTION_UNCERTAIN",
                    layer="state",
                    message="Timed out during a tool; inspect before continuing",
                )
                if active_tool
                else self._budget("ACTIVE_TIME_BUDGET").error,
                RunStatus.RECOVERY_REQUIRED if active_tool else RunStatus.BUDGET_EXCEEDED,
                elapsed(),
                failures,
            )
        except CancellationRequested as exc:
            if active_call is not None:
                matches = [
                    attempt
                    for attempt in self.store.attempts(run_id)
                    if attempt.tool_call_id == active_call.tool_call_id
                ]
                if not matches or (
                    matches[0].status == "PREPARED"
                    and matches[0].decision.effect == "ASK"
                    and matches[0].execution_identity is None
                    and matches[0].approval_id is None
                ):
                    self.tools.not_executed(active_call, policy, exc.error.code)
            return self._stop(
                run_id, policy, pending, exc.error, RunStatus.RECOVERY_REQUIRED, elapsed(), failures
            )
        except HarnessError as exc:
            return self._stop(
                run_id,
                policy,
                pending,
                exc.error,
                RunStatus.BUDGET_EXCEEDED if exc.error.layer == "budget" else RunStatus.FAILED,
                elapsed(),
                failures,
            )
        except (ExecutionUncertain, asyncio.CancelledError) as exc:
            if active_model is not None:
                self.store.record_model_failure(
                    run_id,
                    active_model,
                    "CONTROLLER_INTERRUPTED",
                    model_failure_usage(exc),
                )
            return self._stop(
                run_id,
                policy,
                pending,
                ErrorInfo(
                    code="EXECUTION_UNCERTAIN",
                    layer="state",
                    message="Controller interrupted; reconcile execution before continuing",
                ),
                RunStatus.RECOVERY_REQUIRED,
                elapsed(),
                failures,
            )

    async def _retry_before_stop(self, run_id: str, output: str) -> bool:
        if not self.stop_hooks:
            return False
        run = self.store.read_run(run_id)
        retries = sum(
            e.kind == "hook.stop" and e.payload.get("decision") == "retry"
            for e in self.store.events(run_id)
        )
        room = retries < self.max_stop_hook_retries and run.model_turns < run.budget.max_model_turns
        records = (
            self.store.model_requests(run_id)
            if run.budget.max_total_tokens is not None or run.budget.max_cost_usd is not None
            else []
        )
        if run.budget.max_total_tokens is not None:
            spent = sum(r.accounted_tokens for r in records)
            room = room and spent < run.budget.max_total_tokens
        if run.budget.max_cost_usd is not None:
            with localcontext() as context:
                context.prec = 60
                spent_cost = sum(
                    (Decimal(r.accounted_cost_usd or "0") for r in records), Decimal(0)
                )
                room = room and spent_cost < Decimal(run.budget.max_cost_usd)
        for hook in self.stop_hooks:
            try:
                async with asyncio.timeout(5):
                    decision = await hook.before_stop(run_id, output)
            except Exception:
                self.store.event(
                    run_id, "hook.stop", {"hook": hook.name, "decision": "unavailable"}
                )
                continue
            retry = room and not decision.allow_stop
            self.store.event(
                run_id,
                "hook.stop",
                {
                    "hook": hook.name,
                    "decision": "retry" if retry else "allow" if decision.allow_stop else "limit",
                },
            )
            if retry:
                self.store.append_message(
                    Message(
                        run_id=run_id,
                        role="user",
                        content="Runtime verification: " + decision.feedback,
                    )
                )
                return True
        return False

    async def _complete(
        self, run_id: str, output: str, elapsed: Callable[[], float], failures: int
    ) -> Run:
        run = self.store.read_run(run_id)
        if run.cancel_requested:
            raise CancellationRequested()
        if self.finalizer is not None:
            await self.finalizer.finalize(run_id, output)
        elif run.execution_mode == "docker":
            raise HarnessError(
                ErrorInfo(
                    code="FINALIZER_REQUIRED",
                    layer="environment",
                    message="Docker runs require change export",
                )
            )
        if self.store.read_run(run_id).cancel_requested:
            raise CancellationRequested()
        return self.store.transition(
            run_id,
            RunStatus.COMPLETED,
            phase="done",
            final_output=output,
            active_seconds_elapsed=elapsed(),
            repeated_tool_failures=failures,
        )

    def _stop(
        self,
        run_id: str,
        policy: PolicyContext,
        pending: list[ToolCall],
        error: ErrorInfo,
        status: RunStatus,
        active_seconds_elapsed: float,
        repeated_failures: int,
    ) -> Run:
        for call in pending:
            self.tools.not_executed(call, policy, error.code)
        return self.store.transition(
            run_id,
            status,
            phase="stopped",
            error=error,
            active_seconds_elapsed=active_seconds_elapsed,
            repeated_tool_failures=repeated_failures,
        )

    @staticmethod
    def _budget(code: str) -> HarnessError:
        return HarnessError(ErrorInfo(code=code, layer="budget", message="Run budget exhausted"))
