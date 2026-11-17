"""Read-only observations for future controlled apply; they grant no write authority."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Contract, content_hash


class ApplyReviewEntry(Contract):
    path: str = Field(min_length=1, max_length=1024)
    operation: Literal["create", "update", "delete"]
    old_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    new_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    current_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    current_size: int = Field(ge=0, le=2 * 1024 * 1024)
    current_executable: bool | None
    current_mode: int | None = Field(default=None, ge=0, le=0o7777)
    result_executable: bool | None = None
    status: Literal["BASELINE_MATCH_AT_REVIEW", "ALREADY_RESULT_AT_REVIEW", "CONFLICT"]
    conflict_code: Literal["CONTENT_CHANGED", "MODE_CHANGED"] | None


class ApplyReview(Contract):
    schema_version: Literal["apply-review-v1"] = "apply-review-v1"
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    observed_at: datetime
    status: Literal["REVIEWED_NOT_AUTHORIZED", "CONFLICT", "NO_CHANGES"]
    source_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_id: str
    baseline_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    changeset_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    entries: list[ApplyReviewEntry] = Field(max_length=10000)
    consistent_project_snapshot_claimed: Literal[False] = False
    apply_authorized: Literal[False] = False
    files_written: Literal[0] = 0
    verification: Literal["NOT_GRADED"] = "NOT_GRADED"

    @property
    def review_hash(self) -> str:
        return content_hash(self.model_dump_json())
