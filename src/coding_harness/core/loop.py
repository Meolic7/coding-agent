import asyncio

from coding_harness.contracts.errors import (
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
    model_failure_usage,
)
from coding_harness.contracts.interfaces import (
    ContextManager,
    ModelBudget,
    ModelProvider,
    RunFinalizer,
    StateStore,
    TextSink,
    ToolExecutor,
)
from coding_harness.contracts.types import (
    ErrorInfo,
    ModelRequest,
    PolicyContext,
    Run,
    RunStatus,
    StopReason,
    ToolCall,
    new_id,
)
from coding_harness.core.stream import collect_turn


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

    async def execute(self, run_id: str) -> Run:
        run = self.store.read_run(run_id)
        if run.status != RunStatus.RUNNING:
            raise ValueError("AgentLoop requires an active run controller")
        policy = PolicyContext(run_id=run_id, revision=run.policy_revision)
        pending: list[ToolCall] = []
        failures = 0
        active_tool = False
        active_model: str | None = None
        active_call: ToolCall | None = None
        try:
            async with asyncio.timeout(run.budget.max_active_seconds):
                while True:
                    run = self.store.read_run(run_id)
                    if run.cancel_requested:
                        raise CancellationRequested()
                    if run.model_turns >= run.budget.max_model_turns:
                        raise self._budget("MODEL_TURN_BUDGET")
                    messages = await self.context.build(run_id)
                    request = ModelRequest(
                        run_id=run_id,
                        model_turn_id=new_id("turn"),
                        messages=messages,
                        tools=self.tools.definitions(),
                    )
                    self.store.set_phase(run_id, "model")
                    if self.model_budget is None:
                        self.store.start_model(run_id, request.model_turn_id)
                    else:
                        reservation = self.model_budget.prepare(request)
                        self.store.start_model(run_id, request.model_turn_id, reservation)
                    try:
                        active_model = request.model_turn_id
                        message, usage, reason = await collect_turn(self.model, request, self.sink)
                    except HarnessError as exc:
                        self.store.record_model_failure(
                            run_id, request.model_turn_id, exc.error.code, exc.usage
                        )
                        active_model = None
                        raise
                    active_model = None
                    self.store.record_turn(message, usage)
                    pending = list(message.tool_calls)
                    self.store.check_model_budget(run_id)
                    if self.store.read_run(run_id).cancel_requested:
                        raise CancellationRequested()
                    if reason == StopReason.END:
                        self.store.set_phase(run_id, "finalizing")
                        if self.finalizer is not None:
                            await self.finalizer.finalize(run_id, message.content)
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
                            run_id, RunStatus.COMPLETED, phase="done", final_output=message.content
                        )
                    self.store.set_phase(run_id, "tools")
                    while pending:
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        if self.store.read_run(run_id).tool_calls >= run.budget.max_tool_calls:
                            raise self._budget("TOOL_CALL_BUDGET")
                        # Remove the active call before awaiting: failures must never replay it.
                        call = pending.pop(0)
                        active_call = call
                        active_tool = True
                        result = await self.tools.execute(call, policy)
                        active_tool = False
                        active_call = None
                        if self.store.read_run(run_id).cancel_requested:
                            raise CancellationRequested()
                        failures = failures + 1 if result.status != "succeeded" else 0
                        if failures >= run.budget.max_repeated_failures:
                            raise HarnessError(
                                ErrorInfo(
                                    code="REPEATED_TOOL_FAILURES",
                                    layer="tool",
                                    message="Repeated failures exceeded limit",
                                )
                            )
        except TimeoutError as exc:
            if active_model is not None:
                self.store.record_model_failure(
                    run_id, active_model, "ACTIVE_TIME_BUDGET", model_failure_usage(exc)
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
            )
        except CancellationRequested as exc:
            if active_call is not None and not any(
                attempt.tool_call_id == active_call.tool_call_id
                for attempt in self.store.attempts(run_id)
            ):
                self.tools.not_executed(active_call, policy, exc.error.code)
            return self._stop(run_id, policy, pending, exc.error, RunStatus.RECOVERY_REQUIRED)
        except HarnessError as exc:
            return self._stop(
                run_id,
                policy,
                pending,
                exc.error,
                RunStatus.BUDGET_EXCEEDED if exc.error.layer == "budget" else RunStatus.FAILED,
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
            )

    def _stop(
        self,
        run_id: str,
        policy: PolicyContext,
        pending: list[ToolCall],
        error: ErrorInfo,
        status: RunStatus,
    ) -> Run:
        for call in pending:
            self.tools.not_executed(call, policy, error.code)
        return self.store.transition(run_id, status, phase="stopped", error=error)

    @staticmethod
    def _budget(code: str) -> HarnessError:
        return HarnessError(ErrorInfo(code=code, layer="budget", message="Run budget exhausted"))
