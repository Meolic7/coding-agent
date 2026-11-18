"""Isolate export writers by attempt and publish output only after the job ends."""

import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.windows_files import WindowsFiles, WindowsReadUnsupported
from coding_harness.runtime.workspaces import WorkspaceError

_EXPORT_ENTRIES = ("candidate.tar", "changes")


def _attempt_path(root: Path, attempt_id: str) -> Path:
    if re.fullmatch(r"attempt_[a-f0-9]{32}", attempt_id) is None:
        raise WorkspaceError("EXPORT_RECOVERY_ATTEMPT_INVALID")
    return root / "recovery-exports" / attempt_id


@dataclass(frozen=True)
class _ExportDirectory:
    handle: int
    windows: WindowsFiles | None = None

    @contextmanager
    def directory(
        self, name: str, *, create: bool = False, exist_ok: bool = False
    ) -> Iterator[Self]:
        if self.windows is not None:
            with self.windows.directory(
                self.handle, name, create=create, exist_ok=exist_ok
            ) as child:
                yield type(self)(child, self.windows)
            return
        if sys.platform == "win32":
            raise WorkspaceError("EXPORT_RECOVERY_SECURE_WRITE_UNSUPPORTED")
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=self.handle)
            except FileExistsError:
                if not exist_ok:
                    raise
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.handle)
        try:
            yield type(self)(child)
        finally:
            os.close(child)

    def has_entry(self, name: str) -> bool:
        if self.windows is not None:
            return self.windows.entry_exists(self.handle, name, directory=name == "changes")
        try:
            info = os.stat(name, dir_fd=self.handle, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if name == "changes":
            valid = stat.S_ISDIR(info.st_mode)
        else:
            valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if not valid:
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_TYPE_MISMATCH")
        return True

    def move_changes_to(self, destination: Self) -> None:
        try:
            if self.windows is not None:
                self.windows.move_directory(self.handle, destination.handle, "changes")
            else:
                os.rename(
                    "changes", "changes", src_dir_fd=self.handle, dst_dir_fd=destination.handle
                )
        except FileExistsError:
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT") from None

    def sync(self) -> None:
        if self.windows is None:
            os.fsync(self.handle)


@contextmanager
def _open_export_directory(root: Path) -> Iterator[_ExportDirectory]:
    if os.name == "nt":
        try:
            windows = WindowsFiles()
            with windows.project(root) as (_, handle):
                yield _ExportDirectory(handle, windows)
        except WindowsReadUnsupported:
            raise WorkspaceError("EXPORT_RECOVERY_SECURE_WRITE_UNSUPPORTED") from None
        return
    with EvaluationDirectory(root) as directory:
        if directory.descriptor is None:
            raise WorkspaceError("EXPORT_RECOVERY_SECURE_WRITE_UNSUPPORTED")
        yield _ExportDirectory(directory.descriptor)


def prepare_export(root: Path, attempt_id: str) -> Path:
    path = _attempt_path(root, attempt_id)
    with (
        _open_export_directory(root) as run,
        run.directory(path.parent.name, create=True, exist_ok=True) as archive,
    ):
        with archive.directory(path.name, create=True):
            archive.sync()
        run.sync()
    return path


def publish_export(root: Path, attempt: Path) -> None:
    path = _attempt_path(root, attempt.name)
    if attempt != path:
        raise WorkspaceError("EXPORT_RECOVERY_ATTEMPT_INVALID")
    with (
        _open_export_directory(root) as run,
        run.directory(path.parent.name) as archive,
        archive.directory(path.name) as stage,
    ):
        if run.has_entry("changes") or not stage.has_entry("changes"):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        stage.move_changes_to(run)
        stage.sync()
        run.sync()


def preserve_export(root: Path, attempt_id: str) -> tuple[str, ...]:
    """Leave old staging intact, returning unpublished output to its attempt if needed."""
    path = _attempt_path(root, attempt_id)
    with _open_export_directory(root) as run:
        published = run.has_entry("changes")
        if run.has_entry("candidate.tar"):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        try:
            with (
                run.directory(path.parent.name) as archive,
                archive.directory(path.name) as previous,
            ):
                kept = [name for name in _EXPORT_ENTRIES if previous.has_entry(name)]
                if published:
                    if "changes" in kept or "candidate.tar" not in kept:
                        raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
                    run.move_changes_to(previous)
                    kept.append("changes")
                previous.sync()
                run.sync()
                return tuple(kept)
        except FileNotFoundError:
            if published:
                raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT") from None
            return ()
