import asyncio
from typing import Literal

from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.interfaces import (
    ContextManager,
    LockFactory,
    ModelProvider,
    RunFinalizer,
    RunPreparer,
    RunStopHandler,
    StateStore,
    TextSink,
    ToolExecutor,
)
from coding_harness.contracts.types import (
    Budget,
    ErrorInfo,
    Message,
    Run,
    RunStatus,
    RunSummary,
    Session,
    content_hash,
    new_id,
)
from coding_harness.core.loop import AgentLoop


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
    ) -> None:
        self.store, self.lock_factory = store, lock_factory
        self.loop = AgentLoop(model, context, tools, store, sink, finalizer)
        self.preparer = preparer
        self.stop_handler = stop_handler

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
    ) -> Run:
        session = Session(session_id=new_id("session"), project_id=project_id)
        store.create_session(session)
        run = Run(
            run_id=new_id("run"),
            session_id=session.session_id,
            task_text=task,
            execution_mode=execution_mode,
            model_config_hash=model_hash,
            budget=budget,
        )
        store.create_run(run)
        store.append_message(Message(run_id=run.run_id, role="user", content=task))
        return run

    async def execute(self, run_id: str) -> RunSummary:
        with self.lock_factory(run_id):
            self.store.transition(
                run_id,
                RunStatus.RUNNING,
                phase="preparing" if self.preparer is not None else "model",
            )
            if self.preparer is not None:
                try:
                    async with asyncio.timeout(120):
                        await self.preparer.prepare(run_id)
                except HarnessError as exc:
                    self.store.transition(
                        run_id, RunStatus.FAILED, phase="preparing", error=exc.error
                    )
                    return self.summary(run_id)
                except (Exception, asyncio.CancelledError) as exc:
                    code = (
                        "PREPARATION_UNCERTAIN"
                        if isinstance(
                            exc, (ExecutionUncertain, asyncio.CancelledError, TimeoutError)
                        )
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
                    return self.summary(run_id)
            await self.loop.execute(run_id)
            stopped = self.store.read_run(run_id)
            if self.stop_handler is not None and stopped.status not in {
                RunStatus.COMPLETED,
                RunStatus.RECOVERY_REQUIRED,
            }:
                try:
                    await self.stop_handler.stopped(run_id, stopped.status, stopped.error)
                except Exception:
                    self.store.event(
                        run_id, "artifact.export_failed", {"reason": "STOPPED_ARTIFACTS_FAILED"}
                    )
        return self.summary(run_id)

    def summary(self, run_id: str) -> RunSummary:
        run = self.store.read_run(run_id)
        return RunSummary(
            run=run,
            usage=self.store.usages(run_id),
            messages=self.store.messages(run_id),
            attempts=self.store.attempts(run_id),
            verification="SIMULATED_NOT_GRADED"
            if run.execution_mode == "simulated"
            else "NOT_GRADED",
        )
