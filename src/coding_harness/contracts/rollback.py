"""Independent immutable rollback proposals; preparation and approval never restore files."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from coding_harness.contracts.apply_operation import (
    POSIX_APPLY_WRITER,
    WINDOWS_ATOMIC_APPLY_WRITER,
    ApplyOperation,
)
from coding_harness.contracts.apply_recovery import (
    ApplyObservedFile,
    ApplyRecoveryChoice,
    ApplyRecoveryDecision,
    ApplyRecoveryReview,
    RecoveryFileObservation,
    WindowsObservedFile,
)
from coding_harness.contracts.rollback_recovery import (
    MAX_ROLLBACK_ANCESTORS,
    RollbackCounterAnchor,
    RollbackRecoveryChoice,
    RollbackRecoveryDecision,
    RollbackRecoveryEntry,
    RollbackRecoveryReview,
)
from coding_harness.contracts.types import (
    ApprovalBinding,
    ApprovalGate,
    Contract,
    ProposedAction,
    action_hash,
    content_hash,
)

ROLLBACK_POLICY = "host-rollback-v1"
CONTINUATION_POLICY = "host-rollback-continue-v1"
POSIX_ROLLBACK_WRITER: Literal["posix-text-rollback-v1"] = "posix-text-rollback-v1"
WINDOWS_ROLLBACK_WRITER: Literal["windows-text-rollback-v1"] = "windows-text-rollback-v1"
POSIX_CONTINUATION_WRITER: Literal["posix-text-rollback-continuation-v1"] = (
    "posix-text-rollback-continuation-v1"
)
WINDOWS_CONTINUATION_WRITER: Literal["windows-text-rollback-continuation-v1"] = (
    "windows-text-rollback-continuation-v1"
)
type RollbackWriter = Literal["posix-text-rollback-v1", "windows-text-rollback-v1"]
type ContinuationWriter = Literal[
    "posix-text-rollback-continuation-v1", "windows-text-rollback-continuation-v1"
]


class RollbackScope(Contract):
    source_index: int = Field(ge=0, le=99)
    path: str
    parent_identity_hash: str
    current: RecoveryFileObservation
    original_path: str | None
    original: RecoveryFileObservation | None
    ancestor_counters: list[RollbackCounterAnchor] = Field(
        default_factory=list, max_length=MAX_ROLLBACK_ANCESTORS
    )


class RollbackChange(Contract):
    source_index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    operation: Literal["create", "update", "delete"]
    parent_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected: RecoveryFileObservation
    restore_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    restore_mode: int | None = Field(ge=0, le=0o777)
    retained_path: str = Field(min_length=1, max_length=1200)
    retained: RecoveryFileObservation


def rollback_writer_for(source: ApplyOperation) -> RollbackWriter:
    if source.plan.writer_contract != POSIX_APPLY_WRITER:
        return WINDOWS_ROLLBACK_WRITER
    return POSIX_ROLLBACK_WRITER


def changes_from_review(
    source: ApplyOperation,
    review: ApplyRecoveryReview,
    decision: ApplyRecoveryDecision | None = None,
) -> list[RollbackChange]:
    windows = rollback_writer_for(source) == WINDOWS_ROLLBACK_WRITER
    observation_type = WindowsObservedFile if windows else ApplyObservedFile
    if (
        source.status not in {"APPLIED", "CANCELLED", "APPLY_INCOMPLETE"}
        or review.operation_id != source.operation_id
        or review.operation_identity_hash != source.identity_hash
        or review.plan_hash != source.plan.plan_hash
        or review.project_id != source.plan.project_id
        or review.project_identity_hash != source.plan.project_identity_hash
        or review.operation_status != source.status
        or review.recorded_files_written != source.files_written
        or len(review.entries) != len(source.plan.entries)
    ):
        raise ValueError("ROLLBACK_SOURCE_REVIEW_MISMATCH")
    if decision is not None and (
        decision.operation_id != source.operation_id
        or decision.operation_identity_hash != source.identity_hash
        or decision.source_run_id != source.plan.source_run_id
        or decision.project_id != review.project_id
        or decision.project_identity_hash != review.project_identity_hash
        or decision.control_evidence_hash != review.control_evidence_hash
        or decision.decision_evidence_hash != review.decision_evidence_hash
        or decision.entry != review.pending_decision
    ):
        raise ValueError("ROLLBACK_RECOVERY_DECISION_EVIDENCE_CHANGED")
    changes = []
    for index, entry in enumerate(review.entries):
        original = source.plan.entries[index]
        if entry.index != index or entry.path != original.path:
            raise ValueError("ROLLBACK_REVIEW_SCOPE_MISMATCH")
        if not isinstance(entry.current, observation_type) or (
            entry.retained is not None and not isinstance(entry.retained, observation_type)
        ):
            raise ValueError("ROLLBACK_REVIEW_WRITER_MISMATCH")
        decided = decision is not None and entry == decision.entry
        if (
            entry.assessment == "DIVERGED"
            or not decided
            and (entry.journal_state == "INTENT" or entry.assessment == "UNRESOLVED_INTENT")
        ):
            raise ValueError("ROLLBACK_REQUIRES_CONFIRMED_UNCHANGED_FILES")
        if decided:
            assert decision is not None
            if decision.baseline_hash != original.current_hash:
                raise ValueError("ROLLBACK_RECOVERY_DECISION_EVIDENCE_CHANGED")
            if decision.choice == ApplyRecoveryChoice.ACCEPT_BASELINE:
                if (entry.current.content_hash, entry.current.mode) != (
                    original.current_hash,
                    original.current_mode,
                ):
                    raise ValueError("ROLLBACK_RECOVERY_DECISION_EVIDENCE_CHANGED")
                continue
        elif entry.journal_state != "APPLIED":
            if (entry.journal_state, entry.assessment) not in {
                ("NOT_DISPATCHED", "NOT_DISPATCHED"),
                ("SKIPPED", "NO_WRITE_RECORDED"),
            }:
                raise ValueError("ROLLBACK_REVIEW_INCONSISTENT")
            continue
        slot = source.slot_path(index)
        if (
            windows
            and source.plan.writer_contract != WINDOWS_ATOMIC_APPLY_WRITER
            and original.current_hash is not None
            and original.new_hash is not None
        ):
            raise ValueError("ROLLBACK_WINDOWS_REPLACEMENT_UNSUPPORTED")
        if (
            entry.assessment != ("UNRESOLVED_INTENT" if decided else "RECORDED_RESULT_OBSERVED")
            or entry.parent_matches_journal is not True
            or (entry.current.content_hash, entry.current.mode)
            != (original.new_hash, source.plan.target_modes[original.path])
            or entry.retained_path != slot
            or slot is None
            or entry.retained is None
            or (entry.retained.content_hash, entry.retained.mode)
            != (original.current_hash, original.current_mode)
        ):
            raise ValueError("ROLLBACK_REQUIRES_CONFIRMED_UNCHANGED_FILES")
        changes.append(
            RollbackChange(
                source_index=index,
                path=entry.path,
                operation="delete"
                if original.current_hash is None
                else "create"
                if original.new_hash is None
                else "update",
                parent_identity_hash=entry.parent_identity_hash,
                expected=entry.current,
                restore_hash=original.current_hash,
                restore_mode=original.current_mode,
                retained_path=slot,
                retained=entry.retained,
            )
        )
    if not changes:
        raise ValueError("ROLLBACK_NO_CONFIRMED_CHANGES")
    return changes


class BaseRollbackPlan(Contract):
    schema_version: str
    writer_contract: RollbackWriter = POSIX_ROLLBACK_WRITER
    source: ApplyOperation
    review: ApplyRecoveryReview
    changes: list[RollbackChange] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def coherent_scope(self) -> BaseRollbackPlan:
        if self.writer_contract != rollback_writer_for(self.source):
            raise ValueError("ROLLBACK_REVIEW_WRITER_MISMATCH")
        if self.changes != changes_from_review(self.source, self.review, self.source_decision):
            raise ValueError("ROLLBACK_PLAN_SCOPE_MISMATCH")
        return self

    @property
    def plan_hash(self) -> str:
        return content_hash(self.model_dump_json())

    @property
    def source_review(self) -> ApplyRecoveryReview:
        return self.review

    @property
    def source_decision(self) -> ApplyRecoveryDecision | None:
        return None

    @property
    def scope(self) -> list[RollbackScope]:
        scope = []
        for entry in self.review.entries:
            scope.append(
                RollbackScope(
                    source_index=entry.index,
                    path=entry.path,
                    parent_identity_hash=entry.parent_identity_hash,
                    current=entry.current,
                    original_path=entry.retained_path,
                    original=entry.retained,
                )
            )
        return scope


class RollbackPlan(BaseRollbackPlan):
    schema_version: Literal["rollback-plan-v1"] = "rollback-plan-v1"


class DecidedRollbackPlan(BaseRollbackPlan):
    schema_version: Literal["rollback-after-decision-plan-v1"] = "rollback-after-decision-plan-v1"
    decision: ApplyRecoveryDecision

    @property
    def source_decision(self) -> ApplyRecoveryDecision:
        return self.decision


def observed_rollback_choice(
    change: RollbackChange, entry: RollbackRecoveryEntry, *, windows: bool
) -> RollbackRecoveryChoice | None:
    original, counter = entry.original, entry.counter
    if original is None or counter is None:
        return None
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


def continuation_changes(
    parent: RollbackPlanType,
    review: RollbackRecoveryReview,
    decision: RollbackRecoveryDecision | None = None,
) -> list[RollbackChange]:
    windows = uses_windows_rollback(parent)
    scope = parent.scope
    if (
        review.operation_status not in {"ROLLBACK_CANCELLED", "ROLLBACK_INCOMPLETE"}
        or not review.source_control_matches_plan
        or review.rollback_plan_hash != parent.plan_hash
        or review.project_id != parent.source.plan.project_id
        or review.project_identity_hash != parent.source.plan.project_identity_hash
        or len(review.entries) != len(scope)
    ):
        raise ValueError("ROLLBACK_CONTINUATION_SOURCE_MISMATCH")
    if decision is not None and (
        review.pending_decision != decision.entry
        or (review.rollback_id, review.rollback_identity_hash, review.rollback_plan_hash)
        != (decision.rollback_id, decision.rollback_identity_hash, decision.rollback_plan_hash)
        or (review.project_id, review.project_identity_hash, parent.source.plan.source_run_id)
        != (decision.project_id, decision.project_identity_hash, decision.source_run_id)
        or decision.control_evidence_hash != review.control_evidence_hash
        or decision.decision_evidence_hash != review.decision_evidence_hash
    ):
        raise ValueError("ROLLBACK_CONTINUATION_DECISION_CHANGED")
    mapping = {c.source_index: i for i, c in enumerate(parent.changes)}
    changes: list[RollbackChange] = []
    confirmed = 0
    for original, entry in zip(scope, review.entries, strict=True):
        selected = mapping.get(original.source_index)
        if any(
            item is not None and isinstance(item, WindowsObservedFile) != windows
            for item in (entry.current, entry.original, entry.counter)
        ):
            raise ValueError("ROLLBACK_CONTINUATION_WRITER_UNSUPPORTED")
        accepted = decision if decision is not None and decision.entry == entry else None
        restored_by_decision = (
            accepted is not None and accepted.choice == RollbackRecoveryChoice.ACCEPT_RESTORED
        )
        vacated = (
            windows
            and selected is not None
            and (entry.journal_state == "RESTORED" or restored_by_decision)
            and parent.changes[selected].restore_hash is not None
        )
        original_matches = (
            entry.original is not None and entry.original.content_hash is None
            if vacated
            else entry.original == original.original
        )
        if (
            entry.source_index != original.source_index
            or entry.path != original.path
            or entry.rollback_index != selected
            or entry.parent_identity_hash != original.parent_identity_hash
            or entry.original_path != original.original_path
            or [observed.anchor for observed in entry.ancestor_counters]
            != original.ancestor_counters
            or any(
                anchor.rollback_id == review.rollback_id for anchor in original.ancestor_counters
            )
        ):
            raise ValueError("ROLLBACK_CONTINUATION_SCOPE_MISMATCH")
        if entry.journal_state == "INTENT" and accepted is None:
            raise ValueError("ROLLBACK_CONTINUATION_UNRESOLVED_INTENT")
        if not original_matches:
            raise ValueError("ROLLBACK_CONTINUATION_SCOPE_MISMATCH")
        if any(
            not observed.matches_plan or observed.current != observed.anchor.expected
            for observed in entry.ancestor_counters
        ):
            raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
        if selected is None:
            if (
                entry.journal_state != "NOT_SELECTED"
                or entry.assessment != "UNCHANGED_UNSELECTED"
                or entry.current != original.current
                or entry.counter_path is not None
                or entry.counter is not None
            ):
                raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
            continue
        change = parent.changes[selected]
        slot = str(
            PurePosixPath(change.path).parent
            / ".harness"
            / review.rollback_id
            / f"{selected:04d}.original"
        )
        if (
            entry.counter_path != slot
            or entry.counter is None
            or entry.original_matches_plan != (not vacated)
        ):
            raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
        if accepted is not None:
            if (
                changes
                or observed_rollback_choice(change, entry, windows=windows) != accepted.choice
            ):
                raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
            if accepted.choice == RollbackRecoveryChoice.ACCEPT_BEFORE:
                changes.append(change)
        elif entry.journal_state == "RESTORED":
            if (
                changes
                or entry.assessment != "RECORDED_RESTORE_OBSERVED"
                or (entry.current.content_hash, entry.current.mode)
                != (change.restore_hash, change.restore_mode)
                or (entry.counter.content_hash, entry.counter.mode)
                != (change.expected.content_hash, change.expected.mode)
            ):
                raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
            confirmed += 1
        elif entry.journal_state == "NOT_DISPATCHED":
            if (
                entry.assessment != "NOT_DISPATCHED"
                or entry.current != change.expected
                or entry.counter.content_hash is not None
            ):
                raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
            changes.append(change)
        else:
            raise ValueError("ROLLBACK_CONTINUATION_DIVERGED")
    if confirmed != review.confirmed_file_results or (decision is None and confirmed == 0):
        raise ValueError("ROLLBACK_CONTINUATION_NO_CONFIRMED_PREFIX")
    if not changes:
        raise ValueError("ROLLBACK_CONTINUATION_NO_REMAINING_CHANGES")
    return changes


def continuation_writer_for(parent: RollbackPlanType) -> ContinuationWriter:
    if uses_windows_rollback(parent):
        return WINDOWS_CONTINUATION_WRITER
    return POSIX_CONTINUATION_WRITER


class BaseRollbackContinuationPlan(Contract):
    schema_version: str
    writer_contract: ContinuationWriter = POSIX_CONTINUATION_WRITER
    parent_plan: Annotated[
        RollbackPlan
        | DecidedRollbackPlan
        | RollbackContinuationPlan
        | DecidedRollbackContinuationPlan,
        Field(discriminator="schema_version"),
    ]
    review: RollbackRecoveryReview
    changes: list[RollbackChange] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def coherent_scope(self) -> BaseRollbackContinuationPlan:
        if self.writer_contract != continuation_writer_for(self.parent_plan):
            raise ValueError("ROLLBACK_CONTINUATION_WRITER_UNSUPPORTED")
        if self.changes != continuation_changes(
            self.parent_plan, self.review, self.rollback_decision
        ):
            raise ValueError("ROLLBACK_CONTINUATION_PLAN_SCOPE_MISMATCH")
        return self

    @property
    def source(self) -> ApplyOperation:
        return self.parent_plan.source

    @property
    def source_review(self) -> ApplyRecoveryReview:
        return self.parent_plan.source_review

    @property
    def source_decision(self) -> ApplyRecoveryDecision | None:
        return self.parent_plan.source_decision

    @property
    def rollback_decision(self) -> RollbackRecoveryDecision | None:
        return None

    @property
    def scope(self) -> list[RollbackScope]:
        result = []
        for entry in self.review.entries:
            anchors = [observation.anchor for observation in entry.ancestor_counters]
            if entry.rollback_index is not None:
                assert entry.counter is not None and entry.counter_path is not None
                anchors.append(
                    RollbackCounterAnchor(
                        rollback_id=self.review.rollback_id,
                        index=entry.rollback_index,
                        path=entry.counter_path,
                        expected=entry.counter,
                    )
                )
            result.append(
                RollbackScope(
                    source_index=entry.source_index,
                    path=entry.path,
                    parent_identity_hash=entry.parent_identity_hash,
                    current=entry.current,
                    original_path=entry.original_path,
                    original=entry.original,
                    ancestor_counters=anchors,
                )
            )
        return result

    @property
    def plan_hash(self) -> str:
        return content_hash(self.model_dump_json())


class RollbackContinuationPlan(BaseRollbackContinuationPlan):
    schema_version: Literal["rollback-continuation-plan-v1"] = "rollback-continuation-plan-v1"


class DecidedRollbackContinuationPlan(BaseRollbackContinuationPlan):
    schema_version: Literal["rollback-recovery-continuation-plan-v1"] = (
        "rollback-recovery-continuation-plan-v1"
    )
    decision: RollbackRecoveryDecision

    @property
    def rollback_decision(self) -> RollbackRecoveryDecision:
        return self.decision


RollbackPlanType = Annotated[
    RollbackPlan | DecidedRollbackPlan | RollbackContinuationPlan | DecidedRollbackContinuationPlan,
    Field(discriminator="schema_version"),
]


def uses_windows_rollback(plan: BaseRollbackPlan | BaseRollbackContinuationPlan) -> bool:
    return plan.writer_contract in {WINDOWS_ROLLBACK_WRITER, WINDOWS_CONTINUATION_WRITER}


class RollbackOperation(Contract):
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    plan: RollbackPlanType
    approval_id: str = Field(pattern=r"^approval_[a-f0-9]{32}$")
    created_at: datetime
    status: Literal[
        "WAITING_APPROVAL",
        "ROLLING_BACK",
        "ROLLED_BACK",
        "ROLLBACK_CONFLICT",
        "ROLLBACK_INCOMPLETE",
        "ROLLBACK_CANCELLED",
    ] = "WAITING_APPROVAL"
    files_written: int | None = Field(default=0, ge=0, le=100)
    error_code: str | None = None
    cancel_requested: bool = False

    def slot_path(self, index: int) -> str:
        return str(
            PurePosixPath(self.plan.changes[index].path).parent
            / ".harness"
            / self.rollback_id
            / f"{index:04d}.original"
        )

    @property
    def identity_hash(self) -> str:
        return content_hash(
            self.model_dump_json(include={"rollback_id", "plan", "approval_id", "created_at"})
        )

    @property
    def action(self) -> ProposedAction:
        continuation = isinstance(self.plan, BaseRollbackContinuationPlan)
        arguments: dict[str, JsonValue] = {
            "source_apply_id": self.plan.source.operation_id,
            "plan_hash": self.plan.plan_hash,
            "project_id": self.plan.source.plan.project_id,
            "writer_contract": self.plan.writer_contract,
        }
        if isinstance(self.plan, BaseRollbackContinuationPlan):
            arguments["source_rollback_id"] = self.plan.review.rollback_id
            if self.plan.rollback_decision is not None:
                arguments["source_rollback_recovery_decision_id"] = (
                    self.plan.rollback_decision.decision_id
                )
        if self.plan.source_decision is not None:
            arguments["source_recovery_decision_id"] = self.plan.source_decision.decision_id
        tool = "host_rollback_continuation" if continuation else "host_rollback"
        return ProposedAction(
            tool_name=tool,
            arguments=arguments,
            arguments_hash=action_hash(tool, arguments),
        )

    @property
    def binding(self) -> ApprovalBinding:
        return ApprovalBinding(
            run_id=self.plan.source.plan.source_run_id,
            operation_id=self.rollback_id,
            operation="host.rollback.continue"
            if isinstance(self.plan, BaseRollbackContinuationPlan)
            else "host.rollback",
            arguments_hash=self.action.arguments_hash,
            artifact_hash=self.plan.plan_hash,
            baseline_hash=self.plan.review.observation_hash,
            policy_revision=CONTINUATION_POLICY
            if isinstance(self.plan, BaseRollbackContinuationPlan)
            else ROLLBACK_POLICY,
        )


class RollbackFileProgress(Contract):
    index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    expected_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    restored_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    slot_path: str = Field(min_length=1, max_length=1200)
    state: Literal["INTENT", "RESTORED"] = "INTENT"


class WindowsRollbackResult(RollbackFileProgress):
    windows_moved: WindowsObservedFile

    @model_validator(mode="after")
    def coherent_move(self) -> WindowsRollbackResult:
        expected = self.restored_hash or self.expected_hash
        if (
            self.state != "RESTORED"
            or expected is None
            or self.windows_moved.content_hash != expected
        ):
            raise ValueError("ROLLBACK_WINDOWS_RESULT_INVALID")
        return self


class WindowsRollbackExchangeResult(WindowsRollbackResult):
    windows_displaced: WindowsObservedFile

    @model_validator(mode="after")
    def coherent_exchange(self) -> WindowsRollbackExchangeResult:
        if (
            self.restored_hash is None
            or self.expected_hash is None
            or self.windows_displaced.content_hash != self.expected_hash
            or self.windows_displaced.version_hash == self.windows_moved.version_hash
        ):
            raise ValueError("ROLLBACK_WINDOWS_RESULT_INVALID")
        return self


type RollbackJournalEntry = (
    RollbackFileProgress | WindowsRollbackResult | WindowsRollbackExchangeResult
)


def windows_rollback_matches(
    record: WindowsRollbackResult,
    current: RecoveryFileObservation,
    counter: RecoveryFileObservation | None,
) -> bool:
    if isinstance(record, WindowsRollbackExchangeResult):
        return current == record.windows_moved and counter == record.windows_displaced
    moved = counter if record.expected_hash is not None else current
    return moved == record.windows_moved


class RollbackOperationView(Contract):
    operation: RollbackOperation
    approval: ApprovalGate
    status: Literal[
        "WAITING_APPROVAL",
        "APPROVED_NOT_ROLLED_BACK",
        "DENIED_NOT_ROLLED_BACK",
        "EXPIRED",
        "CONSUMED_REQUIRES_ATTENTION",
        "CANCEL_PENDING",
        "ROLLING_BACK",
        "ROLLED_BACK",
        "ROLLBACK_CONFLICT",
        "ROLLBACK_INCOMPLETE",
        "ROLLBACK_CANCELLED",
    ]
    execution_available: bool = False
    files_written: int | None = Field(default=0, ge=0, le=100)
    file_journal: list[RollbackJournalEntry] = Field(default_factory=list, max_length=100)


class RollbackCancellation(Contract):
    status: Literal["CANCEL_PENDING", "CANCELLED", "RECOVERY_REQUIRED", "ALREADY_FINISHED"]
    operation: RollbackOperationView
    cancellation_confirmed: bool
    effects_reversed: Literal[False] = False
