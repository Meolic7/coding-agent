"""Validate frozen candidate bytes against an independent original baseline and edit policy."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import BinaryIO, Protocol

from coding_harness.contracts.evaluation import CandidateReview, GradingPolicy
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.runtime.workspaces import PathInventory, WorkspaceError, excluded
from coding_harness.tools.schema import relative_path


class CandidateRejected(ValueError):
    """Fixed machine-readable code; never interpolate candidate content."""


class BlobReader(Protocol):
    def read(self, digest: str, size: int) -> bytes: ...


@dataclass(frozen=True)
class CandidateFile:
    entry: FileEntry
    data: bytes


@dataclass(frozen=True)
class ValidatedCandidate:
    review: CandidateReview
    files: tuple[CandidateFile, ...]


def manifest_hash(value: object) -> str:
    return content_hash(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")))


def protected_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return (
        excluded(path)
        or any(part.casefold() in {"tests", "grader", "trusted_tests"} for part in parts)
        or parts[-1].casefold()
        in {
            "conftest.py",
            "sitecustomize.py",
            "usercustomize.py",
            "pyproject.toml",
            "pytest.ini",
            ".pytest.ini",
            "tox.ini",
            "setup.cfg",
            "setup.py",
        }
        or parts[-1].casefold().endswith((".pth", ".so", ".pyd", ".dll", ".dylib"))
    )


def _path(path: str) -> str:
    try:
        normalized = relative_path(path)
    except ValueError:
        raise CandidateRejected("CANDIDATE_PATH_INVALID") from None
    if normalized != path:
        raise CandidateRejected("CANDIDATE_PATH_NOT_CANONICAL")
    return path


def _bytes(reader: BlobReader, item: FileEntry, limits: WorkspaceLimits) -> bytes:
    if item.size > limits.max_file_bytes:
        raise CandidateRejected("CANDIDATE_FILE_LIMIT")
    data = reader.read(item.content_hash, item.size)
    if len(data) != item.size or hashlib.sha256(data).hexdigest() != item.content_hash:
        raise CandidateRejected("CANDIDATE_BLOB_MISMATCH")
    return data


def validate_candidate(
    baseline: WorkspaceSnapshot,
    changeset: ChangeSet,
    policy: GradingPolicy,
    original_blobs: BlobReader,
    candidate_blobs: BlobReader,
    limits: WorkspaceLimits | None = None,
) -> ValidatedCandidate:
    limits = limits or WorkspaceLimits()
    if baseline.schema_version != 1 or changeset.schema_version != 1:
        raise CandidateRejected("CANDIDATE_SCHEMA_UNSUPPORTED")
    if baseline.exclusions:
        raise CandidateRejected("FIXTURE_BASELINE_INCOMPLETE")
    expected = manifest_hash([entry.model_dump() for entry in baseline.files])
    if expected != baseline.manifest_hash or expected != policy.baseline_manifest_hash:
        raise CandidateRejected("FIXTURE_BASELINE_MISMATCH")
    if baseline.snapshot_id != changeset.snapshot_id:
        raise CandidateRejected("CANDIDATE_SNAPSHOT_MISMATCH")
    if not changeset.complete or changeset.reasons or changeset.diff_truncated:
        raise CandidateRejected("CANDIDATE_EXPORT_INCOMPLETE")
    if changeset.changeset_hash != manifest_hash([c.model_dump() for c in changeset.changes]):
        raise CandidateRejected("CANDIDATE_CHANGESET_MISMATCH")
    if len(baseline.files) > limits.max_entries or len(changeset.changes) > limits.max_entries:
        raise CandidateRejected("CANDIDATE_ENTRY_LIMIT")
    try:
        allowed = {_path(path) for path in policy.editable_paths}
    except CandidateRejected:
        raise CandidateRejected("FIXTURE_EDIT_POLICY_INVALID") from None
    if len(allowed) != len(policy.editable_paths) or any(protected_path(p) for p in allowed):
        raise CandidateRejected("FIXTURE_EDIT_POLICY_INVALID")
    policy_inventory = PathInventory()
    try:
        for path in sorted(allowed):
            policy_inventory.register(path, False)
    except WorkspaceError:
        raise CandidateRejected("FIXTURE_EDIT_POLICY_COLLISION") from None
    original: dict[str, FileEntry] = {}
    inventory = PathInventory()
    try:
        for entry in baseline.files:
            path = _path(entry.path)
            if (
                path in original
                or excluded(path)
                or PurePosixPath(path).parts[0].casefold() == "grader"
            ):
                raise CandidateRejected("FIXTURE_BASELINE_PATH_INVALID")
            inventory.register(path, False)
            original[path] = entry
    except WorkspaceError:
        raise CandidateRejected("FIXTURE_BASELINE_PATH_COLLISION") from None
    # Validate every original blob, including deleted or replaced files. Never trust stale metadata.
    total = sum(item.size for item in baseline.files)
    if total > limits.max_total_bytes:
        raise CandidateRejected("CANDIDATE_TOTAL_LIMIT")
    frozen = {
        path: CandidateFile(item, _bytes(original_blobs, item, limits))
        for path, item in original.items()
    }
    changed: set[str] = set()
    for change in changeset.changes:
        path = _path(change.path)
        if path in changed:
            raise CandidateRejected("CANDIDATE_DUPLICATE_CHANGE")
        changed.add(path)
        if path not in allowed or protected_path(path):
            raise CandidateRejected("CANDIDATE_PATH_NOT_EDITABLE")
        old = original.get(path)
        if change.size < 0 or (
            change.operation == "create"
            and (old is not None or change.old_hash is not None)
            or change.operation in {"update", "delete"}
            and (old is None or change.old_hash != old.content_hash)
        ):
            raise CandidateRejected("CANDIDATE_OLD_CONTENT_MISMATCH")
        if change.operation == "delete":
            if change.new_hash is not None or change.size != 0 or change.executable:
                raise CandidateRejected("CANDIDATE_DELETE_INVALID")
            total -= frozen.pop(path).entry.size
            continue
        if change.new_hash is None:
            raise CandidateRejected("CANDIDATE_NEW_CONTENT_INVALID")
        try:
            entry = FileEntry(
                path=path,
                content_hash=change.new_hash,
                size=change.size,
                executable=change.executable,
            )
        except ValueError:
            raise CandidateRejected("CANDIDATE_NEW_CONTENT_INVALID") from None
        # Bound every fetched blob and the resulting workspace.
        if change.size > limits.max_file_bytes:
            raise CandidateRejected("CANDIDATE_FILE_LIMIT")
        total += entry.size - (old.size if old else 0)
        if total > limits.max_total_bytes:
            raise CandidateRejected("CANDIDATE_TOTAL_LIMIT")
        frozen[path] = CandidateFile(entry, _bytes(candidate_blobs, entry, limits))
        if len(frozen) > limits.max_entries:
            raise CandidateRejected("CANDIDATE_ENTRY_LIMIT")
    final = tuple(frozen[path] for path in sorted(frozen))
    final_inventory = PathInventory()
    try:
        for item in final:
            final_inventory.register(item.entry.path, False)
    except WorkspaceError:
        raise CandidateRejected("CANDIDATE_FINAL_PATH_COLLISION") from None
    entries = [item.entry for item in final]
    return ValidatedCandidate(
        review=CandidateReview(
            fixture_id=policy.fixture_id,
            fixture_version=policy.fixture_version,
            snapshot_id=baseline.snapshot_id,
            policy_hash=policy.revision,
            baseline_manifest_hash=baseline.manifest_hash,
            changeset_hash=changeset.changeset_hash,
            final_manifest_hash=manifest_hash([entry.model_dump() for entry in entries]),
            changed_paths=sorted(changed),
            files=entries,
            total_bytes=total,
        ),
        files=final,
    )


def write_candidate_archive(candidate: ValidatedCandidate, output: BinaryIO) -> None:
    """Write already frozen bytes only, never source paths or an Agent-supplied patch."""
    with tarfile.open(fileobj=output, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        directories = {"."}
        for item in candidate.files:
            directories.update(str(p) for p in PurePosixPath(item.entry.path).parents)
        for path in sorted(directories):
            member = tarfile.TarInfo(path)
            member.type, member.mode = tarfile.DIRTYPE, 0o755
            member.uid, member.gid = 10001, 10001
            archive.addfile(member)
        for item in candidate.files:
            member = tarfile.TarInfo(item.entry.path)
            member.uid, member.gid = 10001, 10001
            member.mode = 0o755 if item.entry.executable else 0o644
            member.size = len(item.data)
            archive.addfile(member, io.BytesIO(item.data))
