"""Immutable host-write proposals. Approval preparation alone never applies their contents."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from coding_harness.contracts.apply_recovery import (
    ApplyRecoveryChoice,
    ApplyRecoveryDecision,
    ApplyRecoveryReview,
    WindowsObservedFile,
)
from coding_harness.contracts.apply_review import ApplyReviewEntry
from coding_harness.contracts.types import (
    ApprovalBinding,
    ApprovalGate,
    Contract,
    ProposedAction,
    action_hash,
    content_hash,
)

APPLY_POLICY = "host-apply-v1"
POSIX_APPLY_WRITER: Literal["posix-text-apply-v1"] = "posix-text-apply-v1"
WINDOWS_APPLY_WRITER: Literal["windows-text-apply-v1"] = "windows-text-apply-v1"
WINDOWS_ATOMIC_APPLY_WRITER: Literal["windows-text-apply-atomic-v2"] = (
    "windows-text-apply-atomic-v2"
)
type ApplyWriter = Literal[
    "posix-text-apply-v1", "windows-text-apply-v1", "windows-text-apply-atomic-v2"
]


class BaseApplyPlan(Contract):
    schema_version: str
    writer_contract: ApplyWriter = POSIX_APPLY_WRITER
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    project_root_ref: str = Field(min_length=1, max_length=4096)
    project_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_identity_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_evidence_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_id: str
    baseline_manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    changeset_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    entries: list[ApplyReviewEntry] = Field(min_length=1, max_length=10000)
    target_modes: dict[str, int | None]

    @model_validator(mode="after")
    def coherent_observations(self) -> BaseApplyPlan:
        paths = [entry.path for entry in self.entries]
        if (
            paths != sorted(set(paths))
            or set(paths) != set(self.target_modes)
            or self.project_id != content_hash(self.project_root_ref)
        ):
            raise ValueError("Apply plan scope is inconsistent")
        for entry in self.entries:
            mode = self.target_modes[entry.path]
            if entry.status == "CONFLICT" or entry.conflict_code is not None:
                raise ValueError("Apply plan contains an unsupported observation")
            if self.writer_contract != POSIX_APPLY_WRITER:
                expected = (
                    entry.new_hash if entry.status == "ALREADY_RESULT_AT_REVIEW" else entry.old_hash
                )
                if (
                    mode is not None
                    or entry.current_mode is not None
                    or entry.current_hash != expected
                    or (entry.old_hash is None) != (entry.operation == "create")
                    or (entry.new_hash is None) != (entry.operation == "delete")
                    or entry.current_executable is not (False if expected is not None else None)
                    or entry.result_executable
                    is not (False if entry.new_hash is not None else None)
                    or expected is None
                    and entry.current_size != 0
                ):
                    raise ValueError("Windows apply plan contains an unsupported observation")
            elif (
                (entry.current_hash is None) != (entry.current_mode is None)
                or entry.current_mode is not None
                and entry.current_mode & 0o7000
                or mode is not None
                and not 0 <= mode <= 0o777
                or (entry.new_hash is None) != (mode is None)
                or entry.new_hash is not None
                and (
                    entry.result_executable is None
                    or bool(mode and mode & 0o100) != entry.result_executable
                )
            ):
                raise ValueError("Apply plan contains an unsupported observation")
        return self

    @property
    def plan_hash(self) -> str:
        return content_hash(self.model_dump_json())

    @property
    def current_baseline_hash(self) -> str:
        fields = {"project_id", "project_identity_hash", "entries"}
        if self.writer_contract != POSIX_APPLY_WRITER:
            fields.add("writer_contract")
        return content_hash(self.model_dump_json(include=fields))


class ApplyPlan(BaseApplyPlan):
    schema_version: Literal["apply-plan-v1"] = "apply-plan-v1"


class ResumedApplyPlan(BaseApplyPlan):
    schema_version: Literal["apply-resume-plan-v1"] = "apply-resume-plan-v1"
    recovery: ApplyRecoveryReview
    decision: ApplyRecoveryDecision

    @model_validator(mode="after")
    def coherent_recovery(self) -> ResumedApplyPlan:
        recovery, decision = self.recovery, self.decision
        if (
            recovery.pending_decision is None
            or decision.entry != recovery.pending_decision
            or decision.operation_id != recovery.operation_id
            or decision.operation_identity_hash != recovery.operation_identity_hash
            or decision.control_evidence_hash != recovery.control_evidence_hash
            or decision.decision_evidence_hash != recovery.decision_evidence_hash
            or decision.source_run_id != self.source_run_id
            or decision.project_id != self.project_id
            or decision.project_identity_hash != self.project_identity_hash
            or recovery.project_id != self.project_id
            or recovery.project_identity_hash != self.project_identity_hash
            or len(recovery.entries) != len(self.entries)
        ):
            raise ValueError("APPLY_RESUME_DECISION_EVIDENCE_CHANGED")
        windows = self.writer_contract != POSIX_APPLY_WRITER
        has_remaining = False
        for index, (entry, prior) in enumerate(zip(self.entries, recovery.entries, strict=True)):
            current = (entry.current_hash, entry.current_mode)
            desired = (entry.new_hash, self.target_modes[entry.path])
            if (
                index != prior.index
                or entry.path != prior.path
                or current != (prior.current.content_hash, prior.current.mode)
                or isinstance(prior.current, WindowsObservedFile) != windows
                or prior.retained is not None
                and isinstance(prior.retained, WindowsObservedFile) != windows
            ):
                raise ValueError("APPLY_RESUME_SCOPE_CHANGED")
            if prior == decision.entry:
                if decision.choice == ApplyRecoveryChoice.ACCEPT_RESULT and current != desired:
                    raise ValueError("APPLY_RESUME_DECISION_EVIDENCE_CHANGED")
            elif prior.assessment not in {
                "RECORDED_RESULT_OBSERVED",
                "NO_WRITE_RECORDED",
                "NOT_DISPATCHED",
            }:
                raise ValueError("APPLY_RESUME_REQUIRES_UNCHANGED_OBSERVATIONS")
            elif (
                prior.assessment in {"RECORDED_RESULT_OBSERVED", "NO_WRITE_RECORDED"}
                and current != desired
            ):
                raise ValueError("APPLY_RESUME_SCOPE_CHANGED")
            has_remaining |= current != desired
        if not has_remaining:
            raise ValueError("APPLY_RESUME_NO_REMAINING_CHANGES")
        return self


ApplyPlanType = Annotated[ApplyPlan | ResumedApplyPlan, Field(discriminator="schema_version")]


class ApplyOperation(Contract):
    operation_id: str = Field(pattern=r"^apply_[a-f0-9]{32}$")
    plan: ApplyPlanType
    approval_id: str = Field(pattern=r"^approval_[a-f0-9]{32}$")
    created_at: datetime
    status: Literal[
        "WAITING_APPROVAL", "APPLYING", "APPLIED", "CONFLICT", "APPLY_INCOMPLETE", "CANCELLED"
    ] = "WAITING_APPROVAL"
    files_written: int | None = Field(default=0, ge=0, le=10000)
    error_code: str | None = None
    cancel_requested: bool = False

    def slot_path(self, index: int) -> str | None:
        entry = self.plan.entries[index]
        if (entry.current_hash, entry.current_mode) == (
            entry.new_hash,
            self.plan.target_modes[entry.path],
        ):
            return None
        return str(
            PurePosixPath(entry.path).parent
            / ".harness"
            / self.operation_id
            / f"{index:04d}.original"
        )

    @property
    def identity_hash(self) -> str:
        return content_hash(
            self.model_dump_json(include={"operation_id", "plan", "approval_id", "created_at"})
        )

    @property
    def action(self) -> ProposedAction:
        arguments: dict[str, JsonValue] = {
            "plan_hash": self.plan.plan_hash,
            "project_id": self.plan.project_id,
            "writer_contract": self.plan.writer_contract,
        }
        if isinstance(self.plan, ResumedApplyPlan):
            arguments["source_apply_id"] = self.plan.recovery.operation_id
            arguments["source_recovery_decision_id"] = self.plan.decision.decision_id
        return ProposedAction(
            tool_name="host_apply",
            arguments=arguments,
            arguments_hash=action_hash("host_apply", arguments),
        )

    @property
    def binding(self) -> ApprovalBinding:
        return ApprovalBinding(
            run_id=self.plan.source_run_id,
            operation_id=self.operation_id,
            operation="host.apply",
            arguments_hash=self.action.arguments_hash,
            artifact_hash=self.plan.plan_hash,
            baseline_hash=self.plan.current_baseline_hash,
            policy_revision=APPLY_POLICY,
        )


class ApplyFileProgress(Contract):
    index: int = Field(ge=0, le=9999)
    path: str = Field(min_length=1, max_length=1024)
    expected_hash: str | None
    result_hash: str | None
    slot_path: str | None
    parent_identity_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    state: Literal["INTENT", "APPLIED", "SKIPPED"] = "INTENT"


class ApplyOperationView(Contract):
    operation: ApplyOperation
    approval: ApprovalGate
    status: Literal[
        "WAITING_APPROVAL",
        "APPROVED_NOT_APPLIED",
        "DENIED_NOT_APPLIED",
        "EXPIRED",
        "CONSUMED_REQUIRES_ATTENTION",
        "CANCEL_PENDING",
        "APPLYING",
        "APPLIED",
        "CONFLICT",
        "APPLY_INCOMPLETE",
        "CANCELLED",
    ]
    execution_available: bool = False
    files_written: int | None = Field(default=0, ge=0, le=10000)
    file_journal: list[ApplyFileProgress] = Field(default_factory=list, max_length=10000)


class ApplyCancellation(Contract):
    status: Literal["CANCEL_PENDING", "CANCELLED", "RECOVERY_REQUIRED", "ALREADY_FINISHED"]
    operation: ApplyOperationView
    cancellation_confirmed: bool
    rollback_performed: Literal[False] = False
