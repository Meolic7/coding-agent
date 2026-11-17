"""Recovery coordinates observations; it never resubmits tool actions."""

import asyncio

from coding_harness.contracts.errors import RecoveryNotAllowed
from coding_harness.contracts.interfaces import LockFactory, RecoveryBackend, StateStore
from coding_harness.contracts.recovery import RecoveryDecision
from coding_harness.contracts.types import RecoveryReport, RunStatus


class RecoveryCoordinator:
    def __init__(
        self, store: StateStore, backend: RecoveryBackend, lock_factory: LockFactory
    ) -> None:
        self.store, self.backend, self.lock_factory = store, backend, lock_factory

    async def reconcile(self, run_id: str) -> RecoveryReport:
        with self.lock_factory(run_id):
            run = self.store.read_run(run_id)
            if run.execution_mode != "docker" or run.status not in {
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
            }:
                raise RecoveryNotAllowed("Run is not recoverable")
            return await self._reconcile_locked(run_id)

    async def abandon(
        self, run_id: str, expected_observation_hash: str, reason: str
    ) -> RecoveryDecision:
        with self.lock_factory(run_id):
            previous = self.store.recovery_decision(run_id)
            # Persist the choice and cancel flag before any Docker RPC. A failed observation
            # cannot erase that intent, resolve UNKNOWN or permit another model/tool request.
            decision = self.store.abandon_recovery(run_id, expected_observation_hash, reason)
            if previous is None:
                await self._reconcile_locked(run_id)
            return decision

    async def _reconcile_locked(self, run_id: str) -> RecoveryReport:
        run = self.store.read_run(run_id)
        self.store.event(run_id, "recovery.started")
        try:
            async with asyncio.timeout(60):
                report = await self.backend.reconcile(
                    run, self.store.attempts(run_id), self.store.events(run_id)
                )
        except (Exception, asyncio.CancelledError):
            report = RecoveryReport(
                run_id=run_id,
                observations=[],
                workspace="UNAVAILABLE",
                blockers=["RECONCILIATION_INTERRUPTED"],
            )
        if report.run_id != run_id:
            raise ValueError("Recovery run binding mismatch")
        self.store.record_recovery(report)
        return report
