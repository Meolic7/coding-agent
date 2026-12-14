from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def utc_now() -> datetime:
    return datetime.now(UTC)


def content_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def action_hash(tool_name: str, arguments: dict[str, JsonValue]) -> str:
    return content_hash(json.dumps([tool_name, arguments], sort_keys=True, ensure_ascii=True))


def tool_operation_id(run_id: str, tool_call_id: str) -> str:
    return content_hash(json.dumps([run_id, tool_call_id]))


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RunStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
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


type UsdAmount = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,18})?$")]
type TokenRate = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?$")]


class ModelPrice(Contract):
    model: str = Field(min_length=1, max_length=256)
    currency: Literal["USD"] = "USD"
    input_per_million: TokenRate
    output_per_million: TokenRate
    cache_write_per_million: TokenRate | None = Field(default=None, exclude_if=lambda v: v is None)
    cached_input_per_million: TokenRate | None = None
    source: str = Field(min_length=1, max_length=2048)
    valid_from: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    valid_until: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")

    @property
    def revision(self) -> str:
        return content_hash(self.model_dump_json())

    @model_validator(mode="after")
    def valid_dates(self) -> ModelPrice:
        if date.fromisoformat(self.valid_from) > date.fromisoformat(self.valid_until):
            raise ValueError("Invalid price validity")
        return self


class Budget(Contract):
    max_parallel_reads: int = Field(default=8, ge=1, le=16, exclude_if=lambda v: v == 8)
    max_model_turns: int = Field(default=30, ge=1, le=1000)
    max_tool_calls: int = Field(default=60, ge=1, le=10000)
    max_active_seconds: int = Field(default=600, ge=1, le=86400)
    max_repeated_failures: int = Field(default=3, ge=1, le=100)
    max_total_tokens: int | None = Field(default=None, ge=1, le=10**12)
    max_cost_usd: UsdAmount | None = None


class Usage(Contract):
    # Local budget estimate when the provider does not confirm both token counts.
    unconfirmed_estimate: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    input_tokens: int | None = Field(default=None, ge=0, le=10**12)
    output_tokens: int | None = Field(default=None, ge=0, le=10**12)
    cache_creation_input_tokens: int | None = Field(
        default=None, ge=0, le=10**12, exclude_if=lambda v: v is None
    )
    cached_input_tokens: int | None = Field(default=None, ge=0, le=10**12)
    request_count: int = Field(default=1, ge=0)
    source: Literal["provider", "estimated", "unknown"] = "unknown"
    cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cost_usd: UsdAmount | None = None
    cost_source: Literal["configured_price", "unknown"] = "unknown"
    price_revision: str | None = None


class ModelBudgetProfile(Contract):
    provider: Literal["openai_compatible", "anthropic"] = "openai_compatible"
    model: str
    endpoint_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    configuration_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    context_window_tokens: int = Field(ge=128, le=2000000)
    max_input_tokens: int | None = Field(
        default=None, ge=128, le=2000000, exclude_if=lambda v: v is None
    )
    max_output_tokens: int = Field(ge=1, le=384000)
    output_token_field: Literal["max_tokens", "max_completion_tokens"]
    price: ModelPrice | None = None

    @property
    def input_reservation(self) -> int:
        return self.max_input_tokens or self.context_window_tokens

    @property
    def identity_hash(self) -> str:
        return content_hash(self.model_dump_json())

    @model_validator(mode="after")
    def bound_price(self) -> ModelBudgetProfile:
        if self.price is not None and self.price.model != self.model:
            raise ValueError("Price model mismatch")
        if (
            self.max_input_tokens
            and self.max_input_tokens + self.max_output_tokens > self.context_window_tokens
        ):
            raise ValueError("Combined token limits exceed the model window")
        if self.max_output_tokens >= self.context_window_tokens:
            raise ValueError("Invalid model capacity")
        return self


class ModelReservation(Contract):
    profile: ModelBudgetProfile
    prompt_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    estimated_input: int | None = Field(default=None, ge=1, exclude_if=lambda x: x is None)
    output_limit: int | None = Field(default=None, ge=1, exclude_if=lambda x: x is None)
    input_upper_bound: int | None = Field(default=None, ge=1, exclude_if=lambda x: x is None)

    @model_validator(mode="after")
    def validate_bounds(self) -> ModelReservation:
        if (self.estimated_input is None) != (self.output_limit is None):
            raise ValueError("Incomplete per-request token reservation")
        if (
            self.inputs > self.profile.input_reservation
            or self.outputs > self.profile.max_output_tokens
        ):
            raise ValueError("Reservation exceeds configured limits")
        return self

    @property
    def inputs(self) -> int:
        return self.estimated_input or self.profile.input_reservation

    @property
    def outputs(self) -> int:
        return self.output_limit or self.profile.max_output_tokens

    @property
    def tokens(self) -> int:
        return self.reserved_inputs + self.outputs

    @property
    def reserved_inputs(self) -> int:
        return max(self.inputs, self.input_upper_bound or 0)


class ModelRequestRecord(Contract):
    run_id: str
    model_turn_id: str
    helper_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    reservation: ModelReservation
    status: Literal["RESERVED", "SETTLED", "FAILED"] = "RESERVED"
    accounted_tokens: int = Field(ge=0)
    accounted_cost_usd: UsdAmount | None
    usage: Usage | None = None
    error_code: str | None = None


class Session(Contract):
    session_id: str
    deleted_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    purge_after: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    purge_started_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    project_id: str
    created_at: datetime = Field(default_factory=utc_now)
    schema_version: int = 1


class Run(Contract):
    vision_profile_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )
    parent_run_id: str | None = Field(default=None, pattern=r"^run_[0-9a-f]{32}$")
    inherit_session_history: bool = Field(default=False, exclude_if=lambda value: not value)
    run_id: str
    session_id: str
    task_text: str
    status: RunStatus = RunStatus.CREATED
    phase: str = "created"
    execution_mode: Literal["simulated", "docker"]
    purpose: Literal["agent", "grader"] = "agent"
    cancel_requested: bool = False
    cleanup_status: Literal[
        "NOT_RECORDED", "NOT_REQUIRED", "WORKSPACE_RETAINED", "INCOMPLETE", "CLEANED"
    ] = "NOT_RECORDED"
    policy_revision: str = "m0-workspace-v1"
    model_config_hash: str
    budget: Budget
    created_at: datetime = Field(default_factory=utc_now)
    model_turns: int = 0
    tool_calls: int = 0
    error: ErrorInfo | None = None
    final_output: str | None = None
    approval_checkpoint: ToolApprovalCheckpoint | None = None
    active_seconds_elapsed: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    repeated_tool_failures: int = Field(default=0, ge=0)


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
    anthropic_blocks: list[dict[str, JsonValue]] = Field(
        default_factory=list, max_length=128, exclude_if=lambda v: not v
    )
    message_id: str = Field(default_factory=lambda: new_id("msg"))
    run_id: str
    model_turn_id: str | None = None
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: ToolResult | None = None
    created_at: datetime = Field(default_factory=utc_now)

    def context_record(self) -> dict[str, Any]:
        """Represent the model's saved observation once when budgeting or summarizing history."""
        if self.role == "tool" and self.content and self.tool_result is not None:
            record = self.model_dump(mode="json", exclude={"tool_result"})
            record["tool_call_id"] = self.tool_result.tool_call_id
            return record
        return self.model_dump(mode="json")

    @model_serializer(mode="wrap")
    def serialize_message(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.reasoning_content is None:
            data.pop("reasoning_content", None)
        return data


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


def approval_operation(tool_name: str) -> str:
    if tool_name.startswith("mcp__"):
        return "tool.mcp." + content_hash(tool_name)[:48]
    return "tool." + tool_name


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


class ToolApprovalCheckpoint(Contract):
    schema_version: Literal[1] = 1
    approval_id: str
    attempt_id: str
    tool_call_id: str
    batch_message_id: str
    history_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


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
    approval_id: str | None = None


class RecoveryObservation(Contract):
    attempt_id: str | None
    identity: ExecutionIdentity | None = None
    state: Literal["ABSENT", "STOPPED", "STOPPED_BY_RECOVERY", "UNAVAILABLE", "UNTRUSTED"]
    reason: str
    result_persisted: bool = False
    exit_code: int | None = None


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


class VisionImage(Contract):
    mime: Literal["image/png", "image/jpeg"]
    data: str = Field(min_length=1, max_length=4194304, repr=False, exclude=True)


class ModelRequest(Contract):
    images: list[VisionImage] = Field(default_factory=list, max_length=4, repr=False, exclude=True)
    vision_input_estimate: int | None = Field(default=None, ge=1, exclude=True)
    output_limit: int | None = Field(default=None, ge=1, exclude_if=lambda x: x is None)
    run_id: str
    model_turn_id: str
    messages: list[Message]
    tools: list[ToolDefinition]
    purpose: Literal["agent", "context_summary", "investigation", "delegation", "vision"] = "agent"


class TextDelta(Contract):
    kind: Literal["text_delta"] = "text_delta"
    text: str


class ReasoningDelta(Contract):
    kind: Literal["reasoning_delta"] = "reasoning_delta"
    text: str


class ToolCallDelta(Contract):
    kind: Literal["tool_call_delta"] = "tool_call_delta"
    index: int = Field(ge=0, le=59)
    tool_name: str | None = None
    arguments_json: str = ""


class TurnCompleted(Contract):
    anthropic_blocks: list[dict[str, JsonValue]] = Field(
        default_factory=list, max_length=128, exclude_if=lambda v: not v
    )
    kind: Literal["turn_completed"] = "turn_completed"
    stop_reason: StopReason


class UsageEvent(Contract):
    kind: Literal["usage"] = "usage"
    usage: Usage


class ModelError(Contract):
    kind: Literal["error"] = "error"
    error: ErrorInfo


type ModelEvent = (
    TextDelta | ReasoningDelta | ToolCallDelta | TurnCompleted | UsageEvent | ModelError
)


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
Run.model_rebuild()


class DeliveryCheck(Contract):
    status: Literal["passed", "failed", "not_applicable", "unavailable"]
    summary: str
    details: list[str] = Field(default_factory=list)

    @classmethod
    def from_events(cls, events: list[Event]) -> DeliveryCheck | None:
        for event in reversed(events):
            if event.kind == "workspace.exported":
                data = event.payload.get("delivery_check")
                return cls.model_validate(data) if data is not None else None
        return None


class RunSummary(Contract):
    run: Run
    usage: list[Usage]
    messages: list[Message]
    attempts: list[ToolAttempt]
    delivery_check: DeliveryCheck | None = Field(
        default=None, exclude_if=lambda check: check is None
    )
    model_requests: list[ModelRequestRecord] = Field(default_factory=list)
    verification: Literal["SIMULATED_NOT_GRADED", "NOT_GRADED"] = "SIMULATED_NOT_GRADED"
