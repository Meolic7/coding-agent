"""Handle protocol checks on any host and real NTFS cases when running on Windows."""

import asyncio
import ctypes
import hashlib
import io
import os
import struct
import tarfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import PureWindowsPath

import pytest

from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime import windows_files, windows_snapshot
from coding_harness.runtime.windows_files import (
    WindowsEntry,
    WindowsFiles,
    WindowsReadUnsupported,
    WindowsReparsePoint,
    WindowsVersion,
    _ObjectAttributes,
    directory_entries,
    validate_component,
)
from coding_harness.runtime.workspace_jobs import run_job
from coding_harness.runtime.workspaces import (
    WorkspaceError,
    create_snapshot,
    load_snapshot,
    write_snapshot_archive,
)

pytestmark = pytest.mark.contract
CRLF = "value = '中文'\r\n".encode()


@pytest.mark.skipif(os.name != "nt", reason="Windows path length regression")
def test_native_windows_long_blob_paths(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "file.txt").write_bytes(CRLF)
    snapshot_dir = tmp_path / ("a" * 75) / ("b" * 75) / ("c" * 75) / "snapshot"
    snapshot = create_snapshot(project, snapshot_dir)
    assert load_snapshot(snapshot_dir) == snapshot
    archive = io.BytesIO()
    write_snapshot_archive(snapshot_dir, archive)
    archive.seek(0)
    with tarfile.open(fileobj=archive) as imported:
        assert imported.extractfile("file.txt").read() == CRLF


def directory_record(name, *, next_offset=0, file_id=b"f" * 16):
    encoded = name.encode("utf-16-le")
    record = bytearray(next_offset or 88 + len(encoded))
    struct.pack_into("<I", record, 0, next_offset)
    struct.pack_into("<qqq", record, 24, 10, 12, 1)  # LastWrite, ChangeTime, EndOfFile.
    struct.pack_into("<II", record, 56, 0x20, len(encoded))
    record[72:88] = file_id
    record[88 : 88 + len(encoded)] = encoded
    return record


def test_directory_records_decode_utf16_and_follow_linked_offsets():
    content = directory_record(".", next_offset=96)
    content.extend(directory_record("中文 a.py", next_offset=112))
    content.extend(directory_record("b", file_id=b"b" * 16))
    assert list(directory_entries(bytes(content))) == [
        WindowsEntry("中文 a.py", 0x20, b"f" * 16, 1, 10, 12),
        WindowsEntry("b", 0x20, b"b" * 16, 1, 10, 12),
    ]


@pytest.mark.parametrize(("offset", "value"), [(0, 8), (0, 512), (60, 1), (60, 512)])
def test_directory_records_fail_closed_at_malformed_offsets_or_lengths(offset, value):
    content = directory_record("a.py")
    struct.pack_into("<I", content, offset, value)
    with pytest.raises(OSError, match="INVALID_WINDOWS_DIRECTORY_BUFFER"):
        list(directory_entries(bytes(content)))


@pytest.mark.parametrize(
    "name", ["../outside", "a\\b", "a:stream", "CONIN$.txt", "COM¹.txt", "a ", "a?"]
)
def test_rejects_unsafe_win32_components(name):
    with pytest.raises(ValueError, match="Unsafe Windows path"):
        validate_component(name)


@pytest.mark.parametrize(
    ("directory", "sharing", "kind"), [(False, 1, 0x40), (True, 3, 1), (None, 3, 0)]
)
def test_nt_open_passes_one_relative_name_and_pins_the_handle(directory, sharing, kind):
    reader = WindowsFiles.__new__(WindowsFiles)
    closed = []
    reader.close = closed.append

    def nt_open(
        handle, access, attributes, _io, _allocation, _flags, share, disposition, options, *_
    ):
        values = ctypes.cast(attributes, ctypes.POINTER(_ObjectAttributes)).contents
        name = values.object_name.contents
        assert values.root_directory == 42
        assert values.attributes == 0x1040  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE.
        assert ctypes.string_at(name.buffer, name.length).decode("utf-16-le") == "中文 a.py"
        assert access == {False: 0x100081, True: 0x1000A1, None: 0x100080}[directory]
        assert share == sharing and disposition == 1 and options == 0x200020 | kind
        ctypes.cast(handle, ctypes.POINTER(ctypes.c_void_p)).contents.value = 100
        return 0

    reader.open_relative = nt_open
    with reader.child(42, "中文 a.py", directory=directory) as handle:
        assert handle == 100 and not closed
    assert closed == [100]


class AbsoluteWindowsPath(PureWindowsPath):
    def absolute(self):
        return self


def test_rejects_network_roots_before_opening_any_native_handle():
    reader = WindowsFiles.__new__(WindowsFiles)
    reader.drive_type = lambda _: 4  # DRIVE_REMOTE, even when addressed through a letter.
    for path in (r"\\host\share\project", r"Z:\project"):
        with pytest.raises(WindowsReadUnsupported, match="WINDOWS_LOCAL_DRIVE_REQUIRED"):
            with reader.project(AbsoluteWindowsPath(path)):
                pytest.fail("Remote drive exposed an opened handle")


def test_control_path_resolves_existing_handles_and_checks_missing_components(monkeypatch):
    reader = WindowsFiles.__new__(WindowsFiles)
    opened, closed = [], []
    nodes = {1: "\\\\?\\D:\\", 2: r"\\?\D:\实际目录"}
    reader.drive_type = lambda root: 3 if root == "D:\\" else 4
    reader.open_absolute = lambda *_: 1
    reader.version = lambda handle: node_version(handle, directory=True)
    reader.close = closed.append
    monkeypatch.setattr(windows_files, "Path", AbsoluteWindowsPath)

    @contextmanager
    def open_child(parent, name, *, directory):
        assert directory
        opened.append((parent, name))
        if name != "alias":
            raise FileNotFoundError
        try:
            yield 2
        finally:
            reader.close(2)

    def final_path(handle, result, _, __):
        result.value = nodes[handle]
        return len(result.value)

    reader.child = open_child
    reader.final_path = final_path
    path = AbsoluteWindowsPath(r"D:\alias\new state\nested")
    assert reader.control_path(path) == AbsoluteWindowsPath(r"D:\实际目录\new state\nested")
    assert opened == [(1, "alias"), (2, "new state")] and closed == [2, 1]
    with pytest.raises(FileNotFoundError), reader.project(path):
        pytest.fail("A project path must exist")
    with pytest.raises(ValueError, match="Unsafe Windows path component"):
        reader.control_path(path / "NUL.txt")
    assert opened == [(1, "alias"), (2, "new state")] * 2 and closed == [2, 1] * 2


def node_version(handle, *, directory=False, links=1, size=1, attributes=None):
    if attributes is None:
        attributes = 0x10 if directory else 0x20
    return WindowsVersion(attributes, 123, bytes([handle]) * 16, size, 10, 12, links, directory)


def test_directory_index_can_lag_while_its_opened_identity_stays_current():
    opened = node_version(1, directory=True)
    listed = WindowsEntry("src", opened.attributes, opened.file_id, 0, 5, 6)
    assert opened.matches(listed, opened.volume)
    assert not opened.matches(replace(listed, file_id=b"x" * 16), opened.volume)


class FixtureHandles:
    def __init__(self):
        self.nodes = {1: node_version(1, directory=True)}
        self.children = {1: {}}
        self.content = {}
        self.opened = []
        self.reads = []
        self.positions = {}
        self.rename = None
        self.late_change = None

    def add(self, parent, name, handle, *, raw=None, directory=False, links=1, attributes=None):
        self.nodes[handle] = node_version(
            handle, directory=directory, links=links, size=len(raw or b""), attributes=attributes
        )
        self.children[parent][name] = handle
        if raw is not None:
            self.content[handle] = raw
        if directory:
            self.children[handle] = {}

    @contextmanager
    def project(self, project):
        yield project, 1

    def entries(self, directory):
        for name, handle in self.children[directory].items():
            version = self.nodes[handle]
            yield WindowsEntry(
                name,
                version.attributes,
                version.file_id,
                version.size,
                version.modified,
                version.changed,
            )

    @contextmanager
    def child(self, parent, name, *, directory):
        if name not in self.children[parent]:
            raise FileNotFoundError
        self.opened.append(name)
        handle = self.children[parent][name]
        yield handle if name != self.rename else 33

    def version(self, handle):
        return self.nodes[handle]

    def read(self, handle, size):
        self.reads.append(handle)
        start = self.positions.get(handle, 0)
        value = self.content[handle][start : start + size]
        self.positions[handle] = start + len(value)
        if self.late_change == handle:
            self.nodes[handle] = replace(self.nodes[handle], changed=13)
        return value


def test_snapshot_publishes_only_verified_files_with_shared_archive_bytes(tmp_path, monkeypatch):
    fixture = FixtureHandles()
    fixture.add(1, ".env", 2, raw=b"credential")
    fixture.add(1, "workspace junction", 3, directory=True, attributes=0x410)
    fixture.add(1, "linked.txt", 4, raw=b"hard link", links=2)
    fixture.add(1, "repo", 5, directory=True)
    fixture.add(5, ".git", 6, raw=b"repository pointer")
    fixture.add(1, "CONOUT$.txt", 7, raw=b"device alias")
    fixture.add(1, "src 中文", 8, directory=True)
    fixture.add(8, "file a.py", 9, raw=CRLF)
    monkeypatch.setattr(windows_snapshot, "WindowsFiles", lambda: fixture)
    project = tmp_path / "project"
    output = tmp_path / "state" / "snapshot"
    project.mkdir()
    result = windows_snapshot.create_windows_snapshot(project, output, WorkspaceLimits())
    (entry,) = result.files
    assert entry.path == "src 中文/file a.py" and entry.executable is False
    assert (output / "blobs" / entry.content_hash).read_bytes() == CRLF
    assert {item.path: item.reason for item in result.exclusions} == {
        ".env": "DEFAULT_EXCLUSION",
        "CONOUT$.txt": "UNSUPPORTED_PATH",
        "workspace junction": "UNSUPPORTED_FILE_TYPE",
        "linked.txt": "UNSUPPORTED_FILE_TYPE",
        "repo": "NESTED_REPOSITORY",
    }
    assert set(fixture.reads) == {9}
    assert not {".env", "CONOUT$.txt", "workspace junction"}.intersection(fixture.opened)
    stream = io.BytesIO()
    write_snapshot_archive(output, stream)
    with tarfile.open(fileobj=io.BytesIO(stream.getvalue())) as archive:
        assert archive.extractfile(entry.path).read() == CRLF
        assert archive.getmember(entry.path).mode == 0o644


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("replaced", "SOURCE_CHANGED_DURING_IMPORT"),
        ("edited", "SOURCE_CHANGED_DURING_IMPORT"),
        ("alias", "CASE_OR_TYPE_COLLISION"),
        ("bytes", "CONTENT_SIZE_LIMIT"),
        ("entries", "ENTRY_LIMIT"),
    ],
)
def test_snapshot_failure_cannot_publish_a_manifest(tmp_path, monkeypatch, failure, reason):
    fixture = FixtureHandles()
    fixture.add(1, "a.py", 2, raw=CRLF)
    limits = WorkspaceLimits()
    if failure == "replaced":
        fixture.rename = "a.py"
        fixture.nodes[33] = node_version(33, size=len(CRLF))
    elif failure == "edited":
        fixture.late_change = 2
    elif failure in {"alias", "entries"}:
        fixture.add(1, "A.py", 3, raw=CRLF)
        if failure == "entries":
            limits = WorkspaceLimits(max_entries=1)
    else:
        limits = WorkspaceLimits(max_total_bytes=1)
    monkeypatch.setattr(windows_snapshot, "WindowsFiles", lambda: fixture)
    project = tmp_path / "project"
    project.mkdir()
    output = tmp_path / "snapshot"
    with pytest.raises(WorkspaceError, match=reason):
        windows_snapshot.create_windows_snapshot(project, output, limits)
    assert not (output / "manifest.json").exists()
    if failure == "replaced":
        assert fixture.reads == []


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows file handles")
@pytest.mark.parametrize("through_worker", [False, True])
def test_native_windows_snapshot_and_archive_preserve_original_bytes(tmp_path, through_worker):
    project = tmp_path / "汉字 project"
    nested = project / "child"
    nested.mkdir(parents=True)
    source = nested / "source file.py"
    source.write_bytes(CRLF)
    (project / ".env").write_bytes(b"credential")
    (project / "link.py").hardlink_to(source)
    independent = project / "separate CRLF.py"
    independent.write_bytes(CRLF)
    output = tmp_path / "snapshot"
    if through_worker:
        receipt = asyncio.run(run_job("snapshot", project, output))
        snapshot = load_snapshot(output)
        assert receipt["manifest_hash"] == snapshot.manifest_hash
    else:
        snapshot = create_snapshot(project, output)
    (entry,) = snapshot.files
    assert entry.path == independent.name and entry.content_hash == hashlib.sha256(CRLF).hexdigest()
    assert entry.executable is False
    assert {item.path for item in snapshot.exclusions} == {
        ".env",
        "child/source file.py",
        "link.py",
    }
    archive = io.BytesIO()
    write_snapshot_archive(output, archive)
    with tarfile.open(fileobj=io.BytesIO(archive.getvalue())) as tar:
        assert tar.extractfile(entry.path).read() == CRLF


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows reparse handling")
def test_native_windows_root_and_ancestor_reparse_points_are_refused(tmp_path):
    real = tmp_path / "real"
    (real / "project").mkdir(parents=True)
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink privilege unavailable (winerror={exc.winerror})")
    for candidate in (link, link / "project"):
        with pytest.raises((WorkspaceError, WindowsReparsePoint), match="PROJECT_ROOT_REPARSE"):
            create_snapshot(candidate, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows handle sharing")
def test_native_windows_reader_refuses_a_concurrent_write_handle(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    source = project / "source.py"
    source.write_bytes(CRLF)
    with source.open("r+b"):
        with pytest.raises(OSError, match="WINDOWS_RELATIVE_OPEN_FAILED"):
            create_snapshot(project, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot" / "manifest.json").exists()
