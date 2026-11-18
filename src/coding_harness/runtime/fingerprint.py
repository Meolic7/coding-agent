"""Trusted byte-only inspection used inside the restricted fingerprint worker."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

from coding_harness.contracts.workspace import FingerprintLimits, WorkspaceFingerprint
from coding_harness.runtime.workspaces import PathInventory, WorkspaceError
from coding_harness.tools.schema import relative_path


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    # atime is intentionally omitted: inspection must not invalidate its own binding.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def fingerprint_workspace(
    root: Path, limits: FingerprintLimits | None = None
) -> WorkspaceFingerprint:
    """Hash without importing files, interpreting content, following links or writing a snapshot."""
    limits = limits or FingerprintLimits()
    if (
        sys.platform == "win32"
        or os.open not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
    ):
        raise WorkspaceError("FINGERPRINT_SECURE_SCAN_UNSUPPORTED")
    metadata: dict[str, tuple[int, ...]] = {}
    records: dict[str, dict[str, object]] = {}
    total = files = 0
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def walk(directory: int, prefix: str, verify: bool, inventory: PathInventory) -> None:
        nonlocal total, files
        current = os.fstat(directory)
        if not stat.S_ISDIR(current.st_mode):
            raise WorkspaceError("FINGERPRINT_DIRECTORY_INVALID")
        key = prefix or "."
        if verify:
            if metadata.get(key) != _metadata(current):
                raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
        else:
            metadata[key] = _metadata(current)
            records[key] = {
                "path": key,
                "kind": "directory",
                "mode": stat.S_IMODE(current.st_mode),
                "uid": current.st_uid,
                "gid": current.st_gid,
                "mtime_ns": current.st_mtime_ns,
                "ctime_ns": current.st_ctime_ns,
            }
        with os.scandir(directory) as entries:
            for entry in entries:
                inventory_count[0] += 1
                if inventory_count[0] > limits.max_entries:
                    raise WorkspaceError("FINGERPRINT_ENTRY_LIMIT")
                path = f"{prefix}/{entry.name}" if prefix else entry.name
                if relative_path(path) != path:
                    raise WorkspaceError("FINGERPRINT_PATH_INVALID")
                before = os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                is_directory = stat.S_ISDIR(before.st_mode)
                inventory.register(path, is_directory)
                if is_directory:
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                    )
                    try:
                        if _metadata(os.fstat(child)) != _metadata(before):
                            raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
                        walk(child, path, verify, inventory)
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise WorkspaceError("FINGERPRINT_FILE_TYPE_INVALID")
                elif verify:
                    if metadata.get(path) != _metadata(before):
                        raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
                else:
                    if before.st_size > limits.max_total_bytes - total:
                        raise WorkspaceError("FINGERPRINT_BYTE_LIMIT")
                    fd = os.open(
                        entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                    )
                    with os.fdopen(fd, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if _metadata(opened) != _metadata(before):
                            raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
                        size, digest = 0, hashlib.sha256()
                        while chunk := stream.read(
                            min(65536, limits.max_total_bytes - total - size + 1)
                        ):
                            size += len(chunk)
                            if total + size > limits.max_total_bytes:
                                raise WorkspaceError("FINGERPRINT_BYTE_LIMIT")
                            digest.update(chunk)
                        if size != before.st_size or _metadata(
                            os.fstat(stream.fileno())
                        ) != _metadata(before):
                            raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
                    total += size
                    files += 1
                    metadata[path] = _metadata(before)
                    records[path] = {
                        "path": path,
                        "kind": "file",
                        "size": size,
                        "content_hash": digest.hexdigest(),
                        "mode": stat.S_IMODE(before.st_mode),
                        "uid": before.st_uid,
                        "gid": before.st_gid,
                        "mtime_ns": before.st_mtime_ns,
                        "ctime_ns": before.st_ctime_ns,
                    }
                if _metadata(
                    os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                ) != _metadata(before):
                    raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
                observed.add(path)
        if _metadata(os.fstat(directory)) != _metadata(current):
            raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")

    inventory_count = [0]
    observed: set[str] = set()
    try:
        walk(descriptor, "", False, PathInventory())
        expected = observed.copy()
        count = inventory_count[0]
        inventory_count, observed = [0], set()
        walk(descriptor, "", True, PathInventory())
        if observed != expected or _metadata(os.stat(root, follow_symlinks=False)) != metadata["."]:
            raise WorkspaceError("FINGERPRINT_CHANGED_DURING_SCAN")
    finally:
        os.close(descriptor)
    encoded = json.dumps(
        {"schema_version": 1, "entries": [records[path] for path in sorted(records)]},
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return WorkspaceFingerprint(
        manifest_hash=hashlib.sha256(encoded.encode()).hexdigest(),
        bytes=total,
        files=files,
        entries=count,
    )
