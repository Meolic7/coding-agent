"""Bounded verification of frozen exports without executing project code or patches."""

import hashlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path

from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileChange,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.workspaces import PathInventory, _newline, excluded, patch_lines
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


def _validate_metadata(
    snapshot: WorkspaceSnapshot, changes: ChangeSet, limits: WorkspaceLimits, *, max_changes: int
) -> None:
    if (
        snapshot.schema_version != 1
        or changes.schema_version != 1
        or snapshot.snapshot_id != changes.snapshot_id
        or changes.complete != (not changes.reasons)
        or changes.diff_truncated != ("DIFF_SIZE_LIMIT" in changes.reasons)
    ):
        raise FrozenExportRejected("FROZEN_SOURCE_METADATA_INVALID")
    if snapshot.manifest_hash != manifest_hash(
        [f.model_dump() for f in snapshot.files]
    ) or changes.changeset_hash != manifest_hash([f.model_dump() for f in changes.changes]):
        raise FrozenExportRejected("FROZEN_SOURCE_HASH_MISMATCH")
    if (
        len(snapshot.files) + len(snapshot.exclusions) > limits.max_entries
        or len(changes.changes) > max_changes
        or sum(entry.size for entry in snapshot.files) > limits.max_total_bytes
        or sum(change.size for change in changes.changes) > limits.max_total_bytes
    ):
        raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")


def _changed_entries(
    snapshot: WorkspaceSnapshot,
    changes: ChangeSet,
    validator: Callable[[str], None] | None,
) -> Iterator[tuple[FileChange, FileEntry | None, FileEntry | None]]:
    original = {entry.path: entry for entry in snapshot.files}
    if len(original) != len(snapshot.files):
        raise FrozenExportRejected("FROZEN_SOURCE_DUPLICATE_PATH")
    seen: set[str] = set()
    for change in changes.changes:
        _path(change.path, validator)
        if change.path in seen:
            raise FrozenExportRejected("FROZEN_SOURCE_DUPLICATE_PATH")
        seen.add(change.path)
        old = original.get(change.path)
        if (
            change.operation == "create"
            and (old is not None or change.old_hash is not None)
            or change.operation != "create"
            and (old is None or change.old_hash != old.content_hash)
        ):
            raise FrozenExportRejected("FROZEN_SOURCE_OLD_HASH_MISMATCH")
        if change.operation == "delete":
            if (
                change.new_hash is not None
                or change.size != 0
                or change.executable
                or any(reason != "DIFF_SIZE_LIMIT" for reason in changes.reasons)
            ):
                raise FrozenExportRejected("FROZEN_SOURCE_DELETE_INVALID")
            yield change, old, None
            continue
        if change.new_hash is None:
            raise FrozenExportRejected("FROZEN_SOURCE_NEW_HASH_INVALID")
        yield (
            change,
            old,
            FileEntry(
                path=change.path,
                content_hash=change.new_hash,
                size=change.size,
                executable=change.executable,
            ),
        )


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
        _validate_metadata(snapshot, changes, limits, max_changes=limits.max_entries)
        files: dict[str, FileEntry] = {}
        inventory = PathInventory()
        total = sum(entry.size for entry in snapshot.files)
        for entry in snapshot.files:
            _path(entry.path, path_validator)
            if entry.path in files:
                raise FrozenExportRejected("FROZEN_SOURCE_DUPLICATE_PATH")
            inventory.register(entry.path, False)
            _blob(old_blobs, entry, limits)
            files[entry.path] = entry
        for change, old, new_entry in _changed_entries(snapshot, changes, path_validator):
            if new_entry is None:
                total -= files.pop(change.path).size
            else:
                total += new_entry.size - (old.size if old else 0)
                if total > limits.max_total_bytes:
                    raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
                _blob(new_blobs, new_entry, limits)
                files[new_entry.path] = new_entry
            if len(files) > limits.max_entries:
                raise FrozenExportRejected("FROZEN_SOURCE_SIZE_LIMIT")
        inventory = PathInventory()
        for path in files:
            inventory.register(path, False)
        return snapshot, changes, [files[path] for path in sorted(files)]


def conversation_files(
    baseline: WorkspaceSnapshot, parent: Path
) -> tuple[list[FileEntry], set[str]]:
    """Resolve the same pending changes for Docker import and historical evidence checks."""
    from coding_harness.contracts.errors import HarnessError
    from coding_harness.contracts.types import ErrorInfo
    from coding_harness.runtime.workspaces import WorkspaceError

    previous, changes, final = read_frozen_export(parent, require_default_exclusions=False)
    if previous.source_root_ref != baseline.source_root_ref:
        raise WorkspaceError("SESSION_PROJECT_MISMATCH")
    old = {entry.path: entry for entry in previous.files}
    result = {entry.path: entry for entry in final}
    files = {entry.path: entry for entry in baseline.files}
    inherited = set()
    for change in changes.changes:
        path = change.path
        current, desired = files.get(path), result.get(path)
        if current == desired:
            continue
        if current != old.get(path) or any(
            path == e.path or path.startswith(e.path + "/") for e in baseline.exclusions
        ):
            raise HarnessError(
                ErrorInfo(
                    code="SESSION_FILE_CONFLICT",
                    layer="environment",
                    message=f"无法继承补丁：原项目中的 {path} 已变化或无法安全读取。",
                )
            )
        if desired is None:
            files.pop(path)
        else:
            files[path] = desired
            inherited.add(path)
    return [files[p] for p in sorted(files)], inherited


def write_conversation_import(root: Path, parent: Path, destination: Path) -> None:
    from coding_harness.runtime.workspaces import _write_import, load_snapshot

    files, inherited = conversation_files(load_snapshot(root / "snapshot"), parent)
    limits = WorkspaceLimits()
    with (
        EvaluationDirectory(root / "snapshot/blobs") as original,
        EvaluationDirectory(parent / "changes/blobs") as updated,
        destination.open("xb") as stream,
    ):
        _write_import(
            files,
            stream,
            limits,
            True,
            lambda item: _blob(updated if item.path in inherited else original, item, limits),
        )


def _verify_patch(
    root: Path, snapshot: WorkspaceSnapshot, changes: ChangeSet, patch: bytes
) -> None:
    limits = WorkspaceLimits()
    entries = sorted(_changed_entries(snapshot, changes, None), key=lambda item: item[0].path)
    offset = 0
    truncated = False
    with ExitStack() as readers:
        old_blobs = (
            readers.enter_context(EvaluationDirectory(root / "snapshot/blobs"))
            if any(old is not None for _, old, _ in entries)
            else None
        )
        new_blobs = (
            readers.enter_context(EvaluationDirectory(root / "changes/blobs"))
            if any(new is not None for _, _, new in entries)
            else None
        )
        for change, old, new in entries:
            old_data = _blob(old_blobs, old, limits) if old_blobs and old is not None else None
            new_data = _blob(new_blobs, new, limits) if new_blobs and new is not None else None
            if change.newline != _newline(new_data or b""):
                raise FrozenExportRejected("FROZEN_SOURCE_METADATA_INVALID")
            if truncated:
                continue
            for line in patch_lines(change.path, old_data, new_data):
                encoded = line.encode("utf-8")
                if offset + len(encoded) > limits.max_diff_bytes:
                    truncated = True
                    break
                if not patch.startswith(encoded, offset):
                    raise FrozenExportRejected("FROZEN_PATCH_MISMATCH")
                offset += len(encoded)
    if offset != len(patch) or truncated != changes.diff_truncated:
        raise FrozenExportRejected("FROZEN_PATCH_MISMATCH")


def frozen_export_receipt(root: Path) -> dict[str, str]:
    """Verify the complete inventory and the stored patch for recovery."""
    snapshot, changes, _ = read_frozen_export(root, require_default_exclusions=False)
    with EvaluationDirectory(root / "changes") as exported:
        patch = exported.read_relative("changes.patch", WorkspaceLimits().max_diff_bytes)
    _verify_patch(root, snapshot, changes, patch)
    return {
        "snapshot_id": snapshot.snapshot_id,
        "manifest_hash": snapshot.manifest_hash,
        "project_id": content_hash(snapshot.source_root_ref),
        "changeset_hash": changes.changeset_hash,
        "patch_hash": hashlib.sha256(patch).hexdigest(),
    }


def diff_receipt(root: Path) -> dict[str, str]:
    """Verify the reviewed changes and exact patch, including an incomplete export."""
    limits = WorkspaceLimits()
    with (
        EvaluationDirectory(root / "snapshot") as original,
        EvaluationDirectory(root / "changes") as exported,
    ):
        snapshot = WorkspaceSnapshot.model_validate(original.read_json("manifest.json", 8 << 20))
        changes = ChangeSet.model_validate(exported.read_json("changes.json", 8 << 20))
        patch = exported.read_relative("changes.patch", limits.max_diff_bytes)
    _validate_metadata(snapshot, changes, limits, max_changes=2 * limits.max_entries)
    _verify_patch(root, snapshot, changes, patch)
    return {
        "snapshot_id": snapshot.snapshot_id,
        "manifest_hash": snapshot.manifest_hash,
        "changes_manifest_hash": content_hash(changes.model_dump_json()),
        "patch_hash": hashlib.sha256(patch).hexdigest(),
    }
