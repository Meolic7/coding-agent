"""Grading preparation contracts. A valid candidate is not a passing grade."""

from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Budget, Contract, content_hash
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


class FixtureManifest(Contract):
    schema_version: Literal[1] = 1
    fixture_id: str = Field(pattern=r"^F(?:0[1-9]|10)$")
    version: str = Field(min_length=1, max_length=128)
    language: Literal["python"] = "python"
    development_usage: Literal["DEVELOPMENT_REVIEWED"] = "DEVELOPMENT_REVIEWED"
    image_ref: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    instruction: Literal["agent_visible/task.md"] = "agent_visible/task.md"
    editable_paths: list[str] = Field(min_length=1, max_length=100)
    agent_files: list[FileEntry] = Field(min_length=1, max_length=100)
    grader_files: list[FileEntry] = Field(min_length=1, max_length=100)
    reference_files: list[FileEntry] = Field(min_length=1, max_length=100)
    baseline_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    reference_patch_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    fail_to_pass: list[str] = Field(min_length=1, max_length=100)
    pass_to_pass: list[str] = Field(min_length=1, max_length=100)
    grader_timeout_seconds: int = Field(default=30, ge=1, le=300)
    budget: Budget
