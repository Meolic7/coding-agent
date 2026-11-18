"""Pinned parent descriptors, private retained exchange slots and bounded byte observations."""

import errno
import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from coding_harness.applying.project import identity, version
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.state.apply import ApplyOperationRejected
from coding_harness.tools.schema import relative_path


@dataclass(frozen=True)
class Observation:
    digest: str | None
    mode: int | None
    version: tuple[int, int, int, int, int] | None


def observe(parent: int, name: str) -> Observation:
    return read_observed(parent, name)[0]


def read_observed(parent: int, name: str) -> tuple[Observation, bytes]:
    if sys.platform == "win32":
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return Observation(None, None, None), b""
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        try:
            attributes = os.listxattr(stream.fileno())
        except OSError as exc:
            if exc.errno != errno.ENOTSUP:
                raise
            attributes = []
        if attributes or before.st_gid != os.getegid():
            raise ApplyOperationRejected("APPLY_FILE_METADATA_UNSUPPORTED")
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) & 0o7000
        ):
            raise ApplyOperationRejected("APPLY_FILE_TYPE_OR_OWNER_UNSUPPORTED")
        if before.st_size > 2 * 1024 * 1024:
            raise ApplyOperationRejected("APPLY_FILE_SIZE_LIMIT")
        data = stream.read(2 * 1024 * 1024 + 1)
        if (
            len(data) != before.st_size
            or version(before) != version(os.fstat(stream.fileno()))
            or version(before) != version(os.stat(name, dir_fd=parent, follow_symlinks=False))
        ):
            raise ApplyOperationRejected("APPLY_FILE_CHANGED_DURING_READ")
        return Observation(
            hashlib.sha256(data).hexdigest(), stat.S_IMODE(before.st_mode), version(before)
        ), data


@dataclass
class Parent:
    descriptor: int
    leaf: str
    root: int
    project: Path
    project_identity: str
    links: list[tuple[int, str, int]]

    def verify(self) -> None:
        with EvaluationDirectory(self.project) as directory:
            assert directory.descriptor is not None
            if (
                identity(os.fstat(self.root)) != identity(os.fstat(directory.descriptor))
                or content_hash(json.dumps(identity(os.fstat(self.root)))) != self.project_identity
            ):
                raise ApplyOperationRejected("APPLY_PROJECT_IDENTITY_CHANGED")
        for ancestor, name, child in self.links:
            if identity(os.stat(name, dir_fd=ancestor, follow_symlinks=False)) != identity(
                os.fstat(child)
            ):
                raise ApplyOperationRejected("APPLY_PARENT_IDENTITY_CHANGED")


@contextmanager
def open_parent(root: int, project: Path, project_identity: str, path: str) -> Iterator[Parent]:
    if sys.platform == "win32":
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
    if relative_path(path) != path:
        raise ApplyOperationRejected("APPLY_PATH_INVALID")
    descriptors = [os.dup(root)]
    links = []
    try:
        parts = path.split("/")
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1]
            )
            links.append((descriptors[-1], part, child))
            descriptors.append(child)
        parent = Parent(descriptors[-1], parts[-1], root, project, project_identity, links)
        parent.verify()
        yield parent
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


class PrivateSlots:
    def __init__(self, operation_id: str) -> None:
        self.operation_id = operation_id
        self.directories: dict[tuple[int, int], int] = {}

    def directory(self, parent: int) -> int:
        if sys.platform == "win32":
            raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
        key = identity(os.fstat(parent))
        if key in self.directories:
            return self.directories[key]
        try:
            os.mkdir(".harness", mode=0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        namespace = os.open(".harness", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(namespace)
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_dev != key[0]:
                raise ApplyOperationRejected("APPLY_PRIVATE_DIRECTORY_UNSAFE")
            os.mkdir(self.operation_id, mode=0o700, dir_fd=namespace)
            os.fsync(namespace)
            descriptor = os.open(
                self.operation_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=namespace
            )
            self.directories[key] = descriptor
            return descriptor
        finally:
            os.close(namespace)

    def close(self) -> None:
        for descriptor in self.directories.values():
            os.close(descriptor)


def stage(directory: int, name: str, data: bytes, mode: int) -> None:
    if sys.platform == "win32":
        raise ApplyOperationRejected("APPLY_ATOMIC_PLATFORM_UNSUPPORTED")
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    with os.fdopen(fd, "wb") as output:
        output.write(data)
        output.flush()
        os.fchmod(output.fileno(), mode)
        os.fsync(output.fileno())
    os.fsync(directory)
