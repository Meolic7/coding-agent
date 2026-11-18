"""Same-volume replacement with a retained original in one Windows transaction."""

from __future__ import annotations

import ctypes
import hashlib
import re
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace

from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.windows_files import (
    _GENERIC_WRITE,
    _INVALID_HANDLE,
    _OPEN_EXISTING,
    _READ_ATTRIBUTES,
    _READ_DATA,
    _SHARE_READ,
    _SHARE_WRITE,
    _SYNCHRONIZE,
    _WIN32_OPEN_REPARSE_POINT,
    WindowsFiles,
    WindowsVersion,
    validate_component,
)

_VOLUME_NAME_GUID = 1
_FILE_SUPPORTS_TRANSACTIONS = 0x00200000
_SHARE_DELETE = 4
_READ_CONTROL = 0x20000
_FILE_STREAM_INFO = struct.Struct("<IIqq")
_VOLUME_PATH = re.compile(r"^\\\\\?\\Volume\{[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\}\\", re.I)


class WindowsReplaceUnsupported(OSError):
    """The pinned volume or host cannot provide the required atomic write."""


class WindowsReplaceConflict(OSError):
    """A file identity, version, or destination no longer satisfies the write plan."""


@dataclass(frozen=True)
class WindowsReplaceSource:
    parent: int
    name: str
    version: WindowsVersion
    digest: str


class WindowsAtomicReplace:
    def __init__(self, files: WindowsFiles) -> None:
        self.files = files
        loader = getattr(ctypes, "WinDLL", None)
        if loader is None:
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")
        try:
            kernel = loader("kernel32.dll", use_last_error=True)
            ktm = loader("ktmw32.dll", use_last_error=True)
            security = loader("advapi32.dll", use_last_error=True)
            self.volume_info = kernel.GetVolumeInformationByHandleW
            self.create_transaction = ktm.CreateTransaction
            self.commit_transaction = ktm.CommitTransaction
            self.rollback_transaction = ktm.RollbackTransaction
            self.open_transacted = kernel.CreateFileTransactedW
            self.move_transacted = kernel.MoveFileTransactedW
            self.security_info = security.GetSecurityInfo
            self.security_length = security.GetSecurityDescriptorLength
            self.local_free = kernel.LocalFree
        except (AttributeError, OSError):
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_UNSUPPORTED") from None

        handle = ctypes.c_void_p
        uint32 = ctypes.c_uint32
        wide = ctypes.c_wchar_p
        uint32_ptr = ctypes.POINTER(uint32)
        self.volume_info.argtypes = [
            handle,
            wide,
            uint32,
            uint32_ptr,
            uint32_ptr,
            uint32_ptr,
            wide,
            uint32,
        ]
        self.volume_info.restype = ctypes.c_int32
        self.create_transaction.argtypes = [handle, handle, uint32, uint32, uint32, uint32, wide]
        self.create_transaction.restype = handle
        self.commit_transaction.argtypes = [handle]
        self.commit_transaction.restype = ctypes.c_int32
        self.rollback_transaction.argtypes = [handle]
        self.rollback_transaction.restype = ctypes.c_int32
        self.open_transacted.argtypes = [
            wide,
            uint32,
            uint32,
            handle,
            uint32,
            uint32,
            handle,
            handle,
            uint32_ptr,
            handle,
        ]
        self.open_transacted.restype = handle
        self.move_transacted.argtypes = [wide, wide, handle, handle, uint32, handle]
        self.move_transacted.restype = ctypes.c_int32
        self.security_info.argtypes = [handle, uint32, uint32, *([ctypes.POINTER(handle)] * 5)]
        self.security_info.restype = uint32
        self.security_length.argtypes = [handle]
        self.security_length.restype = uint32
        self.local_free.argtypes = [handle]
        self.local_free.restype = handle

    def require(self, parent: int) -> None:
        flags = ctypes.c_uint32()
        if not self.volume_info(parent, None, 0, None, None, ctypes.byref(flags), None, 0):
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")
        if not flags.value & _FILE_SUPPORTS_TRANSACTIONS:
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_UNSUPPORTED")
        self._volume_path(parent)

    def _volume_path(self, parent: int) -> str:
        path = ctypes.create_unicode_buffer(32768)
        length = self.files.final_path(parent, path, len(path), _VOLUME_NAME_GUID)
        if not 0 < length < len(path) or _VOLUME_PATH.match(path.value) is None:
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_VOLUME_PATH_UNAVAILABLE")
        return path.value

    def _path(self, parent: int, name: str, volume: int) -> str:
        validate_component(name)
        version = self.files.version(parent)
        if version.unsafe or not version.directory or version.volume != volume:
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_PARENT_CHANGED")
        return self._volume_path(parent).rstrip("\\") + "\\" + name

    @contextmanager
    def _transaction(self) -> Iterator[int]:
        handle = self.create_transaction(None, None, 0, 0, 0, 0, None)
        if handle is None or handle == _INVALID_HANDLE:
            raise WindowsReplaceUnsupported("WINDOWS_ATOMIC_REPLACE_TRANSACTION_UNAVAILABLE")
        committed = False
        try:
            yield handle
            if not self.commit_transaction(handle):
                raise OSError("WINDOWS_REPLACEMENT_COMMIT_UNCONFIRMED")
            committed = True
        finally:
            if not committed:
                self.rollback_transaction(handle)
            # Closing the last handle also aborts a transaction that has not committed.
            self.files.close(handle)

    @contextmanager
    def _open(self, path: str, transaction: int, *, lock: bool) -> Iterator[int]:
        access = _READ_DATA | _READ_ATTRIBUTES | _SYNCHRONIZE | _READ_CONTROL
        if lock:
            # A transacted writer locks the underlying file until commit or rollback.
            access |= _GENERIC_WRITE
        handle = self.open_transacted(
            path,
            access,
            _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _WIN32_OPEN_REPARSE_POINT,
            None,
            transaction,
            None,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_FILE_UNAVAILABLE")
        try:
            yield handle
        finally:
            self.files.close(handle)

    def _verify(
        self, transaction: int, path: str, expected: WindowsReplaceSource, *, moved: bool
    ) -> tuple[WindowsVersion, bytes]:
        with self._open(path, transaction, lock=not moved) as handle:
            version = self.files.version(handle)
            expected_version = expected.version
            comparable = replace(version, changed=expected_version.changed) if moved else version
            if (
                comparable != expected_version
                or version.unsafe
                or version.directory
                or version.links != 1
                or not 0 <= version.size <= WorkspaceLimits().max_file_bytes
            ):
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_VERSION_CHANGED")
            security = self._metadata(handle, version.size)
            digest = hashlib.sha256()
            count = 0
            while data := self.files.read(handle, min(65536, version.size - count + 1)):
                count += len(data)
                if count > version.size:
                    raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_VERSION_CHANGED")
                digest.update(data)
            if (
                count != version.size
                or digest.hexdigest() != expected.digest
                or self.files.version(handle) != version
            ):
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_VERSION_CHANGED")
            return version, security

    def _metadata(self, handle: int, size: int) -> bytes:
        streams = ctypes.create_string_buffer(256)
        if not self.files.info(handle, 7, streams, len(streams)):  # FileStreamInfo
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_STREAMS_UNAVAILABLE")
        following, name_size, stream_size, _ = _FILE_STREAM_INFO.unpack_from(streams)
        start = _FILE_STREAM_INFO.size
        default_name = "::$DATA".encode("utf-16-le")
        if (
            following
            or stream_size != size
            or name_size != 0
            and streams.raw[start : start + name_size] != default_name
        ):
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_STREAMS_UNSUPPORTED")
        descriptor = ctypes.c_void_p()
        result = self.security_info(
            handle, 1, 0x17, None, None, None, None, ctypes.byref(descriptor)
        )  # SE_FILE_OBJECT: owner, group, DACL and integrity label.
        if result or not descriptor.value:
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_SECURITY_UNAVAILABLE")
        try:
            size = self.security_length(descriptor)
            if not 0 < size <= 65536:
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_SECURITY_UNAVAILABLE")
            return ctypes.string_at(descriptor, size)
        finally:
            self.local_free(descriptor)

    def _move(self, source: str, destination: str, transaction: int) -> None:
        # No cross-volume copying, collision replacement, or delayed moves.
        if not self.move_transacted(source, destination, None, None, 0, transaction):
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_MOVE_REJECTED")

    def exchange(
        self,
        current: WindowsReplaceSource,
        replacement: WindowsReplaceSource,
        retained_parent: int,
        retained_name: str,
    ) -> tuple[WindowsVersion, WindowsVersion]:
        """Place the exact replacement at the current name and retain the exact original."""
        volume = current.version.volume
        if replacement.version.volume != volume:
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_PARENT_CHANGED")
        self.require(current.parent)
        target = self._path(current.parent, current.name, volume)
        candidate = self._path(replacement.parent, replacement.name, volume)
        retained = self._path(retained_parent, retained_name, volume)
        if len({path.casefold() for path in (target, candidate, retained)}) != 3:
            raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_PATH_COLLISION")
        with self._transaction() as transaction:
            _, security = self._verify(transaction, target, current, moved=False)
            _, candidate_security = self._verify(transaction, candidate, replacement, moved=False)
            if (
                current.version.attributes != replacement.version.attributes
                or candidate_security != security
            ):
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_METADATA_MISMATCH")
            self._move(target, retained, transaction)
            self._move(candidate, target, transaction)
            installed, installed_security = self._verify(
                transaction, target, replacement, moved=True
            )
            displaced, displaced_security = self._verify(transaction, retained, current, moved=True)
            if installed_security != security or displaced_security != security:
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_METADATA_MISMATCH")
            if (target, candidate, retained) != (
                self._path(current.parent, current.name, volume),
                self._path(replacement.parent, replacement.name, volume),
                self._path(retained_parent, retained_name, volume),
            ):
                raise WindowsReplaceConflict("WINDOWS_REPLACEMENT_PARENT_CHANGED")
            return installed, displaced
