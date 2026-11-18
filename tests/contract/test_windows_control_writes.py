"""Windows publication semantics and native controller receipt operations."""

import ctypes
import os
from dataclasses import replace

import pytest

from coding_harness.contracts.recovery import CapturedResult
from coding_harness.contracts.types import ExecutionIdentity, ToolResult
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime import windows_files
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.runtime.windows_files import WindowsFiles, WindowsVersion

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("failure", [None, "write", "flush", "target_exists", "linked"])
def test_control_publication_flushes_and_renames_only_its_staging_handle(failure):
    native = WindowsFiles.__new__(WindowsFiles)
    work = []
    written = bytearray()
    data = b"a" * 65536 + b"\x00\xff\r\n"
    target = "证据 🌐.json"
    root = WindowsVersion(0x10, 9, b"d" * 16, 0, 0, 0, 1, True)
    leaf = WindowsVersion(0x20, 9, b"f" * 16, 0, 0, 0, 2 if failure == "linked" else 1, False)

    def open_relative(handle, access, attributes, _, size, flags, share, disposition, options, *ea):
        info = ctypes.cast(attributes, ctypes.POINTER(windows_files._ObjectAttributes)).contents
        name = info.object_name.contents
        staging = ctypes.string_at(name.buffer, name.length).decode("utf-16-le")
        assert info.root_directory == 20 and info.attributes == 0x1040
        assert staging.startswith("pending_") and len(staging) == 40
        assert (access, size, flags, share, disposition, options, ea) == (
            0x40110080,
            None,
            0,
            0,
            2,
            0x200060,
            (None, 0),
        )
        ctypes.cast(handle, ctypes.POINTER(ctypes.c_void_p))[0] = 21
        work.append("create")
        return 0

    def write(handle, chunk, size, count, overlapped):
        assert handle == 21 and 0 < size == len(chunk) <= 65536 and overlapped is None
        work.append("write")
        # Simulate a short successful write on the first block.
        n = min(size, 65535) if failure != "write" else 0
        written.extend(chunk[:n])
        ctypes.cast(count, ctypes.POINTER(ctypes.c_uint32))[0] = n
        return 1

    def flush(handle):
        assert handle == 21 and written == data
        work.append("flush")
        return int(failure != "flush")

    def set_information(handle, _, buffer, length, kind):
        assert handle == 21
        if kind == 13:
            assert length == 1 and ctypes.string_at(buffer, length) == b"\x01"
            work.append("delete")
            return 0
        assert kind == 10
        info = windows_files._RenameInformation.from_buffer(buffer)
        raw = target.encode("utf-16-le")
        offset = windows_files._RenameInformation.name.offset
        assert info.flags == 0 and info.root_directory is None and info.name_length == len(raw)
        assert length >= ctypes.sizeof(windows_files._RenameInformation) + len(raw)
        assert bytes(buffer)[offset : offset + len(raw)] == raw
        work.append("rename")
        return -1073741771 if failure == "target_exists" else 0  # STATUS_OBJECT_NAME_COLLISION

    native.open_relative = open_relative
    native.version = {20: root, 21: leaf}.__getitem__
    native.write_file = write
    native.flush_file = flush
    native.set_information = set_information
    native.to_winerror = {-1073741771: 183}.__getitem__
    native.close = lambda handle: work.append(f"close {handle}")

    if failure is None:
        native.write_new(20, target, data)
        assert work == ["create", "write", "write", "flush", "rename", "close 21"]
    else:
        error, match, steps = {
            "write": (OSError, "WRITE_FAILED", ["write"]),
            "flush": (OSError, "FLUSH_FAILED", ["write", "write", "flush"]),
            "target_exists": (
                FileExistsError,
                "ENTRY_EXISTS",
                ["write", "write", "flush", "rename"],
            ),
            "linked": (OSError, "TYPE_INVALID", []),
        }[failure]
        with pytest.raises(error, match=match):
            native.write_new(20, target, data)
        assert work == ["create", *steps, "delete", "close 21"]


def test_unsafe_destination_is_rejected_before_native_creation():
    native = WindowsFiles.__new__(WindowsFiles)
    with pytest.raises(ValueError, match="Unsafe Windows path component"):
        native.write_new(20, r"nested\run-setup.json", b"private")


@pytest.mark.parametrize("fault", [None, "changed", "volume"])
def test_move_keeps_an_exclusive_source_handle_and_never_replaces_destination(fault):
    native = WindowsFiles.__new__(WindowsFiles)
    root = WindowsVersion(0x10, 1, b"r" * 16, 0, 1, 1, 1, True)
    leaf = WindowsVersion(0x20, 1, b"f" * 16, 4, 1, 1, 1, False)
    versions = {10: root, 11: leaf, 20: replace(root, volume=2 if fault == "volume" else 1)}
    events = []
    native.version = versions.__getitem__
    native.close = lambda handle: events.append(("close", handle))

    def opened(out, access, attributes, _, size, flags, share, mode, options, *ea):
        info = ctypes.cast(attributes, ctypes.POINTER(windows_files._ObjectAttributes)).contents
        assert info.root_directory == 10 and info.attributes == 0x1040
        assert (access, share, mode, options) == (0x110081, 0, 1, 0x200060)
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = 11
        return 0

    def rename(handle, _, buffer, length, kind):
        assert kind == 10 and handle == 11
        info = windows_files._RenameInformation.from_buffer(buffer)
        assert info.root_directory == 20 and info.flags == 0
        start = windows_files._RenameInformation.name.offset
        assert bytes(buffer)[start : start + info.name_length].decode("utf-16-le") == "original"
        events.append(("rename", handle))
        return 0

    native.open_relative = opened
    native.set_information = rename
    with native.movable_file(10, "source.txt") as handle:
        if fault is None:
            native.move_file(10, handle, leaf, 20, "original")
        else:
            if fault == "changed":
                versions[11] = replace(leaf, changed=99)
            with pytest.raises(OSError, match="SOURCE_CHANGED|TYPE_INVALID"):
                native.move_file(10, handle, leaf, 20, "original")
    assert events == ([("rename", 11)] if fault is None else []) + [("close", 11)]


def test_busy_windows_project_mutex_does_not_release_another_writer():
    native = WindowsFiles.__new__(WindowsFiles)
    events = []
    identity = "1" * 64

    def create(_, owned, name):
        assert owned == 0 and name == "Global\\CodingHarnessApply-" + identity
        return 25

    native.create_mutex = create
    native.wait_mutex = lambda *_: 258
    native.release_mutex = lambda _: pytest.fail("A busy mutex did not belong to this writer")
    native.close = events.append
    with pytest.raises(BlockingIOError, match="WINDOWS_PROJECT_LOCK_BUSY"):
        with native.project_lock(identity):
            pytest.fail("A busy mutex was acquired")
    assert events == [25]


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows control files and receipts")
def test_native_receipts_do_not_overwrite_or_remove_linked_files(tmp_path):
    identity = ExecutionIdentity(
        backend="docker",
        run_id="run_" + "1" * 32,
        attempt_id="attempt_" + "2" * 32,
        execution_id="3" * 64,
        container_name="harness-test",
    )
    receipt = CapturedResult(
        identity=identity,
        arguments_hash="4" * 64,
        result=ToolResult(status="succeeded", tool_call_id="call_fixture"),
    )
    run = tmp_path / identity.run_id
    run.mkdir()
    capture = DockerResultCapture(tmp_path)
    path = run / f"result-{identity.attempt_id}.json"
    data = b"first owner\r\n\x00\xff"
    with EvaluationDirectory(run) as control:
        control.write_new("保留 🌐.bin", data)
        assert control.read_relative("保留 🌐.bin", len(data)) == data
    assert capture.save(receipt) and capture.read(identity) == receipt
    assert capture.save(receipt.model_copy(update={"arguments_hash": "5" * 64})) is False
    assert capture.read(identity) == receipt
    assert sorted(p.name for p in run.iterdir()) == sorted([path.name, "保留 🌐.bin"])

    canary = tmp_path / "existing.bin"
    os.link(path, canary)
    capture.discard(identity)
    assert path.read_bytes() == canary.read_bytes() and capture.read(identity) is None
    canary.unlink()
    capture.discard(identity)
    assert not path.exists() and (run / "保留 🌐.bin").read_bytes() == data
