"""Independent immutable rollback proposals; preparation and approval never restore files."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field, JsonValue, model_validator

from coding_harness.contracts.apply_operation import ApplyOperation
from coding_harness.contracts.apply_recovery import (
    ApplyObservedFile,
    ApplyRecoveryReview,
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


class RollbackChange(Contract):
    source_index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    operation: Literal["create", "update", "delete"]
    parent_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected: ApplyObservedFile
    restore_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    restore_mode: int | None = Field(ge=0, le=0o777)
    retained_path: str = Field(min_length=1, max_length=1200)
    retained: ApplyObservedFile


def changes_from_review(
    source: ApplyOperation, review: ApplyRecoveryReview
) -> list[RollbackChange]:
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
    changes = []
    for index, entry in enumerate(review.entries):
        original = source.plan.entries[index]
        if entry.index != index or entry.path != original.path:
            raise ValueError("ROLLBACK_REVIEW_SCOPE_MISMATCH")
        if entry.journal_state == "INTENT" or entry.assessment in {"DIVERGED", "UNRESOLVED_INTENT"}:
            raise ValueError("ROLLBACK_REQUIRES_CONFIRMED_UNCHANGED_FILES")
        if entry.journal_state != "APPLIED":
            if (entry.journal_state, entry.assessment) not in {
                ("NOT_DISPATCHED", "NOT_DISPATCHED"),
                ("SKIPPED", "NO_WRITE_RECORDED"),
            }:
                raise ValueError("ROLLBACK_REVIEW_INCONSISTENT")
            continue
        slot = source.slot_path(index)
        if (
            entry.assessment != "RECORDED_RESULT_OBSERVED"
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


class RollbackPlan(Contract):
    schema_version: Literal["rollback-plan-v1"] = "rollback-plan-v1"
    writer_contract: Literal["posix-text-rollback-v1"] = "posix-text-rollback-v1"
    source: ApplyOperation
    review: ApplyRecoveryReview
    changes: list[RollbackChange] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def coherent_scope(self) -> RollbackPlan:
        if self.changes != changes_from_review(self.source, self.review):
            raise ValueError("ROLLBACK_PLAN_SCOPE_MISMATCH")
        return self

    @property
    def plan_hash(self) -> str:
        return content_hash(self.model_dump_json())


class RollbackOperation(Contract):
    rollback_id: str = Field(pattern=r"^rollback_[a-f0-9]{32}$")
    plan: RollbackPlan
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
        arguments: dict[str, JsonValue] = {
            "source_apply_id": self.plan.source.operation_id,
            "plan_hash": self.plan.plan_hash,
            "project_id": self.plan.source.plan.project_id,
            "writer_contract": self.plan.writer_contract,
        }
        return ProposedAction(
            tool_name="host_rollback",
            arguments=arguments,
            arguments_hash=action_hash("host_rollback", arguments),
        )

    @property
    def binding(self) -> ApprovalBinding:
        return ApprovalBinding(
            run_id=self.plan.source.plan.source_run_id,
            operation_id=self.rollback_id,
            operation="host.rollback",
            arguments_hash=self.action.arguments_hash,
            artifact_hash=self.plan.plan_hash,
            baseline_hash=self.plan.review.observation_hash,
            policy_revision=ROLLBACK_POLICY,
        )


class RollbackFileProgress(Contract):
    index: int = Field(ge=0, le=99)
    path: str = Field(min_length=1, max_length=1024)
    expected_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    restored_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    slot_path: str = Field(min_length=1, max_length=1200)
    state: Literal["INTENT", "RESTORED"] = "INTENT"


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
    file_journal: list[RollbackFileProgress] = Field(default_factory=list, max_length=100)


class RollbackCancellation(Contract):
    status: Literal["CANCEL_PENDING", "CANCELLED", "RECOVERY_REQUIRED", "ALREADY_FINISHED"]
    operation: RollbackOperationView
    cancellation_confirmed: bool
    effects_reversed: Literal[False] = False
