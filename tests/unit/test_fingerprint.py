"""Trusted scanner reads inert fixture bytes; it never imports or executes the target files."""

import hashlib
import os

import pytest
from pydantic import ValidationError

from coding_harness.contracts.workspace import FingerprintLimits, WorkspaceFingerprint
from coding_harness.runtime.fingerprint import fingerprint_workspace
from coding_harness.runtime.workspaces import WorkspaceError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX descriptor scanner"),
]


def tree(tmp_path):
    root = tmp_path / "workspace"
    (root / "目录 空格").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "目录 空格/data.bin").write_bytes(b"\xff\x00\r\n")
    (root / "module.py").write_bytes(b"raise RuntimeError('must never import project')\n")
    return root


def test_fingerprint_is_repeatable_bounded_and_does_not_execute_or_disclose_content(tmp_path):
    root = tree(tmp_path)
    before = {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }
    first = fingerprint_workspace(root)
    assert first == fingerprint_workspace(root)
    assert first.bytes == sum(map(len, before.values())) and first.entries == 4 and first.files == 2
    assert (
        "must never import" not in first.model_dump_json()
        and "module.py" not in first.model_dump_json()
    )
    assert {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    } == before


@pytest.mark.parametrize(
    "change", ["content", "add", "delete", "rename", "file_mode", "dir_mode", "empty_dir", "mtime"]
)
def test_material_file_directory_and_metadata_changes_invalidate_fingerprint(tmp_path, change):
    root = tree(tmp_path)
    first = fingerprint_workspace(root)
    path = root / "module.py"
    if change == "content":
        path.write_bytes(b"# changed\n")
    elif change == "add":
        (root / "added").write_bytes(b"new")
    elif change == "delete":
        path.unlink()
    elif change == "rename":
        path.rename(root / "renamed.py")
    elif change == "file_mode":
        path.chmod(0o755)
    elif change == "dir_mode":
        (root / "empty").chmod(0o700)
    elif change == "empty_dir":
        (root / "new-empty").mkdir()
    else:
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000))
    assert fingerprint_workspace(root).manifest_hash != first.manifest_hash


@pytest.mark.parametrize("link", ["file", "directory", "hardlink", "fifo", "root"])
def test_links_special_files_and_root_links_are_rejected_without_reading_outside(tmp_path, link):
    root = tree(tmp_path)
    canary = tmp_path / "outside"
    canary.write_bytes(b"SECRET_CANARY")
    if link == "file":
        (root / "link").symlink_to(canary)
    elif link == "directory":
        (root / "link").symlink_to(tmp_path, target_is_directory=True)
    elif link == "hardlink":
        os.link(canary, root / "link")
    elif link == "fifo":
        os.mkfifo(root / "pipe")
    else:
        alias = tmp_path / "root-link"
        alias.symlink_to(root, target_is_directory=True)
        root = alias
    with pytest.raises((WorkspaceError, OSError)):
        fingerprint_workspace(root)
    assert canary.read_bytes() == b"SECRET_CANARY"


def test_byte_and_total_enumeration_limits_are_enforced(tmp_path):
    root = tree(tmp_path)
    with pytest.raises(WorkspaceError, match="BYTE_LIMIT"):
        fingerprint_workspace(root, FingerprintLimits(max_total_bytes=2))
    with pytest.raises(WorkspaceError, match="ENTRY_LIMIT"):
        fingerprint_workspace(root, FingerprintLimits(max_entries=1))


def test_case_and_control_paths_do_not_enter_an_approval_manifest(tmp_path):
    root = tree(tmp_path)
    (root / "Module.py").write_bytes(b"collision")
    with pytest.raises(WorkspaceError, match="COLLISION"):
        fingerprint_workspace(root)
    (root / "Module.py").unlink()
    (root / ".git").mkdir()
    with pytest.raises(ValueError):
        fingerprint_workspace(root)


def test_growth_during_read_is_rejected_before_returning_a_partial_digest(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "file"
    path.write_bytes(b"before")
    original = hashlib.sha256

    class GrowingHash:
        def __init__(self):
            self.digest = original()

        def update(self, data):
            self.digest.update(data)
            path.write_bytes(b"longer replacement")

        def hexdigest(self):
            return self.digest.hexdigest()

    monkeypatch.setattr("coding_harness.runtime.fingerprint.hashlib.sha256", GrowingHash)
    with pytest.raises(WorkspaceError, match="CHANGED_DURING_SCAN"):
        fingerprint_workspace(root)


def test_second_pass_detects_changes_to_an_already_hashed_file(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (root / "first").write_bytes(b"first")
    (root / "second").write_bytes(b"second")
    original = os.scandir
    calls = 0

    def change_before_verify(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            (root / "first").write_bytes(b"late modification")
        return original(fd)

    monkeypatch.setattr("coding_harness.runtime.fingerprint.os.scandir", change_before_verify)
    # Monkeypatch preserves the advertised descriptor capability for this injected race.
    monkeypatch.setattr(os, "supports_fd", {*os.supports_fd, change_before_verify})
    with pytest.raises(WorkspaceError, match="CHANGED_DURING_SCAN"):
        fingerprint_workspace(root)


@pytest.mark.parametrize(
    "updates",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"bytes": True},
        {"files": 2, "entries": 1},
        {"bytes": 1, "files": 0},
        {"entries": 10001},
    ],
)
def test_protocol_rejects_inconsistent_or_unsupported_claims(updates):
    with pytest.raises(ValidationError):
        WorkspaceFingerprint.model_validate(
            {"manifest_hash": "0" * 64, "bytes": 0, "files": 0, "entries": 0, **updates}
        )
