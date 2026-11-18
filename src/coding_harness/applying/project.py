"""Descriptor-relative, bounded, read-only observations of affected project paths."""

import hashlib
import os
import stat
import sys

from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.evaluation.files import EvaluationDirectory


class ApplyReviewRejected(ValueError):
    """Fixed reason codes only; never return target contents or exception bodies."""


def identity(value: os.stat_result) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def version(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (*identity(value), value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class ProjectReader:
    def __init__(self, directory: EvaluationDirectory) -> None:
        if directory.descriptor is None or os.scandir not in os.supports_fd:
            raise ApplyReviewRejected("APPLY_REVIEW_SECURE_READ_UNSUPPORTED")
        self.root = directory.descriptor
        self.indexes: dict[
            tuple[int, int], tuple[tuple[int, int, int, int, int], dict[str, set[str]]]
        ] = {}
        self.entries = 0
        self.bytes = 0
        self.modes: dict[str, int] = {}
        self.limits = WorkspaceLimits()

    def _exists(self, descriptor: int, name: str) -> bool:
        before = os.fstat(descriptor)
        key = identity(before)
        previous = self.indexes.get(key)
        if previous is not None:
            if previous[0] != version(before):
                raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            names = previous[1]
        else:
            names = {}
            with os.scandir(descriptor) as listing:
                for item in listing:
                    self.entries += 1
                    if self.entries > self.limits.max_entries:
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_ENTRY_LIMIT")
                    names.setdefault(item.name.casefold(), set()).add(item.name)
            if version(before) != version(os.fstat(descriptor)):
                raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            self.indexes[key] = (version(before), names)
        matches = names.get(name.casefold(), set())
        if matches - {name}:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CASE_COLLISION")
        return name in matches

    def read(self, path: str) -> tuple[str | None, int, bool | None]:
        if sys.platform == "win32":
            raise ApplyReviewRejected("APPLY_REVIEW_SECURE_READ_UNSUPPORTED")
        parents = [os.dup(self.root)]
        links: list[tuple[int, str, int]] = []
        try:
            parts = path.split("/")
            for part in parts[:-1]:
                if not self._exists(parents[-1], part):
                    return None, 0, None
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parents[-1]
                )
                links.append((parents[-1], part, child))
                parents.append(child)
            parent, name = parents[-1], parts[-1]
            if not self._exists(parent, name):
                return None, 0, None
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID")
                if before.st_size > self.limits.max_file_bytes:
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_FILE_LIMIT")
                self.bytes += before.st_size
                if self.bytes > self.limits.max_total_bytes:
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TOTAL_LIMIT")
                raw = stream.read(self.limits.max_file_bytes + 1)
                if len(raw) != before.st_size or version(os.fstat(stream.fileno())) != version(
                    before
                ):
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if version(current) != version(before) or current.st_mode != before.st_mode:
                raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            for ancestor, component, child in links:
                if identity(os.stat(component, dir_fd=ancestor, follow_symlinks=False)) != identity(
                    os.fstat(child)
                ):
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            self.modes[path] = stat.S_IMODE(before.st_mode)
            return hashlib.sha256(raw).hexdigest(), len(raw), bool(before.st_mode & stat.S_IXUSR)
        finally:
            for descriptor in reversed(parents):
                os.close(descriptor)
