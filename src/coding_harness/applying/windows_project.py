"""Bounded read-only review of affected Windows paths using held directory handles."""

import hashlib
import json
from contextlib import ExitStack

from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.windows_files import (
    WindowsEntry,
    WindowsFiles,
    WindowsReparsePoint,
    WindowsVersion,
    validate_component,
)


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
        version = self._root_version()
        return content_hash(json.dumps(["windows", version.volume, version.file_id.hex()]))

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

    def _digest(self, handle: int, version: WindowsVersion) -> tuple[str, int, bool]:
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
        return digest.hexdigest(), size, False

    def read(self, path: str) -> tuple[str | None, int, bool | None]:
        parts = path.split("/")
        try:
            for part in parts:
                validate_component(part)
        except ValueError:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_PATH_UNAVAILABLE") from None
        parent = self.root
        version = self._root_version()
        opened = {parent: version}
        observation: tuple[str | None, int, bool | None] = (None, 0, None)
        try:
            with ExitStack() as children:
                for index, name in enumerate(parts):
                    entry = self._entry(parent, version, name)
                    if entry is None:
                        break
                    directory = index < len(parts) - 1
                    if entry.unsafe or entry.directory != directory:
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID")
                    try:
                        child = children.enter_context(
                            self.files.child(parent, name, directory=directory)
                        )
                    except FileNotFoundError:
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED") from None
                    current = self.files.version(child)
                    if not current.matches(entry, self.identity[0]):
                        raise ApplyReviewRejected("APPLY_REVIEW_TARGET_CHANGED")
                    if not directory:
                        observation = self._digest(child, current)
                        break
                    opened[child] = current
                    parent, version = child, current
                for handle, before in opened.items():
                    self._check_version(handle, before)
                return observation
        except WindowsReparsePoint:
            raise ApplyReviewRejected("APPLY_REVIEW_TARGET_TYPE_INVALID") from None
