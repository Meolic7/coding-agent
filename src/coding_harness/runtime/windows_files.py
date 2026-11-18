"""Windows handle-relative file operations on local drives with no reparse traversal."""

from __future__ import annotations

import ctypes
import re
import struct
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# Devices, offline files and files marked for recall can have nonlocal read behavior.
_UNSAFE_ATTRIBUTES = _FILE_ATTRIBUTE_REPARSE_POINT | 0x40 | 0x1000 | 0x40000 | 0x400000
_CASE_INSENSITIVE = 0x40
_DONT_REPARSE = 0x1000
_READ_DATA = 1
_READ_ATTRIBUTES = 0x80
_TRAVERSE = 0x20
_DELETE = 0x10000
_SYNCHRONIZE = 0x100000
_GENERIC_WRITE = 0x40000000  # Required by FlushFileBuffers.
_SHARE_READ = 1
_SHARE_WRITE = 2
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000
_WIN32_OPEN_REPARSE_POINT = 0x00200000
_OPEN = 1
_CREATE = 2
_OPEN_IF = 3
_DIRECTORY_FILE = 1
_NON_DIRECTORY_FILE = 0x40
_SYNCHRONOUS_IO = 0x20
_NT_OPEN_REPARSE_POINT = 0x00200000
_REPARSE_ENCOUNTERED = 0xC000050B
_RENAME_INFORMATION = 10
_DISPOSITION_INFORMATION = 13
_INVALID_HANDLE = ctypes.c_void_p(-1).value

# FILE_ID_EXTD_DIR_INFO up to (but excluding) FileName. Directory batches are
# queried on an already-open handle, with offsets relative to each record.
_DIRECTORY_INFO = struct.Struct("<IIqqqqqqIIII16s")
_BASIC_INFO = struct.Struct("<qqqqI4x")
_STANDARD_INFO = struct.Struct("<qqIBB2x")
_ID_INFO = struct.Struct("<Q16s")
_DOS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)


class WindowsReadUnsupported(OSError):
    """Handle-relative file access is unavailable or the root is nonlocal."""


class WindowsReparsePoint(OSError):
    """A reparse point blocked traversal."""


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint16),
        ("capacity", ctypes.c_uint16),
        ("buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("root_directory", ctypes.c_void_p),
        ("object_name", ctypes.POINTER(_UnicodeString)),
        ("attributes", ctypes.c_uint32),
        ("security_descriptor", ctypes.c_void_p),
        ("security_qos", ctypes.c_void_p),
    ]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status_or_pointer", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class _RenameInformation(ctypes.Structure):
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("root_directory", ctypes.c_void_p),
        ("name_length", ctypes.c_uint32),
        ("name", ctypes.c_uint16),
    ]


@dataclass(frozen=True)
class WindowsEntry:
    name: str
    attributes: int
    file_id: bytes
    size: int
    modified: int
    changed: int

    @property
    def directory(self) -> bool:
        return bool(self.attributes & _FILE_ATTRIBUTE_DIRECTORY)

    @property
    def unsafe(self) -> bool:
        return bool(self.attributes & _UNSAFE_ATTRIBUTES)


@dataclass(frozen=True)
class WindowsVersion:
    attributes: int
    volume: int
    file_id: bytes
    size: int
    modified: int
    changed: int
    links: int
    directory: bool

    @property
    def unsafe(self) -> bool:
        return bool(self.attributes & _UNSAFE_ATTRIBUTES)

    def matches(self, entry: WindowsEntry, volume: int) -> bool:
        return (
            not self.unsafe
            and self.volume == volume
            and self.file_id == entry.file_id
            and self.attributes == entry.attributes
            and self.directory == entry.directory
            # NTFS can retain older directory timestamps in its parent's index.
            # The caller checks the opened directory's version across traversal.
            and (
                self.directory
                or (
                    self.size == entry.size
                    and self.modified == entry.modified
                    and self.changed == entry.changed
                )
            )
        )


def validate_component(name: str) -> None:
    if (
        not name
        or name.endswith((".", " "))
        or _DOS_DEVICE.fullmatch(name.split(".", 1)[0].rstrip())
        or any(char in '\\/:*?"<>|' or ord(char) < 32 or ord(char) == 127 for char in name)
        or len(name.encode("utf-16-le")) > 510
    ):
        raise ValueError("Unsafe Windows path component")


def directory_entries(buffer: bytes) -> Iterator[WindowsEntry]:
    offset = 0
    while len(buffer) - offset >= _DIRECTORY_INFO.size:
        (
            next_offset,
            _,
            _,
            _,
            modified,
            changed,
            size,
            _,
            attributes,
            name_length,
            _,
            _,
            file_id,
        ) = _DIRECTORY_INFO.unpack_from(buffer, offset)
        start = offset + _DIRECTORY_INFO.size
        end = start + name_length
        if (
            size < 0
            or not 0 < name_length <= 510
            or name_length % 2
            or end > len(buffer)
            or (next_offset and (next_offset % 8 or offset + next_offset < end))
        ):
            break
        name = buffer[start:end].decode("utf-16-le")
        if name not in {".", ".."}:
            yield WindowsEntry(name, attributes, file_id, size, modified, changed)
        if not next_offset:
            return
        offset += next_offset
    raise OSError("INVALID_WINDOWS_DIRECTORY_BUFFER")


class WindowsFiles:
    def __init__(self) -> None:
        loader = getattr(ctypes, "WinDLL", None)
        last_error = getattr(ctypes, "get_last_error", None)
        if loader is None or last_error is None:
            raise WindowsReadUnsupported("SECURE_SNAPSHOT_PLATFORM_UNSUPPORTED")
        kernel = loader("kernel32.dll", use_last_error=True)
        nt = loader("ntdll.dll")
        self.last_error = last_error
        self.open_absolute = kernel.CreateFileW
        self.open_absolute.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        self.open_absolute.restype = ctypes.c_void_p
        self.open_relative = nt.NtCreateFile
        self.open_relative.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_uint32,
            ctypes.POINTER(_ObjectAttributes),
            ctypes.POINTER(_IoStatus),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        self.open_relative.restype = ctypes.c_int32
        self.set_information = nt.NtSetInformationFile
        self.set_information.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_IoStatus),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_int32,
        ]
        self.set_information.restype = ctypes.c_int32
        self.to_winerror = nt.RtlNtStatusToDosError
        self.to_winerror.argtypes = [ctypes.c_int32]
        self.to_winerror.restype = ctypes.c_uint32
        self.info = kernel.GetFileInformationByHandleEx
        self.info.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32]
        self.info.restype = ctypes.c_int32
        self.file_type = kernel.GetFileType
        self.file_type.argtypes = [ctypes.c_void_p]
        self.file_type.restype = ctypes.c_uint32
        self.final_path = kernel.GetFinalPathNameByHandleW
        self.final_path.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        self.final_path.restype = ctypes.c_uint32
        self.drive_type = kernel.GetDriveTypeW
        self.drive_type.argtypes = [ctypes.c_wchar_p]
        self.drive_type.restype = ctypes.c_uint32
        self.read_file = kernel.ReadFile
        self.read_file.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        self.read_file.restype = ctypes.c_int32
        self.write_file = kernel.WriteFile
        self.write_file.argtypes = self.read_file.argtypes
        self.write_file.restype = ctypes.c_int32
        self.flush_file = kernel.FlushFileBuffers
        self.flush_file.argtypes = [ctypes.c_void_p]
        self.flush_file.restype = ctypes.c_int32
        self.close = kernel.CloseHandle
        self.close.argtypes = [ctypes.c_void_p]
        self.close.restype = ctypes.c_int32
        self.create_mutex = kernel.CreateMutexW
        self.create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_wchar_p]
        self.create_mutex.restype = ctypes.c_void_p
        self.wait_mutex = kernel.WaitForSingleObject
        self.wait_mutex.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.wait_mutex.restype = ctypes.c_uint32
        self.release_mutex = kernel.ReleaseMutex
        self.release_mutex.argtypes = [ctypes.c_void_p]
        self.release_mutex.restype = ctypes.c_int32

    @contextmanager
    def project_lock(self, identity: str) -> Iterator[None]:
        """Serialize cooperating Windows writers regardless of their control directories."""
        if re.fullmatch(r"[a-f0-9]{64}", identity) is None:
            raise ValueError("Invalid Windows project identity")
        handle = self.create_mutex(None, 0, f"Global\\CodingHarnessApply-{identity}")
        if not handle:
            raise OSError("WINDOWS_PROJECT_LOCK_UNAVAILABLE")
        try:
            acquired = self.wait_mutex(handle, 0)
            if acquired == 258:  # WAIT_TIMEOUT
                raise BlockingIOError("WINDOWS_PROJECT_LOCK_BUSY")
            if acquired not in {0, 128}:  # WAIT_OBJECT_0 or WAIT_ABANDONED
                raise OSError("WINDOWS_PROJECT_LOCK_UNAVAILABLE")
            try:
                yield
            finally:
                self.release_mutex(handle)
        finally:
            self.close(handle)

    @contextmanager
    def project(self, source: Path) -> Iterator[tuple[Path, int]]:
        with self._open_path(source, allow_missing=False) as opened:
            yield opened

    def control_path(self, source: Path) -> Path:
        """Resolve a control path relative to existing handles without creating directories."""
        with self._open_path(source, allow_missing=True) as (path, _):
            return path

    @contextmanager
    def _open_path(self, source: Path, *, allow_missing: bool) -> Iterator[tuple[Path, int]]:
        if ".." in source.parts:
            raise WindowsReadUnsupported("WINDOWS_PROJECT_PATH_UNSUPPORTED")
        source = source.absolute()
        if (
            not re.fullmatch(r"[A-Za-z]:", source.drive)
            or source.root != "\\"
            or self.drive_type(source.anchor) not in {2, 3}
        ):
            raise WindowsReadUnsupported("WINDOWS_LOCAL_DRIVE_REQUIRED")
        components = source.parts[1:]
        for component in components:
            validate_component(component)
        handle = self.open_absolute(
            "\\\\?\\" + source.anchor,
            1 | _TRAVERSE | _READ_ATTRIBUTES | _SYNCHRONIZE,
            _SHARE_READ | _SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            _BACKUP_SEMANTICS | _WIN32_OPEN_REPARSE_POINT,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            raise OSError("WINDOWS_VOLUME_OPEN_FAILED")
        with ExitStack() as pins:
            pins.callback(self.close, handle)
            volume = self.version(handle)
            if volume.unsafe or not volume.directory:
                raise WindowsReparsePoint("PROJECT_ROOT_REPARSE")
            missing: tuple[str, ...] = ()
            for index, component in enumerate(components):
                try:
                    handle = pins.enter_context(self.child(handle, component, directory=True))
                except FileNotFoundError:
                    if not allow_missing:
                        raise
                    missing = components[index:]
                    break
                node = self.version(handle)
                if node.unsafe or not node.directory or node.volume != volume.volume:
                    raise WindowsReparsePoint("PROJECT_ROOT_REPARSE")
            path = ctypes.create_unicode_buffer(32768)
            length = self.final_path(handle, path, len(path), 0)
            if not 0 < length < len(path) or not path.value.startswith("\\\\?\\"):
                raise WindowsReadUnsupported("WINDOWS_PROJECT_PATH_UNSUPPORTED")
            canonical = Path(path.value[4:])
            if (
                re.fullmatch(r"[A-Za-z]:", canonical.drive) is None
                or canonical.drive.casefold() != source.drive.casefold()
            ):
                raise WindowsReadUnsupported("WINDOWS_PROJECT_PATH_UNSUPPORTED")
            yield canonical.joinpath(*missing), handle

    def _require_success(self, code: int, error: str) -> None:
        if code >= 0:
            return
        if code & 0xFFFFFFFF == _REPARSE_ENCOUNTERED:
            raise WindowsReparsePoint("WINDOWS_REPARSE_POINT")
        winerror = self.to_winerror(code)
        if winerror in {2, 3}:
            raise FileNotFoundError("WINDOWS_RELATIVE_ENTRY_MISSING")
        if winerror in {80, 183}:
            raise FileExistsError("WINDOWS_RELATIVE_ENTRY_EXISTS")
        raise OSError(error)

    @contextmanager
    def _relative_handle(
        self, parent: int, name: str, access: int, share: int, disposition: int, options: int
    ) -> Iterator[int]:
        validate_component(name)
        encoded = name.encode("utf-16-le")
        buffer = ctypes.create_string_buffer(encoded + b"\0\0")
        reference = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.addressof(buffer))
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            parent,
            ctypes.pointer(reference),
            _CASE_INSENSITIVE | _DONT_REPARSE,
            None,
            None,
        )
        status = _IoStatus()
        opened = ctypes.c_void_p()
        code = self.open_relative(
            ctypes.byref(opened),
            access,
            ctypes.byref(attributes),
            ctypes.byref(status),
            None,
            0,
            share,
            disposition,
            options | _NT_OPEN_REPARSE_POINT | _SYNCHRONOUS_IO,
            None,
            0,
        )
        self._require_success(code, "WINDOWS_RELATIVE_OPEN_FAILED")
        handle = opened.value
        if handle is None or handle == _INVALID_HANDLE:
            raise OSError("WINDOWS_RELATIVE_OPEN_FAILED")
        try:
            yield handle
        finally:
            self.close(handle)

    @contextmanager
    def child(self, parent: int, name: str, *, directory: bool | None) -> Iterator[int]:
        access = _READ_ATTRIBUTES | _SYNCHRONIZE
        if directory is not None:
            access |= 1  # FILE_LIST_DIRECTORY or FILE_READ_DATA.
        if directory:
            access |= _TRAVERSE
        share = _SHARE_READ if directory is False else _SHARE_READ | _SHARE_WRITE
        options = 0
        if directory is not None:
            options = _DIRECTORY_FILE if directory else _NON_DIRECTORY_FILE
        with self._relative_handle(parent, name, access, share, _OPEN, options) as handle:
            yield handle

    def _checked_child(self, parent: int, handle: int, *, directory: bool) -> None:
        root = self.version(parent)
        node = self.version(handle)
        if (
            root.unsafe
            or not root.directory
            or node.unsafe
            or node.directory != directory
            or node.volume != root.volume
            or (not directory and node.links != 1)
        ):
            raise OSError("WINDOWS_CONTROL_FILE_TYPE_INVALID")

    @contextmanager
    def directory(
        self, parent: int, name: str, *, create: bool = False, exist_ok: bool = False
    ) -> Iterator[int]:
        disposition = _OPEN_IF if create and exist_ok else _CREATE if create else _OPEN
        with self._relative_handle(
            parent,
            name,
            1 | _TRAVERSE | _READ_ATTRIBUTES | _SYNCHRONIZE,
            _SHARE_READ | _SHARE_WRITE,
            disposition,
            _DIRECTORY_FILE,
        ) as handle:
            self._checked_child(parent, handle, directory=True)
            yield handle

    def entry_exists(self, parent: int, name: str, *, directory: bool) -> bool:
        try:
            with self.child(parent, name, directory=None) as child:
                self._checked_child(parent, child, directory=directory)
                return True
        except FileNotFoundError:
            return False

    def move_directory(self, source: int, destination: int, name: str) -> None:
        """Move an exclusive directory handle to an anchored free name on the same volume."""
        target = self.version(destination)
        if target.unsafe or not target.directory or self.version(source).volume != target.volume:
            raise OSError("WINDOWS_CONTROL_FILE_TYPE_INVALID")
        with self._relative_handle(
            source, name, _READ_ATTRIBUTES | _SYNCHRONIZE | _DELETE, 0, _OPEN, _DIRECTORY_FILE
        ) as handle:
            self._checked_child(source, handle, directory=True)
            self._rename_new(handle, name, destination=destination)

    @contextmanager
    def movable_file(self, parent: int, name: str) -> Iterator[int]:
        """Keep data and the exact file protected while its contents are checked and moved."""
        with self._relative_handle(
            parent,
            name,
            _READ_DATA | _READ_ATTRIBUTES | _SYNCHRONIZE | _DELETE,
            0,
            _OPEN,
            _NON_DIRECTORY_FILE,
        ) as handle:
            self._checked_child(parent, handle, directory=False)
            yield handle

    def move_file(
        self, source: int, handle: int, expected: WindowsVersion, destination: int, name: str
    ) -> None:
        """Move a verified open file to a free name, without reopening its source path."""
        validate_component(name)
        self._checked_child(source, handle, directory=False)
        target = self.version(destination)
        if target.unsafe or not target.directory or target.volume != expected.volume:
            raise OSError("WINDOWS_CONTROL_FILE_TYPE_INVALID")
        if self.version(handle) != expected:
            raise OSError("WINDOWS_MOVE_SOURCE_CHANGED")
        self._rename_new(handle, name, destination=destination)

    def write_new(self, parent: int, name: str, data: bytes) -> None:
        """Publish flushed bytes as a new sibling of an exclusively held staging file."""
        validate_component(name)
        pending = f"pending_{uuid4().hex}"
        with self._relative_handle(
            parent,
            pending,
            _READ_ATTRIBUTES | _SYNCHRONIZE | _GENERIC_WRITE | _DELETE,
            0,
            _CREATE,
            _NON_DIRECTORY_FILE,
        ) as handle:
            try:
                self._checked_child(parent, handle, directory=False)
                offset = 0
                while offset < len(data):
                    chunk = data[offset : offset + 65536]
                    count = ctypes.c_uint32()
                    if not self.write_file(handle, chunk, len(chunk), ctypes.byref(count), None):
                        raise OSError("WINDOWS_CONTROL_FILE_WRITE_FAILED")
                    if not 0 < count.value <= len(chunk):
                        raise OSError("WINDOWS_CONTROL_FILE_WRITE_FAILED")
                    offset += count.value
                if not self.flush_file(handle):
                    raise OSError("WINDOWS_CONTROL_FILE_FLUSH_FAILED")
                self._rename_new(handle, name)
            except BaseException:
                try:
                    self._mark_delete(handle)
                except OSError:
                    # An unreferenced staging file is never consumed as a receipt or manifest.
                    pass
                raise

    def _rename_new(self, handle: int, name: str, *, destination: int | None = None) -> None:
        raw = name.encode("utf-16-le")
        offset = _RenameInformation.name.offset
        buffer = ctypes.create_string_buffer(ctypes.sizeof(_RenameInformation) + len(raw))
        info = _RenameInformation.from_buffer(buffer)
        # Zero ReplaceIfExists keeps the destination exclusive. A null root keeps the same parent.
        info.root_directory = destination
        info.name_length = len(raw)
        ctypes.memmove(ctypes.addressof(buffer) + offset, raw, len(raw))
        code = self.set_information(
            handle, ctypes.byref(_IoStatus()), buffer, len(buffer), _RENAME_INFORMATION
        )
        self._require_success(code, "WINDOWS_CONTROL_FILE_RENAME_FAILED")

    def _mark_delete(self, handle: int) -> None:
        delete = ctypes.c_ubyte(1)
        code = self.set_information(
            handle, ctypes.byref(_IoStatus()), ctypes.byref(delete), 1, _DISPOSITION_INFORMATION
        )
        self._require_success(code, "WINDOWS_CONTROL_FILE_DELETE_FAILED")

    def remove_file(self, parent: int, name: str) -> None:
        with self._relative_handle(
            parent, name, _READ_ATTRIBUTES | _SYNCHRONIZE | _DELETE, 0, _OPEN, _NON_DIRECTORY_FILE
        ) as handle:
            self._checked_child(parent, handle, directory=False)
            self._mark_delete(handle)

    def remove_open_file(self, parent: int, handle: int, expected: WindowsVersion) -> None:
        """Mark the verified exclusive retained file for deletion when its handle closes."""
        self._checked_child(parent, handle, directory=False)
        if self.version(handle) != expected:
            raise OSError("WINDOWS_CONTROL_FILE_DELETE_VERSION_CHANGED")
        self._mark_delete(handle)

    def _information(self, handle: int, kind: int, layout: struct.Struct) -> tuple[object, ...]:
        result = ctypes.create_string_buffer(layout.size)
        if not self.info(handle, kind, result, len(result)):
            raise OSError("WINDOWS_FILE_INFO_FAILED")
        return layout.unpack(result.raw)

    def version(self, handle: int) -> WindowsVersion:
        if self.file_type(handle) != 1:  # FILE_TYPE_DISK
            raise OSError("WINDOWS_FILE_TYPE_UNSUPPORTED")
        _, _, modified, changed, attributes = self._information(handle, 0, _BASIC_INFO)
        _, size, links, deleting, directory = self._information(handle, 1, _STANDARD_INFO)
        volume, file_id = self._information(handle, 18, _ID_INFO)  # FileIdInfo
        if deleting or not isinstance(file_id, bytes) or not any(file_id):
            raise OSError("WINDOWS_FILE_IDENTITY_UNAVAILABLE")
        # The layouts above fix the types independently of the host Python ABI.
        assert isinstance(attributes, int) and isinstance(volume, int)
        assert isinstance(size, int) and isinstance(links, int)
        assert isinstance(modified, int) and isinstance(changed, int)
        return WindowsVersion(
            attributes, volume, file_id, size, modified, changed, links, bool(directory)
        )

    def entries(self, handle: int) -> Iterator[WindowsEntry]:
        buffer = ctypes.create_string_buffer(65536)
        info_class = 20  # FileIdExtdDirectoryRestartInfo
        while self.info(handle, info_class, buffer, len(buffer)):
            yield from directory_entries(buffer.raw)
            info_class = 19  # FileIdExtdDirectoryInfo
        if self.last_error() != 18:  # ERROR_NO_MORE_FILES
            raise OSError("WINDOWS_DIRECTORY_ENUMERATION_FAILED")

    def read(self, handle: int, size: int) -> bytes:
        result = ctypes.create_string_buffer(size)
        count = ctypes.c_uint32()
        if not self.read_file(handle, result, size, ctypes.byref(count), None):
            raise OSError("WINDOWS_FILE_READ_FAILED")
        return result.raw[: count.value]
