import asyncio
from typing import Literal

from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain, HarnessError
from coding_harness.contracts.interfaces import (
    ContextManager,
    ExternalTools,
    LockFactory,
    ModelBudget,
    ModelProvider,
    RunCanceller,
    RunFinalizer,
    RunPreparer,
    RunStopHandler,
    StateStore,
    TextSink,
    ToolExecutor,
)
from coding_harness.contracts.types import (
    Budget,
    DeliveryCheck,
    ErrorInfo,
    Message,
    Run,
    RunCancellation,
    RunStatus,
    RunSummary,
    Session,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.core.loop import AgentLoop

type Continuation = Literal["approval", "recovery"] | None


class Application:
    def __init__(
        self,
        model: ModelProvider,
        context: ContextManager,
        tools: ToolExecutor,
        store: StateStore,
        lock_factory: LockFactory,
        sink: TextSink,
        finalizer: RunFinalizer | None = None,
        preparer: RunPreparer | None = None,
        stop_handler: RunStopHandler | None = None,
        canceller: RunCanceller | None = None,
        model_budget: ModelBudget | None = None,
        approval_preparer: RunPreparer | None = None,
        recovery_preparer: RunPreparer | None = None,
    ) -> None:
        self.store, self.lock_factory = store, lock_factory
        self.loop = AgentLoop(model, context, tools, store, sink, finalizer, model_budget)
        self.preparer = preparer
        self.approval_preparer = approval_preparer
        self.recovery_preparer = recovery_preparer
        self.stop_handler = stop_handler
        self.canceller = canceller
        self.external: ExternalTools | None = None
        self.cancel_monitor_failed = False

    def create_demo(self, task: str, budget: Budget, model_hash: str) -> Run:
        return self.initialize_run(
            self.store, task, budget, model_hash, content_hash("simulated-demo"), "simulated"
        )

    @staticmethod
    def initialize_run(
        store: StateStore,
        task: str,
        budget: Budget,
        model_hash: str,
        project_id: str,
        execution_mode: Literal["simulated", "docker"],
        purpose: Literal["agent", "grader"] = "agent",
        policy_revision: str = "m0-workspace-v1",
        parent: Run | None = None,
        vision_profile_hash: str | None = None,
    ) -> Run:
        if parent:
            session = store.read_session(parent.session_id)
            if session.project_id != project_id:
                raise ValueError("SESSION_PROJECT_MISMATCH")
        else:
            session = Session(session_id=new_id("session"), project_id=project_id)
            store.create_session(session)
        run = Run(
            run_id=new_id("run"),
            session_id=session.session_id,
            parent_run_id=parent.run_id if parent else None,
            vision_profile_hash=vision_profile_hash,
            inherit_session_history=parent is not None,
            task_text=task,
            execution_mode=execution_mode,
            purpose=purpose,
            policy_revision=policy_revision,
            model_config_hash=model_hash,
            budget=budget,
        )
        store.create_run(run)
        store.append_message(Message(run_id=run.run_id, role="user", content=task))
        return run

    async def execute(self, run_id: str) -> RunSummary:
        return await self._execute(run_id, continuation=None)

    async def continue_approval(self, run_id: str) -> RunSummary:
        """Explicitly continue a checked pending tool batch with the caller's trusted adapters."""
        return await self._execute(run_id, continuation="approval")

    async def continue_recovered(self, run_id: str) -> RunSummary:
        return await self._execute(run_id, continuation="recovery")

    async def _execute(self, run_id: str, *, continuation: Continuation) -> RunSummary:
        with self.lock_factory(run_id):
            initial = self.store.read_run(run_id)
            if initial.status == RunStatus.CREATED and initial.cancel_requested:
                unexpected = bool(self.store.attempts(run_id)) or any(
                    event.kind.startswith("workspace.") or event.kind == "run.started"
                    for event in self.store.events(run_id)
                )
                self.store.record_cancel(
                    RunCancellation(
                        run_id=run_id,
                        stopped=not unexpected,
                        cleanup_status="INCOMPLETE" if unexpected else "NOT_REQUIRED",
                        blockers=["UNEXPECTED_RESOURCE_RECORDS"] if unexpected else [],
                    )
                )
                return self.summary(run_id)
            if continuation == "approval":
                if self.approval_preparer is not None:
                    async with asyncio.timeout(30):
                        await self.approval_preparer.prepare(run_id)
                self.store.begin_approval_continuation(run_id, utc_now())
            elif continuation == "recovery":
                if self.recovery_preparer is None:
                    raise ValueError("Recovery continuation requires a trusted preparer")
                async with asyncio.timeout(60):
                    await self.recovery_preparer.prepare(run_id)
            else:
                self.store.transition(
                    run_id,
                    RunStatus.RUNNING,
                    phase="preparing" if self.preparer is not None else "model",
                )
            self.cancel_monitor_failed = False
            controller = asyncio.create_task(self._execute_steps(run_id, continuation=continuation))
            monitor = asyncio.create_task(self._watch_cancel(run_id, controller))
            try:
                await controller
                current = self.store.read_run(run_id)
                if current.cancel_requested and current.status in {
                    RunStatus.RUNNING,
                    RunStatus.RECOVERY_REQUIRED,
                }:
                    try:
                        async with asyncio.timeout(30):
                            await asyncio.shield(monitor)
                    except TimeoutError:
                        self.cancel_monitor_failed = True
                        monitor.cancel()
                        await asyncio.gather(monitor, return_exceptions=True)
                    report = await self._coordinate_cancel(run_id)
                    if report.run_id != run_id:
                        raise ValueError("Cancellation report binding mismatch")
                    self.store.record_cancel(report)
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                if not controller.done():
                    controller.cancel()
                    await asyncio.gather(controller, return_exceptions=True)
            stopped = self.store.read_run(run_id)
            if self.stop_handler is not None and stopped.status not in {
                RunStatus.COMPLETED,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.CANCELLED,
                RunStatus.WAITING_APPROVAL,
            }:
                try:
                    await self.stop_handler.stopped(run_id, stopped.status, stopped.error)
                except Exception as exc:
                    self.store.event(
                        run_id,
                        "artifact.export_failed",
                        {
                            "reason": "STOPPED_ARTIFACTS_FAILED",
                            "detail": f"{type(exc).__name__}: {exc}"[:500],
                        },
                    )
            if self.stop_handler is not None and stopped.status in {
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.BUDGET_EXCEEDED,
                RunStatus.CANCELLED,
            }:
                await self.stop_handler.cleanup_stopped_containers(run_id)
        return self.summary(run_id)

    async def _execute_steps(self, run_id: str, *, continuation: Continuation) -> None:
        if self.preparer is not None and continuation is None:
            try:
                async with asyncio.timeout(240):
                    await self.preparer.prepare(run_id)
            except CancellationRequested as exc:
                self.store.transition(
                    run_id, RunStatus.RECOVERY_REQUIRED, phase="preparing", error=exc.error
                )
                return
            except HarnessError as exc:
                self.store.transition(run_id, RunStatus.FAILED, phase="preparing", error=exc.error)
                return
            except (Exception, asyncio.CancelledError) as exc:
                code = (
                    "PREPARATION_UNCERTAIN"
                    if isinstance(exc, (ExecutionUncertain, asyncio.CancelledError, TimeoutError))
                    else "PREPARATION_FAILED"
                )
                self.store.transition(
                    run_id,
                    RunStatus.RECOVERY_REQUIRED,
                    phase="preparing",
                    error=ErrorInfo(
                        code=code,
                        layer="environment",
                        message="Inspect preparation before retrying",
                    ),
                )
                return
        try:
            if self.external:
                try:
                    async with asyncio.timeout(
                        min(90, self.store.read_run(run_id).budget.max_active_seconds)
                    ):
                        await self.external.open()
                except Exception:
                    self.store.transition(
                        run_id,
                        RunStatus.FAILED,
                        error=ErrorInfo(
                            code="MCP_CONNECTION_FAILED",
                            layer="environment",
                            message="Configured MCP service unavailable",
                        ),
                    )
                    return
            await self.loop.execute(
                run_id,
                approval_continuation=continuation == "approval",
                recovery_continuation=continuation == "recovery",
            )
        finally:
            if self.external:
                await self.external.close()

    async def _watch_cancel(self, run_id: str, controller: asyncio.Task[None]) -> None:
        try:
            while not controller.done():
                run = self.store.read_run(run_id)
                if run.cancel_requested:
                    if run.phase == "model":
                        controller.cancel()
                    if self.canceller is not None:
                        await self.canceller.request_cancel(run_id)
                    return
                await asyncio.sleep(0.05)
        except Exception:
            self.cancel_monitor_failed = True
            controller.cancel()

    async def _coordinate_cancel(self, run_id: str) -> RunCancellation:
        try:
            if self.cancel_monitor_failed:
                raise ExecutionUncertain("Cancellation monitor failed")
            async with asyncio.timeout(30):
                if self.canceller is not None:
                    await self.canceller.request_cancel(run_id)
                    return await self.canceller.confirm_cancel(run_id)
                if self.store.read_run(run_id).execution_mode == "simulated":
                    return RunCancellation(
                        run_id=run_id,
                        stopped=True,
                        cleanup_status="NOT_REQUIRED",
                    )
        except (Exception, asyncio.CancelledError):
            pass
        return RunCancellation(
            run_id=run_id,
            stopped=False,
            cleanup_status="INCOMPLETE",
            blockers=["EXECUTION_STOP_OR_RPC_UNCONFIRMED"],
        )

    def summary(self, run_id: str) -> RunSummary:
        run = self.store.read_run(run_id)
        return RunSummary(
            run=run,
            usage=self.store.usages(run_id),
            messages=self.store.messages(run_id),
            attempts=self.store.attempts(run_id),
            model_requests=self.store.model_requests(run_id),
            delivery_check=DeliveryCheck.from_events(self.store.events(run_id))
            if run.execution_mode == "docker"
            else None,
            verification="SIMULATED_NOT_GRADED"
            if run.execution_mode == "simulated"
            else "NOT_GRADED",
        )
