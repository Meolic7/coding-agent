from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from coding_harness.contracts.types import Contract

EXPORT_ATTEMPT_LAYOUT = "attempt-v1"


class WorkspaceLimits(Contract):
    max_file_bytes: int = Field(default=2 * 1024 * 1024, ge=1)
    max_total_bytes: int = Field(default=100 * 1024 * 1024, ge=1)
    max_entries: int = Field(default=10000, ge=1)
    max_diff_bytes: int = Field(default=1024 * 1024, ge=1)


class FileEntry(Contract):
    path: str
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=0)
    executable: bool


class Exclusion(Contract):
    path: str
    reason: str


class WorkspaceSnapshot(Contract):
    schema_version: int = 1
    snapshot_id: str
    source_root_ref: str
    manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    files: list[FileEntry]
    exclusions: list[Exclusion]


class FileChange(Contract):
    path: str
    operation: Literal["create", "update", "delete"]
    old_hash: str | None
    new_hash: str | None
    size: int
    executable: bool
    newline: Literal["LF", "CRLF", "MIXED", "NONE", "BINARY"]


class ChangeSet(Contract):
    schema_version: int = 1
    snapshot_id: str
    complete: bool
    reasons: list[str]
    changes: list[FileChange]
    changeset_hash: str
    diff_truncated: bool


class FingerprintLimits(Contract):
    max_total_bytes: int = Field(default=200 * 1024 * 1024, ge=1, le=200 * 1024 * 1024)
    max_entries: int = Field(default=10000, ge=1, le=10000)


class WorkspaceFingerprint(Contract):
    schema_version: Literal[1] = 1
    manifest_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    bytes: int = Field(ge=0, le=200 * 1024 * 1024)
    files: int = Field(ge=0, le=10000)
    entries: int = Field(ge=0, le=10000)

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Fingerprint version must be an integer")
        return value

    @model_validator(mode="after")
    def consistent_counts(self) -> WorkspaceFingerprint:
        if self.files > self.entries or self.files == 0 and self.bytes != 0:
            raise ValueError("Fingerprint counts are inconsistent")
        return self
