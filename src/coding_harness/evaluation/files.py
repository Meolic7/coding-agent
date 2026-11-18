"""Anchored access to explicitly selected control artifacts."""

import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import Self

from coding_harness.contracts.evaluation import GradingPolicy
from coding_harness.contracts.workspace import ChangeSet, WorkspaceSnapshot
from coding_harness.evaluation.candidates import (
    CandidateRejected,
    ValidatedCandidate,
    validate_candidate,
)
from coding_harness.runtime.windows_files import (
    WindowsFiles,
    WindowsReadUnsupported,
    WindowsReparsePoint,
    validate_component,
)
from coding_harness.tools.schema import relative_path


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def _nonfinite(_: str) -> object:
    raise ValueError("Nonfinite JSON")


def _json(data: bytes) -> object:
    try:
        return json.loads(data, object_pairs_hook=_object, parse_constant=_nonfinite)
    except (ValueError, RecursionError):
        raise CandidateRejected("EVALUATION_JSON_INVALID") from None


def parse_control_json(data: bytes) -> object:
    """Parse already bounded control bytes; reject duplicate/nonfinite JSON fields."""
    return _json(data)


class _WindowsArtifactDirectory:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.stack = ExitStack()
        self.reader: WindowsFiles | None = None
        self.handle: int | None = None

    def __enter__(self) -> Self:
        try:
            reader = WindowsFiles()
            with ExitStack() as opening:
                _, handle = opening.enter_context(reader.project(self.path))
                self.stack = opening.pop_all()
            self.reader, self.handle = reader, handle
            return self
        except WindowsReadUnsupported:
            raise CandidateRejected("EVALUATION_SECURE_READ_UNSUPPORTED") from None
        except WindowsReparsePoint:
            raise CandidateRejected("EVALUATION_DIRECTORY_INVALID") from None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.reader = None
        self.handle = None
        self.stack.close()

    def _opened(self) -> tuple[WindowsFiles, int]:
        reader, parent = self.reader, self.handle
        if reader is None or parent is None:
            raise ValueError("Evaluation directory is not open")
        return reader, parent

    def write_new(self, name: str, data: bytes) -> None:
        reader, parent = self._opened()
        reader.write_new(parent, name, data)

    def remove_file(self, name: str) -> None:
        reader, parent = self._opened()
        reader.remove_file(parent, name)

    def read(self, parts: list[str], limit: int) -> bytes:
        reader, parent = self._opened()
        try:
            for part in parts:
                validate_component(part)
        except ValueError:
            raise CandidateRejected("EVALUATION_ARTIFACT_NAME_INVALID") from None
        try:
            root = reader.version(parent)
            if root.unsafe or not root.directory:
                raise CandidateRejected("EVALUATION_DIRECTORY_INVALID")
            with ExitStack() as parents:
                for part in parts[:-1]:
                    parent = parents.enter_context(reader.child(parent, part, directory=True))
                    version = reader.version(parent)
                    if version.unsafe or not version.directory or version.volume != root.volume:
                        raise CandidateRejected("EVALUATION_ARTIFACT_TYPE_INVALID")
                with reader.child(parent, parts[-1], directory=False) as leaf:
                    before = reader.version(leaf)
                    if (
                        before.unsafe
                        or before.directory
                        or before.links != 1
                        or before.volume != root.volume
                    ):
                        raise CandidateRejected("EVALUATION_ARTIFACT_TYPE_INVALID")
                    if not 0 <= before.size <= limit:
                        raise CandidateRejected("EVALUATION_ARTIFACT_SIZE_LIMIT")
                    data = bytearray()
                    while raw := reader.read(leaf, min(65536, limit - len(data) + 1)):
                        data.extend(raw)
                        if len(data) > limit:
                            raise CandidateRejected("EVALUATION_ARTIFACT_SIZE_LIMIT")
                    if len(data) != before.size or reader.version(leaf) != before:
                        raise CandidateRejected("EVALUATION_ARTIFACT_CHANGED")
                    return bytes(data)
        except WindowsReparsePoint:
            raise CandidateRejected("EVALUATION_ARTIFACT_TYPE_INVALID") from None


class EvaluationDirectory:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.descriptor: int | None = None
        self._windows: _WindowsArtifactDirectory | None = None

    def __enter__(self) -> Self:
        if sys.platform == "win32":
            self._windows = _WindowsArtifactDirectory(self.path).__enter__()
            return self
        if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
            raise CandidateRejected("EVALUATION_SECURE_READ_UNSUPPORTED")
        path = self.path.absolute()
        if ".." in path.parts:
            raise CandidateRejected("EVALUATION_DIRECTORY_INVALID")
        descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in path.parts[1:]:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
                os.close(descriptor)
                descriptor = next_fd
            self.descriptor = descriptor
            return self
        except BaseException:
            os.close(descriptor)
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._windows is not None:
            self._windows.__exit__(exc_type, exc, traceback)
            self._windows = None
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None

    def read_file(self, name: str, limit: int) -> bytes:
        if self.descriptor is None and self._windows is None:
            raise ValueError("Evaluation directory is not open")
        # Only fixed JSON names or content-addressed blobs, never a target file path.
        if not re.fullmatch(
            r"(?:manifest\.json|changes\.json|policy\.json|suite\.json|plan\.json|run-setup\.json|run-script\.json|[a-f0-9]{64})",
            name,
        ):
            raise CandidateRejected("EVALUATION_ARTIFACT_NAME_INVALID")
        return self.read_relative(name, limit)

    def read_relative(self, name: str, limit: int) -> bytes:
        if self.descriptor is None and self._windows is None:
            raise ValueError("Evaluation directory is not open")
        if relative_path(name) != name:
            raise CandidateRejected("EVALUATION_ARTIFACT_NAME_INVALID")
        parts = name.split("/")
        if self._windows is not None:
            return self._windows.read(parts, limit)
        if sys.platform == "win32":
            raise CandidateRejected("EVALUATION_SECURE_READ_UNSUPPORTED")
        assert self.descriptor is not None
        parent = os.dup(self.descriptor)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = next_fd
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise CandidateRejected("EVALUATION_ARTIFACT_TYPE_INVALID")
            if metadata.st_size > limit:
                raise CandidateRejected("EVALUATION_ARTIFACT_SIZE_LIMIT")
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise CandidateRejected("EVALUATION_ARTIFACT_SIZE_LIMIT")
        return raw

    def read(self, digest: str, size: int) -> bytes:
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or size < 0:
            raise CandidateRejected("EVALUATION_BLOB_REFERENCE_INVALID")
        return self.read_file(digest, size)

    def read_json(self, name: str, limit: int) -> object:
        """Read bounded control JSON with duplicate and nonfinite fields rejected."""
        return _json(self.read_file(name, limit))

    def write_new(self, name: str, data: bytes, *, durable: bool = True) -> None:
        if relative_path(name) != name or "/" in name:
            raise ValueError("Invalid control file name")
        if self._windows is not None:
            self._windows.write_new(name, data)
            return
        descriptor = self.descriptor
        if sys.platform == "win32" or descriptor is None:
            raise OSError("CONTROL_FILE_SECURE_WRITE_UNSUPPORTED")
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=descriptor,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        if durable:
            os.fsync(descriptor)

    def remove_file(self, name: str) -> None:
        if relative_path(name) != name or "/" in name:
            raise ValueError("Invalid control file name")
        if self._windows is not None:
            self._windows.remove_file(name)
            return
        if self.descriptor is None:
            raise OSError("CONTROL_FILE_SECURE_WRITE_UNSUPPORTED")
        os.unlink(name, dir_fd=self.descriptor)


def write_new_control_file(path: Path, data: bytes, *, durable: bool = True) -> None:
    with EvaluationDirectory(path.parent) as control:
        control.write_new(path.name, data, durable=durable)


def inspect_candidate(
    baseline_directory: Path, candidate_directory: Path, policy_directory: Path
) -> ValidatedCandidate:
    """Read only control directories. No target modules, patch tools, commands or Docker."""
    try:
        with EvaluationDirectory(policy_directory) as policies:
            policy = GradingPolicy.model_validate(
                _json(policies.read_file("policy.json", 1024 * 1024))
            )
        return inspect_candidate_with_policy(baseline_directory, candidate_directory, policy)
    except CandidateRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise CandidateRejected("EVALUATION_INPUT_INVALID") from None


def inspect_candidate_with_policy(
    baseline_directory: Path, candidate_directory: Path, policy: GradingPolicy
) -> ValidatedCandidate:
    """Use the caller's trusted fixture policy; candidate data cannot select permissions."""
    try:
        with (
            EvaluationDirectory(baseline_directory) as baseline,
            EvaluationDirectory(candidate_directory) as candidate,
            EvaluationDirectory(baseline_directory / "blobs") as original_blobs,
            EvaluationDirectory(candidate_directory / "blobs") as candidate_blobs,
        ):
            snapshot = WorkspaceSnapshot.model_validate(
                _json(baseline.read_file("manifest.json", 8 * 1024 * 1024))
            )
            changeset = ChangeSet.model_validate(
                _json(candidate.read_file("changes.json", 8 * 1024 * 1024))
            )
            return validate_candidate(snapshot, changeset, policy, original_blobs, candidate_blobs)
    except CandidateRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise CandidateRejected("EVALUATION_INPUT_INVALID") from None
