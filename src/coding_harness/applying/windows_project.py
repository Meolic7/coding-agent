"""Bounded read-only review of affected Windows paths using held directory handles."""

import hashlib
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.windows_files import (
    WindowsEntry,
    WindowsFiles,
    WindowsReparsePoint,
    WindowsVersion,
    validate_component,
)


def windows_identity(version: WindowsVersion) -> str:
    return content_hash(json.dumps(["windows", version.volume, version.file_id.hex()]))


@dataclass(frozen=True)
class WindowsObservation:
    parent: int | None
    parent_version: WindowsVersion | None
    name: str
    handle: int | None = None
    version: WindowsVersion | None = None
    digest: str | None = None
    size: int = 0
    missing_directory: tuple[str, str] | None = None


def windows_version_observation(
    digest: str | None, version: WindowsVersion | None
) -> WindowsObservedFile:
    return WindowsObservedFile(
        platform="windows",
        content_hash=digest,
        version_hash=content_hash(json.dumps(asdict(version), default=bytes.hex))
        if version is not None
        else None,
    )


def windows_observed_file(observation: WindowsObservation) -> WindowsObservedFile:
    return windows_version_observation(observation.digest, observation.version)


class WindowsProjectReader:
    def __init__(self, files: WindowsFiles, root: int) -> None:
        self.files, self.root = files, root
        version = self.files.version(root)
        self.identity = (version.volume, version.file_id)
        self.indexes: dict[
            tuple[int, bytes], tuple[WindowsVersion, dict[str, list[WindowsEntry]]]
        ] = {}
        self.entries = 0
        self.bytes = 0
        self.limits = WorkspaceLimits()

    def _root_version(self) -> WindowsVersion:
        version = self.files.version(self.root)
        if (
            version.unsafe
            or not version.directory
            or (version.volume, version.file_id) != self.identity
        ):
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
        return version

    def identity_hash(self) -> str:
        return windows_identity(self._root_version())

    def _check_version(self, handle: int, expected: WindowsVersion) -> None:
        if self.files.version(handle) != expected:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")

    def _entry(self, parent: int, version: WindowsVersion, name: str) -> WindowsEntry | None:
        key = (version.volume, version.file_id)
        cached = self.indexes.get(key)
        if cached is None:
            entries: dict[str, list[WindowsEntry]] = {}
            for entry in self.files.entries(parent):
                self.entries += 1
                if self.entries > self.limits.max_entries:
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_ENTRY_LIMIT")
                entries.setdefault(entry.name.casefold(), []).append(entry)
            self._check_version(parent, version)
            self.indexes[key] = (version, entries)
        else:
            if cached[0] != version:
                raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            entries = cached[1]
        matches = entries.get(name.casefold(), [])
        if not matches:
            # A short name or another Windows alias may resolve without appearing as a long name.
            try:
                with self.files.child(parent, name, directory=None):
                    raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CASE_COLLISION")
            except FileNotFoundError:
                return None
        if len(matches) != 1 or matches[0].name != name:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CASE_COLLISION")
        return matches[0]

    def digest_file(self, handle: int, version: WindowsVersion) -> tuple[str, int]:
        if version.links != 1:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID")
        if not 0 <= version.size <= self.limits.max_file_bytes:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_FILE_LIMIT")
        self.bytes += version.size
        if self.bytes > self.limits.max_total_bytes:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TOTAL_LIMIT")
        digest = hashlib.sha256()
        size = 0
        while data := self.files.read(handle, min(65536, version.size - size + 1)):
            size += len(data)
            if size > version.size:
                raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
            digest.update(data)
        if size != version.size:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
        self._check_version(handle, version)
        return digest.hexdigest(), size

    def read(self, path: str) -> tuple[str | None, int, bool | None]:
        with self.observe(path) as observed:
            return observed.digest, observed.size, False if observed.digest is not None else None

    @contextmanager
    def observe(
        self, path: str, *, move: bool = False, verify_on_exit: bool = False, pin_file: bool = True
    ) -> Iterator[WindowsObservation]:
        parts = path.split("/")
        try:
            for part in parts:
                validate_component(part)
        except ValueError:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_PATH_UNAVAILABLE") from None
        parent = self.root
        version = self._root_version()
        opened = {parent: version}
        observation = WindowsObservation(None, None, parts[-1])
        try:
            with ExitStack() as children, ExitStack() as leaf:
                for index, name in enumerate(parts):
                    entry = self._entry(parent, version, name)
                    directory = index < len(parts) - 1
                    if entry is None:
                        if not directory:
                            observation = WindowsObservation(parent, version, name)
                        else:
                            observation = WindowsObservation(
                                None,
                                None,
                                parts[-1],
                                missing_directory=(
                                    "/".join(parts[: index + 1]),
                                    windows_identity(version),
                                ),
                            )
                        break
                    if entry.unsafe or entry.directory != directory:
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID")
                    try:
                        opener = (
                            self.files.movable_file(parent, name)
                            if move and not directory
                            else self.files.child(parent, name, directory=directory)
                        )
                        child = (children if directory else leaf).enter_context(opener)
                    except FileNotFoundError:
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED") from None
                    current = self.files.version(child)
                    if not current.matches(entry, self.identity[0]):
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
                    if not directory:
                        digest, length = self.digest_file(child, current)
                        observation = WindowsObservation(
                            parent,
                            version,
                            name,
                            child if pin_file else None,
                            current,
                            digest,
                            length,
                        )
                        if not pin_file:
                            leaf.close()
                        break
                    opened[child] = current
                    parent, version = child, current
                for handle, before in opened.items():
                    self._check_version(handle, before)
                yield observation
                if verify_on_exit:
                    if observation.handle is not None and observation.version is not None:
                        self._check_version(observation.handle, observation.version)
                    for handle, before in opened.items():
                        self._check_version(handle, before)
        except WindowsReparsePoint:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID") from None

    def observe_versions(
        self, path: str, original_path: str | None, counter_path: str | None
    ) -> tuple[
        str | None, WindowsObservedFile, WindowsObservedFile | None, WindowsObservedFile | None
    ]:
        with ExitStack() as checks:
            current = checks.enter_context(self.observe(path, verify_on_exit=True))
            original = (
                checks.enter_context(self.observe(original_path, verify_on_exit=True))
                if original_path is not None
                else None
            )
            counter = (
                checks.enter_context(self.observe(counter_path, verify_on_exit=True))
                if counter_path is not None
                else None
            )
            return (
                windows_identity(current.parent_version)
                if current.parent_version is not None
                else None,
                windows_observed_file(current),
                windows_observed_file(original) if original is not None else None,
                windows_observed_file(counter) if counter is not None else None,
            )
