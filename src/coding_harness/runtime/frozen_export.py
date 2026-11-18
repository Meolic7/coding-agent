"""Shared bounded verification of complete frozen exports; no project code or patch execution."""

import hashlib
from collections.abc import Callable
from pathlib import Path

from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.workspaces import PathInventory, excluded, patch_lines
from coding_harness.tools.schema import relative_path


class FrozenExportRejected(ValueError):
    """Fixed source-validation codes only."""


def _path(value: str, validator: Callable[[str], None] | None) -> None:
    if relative_path(value) != value or excluded(value):
        raise FrozenExportRejected("FROZEN_SOURCE_PATH_INVALID")
    if validator is not None:
        validator(value)


def _blob(blobs: EvaluationDirectory, entry: FileEntry, limits: WorkspaceLimits) -> bytes:
    if entry.size > limits.max_file_bytes:
        raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
    data = blobs.read(entry.content_hash, entry.size)
    if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.content_hash:
        raise FrozenExportRejected("FROZEN_SOURCE_BLOB_MISMATCH")
    return data


def read_frozen_export(
    root: Path,
    path_validator: Callable[[str], None] | None = None,
    *,
    require_default_exclusions: bool = True,
) -> tuple[WorkspaceSnapshot, ChangeSet, list[FileEntry]]:
    """Verify the complete final file inventory, including replaced/deleted original blobs."""
    limits = WorkspaceLimits()
    with (
        EvaluationDirectory(root / "snapshot") as original,
        EvaluationDirectory(root / "changes") as exported,
        EvaluationDirectory(root / "snapshot/blobs") as old_blobs,
        EvaluationDirectory(root / "changes/blobs") as new_blobs,
    ):
        snapshot = WorkspaceSnapshot.model_validate(original.read_json("manifest.json", 8 << 20))
        changes = ChangeSet.model_validate(exported.read_json("changes.json", 8 << 20))
        if (
            snapshot.schema_version != 1
            or changes.schema_version != 1
            or snapshot.snapshot_id != changes.snapshot_id
            or not changes.complete
            or changes.reasons
            or changes.diff_truncated
            or require_default_exclusions
            and any(
                item.reason != "DEFAULT_EXCLUSION" or not excluded(item.path)
                for item in snapshot.exclusions
            )
        ):
            raise FrozenExportRejected("FROZEN_SOURCE_INCOMPLETE")
        if snapshot.manifest_hash != manifest_hash(
            [f.model_dump() for f in snapshot.files]
        ) or changes.changeset_hash != manifest_hash([f.model_dump() for f in changes.changes]):
            raise FrozenExportRejected("FROZEN_SOURCE_HASH_MISMATCH")
        if (
            len(snapshot.files) + len(snapshot.exclusions) > limits.max_entries
            or len(changes.changes) > limits.max_entries
        ):
            raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
        files: dict[str, FileEntry] = {}
        inventory = PathInventory()
        total = sum(entry.size for entry in snapshot.files)
        if total > limits.max_total_bytes:
            raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
        for entry in snapshot.files:
            _path(entry.path, path_validator)
            if entry.path in files:
                raise FrozenExportRejected("FROZEN_SOURCE_DUPLICATE_PATH")
            inventory.register(entry.path, False)
            _blob(old_blobs, entry, limits)
            files[entry.path] = entry
        changed: set[str] = set()
        for change in changes.changes:
            _path(change.path, path_validator)
            old = files.get(change.path)
            if change.path in changed:
                raise FrozenExportRejected("FROZEN_SOURCE_DUPLICATE_PATH")
            changed.add(change.path)
            if (
                change.operation == "create"
                and (old is not None or change.old_hash is not None)
                or change.operation != "create"
                and (old is None or change.old_hash != old.content_hash)
            ):
                raise FrozenExportRejected("FROZEN_SOURCE_OLD_HASH_MISMATCH")
            if change.operation == "delete":
                if change.new_hash is not None or change.size != 0 or change.executable:
                    raise FrozenExportRejected("FROZEN_SOURCE_DELETE_INVALID")
                total -= files.pop(change.path).size
            else:
                if change.new_hash is None:
                    raise FrozenExportRejected("FROZEN_SOURCE_NEW_HASH_INVALID")
                entry = FileEntry(
                    path=change.path,
                    content_hash=change.new_hash,
                    size=change.size,
                    executable=change.executable,
                )
                total += entry.size - (old.size if old else 0)
                if total > limits.max_total_bytes:
                    raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
                _blob(new_blobs, entry, limits)
                files[entry.path] = entry
            if len(files) > limits.max_entries:
                raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
        inventory = PathInventory()
        for path in files:
            inventory.register(path, False)
        return snapshot, changes, [files[path] for path in sorted(files)]


def frozen_export_receipt(root: Path) -> dict[str, str]:
    """Verify the stored patch against the checked original and changed bytes."""
    snapshot, changes, files = read_frozen_export(root, require_default_exclusions=False)
    limits = WorkspaceLimits()
    before = {entry.path: entry for entry in snapshot.files}
    after = {entry.path: entry for entry in files}
    offset = 0
    with (
        EvaluationDirectory(root / "changes") as exported,
        EvaluationDirectory(root / "snapshot/blobs") as old_blobs,
        EvaluationDirectory(root / "changes/blobs") as new_blobs,
    ):
        patch = exported.read_relative("changes.patch", limits.max_diff_bytes)
        for change in sorted(changes.changes, key=lambda item: item.path):
            old, new = before.get(change.path), after.get(change.path)
            old_data = _blob(old_blobs, old, limits) if old is not None else None
            new_data = _blob(new_blobs, new, limits) if new is not None else None
            for line in patch_lines(change.path, old_data, new_data):
                encoded = line.encode("utf-8")
                if not patch.startswith(encoded, offset):
                    raise FrozenExportRejected("FROZEN_PATCH_MISMATCH")
                offset += len(encoded)
        if offset != len(patch):
            raise FrozenExportRejected("FROZEN_PATCH_MISMATCH")
    return {
        "snapshot_id": snapshot.snapshot_id,
        "manifest_hash": snapshot.manifest_hash,
        "project_id": content_hash(snapshot.source_root_ref),
        "changeset_hash": changes.changeset_hash,
        "patch_hash": hashlib.sha256(patch).hexdigest(),
    }
