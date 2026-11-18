"""Read-only retained-version inventory and separately approved cleanup plans."""

from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field, JsonValue, model_validator

from coding_harness.contracts.apply_recovery import RecoveryFileObservation
from coding_harness.contracts.types import (
    ApprovalBinding,
    ApprovalGate,
    Contract,
    ProposedAction,
    action_hash,
    content_hash,
)

VERSION_CLEANUP_POLICY = "host-version-cleanup-v1"
OPERATION_ID_PATTERN = r"^(?:apply|rollback)_[a-f0-9]{32}$"
CLEANUP_ID_PATTERN = r"^version_cleanup_[a-f0-9]{32}$"


class RetainedVersion(Contract):
    index: int = Field(ge=0, le=99)
    project_path: str = Field(min_length=1, max_length=1024)
    slot_path: str = Field(min_length=1, max_length=1200)
    version: RecoveryFileObservation
    status: Literal["ELIGIBLE", "MISSING", "VERSION_CHANGED", "RECOVERY_REQUIRED", "IN_USE"]
    referenced_by: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def coherent_status(self) -> "RetainedVersion":
        if (
            self.referenced_by != sorted(set(self.referenced_by))
            or self.status == "ELIGIBLE"
            and (self.referenced_by or self.version.content_hash is None)
            or self.status == "MISSING"
            and self.version.content_hash is not None
        ):
            raise ValueError("VERSION_CLEANUP_OBSERVATION_INVALID")
        return self


class VersionCleanupReview(Contract):
    schema_version: Literal["version-cleanup-review-v1"] = "version-cleanup-review-v1"
    operation_id: str = Field(pattern=OPERATION_ID_PATTERN)
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    operation_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation_status: str
    project_root_ref: str = Field(min_length=1, max_length=4096)
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    control_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    versions: list[RetainedVersion] = Field(max_length=100)
    files_removed: Literal[0] = 0
    cleanup_authorized: Literal[False] = False

    @model_validator(mode="after")
    def coherent_scope(self) -> "VersionCleanupReview":
        indexes = [item.index for item in self.versions]
        if (
            indexes != sorted(set(indexes))
            or content_hash(self.project_root_ref) != self.project_id
        ):
            raise ValueError("VERSION_CLEANUP_SCOPE_MISMATCH")
        return self

    @property
    def review_hash(self) -> str:
        return content_hash(self.model_dump_json())


class VersionCleanupPlan(Contract):
    schema_version: Literal["version-cleanup-plan-v1"] = "version-cleanup-plan-v1"
    review: VersionCleanupReview
    index: int = Field(ge=0, le=99)

    @model_validator(mode="after")
    def eligible_scope(self) -> "VersionCleanupPlan":
        if not any(
            item.index == self.index and item.status == "ELIGIBLE" for item in self.review.versions
        ):
            raise ValueError("VERSION_CLEANUP_VERSION_NOT_ELIGIBLE")
        return self

    @property
    def version(self) -> RetainedVersion:
        return next(item for item in self.review.versions if item.index == self.index)

    @property
    def plan_hash(self) -> str:
        return content_hash(self.model_dump_json())


class VersionCleanupOperation(Contract):
    cleanup_id: str = Field(pattern=CLEANUP_ID_PATTERN)
    plan: VersionCleanupPlan
    approval_id: str = Field(pattern=r"^approval_[a-f0-9]{32}$")
    created_at: datetime

    @property
    def quarantine_path(self) -> str:
        return str(
            PurePosixPath(self.plan.version.project_path).parent
            / ".harness"
            / self.cleanup_id
            / "0000.original"
        )

    @property
    def action(self) -> ProposedAction:
        tool = "host_version_cleanup"
        arguments: dict[str, JsonValue] = {
            "source_operation_id": self.plan.review.operation_id,
            "plan_hash": self.plan.plan_hash,
            "project_id": self.plan.review.project_id,
            "slot_path": self.plan.version.slot_path,
        }
        return ProposedAction(
            tool_name=tool, arguments=arguments, arguments_hash=action_hash(tool, arguments)
        )

    @property
    def binding(self) -> ApprovalBinding:
        return ApprovalBinding(
            run_id=self.plan.review.source_run_id,
            operation_id=self.cleanup_id,
            operation="host.version-cleanup",
            arguments_hash=self.action.arguments_hash,
            artifact_hash=self.plan.plan_hash,
            baseline_hash=self.plan.review.review_hash,
            policy_revision=VERSION_CLEANUP_POLICY,
        )


class VersionCleanupView(Contract):
    operation: VersionCleanupOperation
    approval: ApprovalGate
    status: Literal["NOT_STARTED", "CLEANING", "CLEANED", "CLEANUP_INCOMPLETE"] = "NOT_STARTED"
    execution_available: bool = False
    files_removed: Literal[0, 1] | None = 0
    error_code: str | None = None
    quarantine_path: str | None = None
