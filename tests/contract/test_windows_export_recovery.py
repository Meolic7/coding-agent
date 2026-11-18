"""Run export recovery through the Windows backend and its native call boundary."""

import ctypes
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from coding_harness.runtime import export_recovery, windows_files
from coding_harness.runtime.windows_files import WindowsFiles, WindowsVersion
from coding_harness.runtime.workspaces import WorkspaceError

pytestmark = pytest.mark.contract
ATTEMPT = "attempt_" + "1" * 32
RETRY = "attempt_" + "2" * 32
MISSING = -1073741772  # STATUS_OBJECT_NAME_NOT_FOUND
COLLISION = -1073741771  # STATUS_OBJECT_NAME_COLLISION
REPARSE = -1073740533  # STATUS_REPARSE_POINT_ENCOUNTERED


class NativeCalls:
    """Simulate the kernel on the test filesystem with an explicit live handle table."""

    def __init__(self):
        self.handles = {}
        self.last_handle = 0
        self.before_rename = None
        self.windows = WindowsFiles.__new__(WindowsFiles)
        self.windows.project = self.project
        self.windows.open_relative = self.open_relative
        self.windows.version = self.version
        self.windows.close = self.handles.pop
        self.windows.set_information = self.set_information
        self.windows.to_winerror = {MISSING: 2, COLLISION: 183, -1: 5}.__getitem__

    def open_handle(self, path):
        self.last_handle += 1
        self.handles[self.last_handle] = path
        return self.last_handle

    @contextmanager
    def project(self, root):
        with_root = self.open_handle(root)
        try:
            yield root, with_root
        finally:
            self.windows.close(with_root)

    def version(self, handle):
        path = self.handles[handle]
        info = path.lstat()
        directory = path.is_dir()
        return WindowsVersion(
            0x10 if directory else 0x20,
            info.st_dev,
            info.st_ino.to_bytes(16, "little"),
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_nlink,
            directory,
        )

    def open_relative(self, handle, access, attributes, _, size, flags, share, mode, options, *ea):
        info = ctypes.cast(attributes, ctypes.POINTER(windows_files._ObjectAttributes)).contents
        name = info.object_name.contents
        path = self.handles[info.root_directory] / ctypes.string_at(
            name.buffer, name.length
        ).decode("utf-16-le")
        assert info.attributes == 0x1040 and (size, flags, ea) == (None, 0, (None, 0))
        assert options & 0x200020 == 0x200020 and not share & 4
        if access & 0x10000:
            assert mode == 1 and options == 0x200021 and share == 0
        if path.is_symlink():
            return REPARSE
        if path.exists():
            if mode == 2:
                return COLLISION
        elif mode == 1:
            return MISSING
        else:
            assert mode in {2, 3} and options == 0x200021
            path.mkdir()
        if options & 1 and not path.is_dir():
            return -1
        ctypes.cast(handle, ctypes.POINTER(ctypes.c_void_p))[0] = self.open_handle(path)
        return 0

    def set_information(self, handle, _, buffer, length, kind):
        assert kind == 10
        info = windows_files._RenameInformation.from_buffer(buffer)
        offset = windows_files._RenameInformation.name.offset
        assert length >= ctypes.sizeof(type(info)) + info.name_length and info.flags == 0
        destination = self.handles[info.root_directory] / bytes(buffer)[
            offset : offset + info.name_length
        ].decode("utf-16-le")
        source = self.handles[handle]
        assert source.name == destination.name == "changes"
        if self.before_rename:
            self.before_rename(destination)
        if destination.exists():
            return COLLISION
        self.handles[handle] = source.rename(destination)
        return 0


def simulated_native(monkeypatch):
    calls = NativeCalls()
    monkeypatch.setattr(export_recovery, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(export_recovery, "WindowsFiles", lambda: calls.windows)
    return calls


@pytest.fixture(
    params=[
        False,
        pytest.param(
            True,
            marks=[
                pytest.mark.windows,
                pytest.mark.skipif(os.name != "nt", reason="Native Windows export publication"),
            ],
        ),
    ]
)
def root(request, tmp_path, monkeypatch):
    calls = None if request.param else simulated_native(monkeypatch)
    directory = tmp_path / "导出 control"
    directory.mkdir()
    yield directory
    if calls is not None:
        assert not calls.handles


def staged(root, identity=ATTEMPT):
    attempt = export_recovery.prepare_export(root, identity)
    (attempt / "candidate.tar").write_bytes(b"archive bytes")
    (attempt / "changes").mkdir()
    (attempt / "changes" / "changes.patch").write_bytes(b"patch\r\n\x00")
    return attempt


def test_publish_preserve_and_retry_keep_each_attempt(root):
    assert export_recovery.preserve_export(root, ATTEMPT) == ()
    attempt = staged(root)
    with pytest.raises(FileExistsError):
        export_recovery.prepare_export(root, ATTEMPT)
    export_recovery.publish_export(root, attempt)
    assert (root / "changes" / "changes.patch").read_bytes() == b"patch\r\n\x00"
    assert not (attempt / "changes").exists()
    assert export_recovery.preserve_export(root, ATTEMPT) == ("candidate.tar", "changes")
    assert export_recovery.preserve_export(root, ATTEMPT) == ("candidate.tar", "changes")
    assert not (root / "changes").exists()
    retry = staged(root, RETRY)
    (retry / "changes" / "changes.patch").write_bytes(b"retry result")
    export_recovery.publish_export(root, retry)
    assert (root / "changes" / "changes.patch").read_bytes() == b"retry result"
    assert (attempt / "changes" / "changes.patch").read_bytes() == b"patch\r\n\x00"
    assert (attempt / "candidate.tar").read_bytes() == b"archive bytes"


def test_ambiguous_or_linked_evidence_keeps_published_changes(root):
    attempt = staged(root)
    with pytest.raises(WorkspaceError, match="ATTEMPT_INVALID"):
        export_recovery.publish_export(root, root / ATTEMPT)
    export_recovery.publish_export(root, attempt)
    with pytest.raises(WorkspaceError, match="ARTIFACT_CONFLICT"):
        export_recovery.preserve_export(root, RETRY)
    os.link(attempt / "candidate.tar", root / "other.tar")
    with pytest.raises(OSError, match="TYPE_INVALID"):
        export_recovery.preserve_export(root, ATTEMPT)
    assert (root / "changes" / "changes.patch").read_bytes() == b"patch\r\n\x00"
    assert (root / "other.tar").read_bytes() == b"archive bytes"


def test_destination_appearing_at_rename_is_never_overwritten(tmp_path, monkeypatch):
    calls = simulated_native(monkeypatch)
    attempt = staged(tmp_path)

    def concurrent_output(destination):
        destination.mkdir()
        (destination / "keep").write_bytes(b"other output")

    calls.before_rename = concurrent_output
    with pytest.raises(WorkspaceError, match="ARTIFACT_CONFLICT"):
        export_recovery.publish_export(tmp_path, attempt)
    assert (tmp_path / "changes" / "keep").read_bytes() == b"other output"
    assert (attempt / "changes" / "changes.patch").read_bytes() == b"patch\r\n\x00"
    assert not calls.handles


def test_reparse_attempt_storage_cannot_redirect_the_native_writer(tmp_path, monkeypatch):
    calls = simulated_native(monkeypatch)
    canary = tmp_path / "outside"
    canary.mkdir()
    try:
        (tmp_path / "recovery-exports").symlink_to(canary, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Symlink creation unavailable on this Windows runner")
        raise
    with pytest.raises(windows_files.WindowsReparsePoint):
        export_recovery.prepare_export(tmp_path, ATTEMPT)
    assert not list(canary.iterdir()) and not calls.handles
