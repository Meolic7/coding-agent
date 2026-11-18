"""Read-only evidence for explicit host apply recovery; never grants restoration authority."""

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from coding_harness.contracts.types import Contract, content_hash


class ApplyObservedFile(Contract):
    content_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    mode: int | None = Field(ge=0, le=0o777)
    version_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def coherent_absence(self) -> "ApplyObservedFile":
        if len({self.content_hash is None, self.mode is None, self.version_hash is None}) != 1:
            raise ValueError("Absent file observations must have no metadata")
        return self


class WindowsObservedFile(Contract):
    platform: Literal["windows"]
    content_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal[None] = None
    version_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def coherent_absence(self) -> "WindowsObservedFile":
        if (self.content_hash is None) != (self.version_hash is None):
            raise ValueError("Windows file observations bind content and version together")
        return self


type RecoveryFileObservation = ApplyObservedFile | WindowsObservedFile


class ApplyRecoveryEntry(Contract):
    index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    journal_state: Literal["NOT_DISPATCHED", "INTENT", "APPLIED", "SKIPPED"]
    parent_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    parent_matches_journal: bool | None
    current: RecoveryFileObservation
    current_state: Literal["BASELINE", "RESULT", "BASELINE_AND_RESULT", "OTHER"]
    retained_path: str | None = Field(max_length=1200)
    retained: RecoveryFileObservation | None
    retained_state: Literal["NOT_REFERENCED", "MISSING", "BASELINE", "CANDIDATE", "OTHER"]
    assessment: Literal[
        "NOT_DISPATCHED",
        "NO_WRITE_RECORDED",
        "RECORDED_RESULT_OBSERVED",
        "UNRESOLVED_INTENT",
        "DIVERGED",
    ]


class ApplyRecoveryReview(Contract):
    schema_version: Literal["apply-recovery-review-v1"] = "apply-recovery-review-v1"
    operation_id: str = Field(pattern=r"^apply_[a-f0-9]{32}$")
    operation_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    control_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation_status: Literal["APPLIED", "CONFLICT", "APPLY_INCOMPLETE", "CANCELLED"]
    recorded_files_written: int | None = Field(ge=0, le=10000)
    observed_at: datetime
    status: Literal["REVIEWED_NOT_AUTHORIZED", "REQUIRES_ATTENTION"]
    entries: list[ApplyRecoveryEntry] = Field(min_length=1, max_length=100)
    files_written: Literal[0] = 0
    restore_authorized: Literal[False] = False
    consistent_project_snapshot_claimed: Literal[False] = False

    @property
    def observation_hash(self) -> str:
        return content_hash(self.model_dump_json())
