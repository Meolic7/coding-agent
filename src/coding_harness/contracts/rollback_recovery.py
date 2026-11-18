"""Read-only observations of settled rollback journals, source scope and retained versions."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import Field, model_validator

from coding_harness.contracts.apply_recovery import RecoveryFileObservation, WindowsObservedFile
from coding_harness.contracts.types import Contract, content_hash

# Each new generation requires a newly confirmed file and retains at least one remaining action.
MAX_ROLLBACK_ANCESTORS = 99


class RollbackCounterAnchor(Contract):
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1200)
    expected: RecoveryFileObservation


class RollbackCounterObservation(Contract):
    anchor: RollbackCounterAnchor
    current: RecoveryFileObservation
    matches_plan: bool


class RollbackRecoveryEntry(Contract):
    source_index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    rollback_index: int | None = Field(ge=0, le=99)
    journal_state: Literal["NOT_SELECTED", "NOT_DISPATCHED", "INTENT", "RESTORED"]
    parent_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    current: RecoveryFileObservation
    current_state: Literal["BEFORE_ROLLBACK", "RESTORED", "UNCHANGED", "OTHER"]
    original_path: str | None = Field(max_length=1200)
    original: RecoveryFileObservation | None
    original_matches_plan: bool | None
    counter_path: str | None = Field(max_length=1200)
    counter: RecoveryFileObservation | None
    counter_state: Literal[
        "NOT_REFERENCED", "MISSING", "EXPECTED_CANDIDATE", "RESTORE_STAGING", "OTHER"
    ]
    assessment: Literal[
        "UNCHANGED_UNSELECTED",
        "NOT_DISPATCHED",
        "RECORDED_RESTORE_OBSERVED",
        "RECORDED_RESTORE_VERSION_UNKNOWN",
        "UNRESOLVED_INTENT",
        "DIVERGED",
    ]
    ancestor_counters: list[RollbackCounterObservation] = Field(
        default_factory=list, max_length=MAX_ROLLBACK_ANCESTORS
    )

    @model_validator(mode="after")
    def coherent_writer(self) -> "RollbackRecoveryEntry":
        windows = isinstance(self.current, WindowsObservedFile)
        if (
            any(
                item is not None and isinstance(item, WindowsObservedFile) != windows
                for item in (self.original, self.counter)
            )
            or any(
                isinstance(counter.anchor.expected, WindowsObservedFile) != windows
                or isinstance(counter.current, WindowsObservedFile) != windows
                for counter in self.ancestor_counters
            )
            or not windows
            and self.assessment == "RECORDED_RESTORE_VERSION_UNKNOWN"
        ):
            raise ValueError("ROLLBACK_RECOVERY_WRITER_MISMATCH")
        return self


class RollbackRecoveryReview(Contract):
    schema_version: Literal["rollback-recovery-review-v2"] = "rollback-recovery-review-v2"
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    rollback_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    rollback_plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    control_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_control_matches_plan: bool
    operation_status: Literal[
        "ROLLED_BACK", "ROLLBACK_CONFLICT", "ROLLBACK_INCOMPLETE", "ROLLBACK_CANCELLED"
    ]
    recorded_files_written: int | None = Field(ge=0, le=100)
    confirmed_file_results: int = Field(ge=0, le=100)
    observed_at: datetime
    status: Literal["REVIEWED_NOT_AUTHORIZED", "REQUIRES_ATTENTION"]
    entries: list[RollbackRecoveryEntry] = Field(min_length=1, max_length=100)
    files_written: Literal[0] = 0
    continuation_authorized: Literal[False] = False
    consistent_project_snapshot_claimed: Literal[False] = False

    @property
    def observation_hash(self) -> str:
        return content_hash(self.model_dump_json())

    @property
    def decision_evidence_hash(self) -> str:
        return content_hash(self.model_dump_json(exclude={"observed_at"}))

    @property
    def pending_decision(self) -> RollbackRecoveryEntry | None:
        intents = [entry for entry in self.entries if entry.journal_state == "INTENT"]
        if (
            self.operation_status == "ROLLBACK_INCOMPLETE"
            and self.source_control_matches_plan
            and len(intents) == 1
            and intents[0].assessment == "UNRESOLVED_INTENT"
        ):
            return intents[0]
        return None


class RollbackRecoveryChoice(StrEnum):
    ACCEPT_BEFORE = "accept-before"
    ACCEPT_RESTORED = "accept-restored"


class RollbackRecoveryDecision(Contract):
    schema_version: Literal["rollback-recovery-decision-v1"] = "rollback-recovery-decision-v1"
    decision_id: str = Field(pattern=r"^rollback_recovery_[a-f0-9]{32}$")
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    rollback_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    rollback_plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    control_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    choice: RollbackRecoveryChoice
    entry: RollbackRecoveryEntry
    recorded_at: datetime
    files_written: Literal[0] = 0
    continuation_authorized: Literal[False] = False
