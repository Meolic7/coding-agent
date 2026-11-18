"""Pinned no-follow reads of existing private retained files, including bounded source bytes."""

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from coding_harness.applying.filesystem import Observation, Parent, read_observed
from coding_harness.applying.project import identity
from coding_harness.state.rollback import RollbackRejected


@dataclass
class Retained:
    parent: Parent
    directory: int | None
    leaf: str
    links: list[tuple[int, str, int]]

    def verify(self) -> None:
        if sys.platform == "win32":
            raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")
        self.parent.verify()
        for ancestor, name, child in self.links:
            info = os.fstat(child)
            if (
                identity(os.stat(name, dir_fd=ancestor, follow_symlinks=False)) != identity(info)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_dev != os.fstat(self.parent.descriptor).st_dev
            ):
                raise RollbackRejected("ROLLBACK_PRIVATE_DIRECTORY_CHANGED")

    def read(self) -> tuple[Observation, bytes]:
        result = (
            (Observation(None, None, None), b"")
            if self.directory is None
            else read_observed(self.directory, self.leaf)
        )
        self.verify()
        return result


@contextmanager
def open_retained(parent: Parent, operation_id: str, index: int) -> Iterator[Retained]:
    if sys.platform == "win32":
        raise RollbackRejected("ROLLBACK_WRITER_PLATFORM_UNSUPPORTED")
    descriptors = []
    links = []
    descriptor = parent.descriptor
    available = True
    try:
        for name in (".harness", operation_id):
            try:
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
            except FileNotFoundError:
                available = False
                break
            descriptors.append(child)
            links.append((descriptor, name, child))
            descriptor = child
        retained = Retained(
            parent, descriptor if available else None, f"{index:04d}.original", links
        )
        retained.verify()
        yield retained
        retained.verify()
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
