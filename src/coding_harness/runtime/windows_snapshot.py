"""Bounded Windows project snapshots written in the shared manifest and blob format."""

from pathlib import Path

from coding_harness.contracts.workspace import (
    Exclusion,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.runtime.windows_files import (
    WindowsFiles,
    WindowsReadUnsupported,
    WindowsReparsePoint,
    WindowsVersion,
    validate_component,
)
from coding_harness.runtime.workspaces import (
    PathInventory,
    WorkspaceError,
    _copy_blob,
    _save_snapshot,
    _snapshot_destination,
    excluded,
)
from coding_harness.tools.schema import relative_path


def create_windows_snapshot(
    project: Path, output: Path, limits: WorkspaceLimits
) -> WorkspaceSnapshot:
    files: list[FileEntry] = []
    exclusions: list[Exclusion] = []
    inventory = PathInventory()
    count = total = 0
    try:
        reader = WindowsFiles()
        with reader.project(project) as (root, handle):
            output, blobs = _snapshot_destination(root, output)

            def walk(directory: int, prefix: str, before: WindowsVersion) -> None:
                nonlocal count, total
                for entry in reader.entries(directory):
                    count += 1
                    if count > limits.max_entries:
                        raise WorkspaceError("ENTRY_LIMIT")
                    path = f"{prefix}/{entry.name}" if prefix else entry.name
                    if excluded(path):
                        exclusions.append(Exclusion(path=path, reason="DEFAULT_EXCLUSION"))
                        continue
                    try:
                        validate_component(entry.name)
                        if relative_path(path) != path:
                            raise ValueError("Noncanonical project path")
                    except ValueError:
                        exclusions.append(Exclusion(path=path, reason="UNSUPPORTED_PATH"))
                        continue
                    if entry.unsafe:
                        exclusions.append(Exclusion(path=path, reason="UNSUPPORTED_FILE_TYPE"))
                        continue
                    inventory.register(path, entry.directory)
                    try:
                        with reader.child(
                            directory, entry.name, directory=entry.directory
                        ) as child:
                            opened = reader.version(child)
                            if not opened.matches(entry, before.volume):
                                raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT")
                            if opened.directory:
                                if _nested_repository(reader, child):
                                    exclusions.append(
                                        Exclusion(path=path, reason="NESTED_REPOSITORY")
                                    )
                                else:
                                    walk(child, path, opened)
                            elif opened.links != 1:
                                exclusions.append(
                                    Exclusion(path=path, reason="UNSUPPORTED_FILE_TYPE")
                                )
                            elif opened.size > limits.max_file_bytes:
                                exclusions.append(Exclusion(path=path, reason="FILE_SIZE_LIMIT"))
                            else:
                                hashed, size = _copy_blob(
                                    lambda length: reader.read(child, length),
                                    blobs,
                                    min(limits.max_file_bytes, limits.max_total_bytes - total),
                                )
                                if size != opened.size or reader.version(child) != opened:
                                    raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT")
                                total += size
                                files.append(
                                    FileEntry(
                                        path=path, content_hash=hashed, size=size, executable=False
                                    )
                                )
                    except (FileNotFoundError, WindowsReparsePoint):
                        raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT") from None
                if reader.version(directory) != before:
                    raise WorkspaceError("SOURCE_CHANGED_DURING_IMPORT")

            walk(handle, "", reader.version(handle))
            return _save_snapshot(root, output, files, exclusions)
    except WindowsReparsePoint:
        raise WorkspaceError("PROJECT_ROOT_REPARSE") from None
    except WindowsReadUnsupported as exc:
        raise WorkspaceError(str(exc)) from None


def _nested_repository(reader: WindowsFiles, directory: int) -> bool:
    try:
        with reader.child(directory, ".git", directory=None):
            return True
    except FileNotFoundError:
        return False
    except WindowsReparsePoint:
        return True
