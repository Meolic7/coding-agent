from coding_harness.contracts.interfaces import (
    ContextManager,
    LockFactory,
    ModelProvider,
    RunFinalizer,
    StateStore,
    TextSink,
    ToolExecutor,
)
from coding_harness.contracts.types import (
    Budget,
    Message,
    Run,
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
    ) -> None:
        self.store, self.lock_factory = store, lock_factory
        self.loop = AgentLoop(model, context, tools, store, sink, finalizer)

    def create_demo(self, task: str, budget: Budget, model_hash: str) -> Run:
        session = Session(session_id=new_id("session"), project_id=content_hash("simulated-demo"))
        self.store.create_session(session)
        run = Run(
            run_id=new_id("run"),
            session_id=session.session_id,
            task_text=task,
            execution_mode="simulated",
            model_config_hash=model_hash,
            budget=budget,
        )
        self.store.create_run(run)
        self.store.append_message(Message(run_id=run.run_id, role="user", content=task))
        return run

    async def execute(self, run_id: str) -> RunSummary:
        with self.lock_factory(run_id):
            await self.loop.execute(run_id)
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
