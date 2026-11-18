"""Recovery coordinates observations; it never resubmits tool actions."""

import asyncio

from coding_harness.contracts.errors import RecoveryNotAllowed
from coding_harness.contracts.interfaces import (
    LockFactory,
    RecoveryBackend,
    ResultCapture,
    StateStore,
)
from coding_harness.contracts.recovery import CapturedResult, RecoveryDecision
from coding_harness.contracts.types import RecoveryReport, RunStatus


class RecoveryCoordinator:
    def __init__(
        self,
        store: StateStore,
        backend: RecoveryBackend,
        lock_factory: LockFactory,
        result_capture: ResultCapture | None = None,
    ) -> None:
        self.store, self.backend, self.lock_factory = store, backend, lock_factory
        self.result_capture = result_capture

    async def reconcile(self, run_id: str, *, recover_results: bool = False) -> RecoveryReport:
        with self.lock_factory(run_id):
            run = self.store.read_run(run_id)
            if run.execution_mode != "docker" or run.status not in {
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
            }:
                raise RecoveryNotAllowed("Run is not recoverable")
            return await self._reconcile_locked(run_id, recover_results=recover_results)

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

    async def _reconcile_locked(
        self, run_id: str, *, recover_results: bool = False
    ) -> RecoveryReport:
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
        capture = self.result_capture
        captured: CapturedResult | None = None
        if recover_results and capture is not None and not run.cancel_requested:
            # The sequential gateway can leave at most one captured result awaiting commit.
            unresolved = [a for a in self.store.attempts(run_id) if a.result is None]
            if len(unresolved) == 1 and unresolved[0].execution_identity is not None:
                captured = capture.read(unresolved[0].execution_identity)
        self.store.record_recovery(report, captured)
        if (
            capture is not None
            and captured is not None
            and any(
                a.attempt_id == captured.identity.attempt_id and a.result == captured.result
                for a in self.store.attempts(run_id)
            )
        ):
            capture.discard(captured.identity)
        return report
