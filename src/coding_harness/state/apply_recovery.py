"""Store explicit apply recovery decisions in the source run audit stream."""

import json

from coding_harness.contracts.apply_operation import WINDOWS_APPLY_WRITER, ApplyOperation
from coding_harness.contracts.apply_recovery import (
    ApplyRecoveryChoice,
    ApplyRecoveryDecision,
    ApplyRecoveryReview,
    WindowsObservedFile,
    recovery_choice,
)
from coding_harness.contracts.types import Event, new_id, utc_now
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore

_EVENT_KIND = "apply.recovery_decided"


class ApplyRecoveryDecisionRejected(ValueError):
    """Fixed control diagnostics only."""


class ApplyRecoveryDecisions:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def _find(self, operation: ApplyOperation) -> ApplyRecoveryDecision | None:
        run_id = operation.plan.source_run_id
        rows = self.store.db.execute(
            "SELECT seq, data FROM events WHERE run_id=? "
            "AND json_extract(data, '$.kind')=? "
            "AND json_extract(data, '$.payload.operation_id')=? LIMIT 2",
            (run_id, _EVENT_KIND, operation.operation_id),
        ).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_AUDIT_MISMATCH")
        seq, raw = rows[0]
        event = Event.model_validate_json(raw)
        decision = ApplyRecoveryDecision.model_validate_json(json.dumps(event.payload))
        entry = decision.entry
        if (
            event.seq != seq
            or event.run_id != run_id
            or event.kind != _EVENT_KIND
            or operation.status != "APPLY_INCOMPLETE"
            or decision.source_run_id != run_id
            or decision.operation_id != operation.operation_id
            or decision.operation_identity_hash != operation.identity_hash
            or decision.project_id != operation.plan.project_id
            or decision.project_identity_hash != operation.plan.project_identity_hash
            or entry.index >= len(operation.plan.entries)
            or entry.path != operation.plan.entries[entry.index].path
            or entry.retained_path != operation.slot_path(entry.index)
            or decision.baseline_hash != operation.plan.entries[entry.index].current_hash
        ):
            raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_AUDIT_MISMATCH")
        return decision

    def find(self, operation_id: str) -> ApplyRecoveryDecision | None:
        with self.store.snapshot():
            return self._find(ApplyOperations(self.store).record(operation_id))

    def record(
        self, review: ApplyRecoveryReview, evidence_hash: str, choice: ApplyRecoveryChoice
    ) -> ApplyRecoveryDecision:
        with self.store.transaction():
            operation, journal, digest = ApplyOperations(self.store).evidence(review.operation_id)
            existing = self._find(operation)
            if existing is not None:
                return matched_decision(existing, evidence_hash, choice)
            entry = review.pending_decision
            if entry is None or operation.status != "APPLY_INCOMPLETE":
                raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_NO_PENDING_INTENT")
            if (
                digest != review.control_evidence_hash
                or review.decision_evidence_hash != evidence_hash
                or review.operation_identity_hash != operation.identity_hash
                or review.plan_hash != operation.plan.plan_hash
                or review.project_id != operation.plan.project_id
                or review.project_identity_hash != operation.plan.project_identity_hash
                or entry.index >= len(journal)
                or journal[entry.index].state != "INTENT"
                or entry.path != journal[entry.index].path
                or entry.retained_path != journal[entry.index].slot_path
                or entry.parent_identity_hash != journal[entry.index].parent_identity_hash
            ):
                raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_EVIDENCE_CHANGED")
            before = operation.plan.entries[entry.index]
            windows = operation.plan.writer_contract == WINDOWS_APPLY_WRITER
            observed = (entry.current.content_hash, entry.current.mode)
            expected = (
                (before.new_hash, operation.plan.target_modes[before.path])
                if choice == ApplyRecoveryChoice.ACCEPT_RESULT
                else (before.current_hash, before.current_mode)
            )
            if (
                observed != expected
                or recovery_choice(entry, before.current_hash) != choice
                or any(
                    item is not None and isinstance(item, WindowsObservedFile) != windows
                    for item in (entry.current, entry.retained)
                )
                or choice == ApplyRecoveryChoice.ACCEPT_RESULT
                and (entry.retained is None or entry.retained.mode != before.current_mode)
            ):
                raise ApplyRecoveryDecisionRejected(
                    "APPLY_RECOVERY_CHOICE_NOT_SUPPORTED_BY_OBSERVATION"
                )
            decision = ApplyRecoveryDecision(
                decision_id=new_id("apply_recovery"),
                operation_id=operation.operation_id,
                operation_identity_hash=operation.identity_hash,
                source_run_id=operation.plan.source_run_id,
                control_evidence_hash=digest,
                decision_evidence_hash=evidence_hash,
                project_id=operation.plan.project_id,
                project_identity_hash=operation.plan.project_identity_hash,
                baseline_hash=before.current_hash,
                entry=entry,
                choice=choice,
                recorded_at=utc_now(),
            )
            self.store._event(decision.source_run_id, _EVENT_KIND, decision.model_dump(mode="json"))
            return decision


def matched_decision(
    decision: ApplyRecoveryDecision, evidence_hash: str, choice: ApplyRecoveryChoice
) -> ApplyRecoveryDecision:
    if (decision.decision_evidence_hash, decision.choice) != (evidence_hash, choice):
        raise ApplyRecoveryDecisionRejected("APPLY_RECOVERY_DECISION_ALREADY_RECORDED")
    return decision
