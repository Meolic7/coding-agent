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


def prepare_export(root: Path, attempt_id: str) -> Path:
    path = _attempt_path(root, attempt_id)
    with EvaluationDirectory(root) as run:
        assert run.descriptor is not None
        try:
            os.mkdir(path.parent.name, 0o700, dir_fd=run.descriptor)
        except FileExistsError:
            pass
        with EvaluationDirectory(path.parent) as archive:
            assert archive.descriptor is not None
            os.mkdir(path.name, 0o700, dir_fd=archive.descriptor)
            os.fsync(archive.descriptor)
        os.fsync(run.descriptor)
    return path


def publish_export(root: Path, attempt: Path) -> None:
    with EvaluationDirectory(root) as run, EvaluationDirectory(attempt) as stage:
        assert run.descriptor is not None and stage.descriptor is not None
        if _export_entry(run.descriptor, "changes") or not _export_entry(
            stage.descriptor, "changes"
        ):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        os.rename("changes", "changes", src_dir_fd=stage.descriptor, dst_dir_fd=run.descriptor)
        os.fsync(stage.descriptor)
        os.fsync(run.descriptor)


def preserve_export(root: Path, attempt_id: str) -> tuple[str, ...]:
    """Leave old staging intact, returning unpublished output to its attempt if needed."""
    path = _attempt_path(root, attempt_id)
    with EvaluationDirectory(root) as run:
        assert run.descriptor is not None
        published = _export_entry(run.descriptor, "changes")
        if _export_entry(run.descriptor, "candidate.tar"):
            raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
        try:
            with EvaluationDirectory(path) as previous:
                assert previous.descriptor is not None
                kept = [
                    name for name in _EXPORT_ENTRIES if _export_entry(previous.descriptor, name)
                ]
                if published:
                    if "changes" in kept or "candidate.tar" not in kept:
                        raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT")
                    os.rename(
                        "changes",
                        "changes",
                        src_dir_fd=run.descriptor,
                        dst_dir_fd=previous.descriptor,
                    )
                    kept.append("changes")
                os.fsync(previous.descriptor)
                os.fsync(run.descriptor)
                return tuple(kept)
        except FileNotFoundError:
            if published:
                raise WorkspaceError("EXPORT_RECOVERY_ARTIFACT_CONFLICT") from None
            return ()
