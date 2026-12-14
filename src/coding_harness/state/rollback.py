"""Atomically store independent rollback plans, approvals and audit; never dispatch files."""

import json
import re
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Literal

from coding_harness.contracts.apply_operation import ApplyOperation
from coding_harness.contracts.apply_recovery import ApplyRecoveryDecision, WindowsObservedFile
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import (
    BaseRollbackContinuationPlan,
    RollbackFileProgress,
    RollbackJournalEntry,
    RollbackOperation,
    RollbackOperationView,
    RollbackPlanType,
    WindowsRollbackExchangeResult,
    WindowsRollbackResult,
    uses_windows_rollback,
    windows_rollback_matches,
)
from coding_harness.contracts.rollback_recovery import RollbackRecoveryDecision
from coding_harness.contracts.types import Approval, Decision, content_hash, new_id, utc_now
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.apply_recovery import ApplyRecoveryDecisions
from coding_harness.state.sqlite import SQLiteStore


class RollbackRejected(ValueError):
    """Fixed rollback diagnostics only."""


def rollback_writer_available(plan: RollbackPlanType) -> bool:
    platform = "win32" if uses_windows_rollback(plan) else "linux"
    return sys.platform == platform


def require_rollback_writer(plan: RollbackPlanType) -> None:
    if not rollback_writer_available(plan):
        raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")


class RollbackOperations:
    def __init__(self, store: SQLiteStore, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock

    def prepare(self, plan: RollbackPlanType, *, ttl_seconds: int = 900) -> RollbackOperationView:
        from coding_harness.state.version_cleanup import (
            VersionCleanupRejected,
            require_unclaimed_versions,
        )

        encoded = plan.model_dump_json()
        if len(encoded.encode()) > 1024 * 1024:
            raise RollbackRejected("ROLLBACK_PLAN_SIZE_LIMIT")
        plan = type(plan).model_validate_json(encoded)
        with self.store.transaction():
            source, journal, control_hash = ApplyOperations(self.store).evidence(
                plan.source.operation_id
            )
            run = self.store.read_run(source.plan.source_run_id)
            if self.store.read_session(run.session_id).purge_started_at:
                raise RollbackRejected("ROLLBACK_SOURCE_BEING_DELETED")
            if source != plan.source or control_hash != plan.source_review.control_evidence_hash:
                raise RollbackRejected("ROLLBACK_SOURCE_CHANGED_BEFORE_PREPARATION")
            for index, entry in enumerate(plan.source_review.entries):
                record = journal[index] if index < len(journal) else None
                if entry.journal_state != (record.state if record else "NOT_DISPATCHED") or (
                    record
                    and record.parent_identity_hash is not None
                    and entry.parent_identity_hash != record.parent_identity_hash
                ):
                    raise RollbackRejected("ROLLBACK_REVIEW_JOURNAL_MISMATCH")
            self._require_recovery_decision(plan)
            if isinstance(plan, BaseRollbackContinuationPlan):
                self._continuation_unchanged(plan)
            scope = plan.scope
            slots = {
                entry.original_path
                for entry in scope
                if entry.original_path is not None
                and entry.original is not None
                and entry.original.content_hash is not None
            }
            slots.update(
                anchor.path
                for entry in scope
                for anchor in entry.ancestor_counters
                if anchor.expected.content_hash is not None
            )
            try:
                require_unclaimed_versions(self.store, source.plan.source_run_id, slots)
            except VersionCleanupRejected as exc:
                raise RollbackRejected(str(exc)) from None
            operation = RollbackOperation(
                rollback_id=new_id("rollback"),
                plan=plan,
                approval_id=new_id("approval"),
                created_at=self.clock(),
            )
            decision = Decision(
                effect="ASK",
                reason_code="HOST_ROLLBACK_CONTINUATION_REQUIRES_USER"
                if isinstance(plan, BaseRollbackContinuationPlan)
                else "HOST_ROLLBACK_REQUIRES_USER",
                policy_revision=operation.binding.policy_revision,
                action_hash=operation.action.arguments_hash,
            )
            requested = ApprovalService(self.store, self.clock).new_request(
                operation.action, decision, operation.binding, ttl_seconds=ttl_seconds
            )
            approval = requested.model_copy(update={"approval_id": operation.approval_id})
            self.store.db.execute(
                "INSERT INTO rollback_operations VALUES(?, ?, ?, ?, ?, ?)",
                (
                    operation.rollback_id,
                    source.operation_id,
                    source.plan.source_run_id,
                    source.plan.project_id,
                    plan.plan_hash,
                    operation.model_dump_json(),
                ),
            )
            self.store._create_approval(approval)
            self.store.db.execute(
                "INSERT INTO rollback_events VALUES(?, 1, 'rollback.prepared', ?)",
                (
                    operation.rollback_id,
                    json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                ),
            )
            self.store._event(
                source.plan.source_run_id,
                "rollback.prepared",
                {
                    "rollback_id": operation.rollback_id,
                    "source_apply_id": source.operation_id,
                    "plan_hash": plan.plan_hash,
                    "approval_id": operation.approval_id,
                },
            )
            return self.view(operation.rollback_id)

    def record(self, rollback_id: str) -> RollbackOperation:
        with self.store.snapshot():
            if re.fullmatch(r"rollback_[a-f0-9]{32}", rollback_id) is None:
                raise RollbackRejected("ROLLBACK_OPERATION_ID_INVALID")
            if self.store._schema_versions()[-1] < 7:
                raise KeyError(rollback_id)
            row = self.store.db.execute(
                "SELECT source_apply_id, source_run_id, project_id, plan_hash, data "
                "FROM rollback_operations WHERE rollback_id=?",
                (rollback_id,),
            ).fetchone()
            if row is None:
                raise KeyError(rollback_id)
            operation = RollbackOperation.model_validate_json(row[4])
            source = operation.plan.source
            events = self.store.db.execute(
                "SELECT seq, kind, data FROM rollback_events WHERE rollback_id=? ORDER BY seq",
                (rollback_id,),
            ).fetchall()
            if (
                operation.rollback_id != rollback_id
                or row[:4]
                != (
                    source.operation_id,
                    source.plan.source_run_id,
                    source.plan.project_id,
                    operation.plan.plan_hash,
                )
                or not events
                or events[0]
                != (
                    1,
                    "rollback.prepared",
                    json.dumps({"identity_hash": operation.identity_hash}, sort_keys=True),
                )
            ):
                raise RollbackRejected("ROLLBACK_OPERATION_AUDIT_MISMATCH")
            self._validate_lifecycle(operation, events)
            return operation

    def evidence(
        self, rollback_id: str
    ) -> tuple[RollbackOperation, list[RollbackJournalEntry], str]:
        with self.store.snapshot():
            operation = self.record(rollback_id)
            journal = self.journal(operation)
            events = self.store.db.execute(
                "SELECT seq, kind, data FROM rollback_events WHERE rollback_id=? ORDER BY seq",
                (rollback_id,),
            ).fetchall()
            evidence = {
                "operation": operation.model_dump(mode="json"),
                "approval": self._approval(operation).model_dump(mode="json"),
                "events": events,
            }
            return (
                operation,
                journal,
                content_hash(json.dumps(evidence, sort_keys=True, separators=(",", ":"))),
            )

    def recovery_evidence(
        self, rollback_id: str
    ) -> tuple[RollbackOperation, list[RollbackJournalEntry], str, bool]:
        with self.store.snapshot():
            operation, journal, own_hash = self.evidence(rollback_id)
            source, _, source_hash = ApplyOperations(self.store).evidence(
                operation.plan.source.operation_id
            )
            decision = self._read_recovery_decision(operation.plan)
            digest, matches = self._recovery_digest(
                operation, own_hash, source, source_hash, decision
            )
            return operation, journal, digest, matches

    def _recovery_digest(
        self,
        operation: RollbackOperation,
        own_hash: str,
        source: ApplyOperation,
        source_hash: str,
        decision: ApplyRecoveryDecision | None,
    ) -> tuple[str, bool]:
        plan = operation.plan
        matches = source == plan.source and source_hash == plan.source_review.control_evidence_hash
        hashes = {"rollback": own_hash, "source": source_hash}
        if plan.source_decision is not None:
            matches = matches and decision == plan.source_decision
            hashes["recovery_decision"] = (
                content_hash(decision.model_dump_json()) if decision is not None else "missing"
            )
        if isinstance(plan, BaseRollbackContinuationPlan):
            parent, journal, parent_hash = self.evidence(plan.review.rollback_id)
            if parent.plan == plan.parent_plan:
                parent_hash, ancestors_match = self._recovery_digest(
                    parent, parent_hash, source, source_hash, decision
                )
                matches = (
                    matches and ancestors_match and self._parent_matches(plan, parent, parent_hash)
                )
                if plan.rollback_decision is not None:
                    observed = self._read_rollback_decision(parent, journal, parent_hash)
                    hashes["rollback_recovery_decision"] = (
                        content_hash(observed.model_dump_json())
                        if observed is not None
                        else "missing"
                    )
                    matches = matches and observed == plan.rollback_decision
            else:
                matches = False
            hashes["predecessor"] = parent_hash
        return content_hash(json.dumps(hashes, sort_keys=True, separators=(",", ":"))), matches

    def _read_recovery_decision(self, plan: RollbackPlanType) -> ApplyRecoveryDecision | None:
        if plan.source_decision is None:
            return None
        try:
            return ApplyRecoveryDecisions(self.store).find(plan.source.operation_id)
        except ValueError:
            raise RollbackRejected("ROLLBACK_RECOVERY_DECISION_CHANGED") from None

    def _require_recovery_decision(self, plan: RollbackPlanType) -> None:
        if self._read_recovery_decision(plan) != plan.source_decision:
            raise RollbackRejected("ROLLBACK_RECOVERY_DECISION_CHANGED")

    def _read_rollback_decision(
        self,
        parent: RollbackOperation,
        journal: list[RollbackJournalEntry],
        digest: str,
    ) -> RollbackRecoveryDecision | None:
        from coding_harness.state.rollback_recovery_decision import RollbackRecoveryDecisions

        try:
            return RollbackRecoveryDecisions(self.store)._find(parent, journal, digest)
        except ValueError:
            raise RollbackRejected("ROLLBACK_CONTINUATION_DECISION_CHANGED") from None

    @staticmethod
    def _parent_matches(
        plan: BaseRollbackContinuationPlan, parent: RollbackOperation, digest: str
    ) -> bool:
        return (
            parent.plan == plan.parent_plan
            and parent.identity_hash == plan.review.rollback_identity_hash
            and parent.status == plan.review.operation_status
            and parent.files_written == plan.review.recorded_files_written
            and digest == plan.review.control_evidence_hash
        )

    def _continuation_unchanged(self, plan: BaseRollbackContinuationPlan) -> None:
        parent, journal, digest, matches = self.recovery_evidence(plan.review.rollback_id)
        if not matches or not self._parent_matches(plan, parent, digest):
            raise RollbackRejected("ROLLBACK_CONTINUATION_PARENT_CHANGED")
        if (
            plan.rollback_decision is not None
            and self._read_rollback_decision(parent, journal, digest) != plan.rollback_decision
        ):
            raise RollbackRejected("ROLLBACK_CONTINUATION_DECISION_CHANGED")
        if plan.review.confirmed_file_results != sum(f.state == "RESTORED" for f in journal):
            raise RollbackRejected("ROLLBACK_CONTINUATION_JOURNAL_MISMATCH")
        for entry in plan.review.entries:
            index = entry.rollback_index
            expected = (
                "NOT_SELECTED"
                if index is None
                else journal[index].state
                if index < len(journal)
                else "NOT_DISPATCHED"
            )
            if entry.journal_state != expected:
                raise RollbackRejected("ROLLBACK_CONTINUATION_JOURNAL_MISMATCH")
            if uses_windows_rollback(plan) and index is not None and expected == "RESTORED":
                record = journal[index]
                if not isinstance(record, WindowsRollbackResult) or not windows_rollback_matches(
                    record, entry.current, entry.counter
                ):
                    raise RollbackRejected("ROLLBACK_CONTINUATION_JOURNAL_MISMATCH")

    def _validate_lifecycle(
        self, operation: RollbackOperation, events: list[tuple[int, str, str]]
    ) -> None:
        approval = self._approval(operation)
        starts = [e for e in events if e[1] == "rollback.started"]
        finishes = [e for e in events if e[1] == "rollback.finished"]
        cancellations = [e for e in events if e[1] == "rollback.cancel_requested"]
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
            or cancellations
            and any(e[1] == "file.intent" and e[0] > cancellations[0][0] for e in events)
            or sum(e[1] == "rollback.prepared" for e in events) != 1
            or any(
                e[1]
                not in {
                    "rollback.prepared",
                    "rollback.started",
                    "rollback.finished",
                    "rollback.cancel_requested",
                    "file.intent",
                    "file.restored",
                }
                for e in events
            )
        ):
            raise RollbackRejected("ROLLBACK_LIFECYCLE_INVALID")
        finished = json.loads(finishes[0][2]) if finishes else None
        status = (
            finished["status"] if finished else "ROLLING_BACK" if starts else "WAITING_APPROVAL"
        )
        if (
            operation.status != status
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
                status
                not in {
                    "ROLLED_BACK",
                    "ROLLBACK_CONFLICT",
                    "ROLLBACK_INCOMPLETE",
                    "ROLLBACK_CANCELLED",
                }
                or status == "ROLLBACK_CONFLICT"
                and bool(starts)
                or status in {"ROLLED_BACK", "ROLLBACK_INCOMPLETE"}
                and not starts
                or status == "ROLLBACK_CANCELLED"
                and not cancellations
                or status == "ROLLBACK_CANCELLED"
                and not starts
                and approval.consumed_at is not None
                or status == "ROLLED_BACK"
                and operation.cancel_requested
            )
        ):
            raise RollbackRejected("ROLLBACK_LIFECYCLE_INVALID")
        journal = self.journal(operation)
        file_events = [e for e in events if e[1].startswith("file.")]
        if file_events and (not starts or file_events[0][0] <= starts[0][0]):
            raise RollbackRejected("ROLLBACK_LIFECYCLE_INVALID")
        count = (
            None
            if status == "ROLLBACK_INCOMPLETE" or journal and journal[-1].state == "INTENT"
            else len(journal)
        )
        if (
            operation.files_written != count
            or status == "ROLLBACK_CANCELLED"
            and any(f.state == "INTENT" for f in journal)
            or status == "ROLLED_BACK"
            and (
                len(journal) != len(operation.plan.changes)
                or any(f.state != "RESTORED" for f in journal)
            )
        ):
            raise RollbackRejected("ROLLBACK_LIFECYCLE_INVALID")

    def journal(self, operation: RollbackOperation) -> list[RollbackJournalEntry]:
        result: list[RollbackJournalEntry] = []
        for kind, raw in self.store.db.execute(
            "SELECT kind, data FROM rollback_events WHERE rollback_id=? "
            "AND kind IN ('file.intent','file.restored') ORDER BY seq",
            (operation.rollback_id,),
        ):
            payload = json.loads(raw)
            if isinstance(payload, dict) and "windows_displaced" in payload:
                record: RollbackJournalEntry = WindowsRollbackExchangeResult.model_validate(payload)
            elif isinstance(payload, dict) and "windows_moved" in payload:
                record = WindowsRollbackResult.model_validate(payload)
            else:
                record = RollbackFileProgress.model_validate(payload)
            if record.index >= len(operation.plan.changes):
                raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
            change = operation.plan.changes[record.index]
            if (record.path, record.expected_hash, record.restored_hash, record.slot_path) != (
                change.path,
                change.expected.content_hash,
                change.restore_hash,
                operation.slot_path(record.index),
            ):
                raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
            if isinstance(record, WindowsRollbackResult) and (
                kind != "file.restored" or not uses_windows_rollback(operation.plan)
            ):
                raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
            if (
                uses_windows_rollback(operation.plan)
                and kind == "file.restored"
                and (
                    isinstance(record, WindowsRollbackExchangeResult)
                    != (change.operation == "update")
                )
            ):
                raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
            if kind == "file.intent":
                if (
                    record.index != len(result)
                    or record.state != "INTENT"
                    or result
                    and result[-1].state == "INTENT"
                ):
                    raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
                result.append(record)
            elif (
                not result
                or record.index != len(result) - 1
                or result[-1].state != "INTENT"
                or record.state != "RESTORED"
                or record.model_dump(exclude={"state", "windows_moved", "windows_displaced"})
                != result[-1].model_dump(exclude={"state"})
            ):
                raise RollbackRejected("ROLLBACK_JOURNAL_INVALID")
            else:
                result[-1] = record
        return result

    def _source_unchanged(self, operation: RollbackOperation) -> None:
        source, _, control_hash = ApplyOperations(self.store).evidence(
            operation.plan.source.operation_id
        )
        if (
            source != operation.plan.source
            or control_hash != operation.plan.source_review.control_evidence_hash
        ):
            raise RollbackRejected("ROLLBACK_SOURCE_CHANGED")
        self._require_recovery_decision(operation.plan)
        if isinstance(operation.plan, BaseRollbackContinuationPlan):
            self._continuation_unchanged(operation.plan)

    def _save(self, operation: RollbackOperation) -> None:
        self.store.db.execute(
            "UPDATE rollback_operations SET data=? WHERE rollback_id=?",
            (operation.model_dump_json(), operation.rollback_id),
        )

    def _append(self, rollback_id: str, kind: str, data: dict[str, object]) -> None:
        seq = self.store.db.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM rollback_events WHERE rollback_id=?", (rollback_id,)
        ).fetchone()[0]
        self.store.db.execute(
            "INSERT INTO rollback_events VALUES(?, ?, ?, ?)",
            (rollback_id, seq, kind, json.dumps(data, sort_keys=True)),
        )

    def begin(self, rollback_id: str) -> RollbackOperation:
        with self.store.transaction():
            operation = self.record(rollback_id)
            require_rollback_writer(operation.plan)
            if operation.status != "WAITING_APPROVAL":
                raise RollbackRejected("ROLLBACK_OPERATION_NOT_WAITING")
            if operation.cancel_requested:
                raise RollbackRejected("ROLLBACK_CANCEL_REQUESTED")
            self._source_unchanged(operation)
            self.store._consume_approval(operation.binding, self.clock())
            updated = operation.model_copy(update={"status": "ROLLING_BACK"})
            self._save(updated)
            self._append(rollback_id, "rollback.started", {"plan_hash": operation.plan.plan_hash})
            return updated

    def file_intent(self, rollback_id: str, index: int) -> None:
        with self.store.transaction():
            operation = self.record(rollback_id)
            if operation.cancel_requested:
                raise RollbackRejected("ROLLBACK_CANCEL_REQUESTED")
            journal = self.journal(operation)
            if (
                operation.status != "ROLLING_BACK"
                or index != len(journal)
                or index >= len(operation.plan.changes)
                or journal
                and journal[-1].state == "INTENT"
            ):
                raise RollbackRejected("ROLLBACK_FILE_INTENT_INVALID")
            self._source_unchanged(operation)
            change = operation.plan.changes[index]
            record = RollbackFileProgress(
                index=index,
                path=change.path,
                expected_hash=change.expected.content_hash,
                restored_hash=change.restore_hash,
                slot_path=operation.slot_path(index),
            )
            self._append(rollback_id, "file.intent", record.model_dump(mode="json"))
            self._save(operation.model_copy(update={"files_written": None}))

    def file_restored(
        self,
        rollback_id: str,
        *,
        moved: WindowsObservedFile | None = None,
        displaced: WindowsObservedFile | None = None,
    ) -> None:
        with self.store.transaction():
            operation = self.record(rollback_id)
            journal = self.journal(operation)
            if operation.status != "ROLLING_BACK" or not journal or journal[-1].state != "INTENT":
                raise RollbackRejected("ROLLBACK_FILE_RESULT_INVALID")
            windows = uses_windows_rollback(operation.plan)
            change = operation.plan.changes[journal[-1].index]
            if (moved is not None) != windows or (
                (displaced is not None) != (windows and change.operation == "update")
            ):
                raise RollbackRejected("ROLLBACK_FILE_RESULT_WRITER_MISMATCH")
            record = journal[-1].model_copy(update={"state": "RESTORED"})
            if displaced is not None:
                record = WindowsRollbackExchangeResult.model_validate(
                    {**record.model_dump(), "windows_moved": moved, "windows_displaced": displaced}
                )
            elif moved is not None:
                record = WindowsRollbackResult.model_validate(
                    {**record.model_dump(), "windows_moved": moved}
                )
            self._append(rollback_id, "file.restored", record.model_dump(mode="json"))
            self._save(operation.model_copy(update={"files_written": len(journal)}))

    def finish(
        self,
        rollback_id: str,
        status: Literal[
            "ROLLED_BACK", "ROLLBACK_CONFLICT", "ROLLBACK_INCOMPLETE", "ROLLBACK_CANCELLED"
        ],
        code: str | None = None,
    ) -> RollbackOperationView:
        with self.store.transaction():
            operation = self.record(rollback_id)
            if status == "ROLLED_BACK" and operation.cancel_requested:
                status, code = "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
            if (
                status == "ROLLBACK_CANCELLED"
                and (
                    operation.status not in {"WAITING_APPROVAL", "ROLLING_BACK"}
                    or not operation.cancel_requested
                )
                or status == "ROLLBACK_CONFLICT"
                and operation.status != "WAITING_APPROVAL"
                or status not in {"ROLLBACK_CONFLICT", "ROLLBACK_CANCELLED"}
                and operation.status != "ROLLING_BACK"
            ):
                raise RollbackRejected("ROLLBACK_FINISH_INVALID")
            journal = self.journal(operation)
            if status == "ROLLBACK_CANCELLED" and (
                any(f.state == "INTENT" for f in journal)
                or operation.status == "WAITING_APPROVAL"
                and self._approval(operation).consumed_at is not None
            ):
                raise RollbackRejected("ROLLBACK_CANCELLATION_UNCONFIRMED")
            if status == "ROLLED_BACK":
                journal = self.journal(operation)
                if len(journal) != len(operation.plan.changes) or any(
                    f.state != "RESTORED" for f in journal
                ):
                    raise RollbackRejected("ROLLBACK_RESULT_INCOMPLETE")
                self._source_unchanged(operation)
            self._save(
                operation.model_copy(
                    update={
                        "status": status,
                        "error_code": code,
                        "files_written": None
                        if status == "ROLLBACK_INCOMPLETE"
                        else operation.files_written,
                    }
                )
            )
            self._append(rollback_id, "rollback.finished", {"status": status, "error_code": code})
            self.store._event(
                operation.plan.source.plan.source_run_id,
                "rollback.finished",
                {"rollback_id": rollback_id, "status": status, "error_code": code},
            )
            return self.view(rollback_id)

    def request_cancel(self, rollback_id: str) -> RollbackOperation:
        """Durable local stop intent independent of the active dispatcher's operation lock."""
        with self.store.transaction():
            operation = self.record(rollback_id)
            if operation.cancel_requested or operation.status not in {
                "WAITING_APPROVAL",
                "ROLLING_BACK",
            }:
                return operation
            updated = operation.model_copy(update={"cancel_requested": True})
            self._save(updated)
            self._append(rollback_id, "rollback.cancel_requested", {"actor": "local_user"})
            self.store._event(
                operation.plan.source.plan.source_run_id,
                "rollback.cancel_requested",
                {"rollback_id": rollback_id},
            )
            return updated

    def cancel_at_boundary(self, rollback_id: str) -> bool:
        if not self.record(rollback_id).cancel_requested:
            return False
        self.finish(rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED")
        return True

    def _approval(self, operation: RollbackOperation) -> Approval:
        row = self.store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?", (operation.approval_id,)
        ).fetchone()
        if row is None:
            raise RollbackRejected("ROLLBACK_APPROVAL_MISSING")
        approval = Approval.model_validate_json(row[0])
        if (
            approval.approval_id != operation.approval_id
            or approval.binding != operation.binding
            or approval.action != operation.action
        ):
            raise ApprovalRejected("APPROVAL_BINDING_MISMATCH")
        return approval

    def view(self, rollback_id: str) -> RollbackOperationView:
        with self.store.snapshot():
            operation = self.record(rollback_id)
            gate = ApprovalService._gate(self._approval(operation), self.clock())
            return RollbackOperationView.model_validate(
                {
                    "operation": operation,
                    "approval": gate,
                    "status": "CANCEL_PENDING"
                    if operation.cancel_requested
                    and operation.status in {"WAITING_APPROVAL", "ROLLING_BACK"}
                    and not (operation.status == "WAITING_APPROVAL" and gate.status == "CONSUMED")
                    else operation.status
                    if operation.status != "WAITING_APPROVAL"
                    else {
                        "WAITING_APPROVAL": "WAITING_APPROVAL",
                        "APPROVED": "APPROVED_NOT_ROLLED_BACK",
                        "DENIED": "DENIED_NOT_ROLLED_BACK",
                        "EXPIRED": "EXPIRED",
                        "CONSUMED": "CONSUMED_REQUIRES_ATTENTION",
                    }[gate.status],
                    "execution_available": rollback_writer_available(operation.plan),
                    "files_written": None
                    if operation.status == "WAITING_APPROVAL" and gate.status == "CONSUMED"
                    else operation.files_written,
                    "file_journal": self.journal(operation),
                }
            )
