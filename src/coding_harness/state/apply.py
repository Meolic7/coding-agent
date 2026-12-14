"""Atomic immutable ApplyOperation/approval preparation, independently of source run state."""

import json
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from coding_harness.contracts.apply_operation import (
    APPLY_POLICY,
    POSIX_APPLY_WRITER,
    WINDOWS_APPLY_WRITER,
    ApplyFileProgress,
    ApplyOperation,
    ApplyOperationView,
    ApplyPlanType,
    ResumedApplyPlan,
)
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.types import (
    Approval,
    Decision,
    RunStatus,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.evaluation.sources import source_evidence
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.sqlite import SQLiteStore


class ApplyOperationRejected(ValueError):
    """Fixed operation diagnostics only."""


def require_apply_writer(plan: ApplyPlanType) -> None:
    if plan.writer_contract != POSIX_APPLY_WRITER:
        if sys.platform != "win32":
            raise ApplyOperationRejected("APPLY_WRITER_PLATFORM_UNSUPPORTED")
        if plan.writer_contract == WINDOWS_APPLY_WRITER and any(
            e.operation == "update" and e.current_hash != e.new_hash for e in plan.entries
        ):
            raise ApplyOperationRejected("APPLY_WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")


class ApplyOperations:
    def __init__(self, store: SQLiteStore, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock

    def prepare(self, plan: ApplyPlanType, *, ttl_seconds: int = 900) -> ApplyOperationView:
        encoded = plan.model_dump_json()
        if len(encoded.encode()) > 1024 * 1024:
            raise ApplyOperationRejected("APPLY_PLAN_SIZE_LIMIT")
        plan = type(plan).model_validate_json(encoded)
        with self.store.transaction():
            run = self.store.read_run(plan.source_run_id)
            session = self.store.read_session(run.session_id)
            if (
                run.status not in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED}
                or run.cancel_requested
                or run.cleanup_status == "INCOMPLETE"
                or session.project_id != plan.project_id
                or session.purge_started_at is not None
                or any(
                    a.result is None or a.status == "UNKNOWN"
                    for a in self.store.attempts(run.run_id)
                )
                or source_evidence(self.store, run.run_id, plan).evidence_hash
                != plan.source_evidence_hash
            ):
                raise ApplyOperationRejected("APPLY_SOURCE_CHANGED_BEFORE_PREPARATION")
            self._require_resume_binding(plan)
            operation = ApplyOperation(
                operation_id=new_id("apply"),
                plan=plan,
                approval_id=new_id("approval"),
                created_at=self.clock(),
            )
            decision = Decision(
                effect="ASK",
                reason_code="HOST_WRITE_REQUIRES_USER",
                policy_revision=APPLY_POLICY,
                action_hash=operation.action.arguments_hash,
            )
            requested = ApprovalService(self.store, self.clock).new_request(
                operation.action, decision, operation.binding, ttl_seconds=ttl_seconds
            )
            approval = requested.model_copy(update={"approval_id": operation.approval_id})
            self.store.db.execute(
                "INSERT INTO apply_operations VALUES(?, ?, ?, ?, ?)",
                (
                    operation.operation_id,
                    plan.source_run_id,
                    plan.project_id,
                    plan.plan_hash,
                    operation.model_dump_json(),
                ),
            )
            self.store._create_approval(approval)
            self.store.db.execute(
                "INSERT INTO apply_events VALUES(?, 1, 'operation.prepared', ?)",
                (
                    operation.operation_id,
                    json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                ),
            )
            self.store._event(
                run.run_id,
                "apply.prepared",
                {
                    "operation_id": operation.operation_id,
                    "plan_hash": plan.plan_hash,
                    "approval_id": operation.approval_id,
                },
            )
            return self.view(operation.operation_id)

    def _require_resume_binding(self, plan: ApplyPlanType) -> None:
        if not isinstance(plan, ResumedApplyPlan):
            return
        from coding_harness.state.apply_recovery import ApplyRecoveryDecisions
        from coding_harness.state.version_cleanup import (
            VersionCleanupRejected,
            require_unclaimed_versions,
        )

        recovery = plan.recovery
        try:
            prior, journal, proof = self.evidence(recovery.operation_id)
            decision = ApplyRecoveryDecisions(self.store).find(recovery.operation_id)
        except (KeyError, ValueError):
            raise ApplyOperationRejected("APPLY_RESUME_DECISION_CHANGED") from None
        if (
            proof != recovery.control_evidence_hash
            or decision != plan.decision
            or prior.identity_hash != recovery.operation_identity_hash
            or prior.plan.plan_hash != recovery.plan_hash
            or prior.status != recovery.operation_status
            or prior.files_written != recovery.recorded_files_written
        ):
            raise ApplyOperationRejected("APPLY_RESUME_DECISION_CHANGED")
        scope = {
            "writer_contract",
            "source_run_id",
            "project_root_ref",
            "project_id",
            "project_identity_hash",
            "source_evidence_hash",
            "snapshot_id",
            "baseline_manifest_hash",
            "changeset_hash",
            "target_modes",
        }
        frozen = {"path", "operation", "old_hash", "new_hash", "result_executable"}
        if plan.model_dump(include=scope) != prior.plan.model_dump(include=scope) or [
            entry.model_dump(include=frozen) for entry in plan.entries
        ] != [entry.model_dump(include=frozen) for entry in prior.plan.entries]:
            raise ApplyOperationRejected("APPLY_RESUME_SCOPE_CHANGED")
        for index, observed in enumerate(recovery.entries):
            recorded = journal[index] if index < len(journal) else None
            if observed.journal_state != (recorded.state if recorded else "NOT_DISPATCHED") or (
                recorded is not None
                and (
                    recorded.slot_path != observed.retained_path
                    or recorded.parent_identity_hash is not None
                    and recorded.parent_identity_hash != observed.parent_identity_hash
                )
            ):
                raise ApplyOperationRejected("APPLY_RESUME_JOURNAL_MISMATCH")
        slots = {
            entry.retained_path
            for entry in recovery.entries
            if entry.retained_path is not None
            and entry.retained is not None
            and entry.retained.content_hash is not None
        }
        try:
            require_unclaimed_versions(self.store, plan.source_run_id, slots)
        except VersionCleanupRejected as exc:
            raise ApplyOperationRejected(str(exc)) from None

    def record(self, operation_id: str) -> ApplyOperation:
        with self._snapshot():
            return self._record(operation_id)

    @contextmanager
    def _snapshot(self) -> Iterator[None]:
        with self.store.snapshot():
            yield

    def _record(self, operation_id: str) -> ApplyOperation:
        if re.fullmatch(r"apply_[a-f0-9]{32}", operation_id) is None:
            raise ApplyOperationRejected("APPLY_OPERATION_ID_INVALID")
        if self.store._schema_versions()[-1] < 6:
            raise KeyError(operation_id)
        row = self.store.db.execute(
            "SELECT source_run_id, project_id, plan_hash, data FROM apply_operations "
            "WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(operation_id)
        operation = ApplyOperation.model_validate_json(row[3])
        event = self.store.db.execute(
            "SELECT kind, data FROM apply_events WHERE operation_id=? AND seq=1",
            (operation_id,),
        ).fetchone()
        if (
            operation.operation_id != operation_id
            or row[:3]
            != (operation.plan.source_run_id, operation.plan.project_id, operation.plan.plan_hash)
            or event
            != (
                "operation.prepared",
                json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
            )
        ):
            raise ApplyOperationRejected("APPLY_OPERATION_AUDIT_MISMATCH")
        approval = self.approval(operation)
        events = self.store.db.execute(
            "SELECT seq, kind, data FROM apply_events WHERE operation_id=? ORDER BY seq",
            (operation_id,),
        ).fetchall()
        starts = [e for e in events if e[1] == "operation.started"]
        finishes = [e for e in events if e[1] == "operation.finished"]
        cancellations = [e for e in events if e[1] == "operation.cancel_requested"]
        if (
            [e[0] for e in events] != list(range(1, len(events) + 1))
            or len(starts) > 1
            or len(finishes) > 1
            or len(cancellations) > 1
            or operation.cancel_requested != bool(cancellations)
            or any(json.loads(e[2]) != {"actor": "local_user"} for e in cancellations)
            or starts
            and cancellations
            and cancellations[0][0] < starts[0][0]
            or sum(e[1] == "operation.prepared" for e in events) != 1
        ):
            raise ApplyOperationRejected("APPLY_OPERATION_LIFECYCLE_INVALID")
        finished = json.loads(finishes[0][2]) if finishes else None
        expected = finished["status"] if finished else "APPLYING" if starts else "WAITING_APPROVAL"
        if (
            operation.status != expected
            or finished
            and finished["status"] not in {"APPLIED", "CONFLICT", "APPLY_INCOMPLETE", "CANCELLED"}
            or operation.error_code != (finished.get("error_code") if finished else None)
            or starts
            and (
                approval.consumed_at is None
                or json.loads(starts[0][2]) != {"plan_hash": operation.plan.plan_hash}
            )
            or finishes
            and finishes[0][0] != events[-1][0]
            or finished
            and (
                finished["status"] == "CONFLICT"
                and bool(starts)
                or finished["status"] in {"APPLIED", "APPLY_INCOMPLETE"}
                and not starts
                or finished["status"] == "CANCELLED"
                and not cancellations
                or finished["status"] == "CANCELLED"
                and not starts
                and approval.consumed_at is not None
                or finished["status"] == "APPLIED"
                and operation.cancel_requested
            )
            or any(
                e[1]
                not in {
                    "operation.prepared",
                    "operation.started",
                    "operation.finished",
                    "operation.cancel_requested",
                    "file.intent",
                    "file.completed",
                }
                for e in events
            )
        ):
            raise ApplyOperationRejected("APPLY_OPERATION_LIFECYCLE_INVALID")
        journal = self.journal(operation)
        file_events = [e for e in events if e[1].startswith("file.")]
        if file_events and (not starts or file_events[0][0] <= starts[0][0]):
            raise ApplyOperationRejected("APPLY_OPERATION_LIFECYCLE_INVALID")
        count = (
            None
            if operation.status == "APPLY_INCOMPLETE" or journal and journal[-1].state == "INTENT"
            else sum(f.state == "APPLIED" for f in journal)
        )
        if (
            operation.files_written != count
            or operation.status == "CANCELLED"
            and any(f.state == "INTENT" for f in journal)
            or operation.status == "APPLIED"
            and (
                len(journal) != len(operation.plan.entries)
                or any(f.state == "INTENT" for f in journal)
            )
        ):
            raise ApplyOperationRejected("APPLY_OPERATION_LIFECYCLE_INVALID")
        return operation

    def evidence(self, operation_id: str) -> tuple[ApplyOperation, list[ApplyFileProgress], str]:
        with self.store.snapshot():
            operation = self.record(operation_id)
            journal = self.journal(operation)
            events = self.store.db.execute(
                "SELECT seq, kind, data FROM apply_events WHERE operation_id=? ORDER BY seq",
                (operation_id,),
            ).fetchall()
            evidence = {
                "operation": operation.model_dump(mode="json"),
                "approval": self.approval(operation).model_dump(mode="json"),
                "events": events,
            }
            digest = content_hash(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
            return operation, journal, digest

    def approval(self, operation: ApplyOperation) -> Approval:
        row = self.store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?",
            (operation.approval_id,),
        ).fetchone()
        if row is None:
            raise ApplyOperationRejected("APPLY_APPROVAL_MISSING")
        approval = Approval.model_validate_json(row[0])
        if (
            approval.approval_id != operation.approval_id
            or approval.binding != operation.binding
            or approval.action != operation.action
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        return approval

    def view(self, operation_id: str) -> ApplyOperationView:
        with self._snapshot():
            return self._view(operation_id)

    def _view(self, operation_id: str) -> ApplyOperationView:
        operation = self.record(operation_id)
        gate = ApprovalService._gate(self.approval(operation), self.clock())
        available = sys.platform == "linux"
        if operation.plan.writer_contract != POSIX_APPLY_WRITER:
            try:
                require_apply_writer(operation.plan)
                available = True
            except ApplyOperationRejected:
                available = False
        return ApplyOperationView.model_validate(
            {
                "operation": operation,
                "approval": gate,
                "status": "CANCEL_PENDING"
                if operation.cancel_requested
                and operation.status in {"WAITING_APPROVAL", "APPLYING"}
                and not (operation.status == "WAITING_APPROVAL" and gate.status == "CONSUMED")
                else operation.status
                if operation.status != "WAITING_APPROVAL"
                else {
                    "WAITING_APPROVAL": "WAITING_APPROVAL",
                    "APPROVED": "APPROVED_NOT_APPLIED",
                    "DENIED": "DENIED_NOT_APPLIED",
                    "EXPIRED": "EXPIRED",
                    "CONSUMED": "CONSUMED_REQUIRES_ATTENTION",
                }[gate.status],
                "execution_available": available,
                "files_written": None
                if operation.status == "WAITING_APPROVAL" and gate.status == "CONSUMED"
                else operation.files_written,
                "file_journal": self.journal(operation),
            }
        )

    def _append(self, operation_id: str, kind: str, data: dict[str, object]) -> None:
        seq = self.store.db.execute(
            "SELECT COALESCE(MAX(seq), 0)+1 FROM apply_events WHERE operation_id=?",
            (operation_id,),
        ).fetchone()[0]
        self.store.db.execute(
            "INSERT INTO apply_events VALUES(?, ?, ?, ?)",
            (operation_id, seq, kind, json.dumps(data, sort_keys=True)),
        )

    def _save(self, operation: ApplyOperation) -> None:
        self.store.db.execute(
            "UPDATE apply_operations SET data=? WHERE operation_id=?",
            (operation.model_dump_json(), operation.operation_id),
        )

    def begin(self, operation_id: str) -> ApplyOperation:
        with self.store.transaction():
            operation = self.record(operation_id)
            require_apply_writer(operation.plan)
            if operation.status != "WAITING_APPROVAL":
                raise ApplyOperationRejected("APPLY_OPERATION_NOT_WAITING")
            if operation.cancel_requested:
                raise ApplyOperationRejected("APPLY_CANCEL_REQUESTED")
            if (
                source_evidence(
                    self.store, operation.plan.source_run_id, operation.plan
                ).evidence_hash
                != operation.plan.source_evidence_hash
            ):
                raise ApplyOperationRejected("APPLY_SOURCE_CHANGED_BEFORE_EXECUTION")
            self._require_resume_binding(operation.plan)
            self.store._consume_approval(operation.binding, self.clock())
            updated = operation.model_copy(update={"status": "APPLYING"})
            self._save(updated)
            self._append(operation_id, "operation.started", {"plan_hash": operation.plan.plan_hash})
            return updated

    def cancel_at_boundary(self, operation_id: str) -> bool:
        if not self.record(operation_id).cancel_requested:
            return False
        self.finish(operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED")
        return True

    def journal(self, operation: ApplyOperation) -> list[ApplyFileProgress]:
        result: list[ApplyFileProgress] = []
        for kind, raw in self.store.db.execute(
            "SELECT kind, data FROM apply_events WHERE operation_id=? "
            "AND kind IN ('file.intent','file.completed') ORDER BY seq",
            (operation.operation_id,),
        ):
            record = ApplyFileProgress.model_validate_json(raw)
            if record.index >= len(operation.plan.entries):
                raise ApplyOperationRejected("APPLY_JOURNAL_INVALID")
            entry = operation.plan.entries[record.index]
            if (
                record.slot_path != operation.slot_path(record.index)
                or record.state == "SKIPPED"
                and record.slot_path is not None
                or record.state == "APPLIED"
                and record.slot_path is None
            ):
                raise ApplyOperationRejected("APPLY_JOURNAL_INVALID")
            if (record.path, record.expected_hash, record.result_hash) != (
                entry.path,
                entry.current_hash,
                entry.new_hash,
            ):
                raise ApplyOperationRejected("APPLY_JOURNAL_INVALID")
            if kind == "file.intent":
                if (
                    record.index != len(result)
                    or record.state != "INTENT"
                    or result
                    and result[-1].state == "INTENT"
                ):
                    raise ApplyOperationRejected("APPLY_JOURNAL_INVALID")
                result.append(record)
            elif (
                not result
                or record.index != len(result) - 1
                or result[-1].state != "INTENT"
                or record.state == "INTENT"
                or record.model_copy(update={"state": "INTENT"}) != result[-1]
            ):
                raise ApplyOperationRejected("APPLY_JOURNAL_INVALID")
            else:
                result[-1] = record
        return result

    def file_intent(self, operation_id: str, record: ApplyFileProgress) -> None:
        with self.store.transaction():
            operation = self.record(operation_id)
            if operation.cancel_requested:
                raise ApplyOperationRejected("APPLY_CANCEL_REQUESTED")
            previous = self.journal(operation)
            if (
                operation.status != "APPLYING"
                or record.index != len(previous)
                or previous
                and previous[-1].state == "INTENT"
            ):
                raise ApplyOperationRejected("APPLY_FILE_INTENT_INVALID")
            entry = operation.plan.entries[record.index]
            if record.state != "INTENT" or (
                record.path,
                record.expected_hash,
                record.result_hash,
            ) != (entry.path, entry.current_hash, entry.new_hash):
                raise ApplyOperationRejected("APPLY_FILE_INTENT_INVALID")
            if record.slot_path != operation.slot_path(record.index):
                raise ApplyOperationRejected("APPLY_FILE_INTENT_INVALID")
            self._require_resume_binding(operation.plan)
            self._append(operation_id, "file.intent", record.model_dump(mode="json"))
            self._save(operation.model_copy(update={"files_written": None}))

    def file_completed(self, operation_id: str, state: Literal["APPLIED", "SKIPPED"]) -> None:
        if state not in {"APPLIED", "SKIPPED"}:
            raise ApplyOperationRejected("APPLY_FILE_RESULT_INVALID")
        with self.store.transaction():
            operation = self.record(operation_id)
            journal = self.journal(operation)
            if operation.status != "APPLYING" or not journal or journal[-1].state != "INTENT":
                raise ApplyOperationRejected("APPLY_FILE_RESULT_INVALID")
            record = journal[-1].model_copy(update={"state": state})
            if (state == "SKIPPED") != (record.slot_path is None):
                raise ApplyOperationRejected("APPLY_FILE_RESULT_INVALID")
            self._append(operation_id, "file.completed", record.model_dump(mode="json"))
            self._save(
                operation.model_copy(
                    update={
                        "files_written": sum(f.state == "APPLIED" for f in journal)
                        + (state == "APPLIED")
                    }
                )
            )

    def finish(
        self,
        operation_id: str,
        status: Literal["APPLIED", "CONFLICT", "APPLY_INCOMPLETE", "CANCELLED"],
        code: str | None = None,
    ) -> ApplyOperationView:
        with self.store.transaction():
            operation = self.record(operation_id)
            if status == "APPLIED" and operation.cancel_requested:
                status, code = "CANCELLED", "APPLY_CANCEL_CONFIRMED"
            if (
                status == "CANCELLED"
                and (
                    operation.status not in {"WAITING_APPROVAL", "APPLYING"}
                    or not operation.cancel_requested
                )
                or status == "CONFLICT"
                and operation.status != "WAITING_APPROVAL"
                or status not in {"CONFLICT", "CANCELLED"}
                and operation.status != "APPLYING"
            ):
                raise ApplyOperationRejected("APPLY_FINISH_INVALID")
            journal = self.journal(operation)
            if (
                status == "CANCELLED"
                and operation.status == "WAITING_APPROVAL"
                and self.approval(operation).consumed_at is not None
            ):
                raise ApplyOperationRejected("APPLY_CANCELLATION_UNCONFIRMED")
            if status == "CANCELLED" and any(f.state == "INTENT" for f in journal):
                raise ApplyOperationRejected("APPLY_CANCELLATION_UNCONFIRMED")
            if status == "APPLIED" and (
                len(journal) != len(operation.plan.entries)
                or any(f.state == "INTENT" for f in journal)
            ):
                raise ApplyOperationRejected("APPLY_RESULT_INCOMPLETE")
            if status == "APPLIED":
                self._require_resume_binding(operation.plan)
            updated = operation.model_copy(
                update={
                    "status": status,
                    "error_code": code,
                    "files_written": None
                    if status == "APPLY_INCOMPLETE"
                    else operation.files_written,
                }
            )
            self._save(updated)
            self._append(operation_id, "operation.finished", {"status": status, "error_code": code})
            self.store._event(
                operation.plan.source_run_id,
                "apply.finished",
                {"operation_id": operation_id, "status": status, "error_code": code},
            )
            return self.view(operation_id)

    def request_cancel(self, operation_id: str) -> ApplyOperation:
        """Durable stop intent, independent of the live controller's operation lock."""
        with self.store.transaction():
            operation = self.record(operation_id)
            if operation.cancel_requested or operation.status not in {
                "WAITING_APPROVAL",
                "APPLYING",
            }:
                return operation
            updated = operation.model_copy(update={"cancel_requested": True})
            self._save(updated)
            self._append(operation_id, "operation.cancel_requested", {"actor": "local_user"})
            self.store._event(
                operation.plan.source_run_id,
                "apply.cancel_requested",
                {"operation_id": operation_id},
            )
            return updated
