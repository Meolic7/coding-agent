from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from coding_harness.contracts.types import Contract, content_hash, new_id, utc_now
from coding_harness.contracts.workspace import FileEntry

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type MemoryKind = Literal["observed_test_command", "observed_build_command"]
type MemoryValidity = Literal["UNCHECKED", "MATCHING", "POSSIBLY_STALE", "UNKNOWN"]


class ObservedCommand(Contract):
    argv: list[str] = Field(min_length=1, max_length=100)
    cwd: str
    exit_code: Literal[0] = 0


class ProjectMemory(Contract):
    schema_version: Literal[1] = 1
    memory_id: str = Field(
        default_factory=lambda: new_id("memory"), pattern=r"^memory_[a-f0-9]{32}$"
    )
    project_id: Digest
    namespace: Literal["project"] = "project"
    kind: MemoryKind = "observed_test_command"
    content: ObservedCommand
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    source_attempt_id: str = Field(pattern=r"^attempt_[a-f0-9]{32}$")
    source_event_ids: list[str] = Field(min_length=4)
    source_file_hashes: dict[str, Digest]
    source_files: list[FileEntry]
    source_manifest_hash: Digest
    source_evidence_hash: Digest
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    policy_revision: str
    created_at: datetime = Field(default_factory=utc_now)
    validity: MemoryValidity = "UNCHECKED"
    trust_level: Literal["observed_exit_zero"] = "observed_exit_zero"
    disabled: bool = False
    checked_at: datetime | None = None
    checked_manifest_hash: Digest | None = None
    check_reason: str = "NOT_CHECKED"


class MemoryReference(Contract):
    memory_id: str = Field(pattern=r"^memory_[a-f0-9]{32}$")
    record_hash: Digest
    command: ObservedCommand
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    source_attempt_id: str = Field(pattern=r"^attempt_[a-f0-9]{32}$")
    source_event_ids: list[str]
    source_evidence_hash: Digest
    source_manifest_hash: Digest
    image_id: str
    policy_revision: str
    validity: Literal["IMPORTED_BASELINE_MATCHING"] = "IMPORTED_BASELINE_MATCHING"
    trust_level: Literal["observed_exit_zero"] = "observed_exit_zero"


class MemorySelection(Contract):
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    project_id: Digest
    baseline_hash: Digest | None = None
    status: Literal["SELECTED", "SKIPPED", "UNAVAILABLE"]
    reason_code: str
    references: list[MemoryReference] = Field(default_factory=list, max_length=10)
    scanned: int = Field(default=0, ge=0, le=32)
    limit_reached: bool = False
    skipped: dict[str, int] = Field(default_factory=dict)


def reference_for(memory: ProjectMemory) -> MemoryReference:
    return MemoryReference(
        memory_id=memory.memory_id,
        record_hash=content_hash(memory.model_dump_json()),
        command=memory.content,
        source_run_id=memory.source_run_id,
        source_attempt_id=memory.source_attempt_id,
        source_event_ids=memory.source_event_ids,
        source_evidence_hash=memory.source_evidence_hash,
        source_manifest_hash=memory.source_manifest_hash,
        image_id=memory.image_id,
        policy_revision=memory.policy_revision,
    )
