"""Explicit local recovery choices bind observations without resolving unknown side effects."""

import json
from datetime import datetime
from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import (
    Contract,
    Event,
    ExecutionIdentity,
    RecoveryReport,
    ToolAttempt,
    ToolResult,
    content_hash,
)


class RecoveryDecisionRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RecoveryDecision(Contract):
    schema_version: Literal["recovery-decision-v1"] = "recovery-decision-v1"
    decision_id: str = Field(pattern=r"^decision_[a-f0-9]{32}$")
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    action: Literal["ABANDON"] = "ABANDON"
    actor: Literal["local_user"] = "local_user"
    reason: str = Field(min_length=1, max_length=512)
    created_at: datetime
    observation_seq: int = Field(ge=1)
    observation_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_history_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_attempts_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    execution_stopped_claimed: Literal[False] = False
    unknown_results_resolved: Literal[False] = False
    resources_deleted: Literal[False] = False
    continuation_authorized: Literal[False] = False


def observation_hash(event: Event) -> str:
    if event.kind != "recovery.observed":
        raise RecoveryDecisionRejected("RECOVERY_OBSERVATION_INVALID")
    report = RecoveryReport.model_validate(event.payload)
    if report.run_id != event.run_id:
        raise RecoveryDecisionRejected("RECOVERY_OBSERVATION_INVALID")
    return content_hash(event.model_dump_json())


def attempts_hash(attempts: list[ToolAttempt]) -> str:
    return content_hash(
        json.dumps([attempt.model_dump(mode="json") for attempt in attempts], sort_keys=True)
    )


class CapturedResult(Contract):
    """Bound result saved by the controller after a complete Docker attach."""

    schema_version: Literal["captured-tool-result-v1"] = "captured-tool-result-v1"
    identity: ExecutionIdentity
    arguments_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    result: ToolResult

    @property
    def digest(self) -> str:
        return content_hash(self.model_dump_json())
