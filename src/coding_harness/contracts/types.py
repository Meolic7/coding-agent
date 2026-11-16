from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def utc_now() -> datetime:
    return datetime.now(UTC)


def content_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def action_hash(tool_name: str, arguments: dict[str, JsonValue]) -> str:
    return content_hash(json.dumps([tool_name, arguments], sort_keys=True, ensure_ascii=True))


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RunStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    CANCELLED = "CANCELLED"


class StopReason(StrEnum):
    END = "end"
    TOOLS = "tool_calls"
    LENGTH = "length"
    CANCELLED = "cancelled"
    ERROR = "error"
    UNKNOWN = "unknown"


class ErrorInfo(Contract):
    code: str
    message: str
    layer: Literal["model", "tool", "policy", "state", "budget", "environment", "protocol"]
    retryable: bool = False


class Budget(Contract):
    max_model_turns: int = Field(default=30, ge=1, le=1000)
    max_tool_calls: int = Field(default=60, ge=1, le=10000)
    max_active_seconds: int = Field(default=600, ge=1, le=86400)
    max_repeated_failures: int = Field(default=3, ge=1, le=100)


class Usage(Contract):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    request_count: int = Field(default=1, ge=0)
    source: Literal["provider", "estimated", "unknown"] = "unknown"
    cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Session(Contract):
    session_id: str
    project_id: str
    created_at: datetime = Field(default_factory=utc_now)
    schema_version: int = 1


class Run(Contract):
    run_id: str
    session_id: str
    task_text: str
    status: RunStatus = RunStatus.CREATED
    phase: str = "created"
    execution_mode: Literal["simulated", "docker"]
    cancel_requested: bool = False
    cleanup_status: Literal["NOT_RECORDED", "NOT_REQUIRED", "WORKSPACE_RETAINED", "INCOMPLETE"] = (
        "NOT_RECORDED"
    )
    policy_revision: str = "m0-workspace-v1"
    model_config_hash: str
    budget: Budget
    created_at: datetime = Field(default_factory=utc_now)
    model_turns: int = 0
    tool_calls: int = 0
    error: ErrorInfo | None = None
    final_output: str | None = None


class ToolCall(Contract):
    tool_call_id: str
    model_turn_id: str
    tool_name: str
    arguments: dict[str, JsonValue]


class ToolResult(Contract):
    tool_call_id: str
    status: Literal["succeeded", "failed", "denied", "not_executed", "cancelled"]
    exit_code: int | None = None
    stdout_preview: str = ""
    stderr_preview: str = ""
    data: dict[str, JsonValue] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    truncated: bool = False
    error: ErrorInfo | None = None


class Message(Contract):
    message_id: str = Field(default_factory=lambda: new_id("msg"))
    run_id: str
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: ToolResult | None = None
    created_at: datetime = Field(default_factory=utc_now)


class ProposedAction(Contract):
    tool_name: str
    arguments: dict[str, JsonValue]
    arguments_hash: str


class PolicyContext(Contract):
    run_id: str
    revision: str
    profile: Literal["workspace", "readonly"] = "workspace"


class Decision(Contract):
    effect: Literal["ALLOW", "ASK", "DENY"]
    reason_code: str
    policy_revision: str
    action_hash: str


class ApprovalBinding(Contract):
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    operation_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    operation: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    arguments_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    artifact_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    baseline_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    policy_revision: str = Field(min_length=1, max_length=128)


class Approval(ApprovalBinding):
    approval_id: str = Field(
        default_factory=lambda: new_id("approval"), pattern=r"^approval_[a-f0-9]{32}$"
    )
    action: ProposedAction
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    decision: Literal["PENDING", "APPROVED", "DENIED"] = "PENDING"
    decided_at: datetime | None = None
    consumed_at: datetime | None = None

    @property
    def binding(self) -> ApprovalBinding:
        return ApprovalBinding.model_validate(
            {name: getattr(self, name) for name in ApprovalBinding.model_fields}
        )

    @model_validator(mode="after")
    def consistent_record(self) -> Approval:
        timestamps = [self.created_at, self.expires_at, self.decided_at, self.consumed_at]
        if any(value is not None and value.utcoffset() is None for value in timestamps):
            raise ValueError("Approval timestamps require a timezone")
        if self.expires_at <= self.created_at:
            raise ValueError("Approval validity must be positive")
        if (self.decision == "PENDING") != (self.decided_at is None):
            raise ValueError("Approval decision timestamp mismatch")
        if self.consumed_at is not None and self.decision != "APPROVED":
            raise ValueError("Only approved records can be consumed")
        if self.decided_at is not None and not self.created_at <= self.decided_at < self.expires_at:
            raise ValueError("Approval decision is outside its validity")
        if self.consumed_at is not None and (
            self.decided_at is None or not self.decided_at <= self.consumed_at < self.expires_at
        ):
            raise ValueError("Approval consumption is outside its validity")
        json.dumps(self.action.arguments, allow_nan=False)
        if (
            len(self.action.model_dump_json().encode()) > 128 * 1024
            or self.action.arguments_hash != self.arguments_hash
            or action_hash(self.action.tool_name, self.action.arguments) != self.arguments_hash
        ):
            raise ValueError("Approval action binding mismatch")
        return self


class ApprovalGate(Contract):
    status: Literal["WAITING_APPROVAL", "APPROVED", "DENIED", "CONSUMED", "EXPIRED"]
    approval: Approval


class ToolAttempt(Contract):
    attempt_id: str
    run_id: str
    tool_call_id: str
    action: ProposedAction
    decision: Decision
    status: Literal[
        "PREPARED",
        "STARTED",
        "SUCCEEDED",
        "FAILED",
        "DENIED",
        "NOT_EXECUTED",
        "UNKNOWN",
        "CANCELLED",
    ]
    result: ToolResult | None = None
    execution_identity: ExecutionIdentity | None = None
    recovery_reason: str | None = None


class RecoveryObservation(Contract):
    attempt_id: str | None
    identity: ExecutionIdentity | None = None
    state: Literal["ABSENT", "STOPPED", "STOPPED_BY_RECOVERY", "UNAVAILABLE", "UNTRUSTED"]
    reason: str
    result_persisted: bool = False


class RecoveryReport(Contract):
    run_id: str
    observations: list[RecoveryObservation]
    workspace: Literal["AVAILABLE", "MISSING", "UNAVAILABLE", "UNTRUSTED"]
    blockers: list[str]
    # Reconciliation alone cannot authorize a replay or a new model request.
    continuation: Literal["REPLAN_REQUIRED"] = "REPLAN_REQUIRED"


class Event(Contract):
    schema_version: int = 1
    event_id: str = Field(default_factory=lambda: new_id("evt"))
    run_id: str
    seq: int
    kind: str
    timestamp: datetime = Field(default_factory=utc_now)
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class ToolDefinition(Contract):
    name: str
    description: str
    parameters: dict[str, JsonValue]


class ModelRequest(Contract):
    run_id: str
    model_turn_id: str
    messages: list[Message]
    tools: list[ToolDefinition]


class TextDelta(Contract):
    kind: Literal["text_delta"] = "text_delta"
    text: str


class ToolCallDelta(Contract):
    kind: Literal["tool_call_delta"] = "tool_call_delta"
    index: int = Field(ge=0, le=59)
    tool_name: str | None = None
    arguments_json: str = ""


class TurnCompleted(Contract):
    kind: Literal["turn_completed"] = "turn_completed"
    stop_reason: StopReason


class UsageEvent(Contract):
    kind: Literal["usage"] = "usage"
    usage: Usage


class ModelError(Contract):
    kind: Literal["error"] = "error"
    error: ErrorInfo


type ModelEvent = TextDelta | ToolCallDelta | TurnCompleted | UsageEvent | ModelError


class ExecutionRequest(Contract):
    run_id: str
    attempt_id: str
    tool_call_id: str
    action: ProposedAction


class ExecutionIdentity(Contract):
    backend: Literal["memory", "docker"]
    execution_id: str
    run_id: str
    attempt_id: str
    container_name: str | None = None


class CancellationResult(Contract):
    execution_id: str
    stopped: bool
    reason: str


class RunCancellation(Contract):
    run_id: str
    stopped: bool
    executions: list[CancellationResult] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    cleanup_status: Literal["NOT_REQUIRED", "WORKSPACE_RETAINED", "INCOMPLETE"]


ToolAttempt.model_rebuild()


class RunSummary(Contract):
    run: Run
    usage: list[Usage]
    messages: list[Message]
    attempts: list[ToolAttempt]
    verification: Literal["SIMULATED_NOT_GRADED", "NOT_GRADED"] = "SIMULATED_NOT_GRADED"
