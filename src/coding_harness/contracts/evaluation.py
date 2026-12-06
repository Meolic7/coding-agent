"""Grading preparation contracts. A valid candidate is not a passing grade."""

from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Budget, Contract, RunStatus, content_hash
from coding_harness.contracts.workspace import FileEntry

type GradeCase = Literal["original", "reference", "empty", "candidate"]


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


class TestObservation(Contract):
    node_id: str
    outcome: Literal["PASSED", "FAILED", "ERROR", "SKIPPED"]


class CandidateSource(Contract):
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    run_status: RunStatus
    stop_code: str | None = None
    model_config_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    provider: Literal["scripted", "anthropic", "openai_compatible", "unknown"] = "unknown"
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    budget_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    task_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    policy_revision: str
    model_turns: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    snapshot_id: str
    baseline_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    changeset_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class GradingResult(Contract):
    schema_version: Literal[1] = 1
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    fixture_id: str
    fixture_version: str
    case: GradeCase
    status: Literal[
        "PASSED", "FAILED_TESTS", "INVALID_CHANGESET", "TIMEOUT", "INFRA_ERROR", "CANCELLED"
    ]
    execution_mode: Literal["docker"] = "docker"
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    sandbox_config_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    effective_timeout_seconds: int = Field(ge=1)
    manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    final_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    exit_code: int | None = None
    tests: list[TestObservation] = Field(default_factory=list)
    error_code: str | None = None
    preparation_seconds: float = Field(ge=0, allow_inf_nan=False)
    execution_seconds: float = Field(ge=0, allow_inf_nan=False)
    total_seconds: float = Field(ge=0, allow_inf_nan=False)
    model_requests: Literal[0] = 0
    package_version: str
    source: CandidateSource | None = None


class FixtureValidation(Contract):
    fixture_id: str
    fixture_version: str
    status: Literal["VALIDATED", "INVALID", "INFRA_ERROR", "CANCELLED"]
    results: list[GradingResult]
    not_run_cases: list[str] = Field(default_factory=list)
    error_code: str | None = None
