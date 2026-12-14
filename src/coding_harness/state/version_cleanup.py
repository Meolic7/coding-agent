"""Retained-version ownership, live references, and immutable cleanup approvals."""

import json
import re
import sys
from dataclasses import dataclass
from typing import Literal

from coding_harness.contracts.apply_operation import (
    ApplyFileProgress,
    ApplyOperation,
    ResumedApplyPlan,
)
from coding_harness.contracts.apply_recovery import RecoveryFileObservation, WindowsObservedFile
from coding_harness.contracts.errors import ApprovalRejected
from coding_harness.contracts.rollback import (
    RollbackJournalEntry,
    RollbackOperation,
    WindowsRollbackExchangeResult,
    WindowsRollbackResult,
)
from coding_harness.contracts.types import Approval, Decision, Event, new_id, utc_now
from coding_harness.contracts.version_cleanup import (
    CLEANUP_ID_PATTERN,
    OPERATION_ID_PATTERN,
    VERSION_CLEANUP_POLICY,
    VersionCleanupOperation,
    VersionCleanupPlan,
    VersionCleanupView,
)
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.rollback import RollbackOperations
from coding_harness.state.sqlite import SQLiteStore

_PREPARED = "version_cleanup.prepared"
_STARTED = "version_cleanup.started"
_FINISHED = "version_cleanup.finished"


class VersionCleanupRejected(ValueError):
    """Fixed retained-version diagnostics."""


def cleanup_available(operation: VersionCleanupOperation) -> bool:
    windows = isinstance(operation.plan.version.version, WindowsObservedFile)
    return sys.platform == ("win32" if windows else "linux")


def _start_payload(operation: VersionCleanupOperation) -> dict[str, object]:
    return {
        "cleanup_id": operation.cleanup_id,
        "plan_hash": operation.plan.plan_hash,
        "slot_path": operation.plan.version.slot_path,
    }


def _cleanup_claims(store: SQLiteStore, run_id: str) -> dict[str, list[str]]:
    claims: dict[str, list[str]] = {}
    for slot, cleanup_id in store.db.execute(
        "SELECT json_extract(data, '$.payload.slot_path'), "
        "json_extract(data, '$.payload.cleanup_id') "
        "FROM events WHERE run_id=? AND json_extract(data, '$.kind')=?",
        (run_id, _STARTED),
    ):
        if not isinstance(slot, str) or not isinstance(cleanup_id, str):
            raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
        claims.setdefault(slot, []).append(cleanup_id)
    return claims


def require_unclaimed_versions(store: SQLiteStore, run_id: str, slots: set[str]) -> None:
    if slots and not slots.isdisjoint(_cleanup_claims(store, run_id)):
        raise VersionCleanupRejected("VERSION_CLEANUP_ALREADY_STARTED_FOR_SLOT")


@dataclass(frozen=True)
class CleanupControl:
    operation: ApplyOperation | RollbackOperation
    journal: list[ApplyFileProgress] | list[RollbackJournalEntry]
    evidence_hash: str
    source_matches: bool
    references: dict[str, list[str]]

    @property
    def source(self) -> ApplyOperation:
        return (
            self.operation
            if isinstance(self.operation, ApplyOperation)
            else self.operation.plan.source
        )

    @property
    def ready(self) -> bool:
        return self.source_matches and self.operation.status in {"APPLIED", "ROLLED_BACK"}

    def matches_version(self, index: int, observed: RecoveryFileObservation) -> bool:
        if index >= len(self.journal):
            return False
        record = self.journal[index]
        if isinstance(self.operation, ApplyOperation):
            entry = self.operation.plan.entries[index]
            return record.state == "APPLIED" and (observed.content_hash, observed.mode) == (
                entry.current_hash,
                entry.current_mode,
            )
        if record.state != "RESTORED":
            return False
        change = self.operation.plan.changes[index]
        if isinstance(observed, WindowsObservedFile):
            if isinstance(record, WindowsRollbackExchangeResult):
                return observed == record.windows_displaced
            return (
                change.expected.content_hash is not None
                and isinstance(record, WindowsRollbackResult)
                and observed == record.windows_moved
            )
        return (observed.content_hash, observed.mode) == (
            change.expected.content_hash,
            change.expected.mode,
        )

    def parent_matches(self, index: int, observed: str) -> bool:
        if isinstance(self.operation, ApplyOperation):
            record = self.journal[index]
            assert isinstance(record, ApplyFileProgress)
            return record.parent_identity_hash in {None, observed}
        return self.operation.plan.changes[index].parent_identity_hash == observed


class VersionCleanupOperations:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def control(self, operation_id: str) -> CleanupControl:
        if re.fullmatch(OPERATION_ID_PATTERN, operation_id) is None:
            raise VersionCleanupRejected("VERSION_CLEANUP_SOURCE_ID_INVALID")
        with self.store.snapshot():
            if operation_id.startswith("apply_"):
                operation, apply_journal, digest = ApplyOperations(self.store).evidence(
                    operation_id
                )
                references = _cleanup_claims(self.store, operation.plan.source_run_id)
                self._apply_references(operation, references)
                self._rollback_references(operation_id, references)
                return CleanupControl(operation, apply_journal, digest, True, references)
            rollback, rollback_journal, digest, matches = RollbackOperations(
                self.store
            ).recovery_evidence(operation_id)
            references = _cleanup_claims(self.store, rollback.plan.source.plan.source_run_id)
            self._rollback_references(
                rollback.plan.source.operation_id, references, rollback_id=operation_id
            )
            return CleanupControl(rollback, rollback_journal, digest, matches, references)

    def _live(self, operation: ApplyOperation | RollbackOperation) -> bool:
        if operation.status == "WAITING_APPROVAL":
            gate = (
                ApplyOperations(self.store).view(operation.operation_id).approval
                if isinstance(operation, ApplyOperation)
                else RollbackOperations(self.store).view(operation.rollback_id).approval
            )
            return gate.status in {"WAITING_APPROVAL", "APPROVED", "CONSUMED"}
        return operation.status in {
            "APPLYING",
            "APPLY_INCOMPLETE",
            "ROLLING_BACK",
            "ROLLBACK_INCOMPLETE",
        } or (
            operation.status in {"CANCELLED", "ROLLBACK_CANCELLED"}
            and bool(operation.files_written)
        )

    def _apply_references(self, source: ApplyOperation, references: dict[str, list[str]]) -> None:
        operations = ApplyOperations(self.store)
        for (key,) in self.store.db.execute(
            "SELECT operation_id FROM apply_operations WHERE source_run_id=? ORDER BY operation_id",
            (source.plan.source_run_id,),
        ):
            choice = operations.record(key)
            if (
                isinstance(choice.plan, ResumedApplyPlan)
                and choice.plan.recovery.operation_id == source.operation_id
                and self._live(choice)
            ):
                for entry in choice.plan.recovery.entries:
                    if (
                        entry.retained_path is not None
                        and entry.retained
                        and entry.retained.content_hash is not None
                    ):
                        references.setdefault(entry.retained_path, []).append(key)

    def _rollback_references(
        self, apply_id: str, references: dict[str, list[str]], *, rollback_id: str | None = None
    ) -> None:
        if self.store._schema_versions()[-1] < 7:
            return
        operations = RollbackOperations(self.store)
        for (key,) in self.store.db.execute(
            "SELECT rollback_id FROM rollback_operations WHERE source_apply_id=? "
            "ORDER BY rollback_id",
            (apply_id,),
        ):
            rollback = operations.record(key)
            if not self._live(rollback):
                continue
            for entry in rollback.plan.scope:
                if rollback_id is None:
                    if (
                        entry.original_path is not None
                        and entry.original
                        and entry.original.content_hash is not None
                    ):
                        references.setdefault(entry.original_path, []).append(key)
                else:
                    for anchor in entry.ancestor_counters:
                        if (
                            anchor.rollback_id == rollback_id
                            and anchor.expected.content_hash is not None
                        ):
                            references.setdefault(anchor.path, []).append(key)

    def prepare(self, plan: VersionCleanupPlan, *, ttl_seconds: int = 900) -> VersionCleanupView:
        encoded = plan.model_dump_json()
        if len(encoded.encode()) > 1024 * 1024:
            raise VersionCleanupRejected("VERSION_CLEANUP_PLAN_SIZE_LIMIT")
        plan = VersionCleanupPlan.model_validate_json(encoded)
        with self.store.transaction():
            source = self._verify_eligible(plan).source
            run = self.store.read_run(source.plan.source_run_id)
            if self.store.read_session(run.session_id).purge_started_at:
                raise VersionCleanupRejected("VERSION_CLEANUP_SOURCE_BEING_DELETED")
            cleanup = VersionCleanupOperation(
                cleanup_id=new_id("version_cleanup"),
                plan=plan,
                approval_id=new_id("approval"),
                created_at=utc_now(),
            )
            ask = Decision(
                effect="ASK",
                reason_code="HOST_VERSION_CLEANUP_REQUIRES_USER",
                policy_revision=VERSION_CLEANUP_POLICY,
                action_hash=cleanup.action.arguments_hash,
            )
            approval = (
                ApprovalService(self.store)
                .new_request(cleanup.action, ask, cleanup.binding, ttl_seconds=ttl_seconds)
                .model_copy(update={"approval_id": cleanup.approval_id})
            )
            self.store._create_approval(approval)
            self.store._event(source.plan.source_run_id, _PREPARED, cleanup.model_dump(mode="json"))
            return self.view(source.plan.source_run_id, cleanup.cleanup_id)

    def _verify_eligible(self, plan: VersionCleanupPlan) -> CleanupControl:
        control = self.control(plan.review.operation_id)
        source, operation, version = control.source, control.operation, plan.version
        if (
            not control.ready
            or control.evidence_hash != plan.review.control_evidence_hash
            or operation.identity_hash != plan.review.operation_identity_hash
            or operation.status != plan.review.operation_status
            or source.plan.source_run_id != plan.review.source_run_id
            or source.plan.project_root_ref != plan.review.project_root_ref
            or source.plan.project_id != plan.review.project_id
            or source.plan.project_identity_hash != plan.review.project_identity_hash
            or version.index >= len(control.journal)
            or control.journal[version.index].path != version.project_path
            or operation.slot_path(version.index) != version.slot_path
            or not control.matches_version(version.index, version.version)
            or control.references.get(version.slot_path)
        ):
            raise VersionCleanupRejected("VERSION_CLEANUP_OBSERVATION_CHANGED")
        return control

    def begin(self, run_id: str, cleanup: VersionCleanupOperation, parent_identity: str) -> None:
        with self.store.transaction():
            view = self.view(run_id, cleanup.cleanup_id)
            if view.operation != cleanup or view.status != "NOT_STARTED":
                raise VersionCleanupRejected("VERSION_CLEANUP_NOT_WAITING")
            if not view.execution_available:
                raise VersionCleanupRejected("VERSION_CLEANUP_PLATFORM_UNSUPPORTED")
            control = self._verify_eligible(cleanup.plan)
            if not control.parent_matches(cleanup.plan.index, parent_identity):
                raise VersionCleanupRejected("VERSION_CLEANUP_PARENT_CHANGED")
            self.store._consume_approval(cleanup.binding, utc_now())
            self.store._event(run_id, _STARTED, _start_payload(cleanup))

    def finish(
        self, run_id: str, cleanup_id: str, *, error_code: str | None = None
    ) -> VersionCleanupView:
        with self.store.transaction():
            view = self.view(run_id, cleanup_id)
            if view.status != "CLEANING":
                raise VersionCleanupRejected("VERSION_CLEANUP_FINISH_INVALID")
            self.store._event(
                run_id, _FINISHED, {"cleanup_id": cleanup_id, "error_code": error_code}
            )
            return self.view(run_id, cleanup_id)

    def view(self, run_id: str, cleanup_id: str) -> VersionCleanupView:
        if re.fullmatch(CLEANUP_ID_PATTERN, cleanup_id) is None:
            raise VersionCleanupRejected("VERSION_CLEANUP_ID_INVALID")
        with self.store.snapshot():
            rows = self.store.db.execute(
                "SELECT seq, data FROM events WHERE run_id=? AND json_extract(data, '$.kind')=? "
                "AND json_extract(data, '$.payload.cleanup_id')=? LIMIT 2",
                (run_id, _PREPARED, cleanup_id),
            ).fetchall()
            if not rows:
                raise KeyError(cleanup_id)
            if len(rows) != 1:
                raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
            sequence, raw = rows[0]
            event = Event.model_validate_json(raw)
            operation = VersionCleanupOperation.model_validate_json(json.dumps(event.payload))
            approval_row = self.store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (operation.approval_id,)
            ).fetchone()
            if approval_row is None:
                raise VersionCleanupRejected("VERSION_CLEANUP_APPROVAL_MISSING")
            approval = Approval.model_validate_json(approval_row[0])
            if (
                event.seq != sequence
                or event.run_id != run_id
                or event.kind != _PREPARED
                or operation.cleanup_id != cleanup_id
                or operation.plan.review.source_run_id != run_id
                or approval.approval_id != operation.approval_id
                or approval.binding != operation.binding
                or approval.action != operation.action
            ):
                raise ApprovalRejected("VERSION_CLEANUP_APPROVAL_BINDING_MISMATCH")
            lifecycle = self.store.db.execute(
                "SELECT seq, data FROM events WHERE run_id=? "
                "AND json_extract(data, '$.kind') IN (?, ?) "
                "AND json_extract(data, '$.payload.cleanup_id')=? ORDER BY seq LIMIT 3",
                (run_id, _STARTED, _FINISHED, cleanup_id),
            ).fetchall()
            status: Literal["NOT_STARTED", "CLEANING", "CLEANED", "CLEANUP_INCOMPLETE"] = (
                "NOT_STARTED"
            )
            error = None
            if lifecycle:
                if len(lifecycle) > 2 or approval.consumed_at is None:
                    raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
                start_seq, raw = lifecycle[0]
                start = Event.model_validate_json(raw)
                if (
                    start.run_id != run_id
                    or start.seq != start_seq
                    or start_seq <= sequence
                    or start.kind != _STARTED
                    or start.payload != _start_payload(operation)
                ):
                    raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
                status = "CLEANING"
                if len(lifecycle) == 2:
                    finish_seq, raw = lifecycle[1]
                    finish = Event.model_validate_json(raw)
                    code = finish.payload.get("error_code")
                    if (
                        finish.run_id != run_id
                        or finish.seq != finish_seq
                        or finish_seq <= start_seq
                        or finish.kind != _FINISHED
                        or finish.payload != {"cleanup_id": cleanup_id, "error_code": code}
                        or code is not None
                        and (
                            not isinstance(code, str)
                            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", code) is None
                        )
                    ):
                        raise VersionCleanupRejected("VERSION_CLEANUP_AUDIT_MISMATCH")
                    assert code is None or isinstance(code, str)
                    error = code
                    status = "CLEANED" if code is None else "CLEANUP_INCOMPLETE"
            return VersionCleanupView(
                operation=operation,
                approval=ApprovalService._gate(approval, utc_now()),
                status=status,
                execution_available=cleanup_available(operation),
                files_removed=0 if status == "NOT_STARTED" else 1 if status == "CLEANED" else None,
                error_code=error,
                quarantine_path=operation.quarantine_path
                if status in {"CLEANING", "CLEANUP_INCOMPLETE"}
                and not isinstance(operation.plan.version.version, WindowsObservedFile)
                else None,
            )
