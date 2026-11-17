"""Read-only observations of settled rollback journals, full source scope and both version sets."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from coding_harness.contracts.apply_recovery import ApplyObservedFile
from coding_harness.contracts.types import Contract, content_hash


class RollbackCounterAnchor(Contract):
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1200)
    expected: ApplyObservedFile


class RollbackCounterObservation(Contract):
    anchor: RollbackCounterAnchor
    current: ApplyObservedFile
    matches_plan: bool


class RollbackRecoveryEntry(Contract):
    source_index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    rollback_index: int | None = Field(ge=0, le=99)
    journal_state: Literal["NOT_SELECTED", "NOT_DISPATCHED", "INTENT", "RESTORED"]
    parent_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    current: ApplyObservedFile
    current_state: Literal["BEFORE_ROLLBACK", "RESTORED", "UNCHANGED", "OTHER"]
    original_path: str | None = Field(max_length=1200)
    original: ApplyObservedFile | None
    original_matches_plan: bool | None
    counter_path: str | None = Field(max_length=1200)
    counter: ApplyObservedFile | None
    counter_state: Literal[
        "NOT_REFERENCED", "MISSING", "EXPECTED_CANDIDATE", "RESTORE_STAGING", "OTHER"
    ]
    assessment: Literal[
        "UNCHANGED_UNSELECTED",
        "NOT_DISPATCHED",
        "RECORDED_RESTORE_OBSERVED",
        "UNRESOLVED_INTENT",
        "DIVERGED",
    ]
    ancestor_counters: list[RollbackCounterObservation] = Field(default_factory=list, max_length=1)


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
