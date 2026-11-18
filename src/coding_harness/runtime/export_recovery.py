"""Isolate export writers by attempt and publish output only after the job ends."""

import os
import re
import stat
from pathlib import Path

from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.workspaces import WorkspaceError

_EXPORT_ENTRIES = ("candidate.tar", "changes")


def _attempt_path(root: Path, attempt_id: str) -> Path:
    if re.fullmatch(r"attempt_[a-f0-9]{32}", attempt_id) is None:
        raise WorkspaceError("EXPORT_RECOVERY_ATTEMPT_INVALID")
    return root / "recovery-exports" / attempt_id


def _export_entry(parent: int, name: str) -> bool:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if name == "changes":
        valid = stat.S_ISDIR(info.st_mode)
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid:
        raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_TYPE_MISMATCH")
    return True


def _write_descriptor(directory: EvaluationDirectory) -> int:
    if directory.descriptor is None:
        raise WorkspaceError("EXPORT_RECOVERY_SECURE_WRITE_UNSUPPORTED")
    return directory.descriptor


def prepare_export(root: Path, attempt_id: str) -> Path:
    path = _attempt_path(root, attempt_id)
    with EvaluationDirectory(root) as run:
        run_fd = _write_descriptor(run)
        try:
            os.mkdir(path.parent.name, 0o700, dir_fd=run_fd)
        except FileExistsError:
            pass
        with EvaluationDirectory(path.parent) as archive:
            archive_fd = _write_descriptor(archive)
            os.mkdir(path.name, 0o700, dir_fd=archive_fd)
            os.fsync(archive_fd)
        os.fsync(run_fd)
    return path


def publish_export(root: Path, attempt: Path) -> None:
    with EvaluationDirectory(root) as run, EvaluationDirectory(attempt) as stage:
        run_fd, stage_fd = _write_descriptor(run), _write_descriptor(stage)
        if _export_entry(run_fd, "changes") or not _export_entry(stage_fd, "changes"):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        os.rename("changes", "changes", src_dir_fd=stage_fd, dst_dir_fd=run_fd)
        os.fsync(stage_fd)
        os.fsync(run_fd)


def preserve_export(root: Path, attempt_id: str) -> tuple[str, ...]:
    """Leave old staging intact, returning unpublished output to its attempt if needed."""
    path = _attempt_path(root, attempt_id)
    with EvaluationDirectory(root) as run:
        run_fd = _write_descriptor(run)
        published = _export_entry(run_fd, "changes")
        if _export_entry(run_fd, "candidate.tar"):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        try:
            with EvaluationDirectory(path) as previous:
                previous_fd = _write_descriptor(previous)
                kept = [name for name in _EXPORT_ENTRIES if _export_entry(previous_fd, name)]
                if published:
                    if "changes" in kept or "candidate.tar" not in kept:
                        raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
                    os.rename(
                        "changes",
                        "changes",
                        src_dir_fd=run_fd,
                        dst_dir_fd=previous_fd,
                    )
                    kept.append("changes")
                os.fsync(previous_fd)
                os.fsync(run_fd)
                return tuple(kept)
        except FileNotFoundError:
            if published:
                raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT") from None
            return ()
