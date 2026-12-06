"""Explicit live-model scheduling through the shared, strictly preflighted batch controller."""

from collections.abc import Callable
from typing import Literal

from pydantic import Field

from coding_harness.bootstrap import LiveModelSetup, build_live_run, prepare_live_model
from coding_harness.config import SandboxConfig
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.types import Run
from coding_harness.core.application import Application
from coding_harness.evaluation.batch import (
    BatchBlocker,
    BatchInput,
    BatchOutcome,
    BatchRejected,
    BatchRunner,
    BatchStatus,
    PreparedBatch,
)
from coding_harness.evaluation.live_batch import LiveBatch, LiveTrialInput, prepare_live_batch
from coding_harness.runtime.docker_client import DockerTransport
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport, docker_report
from coding_harness.runtime.run_setup import SetupRejected, load_setup
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import TrialRegistry


class LiveBatchResult(BatchOutcome):
    provider: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    model_requests_started: int = Field(ge=0)
    new_agent_model_requests_started: int = Field(ge=0)
    request_count_source: Literal["PERSISTED_DISPATCH_INTENTS"] = "PERSISTED_DISPATCH_INTENTS"


class LiveBatchRunner(BatchRunner[LiveBatch, LiveBatchResult]):
    def __init__(
        self,
        prepared: PreparedBatch[LiveBatch],
        *,
        probe: Callable[[SandboxConfig], DockerReport] = docker_report,
        client_factory: Callable[[TrialReference, Literal["agent", "grader"]], DockerTransport]
        | None = None,
    ) -> None:
        super().__init__(prepared, probe=probe, client_factory=client_factory)
        self._models: dict[str, LiveModelSetup] = {}

    def _result(
        self, status: BatchStatus, blockers: list[BatchBlocker] | None = None
    ) -> LiveBatchResult:
        outcome = self._outcome(status, blockers)
        allocated = set(self.agent_ids)
        return LiveBatchResult(
            **outcome.model_dump(),
            provider=self.prepared.definition.provider,
            model_requests_started=outcome.report.usage.model_requests_started,
            new_agent_model_requests_started=sum(
                trial.model_requests_started
                for trial in outcome.report.trials
                if trial.agent_run_id in allocated
            ),
        )

    def _refresh(self) -> PreparedBatch[LiveBatch]:
        p = self.prepared
        return prepare_live_batch(p.definition, p.fixtures, p.state_dir)

    def _live_reason(self, store: SQLiteStore, run_id: str) -> str | None:
        binding = next(
            b
            for b in TrialRegistry(store).bindings(self.prepared.definition.plan_id)
            if b.run_id == run_id and b.role == "agent"
        )
        item = next(
            i for i in self.prepared.definition.inputs if i.trial_id == binding.reference.trial_id
        )
        try:
            setup = load_setup(store, self.prepared.state_dir, run_id)
        except SetupRejected:
            return "LIVE_BATCH_EXISTING_SETUP_UNAVAILABLE"
        if (
            setup.provider != item.profile.provider
            or setup.config != item.config
            or setup.model_profile != item.profile
        ):
            return "LIVE_BATCH_EXISTING_PROFILE_MISMATCH"
        run, records = store.read_run(run_id), store.model_requests(run_id)
        started = max(
            run.model_turns,
            sum(
                e.kind in {"model.started", "investigation.model_started"}
                for e in store.events(run_id)
            ),
        )
        if len(records) != started or any(
            r.status != "SETTLED" or r.run_id != run_id or r.reservation.profile != item.profile
            for r in records
        ):
            return "LIVE_MODEL_LEDGER_REQUIRES_ATTENTION"
        return None

    def _existing_attention(self, store: SQLiteStore) -> bool:
        if super()._existing_attention(store):
            return True
        for binding in TrialRegistry(store).bindings(self.prepared.definition.plan_id):
            if binding.role != "agent":
                continue
            reason = self._live_reason(store, binding.run_id)
            if reason is not None:
                index = next(
                    i
                    for i, item in enumerate(self.items)
                    if item.trial_id == binding.reference.trial_id
                )
                self.items[index] = self.items[index].model_copy(
                    update={
                        "agent_run_id": binding.run_id,
                        "disposition": "ATTENTION",
                        "error_code": reason,
                    }
                )
                self.active_run_id = binding.run_id
                return True
        return False

    def _prepare_models(self, store: SQLiteStore) -> None:
        allocated = {
            b.reference.trial_id
            for b in TrialRegistry(store).bindings(self.prepared.definition.plan_id)
            if b.role == "agent"
        }
        # Resolve every prospective trial before allocating the first one. Captured immutable
        # settings are reused for this invocation; no later environment lookup can switch it.
        for item in self.prepared.definition.inputs:
            if item.trial_id in allocated:
                continue
            setup = prepare_live_model(item.config)
            if setup.planner.profile != item.profile:
                raise BatchRejected("LIVE_BATCH_MODEL_PROFILE_CHANGED")
            self._models[item.trial_id] = setup

    def _after_agent(self, store: SQLiteStore, run_id: str) -> None:
        reason = self._live_reason(store, run_id)
        if reason is not None:
            raise BatchRejected(reason)

    def _build_agent(
        self,
        item: BatchInput,
        reference: TrialReference,
        store: SQLiteStore,
        report: DockerReport,
        client: DockerTransport,
        on_created: Callable[[str], None],
    ) -> tuple[Application, Run, DockerWorkspace]:
        if not isinstance(item, LiveTrialInput):
            raise BatchRejected("LIVE_BATCH_INPUT_REQUIRED")
        setup = self._models[item.trial_id]
        if setup.planner.profile != item.profile:
            raise BatchRejected("LIVE_BATCH_MODEL_PROFILE_CHANGED")
        slot = next(s for s in self.prepared.record.plan.trials if s.trial_id == reference.trial_id)
        return build_live_run(
            self.prepared.state_dir,
            item.config,
            setup,
            self.prepared.fixtures / slot.fixture_id / "agent_visible",
            item.task,
            lambda _: None,
            store,
            report,
            client=client,
            trial=reference,
            on_created=on_created,
        )

    async def run(self) -> LiveBatchResult:
        try:
            return await super().run()
        finally:
            self._models.clear()
