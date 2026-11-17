"""Persist cancellation intent independently; lock holders alone coordinate execution."""

import asyncio

from coding_harness.contracts.interfaces import LockFactory, RecoveryBackend, StateStore
from coding_harness.contracts.types import RecoveryReport, Run, RunCancellation, RunStatus


class CancellationCoordinator:
    def __init__(
        self, store: StateStore, backend: RecoveryBackend, lock_factory: LockFactory
    ) -> None:
        self.store, self.backend, self.lock_factory = store, backend, lock_factory

    async def cancel(self, run_id: str) -> Run:
        requested = self.store.request_cancel(run_id)  # Independent of the controller lock.
        if requested.status not in {
            RunStatus.CREATED,
            RunStatus.RUNNING,
            RunStatus.RECOVERY_REQUIRED,
            RunStatus.WAITING_APPROVAL,
        }:
            return requested
        with self.lock_factory(run_id):
            run = self.store.read_run(run_id)
            if run.status not in {
                RunStatus.CREATED,
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.WAITING_APPROVAL,
            }:
                return run
            resource_records = bool(self.store.attempts(run_id)) or any(
                event.kind.startswith("workspace.") or event.kind == "run.started"
                for event in self.store.events(run_id)
            )
            if run.status == RunStatus.CREATED and not resource_records:
                return self.store.record_cancel(
                    RunCancellation(
                        run_id=run_id,
                        stopped=True,
                        cleanup_status="NOT_REQUIRED",
                    )
                )
            if run.execution_mode == "simulated":
                return self.store.record_cancel(
                    RunCancellation(
                        run_id=run_id,
                        stopped=True,
                        cleanup_status="NOT_REQUIRED",
                    )
                )
            if run.status in {
                RunStatus.RUNNING,
                RunStatus.RECOVERY_REQUIRED,
                RunStatus.WAITING_APPROVAL,
            }:
                try:
                    async with asyncio.timeout(60):
                        report = await self.backend.reconcile(
                            run, self.store.attempts(run_id), self.store.events(run_id)
                        )
                    if report.run_id != run_id:
                        raise ValueError("Cancellation recovery binding mismatch")
                except (Exception, asyncio.CancelledError):
                    report = RecoveryReport(
                        run_id=run_id,
                        observations=[],
                        workspace="UNAVAILABLE",
                        blockers=["RECONCILIATION_INTERRUPTED"],
                    )
                self.store.record_recovery(report)
            # A new process cannot prove the prior controller's create/start RPCs settled.
            return self.store.record_cancel(
                RunCancellation(
                    run_id=run_id,
                    stopped=False,
                    cleanup_status="INCOMPLETE",
                    blockers=["PRIOR_CONTROLLER_RPC_OUTCOME_UNKNOWN"],
                )
            )
