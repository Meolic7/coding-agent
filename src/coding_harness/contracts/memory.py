from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from coding_harness.contracts.types import Contract, content_hash, new_id, utc_now
from coding_harness.contracts.workspace import FileEntry

type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type CommandKind = Literal["observed_test_command", "observed_build_command"]
type MemoryKind = CommandKind | Literal["observed_project_structure", "observed_command_failure"]
type MemoryTrust = Literal["observed_exit_zero", "observed_frozen_listing", "observed_exit_nonzero"]
type MemoryValidity = Literal["UNCHECKED", "MATCHING", "POSSIBLY_STALE", "UNKNOWN"]

STRUCTURE_SAMPLE_LIMIT = 32


class _CommandInvocation(Contract):
    argv: list[str] = Field(min_length=1, max_length=100)
    cwd: str


class ObservedCommand(_CommandInvocation):
    exit_code: Literal[0] = 0


class ObservedCommandFailure(_CommandInvocation):
    command_kind: CommandKind
    exit_code: int = Field(ge=1, le=5)

    @model_validator(mode="after")
    def supported_exit(self) -> ObservedCommandFailure:
        if self.command_kind == "observed_build_command" and self.exit_code != 1:
            raise ValueError("Unsupported build exit code")
        return self


class ObservedStructure(Contract):
    directory: str
    file_count: int = Field(ge=1, le=1000)
    paths: list[str] = Field(min_length=1, max_length=STRUCTURE_SAMPLE_LIMIT)

    @model_validator(mode="after")
    def consistent_sample(self) -> ObservedStructure:
        if len(self.paths) != min(self.file_count, STRUCTURE_SAMPLE_LIMIT) or self.paths != sorted(
            set(self.paths)
        ):
            raise ValueError("Invalid observed structure sample")
        return self


class ProjectMemory(Contract):
    schema_version: Literal[1] = 1
    memory_id: str = Field(
        default_factory=lambda: new_id("memory"), pattern=r"^memory_[a-f0-9]{32}$"
    )
    project_id: Digest
    namespace: Literal["project"] = "project"
    kind: MemoryKind = "observed_test_command"
    content: ObservedCommand | ObservedStructure | ObservedCommandFailure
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
    trust_level: MemoryTrust = "observed_exit_zero"
    disabled: bool = False
    checked_at: datetime | None = None
    checked_manifest_hash: Digest | None = None
    check_reason: str = "NOT_CHECKED"

    @model_validator(mode="after")
    def content_matches_kind(self) -> ProjectMemory:
        if isinstance(self.content, ObservedStructure):
            valid = (
                self.kind == "observed_project_structure"
                and self.trust_level == "observed_frozen_listing"
            )
        elif isinstance(self.content, ObservedCommandFailure):
            valid = (
                self.kind == "observed_command_failure"
                and self.trust_level == "observed_exit_nonzero"
            )
        else:
            valid = (
                self.kind in {"observed_test_command", "observed_build_command"}
                and self.trust_level == "observed_exit_zero"
            )
        if not valid:
            raise ValueError("Memory kind, content and evidence disagree")
        return self


class _ReferenceSource(Contract):
    memory_id: str = Field(pattern=r"^memory_[a-f0-9]{32}$")
    record_hash: Digest
    source_run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    source_attempt_id: str = Field(pattern=r"^attempt_[a-f0-9]{32}$")
    source_event_ids: list[str]
    source_evidence_hash: Digest
    source_manifest_hash: Digest
    image_id: str
    policy_revision: str
    validity: Literal["IMPORTED_BASELINE_MATCHING"] = "IMPORTED_BASELINE_MATCHING"


class MemoryReference(_ReferenceSource):
    command: ObservedCommand
    trust_level: Literal["observed_exit_zero"] = "observed_exit_zero"


class StructureReference(_ReferenceSource):
    structure: ObservedStructure
    trust_level: Literal["observed_frozen_listing"] = "observed_frozen_listing"


class FailureReference(_ReferenceSource):
    failure: ObservedCommandFailure
    trust_level: Literal["observed_exit_nonzero"] = "observed_exit_nonzero"


type ProjectReference = MemoryReference | StructureReference | FailureReference


class MemorySelection(Contract):
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    project_id: Digest
    baseline_hash: Digest | None = None
    status: Literal["SELECTED", "SKIPPED", "UNAVAILABLE"]
    reason_code: str
    references: list[ProjectReference] = Field(default_factory=list, max_length=10)
    scanned: int = Field(default=0, ge=0, le=32)
    limit_reached: bool = False
    skipped: dict[str, int] = Field(default_factory=dict)


def reference_for(memory: ProjectMemory) -> ProjectReference:
    source = {
        "memory_id": memory.memory_id,
        "record_hash": content_hash(memory.model_dump_json()),
        "source_run_id": memory.source_run_id,
        "source_attempt_id": memory.source_attempt_id,
        "source_event_ids": memory.source_event_ids,
        "source_evidence_hash": memory.source_evidence_hash,
        "source_manifest_hash": memory.source_manifest_hash,
        "image_id": memory.image_id,
        "policy_revision": memory.policy_revision,
    }
    if isinstance(memory.content, ObservedStructure):
        return StructureReference.model_validate({**source, "structure": memory.content})
    if isinstance(memory.content, ObservedCommandFailure):
        return FailureReference.model_validate({**source, "failure": memory.content})
    return MemoryReference.model_validate({**source, "command": memory.content})
