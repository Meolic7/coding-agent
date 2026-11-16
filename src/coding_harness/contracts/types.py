from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue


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
    status: Literal["succeeded", "failed", "denied", "not_executed"]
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


class ToolAttempt(Contract):
    attempt_id: str
    run_id: str
    tool_call_id: str
    action: ProposedAction
    decision: Decision
    status: Literal[
        "PREPARED", "STARTED", "SUCCEEDED", "FAILED", "DENIED", "NOT_EXECUTED", "UNKNOWN"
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


ToolAttempt.model_rebuild()


class RunSummary(Contract):
    run: Run
    usage: list[Usage]
    messages: list[Message]
    attempts: list[ToolAttempt]
    verification: Literal["SIMULATED_NOT_GRADED", "NOT_GRADED"] = "SIMULATED_NOT_GRADED"
