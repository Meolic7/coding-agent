from typing import Literal

from pydantic import Field

from coding_harness.contracts.types import Contract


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
