"""Persist the operator's observed rollback outcome alongside the original evidence."""

import json

from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.rollback import (
    RollbackChange,
    RollbackJournalEntry,
    RollbackOperation,
    uses_windows_rollback,
)
from coding_harness.contracts.rollback_recovery import (
    RollbackRecoveryChoice,
    RollbackRecoveryDecision,
    RollbackRecoveryEntry,
    RollbackRecoveryReview,
)
from coding_harness.contracts.types import Event, new_id, utc_now
from coding_harness.state.rollback import RollbackOperations
from coding_harness.state.sqlite import SQLiteStore

_EVENT_KIND = "rollback.recovery_decided"


class RollbackRecoveryDecisionRejected(ValueError):
    """Fixed diagnostics from the decision controller."""


def matches_decision(
    decision: RollbackRecoveryDecision, evidence_hash: str, choice: RollbackRecoveryChoice
) -> RollbackRecoveryDecision:
    if (decision.decision_evidence_hash, decision.choice) != (evidence_hash, choice):
        raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_ALREADY_RECORDED")
    return decision


def _intent_change(
    operation: RollbackOperation, journal: list[RollbackJournalEntry], entry: RollbackRecoveryEntry
) -> RollbackChange | None:
    index = entry.rollback_index
    if (
        operation.status != "ROLLBACK_INCOMPLETE"
        or index is None
        or not journal
        or index != len(journal) - 1
        or journal[index].state != "INTENT"
        or journal[index].index != index
        or entry.journal_state != "INTENT"
        or entry.assessment != "UNRESOLVED_INTENT"
    ):
        return None
    change = operation.plan.changes[index]
    scope = operation.plan.scope[change.source_index]
    if (
        (entry.path, entry.source_index, entry.parent_identity_hash, entry.original_path)
        != (change.path, change.source_index, change.parent_identity_hash, change.retained_path)
        or entry.counter_path != journal[index].slot_path
        or entry.original is None
        or entry.counter is None
        or isinstance(entry.current, WindowsObservedFile) != uses_windows_rollback(operation.plan)
        or [item.anchor for item in entry.ancestor_counters] != scope.ancestor_counters
        or any(
            not item.matches_plan or item.current != item.anchor.expected
            for item in entry.ancestor_counters
        )
    ):
        return None
    return change


def _observed_choice(
    operation: RollbackOperation, change: RollbackChange, entry: RollbackRecoveryEntry
) -> RollbackRecoveryChoice | None:
    original, counter = entry.original, entry.counter
    assert original is not None and counter is not None
    windows = uses_windows_rollback(operation.plan)
    restored = (change.restore_hash, change.restore_mode)
    candidate = (change.expected.content_hash, change.expected.mode)
    observed_counter = (counter.content_hash, counter.mode)
    original_matches = original == change.retained
    if (
        entry.current == change.expected
        and original_matches
        and (observed_counter == (None, None) or not windows and observed_counter == restored)
    ):
        return RollbackRecoveryChoice.ACCEPT_BEFORE
    if (
        (entry.current.content_hash, entry.current.mode) == restored
        and (original.content_hash is None if windows else original_matches)
        and observed_counter == candidate
    ):
        return RollbackRecoveryChoice.ACCEPT_RESTORED
    return None


class RollbackRecoveryDecisions:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def _find(
        self, operation: RollbackOperation, journal: list[RollbackJournalEntry], control_hash: str
    ) -> RollbackRecoveryDecision | None:
        source = operation.plan.source.plan
        rows = self.store.db.execute(
            "SELECT seq, data FROM events WHERE run_id=? AND json_extract(data, '$.kind')=? "
            "AND json_extract(data, '$.payload.rollback_id')=? LIMIT 2",
            (source.source_run_id, _EVENT_KIND, operation.rollback_id),
        ).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_AUDIT_MISMATCH")
        seq, raw = rows[0]
        event = Event.model_validate_json(raw)
        decision = RollbackRecoveryDecision.model_validate_json(json.dumps(event.payload))
        change = _intent_change(operation, journal, decision.entry)
        if (
            (event.seq, event.run_id, event.kind) != (seq, source.source_run_id, _EVENT_KIND)
            or (decision.rollback_id, decision.rollback_identity_hash, decision.rollback_plan_hash)
            != (operation.rollback_id, operation.identity_hash, operation.plan.plan_hash)
            or (decision.source_run_id, decision.project_id, decision.project_identity_hash)
            != (source.source_run_id, source.project_id, source.project_identity_hash)
            or decision.control_evidence_hash != control_hash
            or change is None
            or _observed_choice(operation, change, decision.entry) != decision.choice
        ):
            raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_DECISION_AUDIT_MISMATCH")
        return decision

    def find(self, rollback_id: str) -> RollbackRecoveryDecision | None:
        with self.store.snapshot():
            operation, journal, digest, _ = RollbackOperations(self.store).recovery_evidence(
                rollback_id
            )
            return self._find(operation, journal, digest)

    def record(
        self, review: RollbackRecoveryReview, evidence_hash: str, choice: RollbackRecoveryChoice
    ) -> RollbackRecoveryDecision:
        with self.store.transaction():
            operation, journal, digest, source_matches = RollbackOperations(
                self.store
            ).recovery_evidence(review.rollback_id)
            existing = self._find(operation, journal, digest)
            if existing is not None:
                return matches_decision(existing, evidence_hash, choice)
            entry = review.pending_decision
            if entry is None:
                raise RollbackRecoveryDecisionRejected("ROLLBACK_RECOVERY_NO_PENDING_INTENT")
            source = operation.plan.source.plan
            if (
                not source_matches
                or review.decision_evidence_hash != evidence_hash
                or review.control_evidence_hash != digest
                or (review.rollback_identity_hash, review.rollback_plan_hash)
                != (operation.identity_hash, operation.plan.plan_hash)
                or (review.project_id, review.project_identity_hash)
                != (source.project_id, source.project_identity_hash)
            ):
                raise RollbackRecoveryDecisionRejected(
                    "ROLLBACK_RECOVERY_DECISION_EVIDENCE_CHANGED"
                )
            change = _intent_change(operation, journal, entry)
            if change is None or _observed_choice(operation, change, entry) != choice:
                raise RollbackRecoveryDecisionRejected(
                    "ROLLBACK_RECOVERY_CHOICE_NOT_SUPPORTED_BY_OBSERVATION"
                )
            decision = RollbackRecoveryDecision(
                decision_id=new_id("rollback_recovery"),
                rollback_id=operation.rollback_id,
                rollback_identity_hash=operation.identity_hash,
                rollback_plan_hash=operation.plan.plan_hash,
                source_run_id=source.source_run_id,
                control_evidence_hash=digest,
                decision_evidence_hash=evidence_hash,
                project_id=source.project_id,
                project_identity_hash=source.project_identity_hash,
                choice=choice,
                entry=entry,
                recorded_at=utc_now(),
            )
            self.store._event(decision.source_run_id, _EVENT_KIND, decision.model_dump(mode="json"))
            return decision
