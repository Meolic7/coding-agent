"""Trusted byte import/export. Never runs project code or extracts archive paths."""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from coding_harness.contracts.types import content_hash, new_id
from coding_harness.contracts.workspace import (
    ChangeSet,
    Exclusion,
    FileChange,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.tools.schema import relative_path

_DEFAULT_LIMITS = WorkspaceLimits()

_EXCLUDED_DIRS = {
    ".git",
    ".harness",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".ssh",
    ".aws",
    ".azure",
    ".kube",
}
_EXCLUDED_NAMES = {"credentials", "id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc"}
_GENERATED_DIRS = {
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}


class WorkspaceError(ValueError):
    """Fixed reason codes only; do not include source content or exception bodies."""


def excluded(path: str) -> bool:
    return any(
        part.casefold() in _EXCLUDED_DIRS
        or part.casefold() in _EXCLUDED_NAMES
        or part.casefold().startswith(".env")
        or part.casefold().endswith((".pem", ".key", ".pyc"))
        for part in PurePosixPath(path).parts
    )


class PathInventory:
    def __init__(self) -> None:
        self.paths: dict[str, tuple[str, bool]] = {}

    def register(self, path: str, directory: bool) -> None:
        parts = PurePosixPath(path).parts
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            is_directory = directory or index < len(parts)
            previous = self.paths.get(prefix.casefold())
            if previous is not None and previous != (prefix, is_directory):
                raise WorkspaceError("CASE_OR_TYPE_COLLISION")
            self.paths[prefix.casefold()] = (prefix, is_directory)


def _canonical_hash(value: object) -> str:
    return content_hash(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")))


def _control_io_path(path: Path) -> Path:
    """Use extended-length I/O for generated files on local Windows drives."""
    if sys.platform == "win32":
        absolute = Path(os.path.abspath(path))
        if len(absolute.drive) == 2 and absolute.drive.endswith(":"):
            return Path("\\\\?\\" + str(absolute))
    return path


def _write_json(path: Path, value: object) -> None:
    # Destinations are control-plane generated names, never target/archive file names.
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2)
        stream.write("\n")
    path.chmod(0o600)


def _copy_blob(read: Callable[[int], bytes], destination: Path, limit: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    temporary = destination / new_id("pending")
    try:
        with temporary.open("xb") as output:
            temporary.chmod(0o600)
            while chunk := read(min(65536, limit - size + 1)):
                size += len(chunk)
                if size > limit:
                    raise WorkspaceError("CONTENT_SIZE_LIMIT")
                output.write(chunk)
                digest.update(chunk)
        hashed = digest.hexdigest()
        os.replace(temporary, destination / hashed)
        return hashed, size
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _open_directory(parent_fd: int, name: str) -> Iterator[int]:
    if sys.platform == "win32":
        raise WorkspaceError("SECURE_SNAPSHOT_PLATFORM_UNSUPPORTED")
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def create_snapshot(
    project: Path, output: Path, limits: WorkspaceLimits = _DEFAULT_LIMITS
) -> WorkspaceSnapshot:
    """Import through the platform's anchored file reader."""
    if sys.platform == "win32":
        from coding_harness.runtime.windows_snapshot import create_windows_snapshot

        return create_windows_snapshot(project, output, limits)
    if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd:
        raise WorkspaceError("SECURE_SNAPSHOT_PLATFORM_UNSUPPORTED")
    if project.is_symlink():
        raise WorkspaceError("PROJECT_ROOT_LINK")
    project = project.resolve(strict=True)
    if not project.is_dir():
        raise WorkspaceError("PROJECT_DIRECTORY_REQUIRED")
    output, blobs = _snapshot_destination(project, output)
    files: list[FileEntry] = []
    exclusions: list[Exclusion] = []
    inventory = PathInventory()
    count = 0
    total = 0

    def walk(directory_fd: int, prefix: str) -> None:
        nonlocal count, total
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                count += 1
                if count > limits.max_entries:
                    raise WorkspaceError("ENTRY_LIMIT")
                path = f"{prefix}/{entry.name}" if prefix else entry.name
                if excluded(path):
                    exclusions.append(Exclusion(path=path, reason="DEFAULT_EXCLUSION"))
                    continue
                try:
                    path = relative_path(path)
                except ValueError:
                    exclusions.append(Exclusion(path=path, reason="UNSUPPORTED_PATH"))
                    continue
                metadata = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    inventory.register(path, True)
                    with _open_directory(directory_fd, entry.name) as child:
                        try:
                            os.stat(".git", dir_fd=child, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                        else:
                            exclusions.append(Exclusion(path=path, reason="NESTED_REPOSITORY"))
                            continue
                        walk(child, path)
                elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    exclusions.append(Exclusion(path=path, reason="UNSUPPORTED_FILE_TYPE"))
                elif metadata.st_size > limits.max_file_bytes:
                    exclusions.append(Exclusion(path=path, reason="FILE_SIZE_LIMIT"))
                else:
                    inventory.register(path, False)
                    descriptor = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    )
                    with os.fdopen(descriptor, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if (
                            not stat.S_ISREG(opened.st_mode)
                            or opened.st_nlink != 1
                            or (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino)
                        ):
                            raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT")
                        hashed, size = _copy_blob(
                            stream.read,
                            blobs,
                            min(limits.max_file_bytes, limits.max_total_bytes - total),
                        )
                        after = os.fstat(stream.fileno())
                        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                            after.st_size,
                            after.st_mtime_ns,
                            after.st_ctime_ns,
                        ):
                            raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT")
                    total += size
                    files.append(
                        FileEntry(
                            path=path,
                            content_hash=hashed,
                            size=size,
                            executable=bool(metadata.st_mode & stat.S_IXUSR),
                        )
                    )

    descriptor = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        walk(descriptor, "")
    finally:
        os.close(descriptor)
    return _save_snapshot(project, output, files, exclusions)


def _snapshot_destination(project: Path, output: Path) -> tuple[Path, Path]:
    output = output.resolve()
    if output.is_relative_to(project) or project.is_relative_to(output):
        raise WorkspaceError("CONTROL_DIRECTORY_OVERLAPS_PROJECT")
    output = _control_io_path(output)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    blobs = output / "blobs"
    blobs.mkdir(mode=0o700)
    return output, blobs


def _save_snapshot(
    project: Path, output: Path, files: list[FileEntry], exclusions: list[Exclusion]
) -> WorkspaceSnapshot:
    files.sort(key=lambda item: item.path)
    snapshot = WorkspaceSnapshot(
        snapshot_id=new_id("snapshot"),
        source_root_ref=str(project),
        files=files,
        exclusions=sorted(exclusions, key=lambda item: item.path),
        manifest_hash=_canonical_hash([item.model_dump() for item in files]),
    )
    _write_json(output / "manifest.json", snapshot.model_dump(mode="json"))
    return snapshot


def load_snapshot(directory: Path) -> WorkspaceSnapshot:
    manifest = _control_io_path(directory) / "manifest.json"
    if manifest.stat().st_size > 8 * 1024 * 1024:
        raise WorkspaceError("MANIFEST_SIZE_LIMIT")
    snapshot = WorkspaceSnapshot.model_validate_json(manifest.read_bytes())
    if _canonical_hash([item.model_dump() for item in snapshot.files]) != snapshot.manifest_hash:
        raise WorkspaceError("MANIFEST_HASH_MISMATCH")
    return snapshot


def _read_blob(directory: Path, item: FileEntry, limits: WorkspaceLimits) -> bytes:
    if item.size > limits.max_file_bytes:
        raise WorkspaceError("BASELINE_FILE_SIZE_LIMIT")
    path = _control_io_path(directory) / "blobs" / item.content_hash
    if path.is_symlink() or path.stat().st_size != item.size:
        raise WorkspaceError("BASELINE_BLOB_INVALID")
    with path.open("rb") as stream:
        data = stream.read(limits.max_file_bytes + 1)
    if len(data) != item.size or hashlib.sha256(data).hexdigest() != item.content_hash:
        raise WorkspaceError("BASELINE_BLOB_HASH_MISMATCH")
    return data


def write_snapshot_archive(
    snapshot_dir: Path,
    destination: BinaryIO,
    limits: WorkspaceLimits = _DEFAULT_LIMITS,
    *,
    for_task_volume: bool = False,
) -> None:
    """Build a deterministic import stream from validated byte blobs."""
    snapshot = load_snapshot(snapshot_dir)
    _write_import(
        snapshot.files,
        destination,
        limits,
        for_task_volume,
        lambda item: _read_blob(snapshot_dir, item, limits),
    )


def _write_import(
    files: list[FileEntry],
    destination: BinaryIO,
    limits: WorkspaceLimits,
    for_task_volume: bool,
    read_blob: Callable[[FileEntry], bytes],
) -> None:
    with tarfile.open(fileobj=destination, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        add_import_tree(archive, "project" if for_task_volume else ".", files, limits, read_blob)


def add_import_tree(
    archive: tarfile.TarFile,
    root: str,
    files: list[FileEntry],
    limits: WorkspaceLimits,
    read_blob: Callable[[FileEntry], bytes],
) -> None:
    """Emit a trusted volume subtree with the same inventory and owner checks as the project."""
    if root not in {".", "project", "library"}:
        raise WorkspaceError("INVALID_IMPORT_LAYOUT")
    if len(files) > limits.max_entries or sum(item.size for item in files) > limits.max_total_bytes:
        raise WorkspaceError("BASELINE_SIZE_LIMIT")
    inventory = PathInventory()
    directories = {"."}
    for item in files:
        path = relative_path(item.path)
        if excluded(path):
            raise WorkspaceError("BASELINE_EXCLUDED_PATH")
        inventory.register(path, False)
        directories.update(str(parent) for parent in PurePosixPath(path).parents)
    for path in sorted(directories):
        member = tarfile.TarInfo(str(PurePosixPath(root, path)))
        member.type, member.mode, member.uid, member.gid = tarfile.DIRTYPE, 0o755, 10001, 10001
        archive.addfile(member)
    for item in files:
        data = read_blob(item)
        member = tarfile.TarInfo(str(PurePosixPath(root, item.path)))
        member.mode, member.uid, member.gid = 0o755 if item.executable else 0o644, 10001, 10001
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))


class BoundedReader(io.RawIOBase):
    def __init__(self, source: BinaryIO, limit: int) -> None:
        super().__init__()
        self.source, self.remaining = source, limit

    def read(self, size: int = -1) -> bytes:
        requested = self.remaining + 1 if size < 0 else min(size, self.remaining + 1)
        chunk = self.source.read(requested)
        self.remaining -= len(chunk)
        if self.remaining < 0:
            raise WorkspaceError("ARCHIVE_SIZE_LIMIT")
        return chunk


def blocked_changeset(snapshot_dir: Path, output: Path, reason: str) -> ChangeSet:
    """Retain an incomplete result without enumerating an unsafe volume."""
    snapshot = load_snapshot(snapshot_dir)
    output = _control_io_path(output)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    result = ChangeSet(
        snapshot_id=snapshot.snapshot_id,
        complete=False,
        reasons=[reason[:128]],
        changes=[],
        changeset_hash=_canonical_hash([]),
        diff_truncated=False,
    )
    _write_json(output / "changes.json", result.model_dump(mode="json"))
    (output / "changes.patch").write_bytes(b"")
    (output / "changes.patch").chmod(0o600)
    return result


def _newline(data: bytes) -> str:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "BINARY"
    if b"\x00" in data:
        return "BINARY"
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf and lf:
        return "MIXED"
    return "CRLF" if crlf else "LF" if lf else "NONE"


def patch_lines(path: str, old: bytes | None, new: bytes | None) -> Iterator[str]:
    before, after = old or b"", new or b""
    if _newline(before) == "BINARY" or _newline(after) == "BINARY":
        yield f"Binary files differ: {path}\n"
        return
    for line in difflib.unified_diff(
        before.decode("utf-8").splitlines(keepends=True),
        after.decode("utf-8").splitlines(keepends=True),
        fromfile=f"a/{path}" if old is not None else "/dev/null",
        tofile=f"b/{path}" if new is not None else "/dev/null",
    ):
        yield line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"


def _archive_contents(
    source: BinaryIO, output: Path, limits: WorkspaceLimits
) -> tuple[dict[str, FileEntry], list[str]]:
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    blobs = output / "blobs"
    blobs.mkdir(mode=0o700)
    inventory = PathInventory()
    seen: set[str] = set()
    candidates: dict[str, FileEntry] = {}
    reasons: list[str] = []
    count = total = 0
    try:
        bounded = BoundedReader(source, limits.max_total_bytes + limits.max_entries * 4096 + 10240)
        with tarfile.open(fileobj=bounded, mode="r|") as archive:
            for member in archive:
                count += 1
                if count > limits.max_entries:
                    raise WorkspaceError("ENTRY_LIMIT")
                if member.isdir() and member.name in {".", "./"}:
                    continue
                path = relative_path(member.name, directory=member.isdir())
                generated = any(
                    part.casefold() in _GENERATED_DIRS for part in PurePosixPath(path).parts
                )
                if path in seen or (excluded(path) and not generated):
                    raise WorkspaceError("DUPLICATE_OR_EXCLUDED_PATH")
                seen.add(path)
                inventory.register(path, member.isdir())
                if member.isdir():
                    continue
                if not member.isfile() or member.linkname or member.sparse is not None:
                    raise WorkspaceError("UNSUPPORTED_FILE_TYPE")
                if member.size < 0:
                    raise WorkspaceError("FILE_SIZE_LIMIT")
                if total + member.size > limits.max_total_bytes:
                    raise WorkspaceError("TOTAL_SIZE_LIMIT")
                if generated:
                    total += member.size
                    continue
                if member.size > limits.max_file_bytes:
                    raise WorkspaceError("FILE_SIZE_LIMIT")
                stream = archive.extractfile(member)
                if stream is None:
                    raise WorkspaceError("ARCHIVE_READ_FAILED")
                with stream:
                    hashed, size = _copy_blob(stream.read, blobs, member.size)
                if size != member.size:
                    raise WorkspaceError("ARCHIVE_TRUNCATED")
                candidates[path] = FileEntry(
                    path=path,
                    content_hash=hashed,
                    size=size,
                    executable=bool(member.mode & stat.S_IXUSR),
                )
                total += size
    except (OSError, ValueError, tarfile.TarError) as exc:
        reasons.append(str(exc) if isinstance(exc, WorkspaceError) else "EXPORT_REJECTED")

    return candidates, reasons


def snapshot_archive(
    source: BinaryIO,
    baseline: WorkspaceSnapshot,
    output: Path,
    snapshot_id: str,
    limits: WorkspaceLimits = _DEFAULT_LIMITS,
) -> WorkspaceSnapshot:
    if source.seek(0, os.SEEK_END) < 1024:
        raise WorkspaceError("ARCHIVE_TRUNCATED")
    source.seek(-1024, os.SEEK_END)
    if source.read(1024) != b"\0" * 1024:
        raise WorkspaceError("ARCHIVE_TRUNCATED")
    source.seek(0)
    output = _control_io_path(output)
    candidates, reasons = _archive_contents(source, output, limits)
    if reasons:
        raise WorkspaceError(reasons[0])
    files = [candidates[path] for path in sorted(candidates)]
    snapshot = WorkspaceSnapshot(
        snapshot_id=snapshot_id,
        source_root_ref=baseline.source_root_ref,
        manifest_hash=_canonical_hash([entry.model_dump() for entry in files]),
        files=files,
        exclusions=[],
    )
    _write_json(output / "manifest.json", snapshot.model_dump(mode="json"))
    return snapshot


def export_archive(
    source: BinaryIO, snapshot_dir: Path, output: Path, limits: WorkspaceLimits = _DEFAULT_LIMITS
) -> ChangeSet:
    """Consume a project-root tar stream into generated hash names. Never call extract()."""
    snapshot = load_snapshot(snapshot_dir)
    output = _control_io_path(output)
    candidates, reasons = _archive_contents(source, output, limits)
    original = {item.path: item for item in snapshot.files}
    # Deletions can only be inferred from a fully consumed, valid enumeration.
    paths = set(candidates) | (set(original) if not reasons else set())
    changes: list[FileChange] = []
    patch_parts: list[str] = []
    patch_size = 0
    diff_truncated = False
    for path in sorted(paths):
        old, new = original.get(path), candidates.get(path)
        if old and new and (old.content_hash, old.executable) == (new.content_hash, new.executable):
            continue
        old_data = _read_blob(snapshot_dir, old, limits) if old else b""
        new_data = _read_blob(output, new, limits) if new else b""
        changes.append(
            FileChange.model_validate(
                {
                    "path": path,
                    "operation": "create" if old is None else "delete" if new is None else "update",
                    "old_hash": old.content_hash if old else None,
                    "new_hash": new.content_hash if new else None,
                    "size": new.size if new else 0,
                    "executable": new.executable if new else False,
                    "newline": _newline(new_data),
                }
            )
        )
        if diff_truncated:
            continue
        for line in patch_lines(path, old_data if old else None, new_data if new else None):
            patch_size += len(line.encode("utf-8"))
            if patch_size > limits.max_diff_bytes:
                diff_truncated = True
                reasons.append("DIFF_SIZE_LIMIT")
                break
            patch_parts.append(line)
    changeset = ChangeSet(
        snapshot_id=snapshot.snapshot_id,
        complete=not reasons,
        reasons=reasons,
        changes=changes,
        changeset_hash=_canonical_hash([change.model_dump() for change in changes]),
        diff_truncated=diff_truncated,
    )
    _write_json(output / "changes.json", changeset.model_dump(mode="json"))
    (output / "changes.patch").write_text("".join(patch_parts), encoding="utf-8", newline="\n")
    (output / "changes.patch").chmod(0o600)
    return changeset
