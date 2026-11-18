"""Verify transaction order, rollback behavior, and the native retained-file exchange."""

import ctypes
import hashlib
import os
import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest

from coding_harness.runtime.windows_atomic import (
    WindowsAtomicReplace,
    WindowsReplaceConflict,
    WindowsReplaceSource,
    WindowsReplaceUnsupported,
)
from coding_harness.runtime.windows_files import WindowsFiles, WindowsVersion

pytestmark = pytest.mark.contract
VOLUME_PATH = "\\\\?\\Volume{01234567-89ab-cdef-0123-456789abcdef}\\"


class Call:
    def __init__(self, function):
        self.function = function

    def __call__(self, *args):
        return self.function(*args)


class Transactions:
    def __init__(self):
        self.events = []
        self.handles = {}
        self.directories = {1: VOLUME_PATH + "project", 2: VOLUME_PATH + "project\\retained"}
        self.target = self.directories[1] + "\\target.txt"
        self.candidate = self.directories[2] + "\\candidate.txt"
        self.backup = self.directories[2] + "\\original.txt"
        self.node = {
            self.target: (self.file_version(10, 3), b"old"),
            self.candidate: (self.file_version(11, 3), b"new"),
        }
        self.pending = None
        self.transacted = True
        self.commit_ok = True
        self.corrupt_after_move = False
        self.has_stream = False
        self.unnamed_stream = False
        self.changed_security = False
        self.security = None

    @staticmethod
    def file_version(index, size, *, directory=False):
        return WindowsVersion(
            16 if directory else 32, 42, bytes([index]) * 16, size, 1, 1, 1, directory
        )

    def libraries(self, library, *, use_last_error):
        assert use_last_error
        return {
            "kernel32.dll": SimpleNamespace(
                GetVolumeInformationByHandleW=Call(self.volume_info),
                CreateFileTransactedW=Call(self.open_transacted),
                MoveFileTransactedW=Call(self.move),
                LocalFree=Call(self.free_security),
            ),
            "ktmw32.dll": SimpleNamespace(
                CreateTransaction=Call(self.begin),
                CommitTransaction=Call(self.commit),
                RollbackTransaction=Call(self.rollback),
            ),
            "advapi32.dll": SimpleNamespace(
                GetSecurityInfo=Call(self.security_info),
                GetSecurityDescriptorLength=Call(self.security_length),
            ),
        }[library]

    def info(self, handle, kind, buffer, length):
        assert handle == 8 and kind == 7 and length == 256
        name = b"" if self.unnamed_stream else "::$DATA".encode("utf-16-le")
        buffer.raw = struct.pack("<IIqq", 40 if self.has_stream else 0, len(name), 3, 3) + name
        return True

    def security_info(self, handle, kind, flags, owner, group, dacl, sacl, descriptor):
        assert (handle, kind, flags, owner, group, dacl, sacl) == (
            8,
            1,
            0x17,
            None,
            None,
            None,
            None,
        )
        assert self.security is None
        different = self.changed_security and self.version(handle).file_id[0] == 11
        self.security = ctypes.create_string_buffer(b"new ACL" if different else b"old ACL")
        ctypes.cast(descriptor, ctypes.POINTER(ctypes.c_void_p)).contents.value = ctypes.addressof(
            self.security
        )
        return 0

    def security_length(self, descriptor):
        assert descriptor.value == ctypes.addressof(self.security)
        return len(self.security)

    def free_security(self, descriptor):
        assert descriptor.value == ctypes.addressof(self.security)
        self.security = None

    def version(self, handle):
        if handle in self.directories:
            return self.file_version(handle, 0, directory=True)
        return self.handles[handle][0]

    def read(self, handle, length):
        version, contents = self.handles[handle]
        self.handles[handle] = (version, contents[length:])
        return contents[:length]

    def close(self, handle):
        if handle == 7:
            self.events.append("transaction-closed")
            self.pending = None
        else:
            self.handles.pop(handle)

    def final_path(self, directory, buffer, size, flags):
        assert size == 32768 and flags == 1
        buffer.value = self.directories[directory]
        return len(buffer.value)

    def volume_info(self, handle, label, label_size, serial, limit, flags, name, name_size):
        assert handle == 1
        assert (label, label_size, serial, limit, name, name_size) == (None, 0, None, None, None, 0)
        ctypes.cast(flags, ctypes.POINTER(ctypes.c_uint32)).contents.value = (
            0x00200000 if self.transacted else 0
        )
        return True

    def begin(self, *args):
        assert args == (None, None, 0, 0, 0, 0, None) and self.pending is None
        self.pending = self.node.copy()
        self.events.append("begin")
        return 7

    def open_transacted(
        self, path, access, share, sa, creation, flags, template, transaction, *tail
    ):
        assert (share, sa, creation, flags, template, transaction, tail) == (
            7,
            None,
            3,
            0x00200000,
            None,
            7,
            (None, None),
        )
        self.events.append((path, "lock" if access & 0x40000000 else "read"))
        if path not in self.pending:
            return ctypes.c_void_p(-1).value
        self.handles[8] = self.pending[path]
        return 8

    def move(self, source, destination, progress, data, flags, transaction):
        assert (progress, data, flags, transaction) == (None, None, 0, 7)
        assert not self.handles
        self.events.append((source, destination))
        if destination in self.pending:
            return False
        version, contents = self.pending.pop(source)
        if self.corrupt_after_move and destination == self.backup:
            contents = b"bad"
        self.pending[destination] = (replace(version, changed=2), contents)
        return True

    def commit(self, handle):
        assert handle == 7 and not self.handles
        self.events.append("commit")
        if self.commit_ok:
            self.node = self.pending
        return self.commit_ok

    def rollback(self, handle):
        assert handle == 7 and not self.handles
        self.events.append("rollback")
        return True


@pytest.fixture
def transactions(monkeypatch):
    files = Transactions()
    monkeypatch.setattr(ctypes, "WinDLL", files.libraries, raising=False)
    return files


def source(parent, name, version, data):
    return WindowsReplaceSource(parent, name, version, hashlib.sha256(data).hexdigest())


def exchange(transactions):
    operation = WindowsAtomicReplace(transactions)
    return operation.exchange(
        source(1, "target.txt", transactions.file_version(10, 3), b"old"),
        source(2, "candidate.txt", transactions.file_version(11, 3), b"new"),
        2,
        "original.txt",
    )


def test_replace_locks_known_versions_and_commits_both_exclusive_moves(transactions):
    files = transactions
    installed, retained = exchange(files)
    assert installed.file_id == bytes([11]) * 16 and retained.file_id == bytes([10]) * 16
    assert files.events == [
        "begin",
        (files.target, "lock"),
        (files.candidate, "lock"),
        (files.target, files.backup),
        (files.candidate, files.target),
        (files.target, "read"),
        (files.backup, "read"),
        "commit",
        "transaction-closed",
    ]
    assert files.node == {files.target: (installed, b"new"), files.backup: (retained, b"old")}


@pytest.mark.parametrize(
    "failure", ["version", "collision", "corrupted_capture", "commit", "acl", "stream"]
)
def test_replace_rolls_back_failed_checks_and_preserves_names(transactions, failure):
    files = transactions
    if failure == "version":
        files.node[files.target] = (files.file_version(12, 3), b"old")
    elif failure == "collision":
        files.node[files.backup] = (files.file_version(13, 4), b"user")
    elif failure == "corrupted_capture":
        files.corrupt_after_move = True
    elif failure == "commit":
        files.commit_ok = False
    elif failure == "acl":
        files.changed_security = True
    elif failure == "stream":
        files.has_stream = True
    before = files.node.copy()
    error = OSError if failure == "commit" else WindowsReplaceConflict
    with pytest.raises(error, match="^WINDOWS_REPLACEMENT_"):
        exchange(files)
    assert files.node == before
    assert files.security is None
    assert files.events[-2:] == ["rollback", "transaction-closed"]
    assert ("commit" in files.events) is (failure == "commit")


def test_replace_requires_transaction_capable_pinned_volume(transactions):
    transactions.transacted = False
    with pytest.raises(WindowsReplaceUnsupported, match="WINDOWS_ATOMIC_REPLACE_UNSUPPORTED"):
        exchange(transactions)
    assert transactions.events == []


def test_replace_accepts_the_unnamed_default_stream_representation(transactions):
    transactions.unnamed_stream = True
    exchange(transactions)
    assert transactions.node[transactions.target][1] == b"new"
    assert transactions.node[transactions.backup][1] == b"old"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows transactional replacement")
def test_native_move_replaces_file_and_retains_original_identity(tmp_path):
    target = tmp_path / "本地 target.txt"
    target.write_bytes(b"old\r\n")
    namespace = tmp_path / "retained"
    namespace.mkdir()
    candidate = namespace / "candidate.txt"
    candidate.write_bytes(b"new\r\n")
    files = WindowsFiles()
    with (
        files.project(tmp_path) as (_, root),
        files.child(root, namespace.name, directory=True) as slot,
    ):
        with files.child(root, target.name, directory=False) as handle:
            original = source(root, target.name, files.version(handle), b"old\r\n")
        with files.child(slot, candidate.name, directory=False) as handle:
            staged = source(slot, candidate.name, files.version(handle), b"new\r\n")
        installed, retained = WindowsAtomicReplace(files).exchange(
            original, staged, slot, "backup.txt"
        )
        with files.child(root, target.name, directory=False) as handle:
            assert files.version(handle).file_id == installed.file_id == staged.version.file_id
        with files.child(slot, "backup.txt", directory=False) as handle:
            assert files.version(handle).file_id == retained.file_id == original.version.file_id
    assert target.read_bytes() == b"new\r\n"
    assert (namespace / "backup.txt").read_bytes() == b"old\r\n"
    assert not candidate.exists()
