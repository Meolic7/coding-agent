"""Grading preparation contracts. A valid candidate is not a passing grade."""

from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Contract, content_hash
from coding_harness.contracts.workspace import FileEntry


class GradingPolicy(Contract):
    schema_version: Literal[1] = 1
    fixture_id: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{0,63}$")
    fixture_version: str = Field(min_length=1, max_length=128)
    baseline_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    editable_paths: list[str] = Field(min_length=1, max_length=1000)

    @property
    def revision(self) -> str:
        return content_hash(self.model_dump_json())


class CandidateReview(Contract):
    status: Literal["VALIDATED_NOT_GRADED"] = "VALIDATED_NOT_GRADED"
    fixture_id: str
    fixture_version: str
    snapshot_id: str
    policy_hash: str
    baseline_manifest_hash: str
    changeset_hash: str
    final_manifest_hash: str
    changed_paths: list[str]
    files: list[FileEntry]
    total_bytes: int = Field(ge=0)
