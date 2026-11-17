"""Cited deterministic evidence views; these are not generated semantic summaries."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, JsonValue, model_validator

from coding_harness.contracts.types import Contract, content_hash


class ToolEvidence(Contract):
    tool_call_id: str
    result_message_id: str
    tool_name_excerpt: str = Field(max_length=64)
    arguments_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    argument_metadata: dict[str, JsonValue]
    reported_status: Literal["succeeded", "failed", "denied", "not_executed", "cancelled"]
    exit_code: int | None
    error_code_excerpt: str | None = Field(max_length=128)
    stdout_excerpt: str = Field(max_length=128)
    stderr_excerpt: str = Field(max_length=128)
    result_data_excerpt: str = Field(max_length=256)
    result_was_truncated: bool
    excerpts_are_incomplete: bool
    result_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class EvidenceGroup(Contract):
    message_ids: list[str] = Field(min_length=1, max_length=61)
    source_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    assistant_claim_excerpt: str = Field(max_length=128)
    assistant_claim_was_truncated: bool
    tools: list[ToolEvidence] = Field(max_length=60)


class CompactionRecord(Contract):
    schema_version: Literal["compaction-evidence-v1"] = "compaction-evidence-v1"
    provider: Literal["deterministic_evidence"] = "deterministic_evidence"
    renderer_version: Literal["evidence-view-v1"] = "evidence-view-v1"
    model: None = None
    usage: None = None
    additional_model_requests: Literal[0] = 0
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    source_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    envelope_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    renderer_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    configuration_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_created_at: datetime
    source_messages: int = Field(ge=1)
    protected_message_ids: list[str] = Field(min_length=1, max_length=20000)
    retained_message_ids: list[str] = Field(min_length=1, max_length=20000)
    retained_boundary_id: str | None
    groups: list[EvidenceGroup] = Field(max_length=1000)
    omitted_messages: int = Field(ge=0)
    summary_input_limit: int = Field(ge=128, le=8192)
    context_input_limit: int = Field(ge=1, le=2000000)
    estimated_added_input: int = Field(ge=0, le=8192)
    semantic_completeness: Literal["NOT_CLAIMED"] = "NOT_CLAIMED"

    @model_validator(mode="after")
    def distinct_ranges(self) -> CompactionRecord:
        covered = [identifier for group in self.groups for identifier in group.message_ids]
        retained = self.retained_message_ids
        if (
            len(set(covered)) != len(covered)
            or len(set(retained)) != len(retained)
            or set(covered) & set(retained)
            or not set(self.protected_message_ids) <= set(retained)
            or len(retained) + len(covered) + self.omitted_messages != self.source_messages
            or self.estimated_added_input > self.summary_input_limit
        ):
            raise ValueError("Compaction ranges or budget are inconsistent")
        return self

    @property
    def record_hash(self) -> str:
        return content_hash(self.model_dump_json())
