"""Validate host paths before allocating state for production Docker work."""

import os
from pathlib import Path

from coding_harness.runtime.docker_plan import SandboxUnavailable
from coding_harness.runtime.windows_files import (
    WindowsFiles,
    WindowsReadUnsupported,
    WindowsReparsePoint,
)
from coding_harness.runtime.workspaces import WorkspaceError


def validate_host_paths(state: Path, *, project: Path | None = None) -> None:
    """Require a supported host filesystem and keep control data outside the project."""
    if os.name == "nt":
        try:
            native = WindowsFiles()
            try:
                control = native.control_path(state)
            except WindowsReparsePoint:
                raise WorkspaceError("CONTROL_ROOT_REPARSE") from None
            source = None
            if project is not None:
                try:
                    with native.project(project) as (opened, _):
                        source = opened
                except WindowsReparsePoint:
                    raise WorkspaceError("PROJECT_ROOT_REPARSE") from None
        except WindowsReadUnsupported as exc:
            raise SandboxUnavailable(str(exc)) from None
    else:
        if (
            os.open not in os.supports_dir_fd
            or os.scandir not in os.supports_fd
            or not hasattr(os, "O_NOFOLLOW")
        ):
            raise SandboxUnavailable("SECURE_SNAPSHOT_PLATFORM_UNSUPPORTED")
        control = state.resolve()
        source = project.resolve(strict=True) if project is not None else None
    if source is not None and (control.is_relative_to(source) or source.is_relative_to(control)):
        raise WorkspaceError("CONTROL_DIRECTORY_OVERLAPS_PROJECT")
