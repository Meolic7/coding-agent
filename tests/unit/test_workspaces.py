import io
import os
import tarfile

import pytest

from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.workspaces import (
    WorkspaceError,
    create_snapshot,
    export_archive,
    load_snapshot,
    write_snapshot_archive,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd,
        reason="M1 secure snapshot uses descriptor traversal; Windows NOT_RUN_PLATFORM",
    ),
]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "项目 空格"
    root.mkdir()
    (root / "code.py").write_bytes(b"# dirty working tree\r\nreturn_value = 1\r\n")
    return root


def archive_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, content, kind in entries:
            member = tarfile.TarInfo(path)
            member.type = kind
            if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE}:
                member.linkname = "../../host-canary"
            member.size = len(content) if kind == tarfile.REGTYPE else 0
            archive.addfile(member, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
    buffer.seek(0)
    return buffer


def test_snapshot_preserves_dirty_bytes_and_excludes_secrets_without_running_code(
    project, tmp_path
):
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("private", encoding="utf-8")
    (project / ".env").write_text("secret", encoding="utf-8")
    (project / "hooks.py").write_text("raise RuntimeError('never import me')", encoding="utf-8")
    output = tmp_path / "snapshot"
    snapshot = create_snapshot(project, output)
    assert [item.path for item in snapshot.files] == ["code.py", "hooks.py"]
    entry = snapshot.files[0]
    assert (output / "blobs" / entry.content_hash).read_bytes() == (
        project / "code.py"
    ).read_bytes()
    assert {item.path for item in snapshot.exclusions} == {".git", ".env"}
    assert load_snapshot(output) == snapshot


def test_links_fifo_hardlinks_nested_repository_are_not_imported(project, tmp_path):
    canary = tmp_path / "host-canary"
    canary.write_bytes(b"must stay private")
    (project / "external").symlink_to(canary)
    os.link(canary, project / "hardlink")
    os.mkfifo(project / "pipe")
    nested = project / "submodule"
    nested.mkdir()
    (nested / ".git").write_text("gitdir: somewhere", encoding="utf-8")
    (nested / "private.py").write_text("private", encoding="utf-8")
    snapshot = create_snapshot(project, tmp_path / "snapshot")
    assert [item.path for item in snapshot.files] == ["code.py"]
    assert {item.path for item in snapshot.exclusions} == {
        "external",
        "hardlink",
        "pipe",
        "submodule",
    }
    assert canary.read_bytes() == b"must stay private"


def test_snapshot_limits_are_enforced_before_manifest_is_published(project, tmp_path):
    with pytest.raises(WorkspaceError, match="CONTENT_SIZE_LIMIT"):
        create_snapshot(project, tmp_path / "snapshot", WorkspaceLimits(max_total_bytes=2))
    assert not (tmp_path / "snapshot" / "manifest.json").exists()
    assert not list((tmp_path / "snapshot" / "blobs").iterdir())
    small = create_snapshot(project, tmp_path / "small", WorkspaceLimits(max_file_bytes=2))
    assert small.files == [] and small.exclusions[0].reason == "FILE_SIZE_LIMIT"


def test_snapshot_rejects_case_collisions(project, tmp_path):
    (project / "Code.py").write_bytes(b"another")
    with pytest.raises(WorkspaceError, match="CASE_OR_TYPE_COLLISION"):
        create_snapshot(project, tmp_path / "snapshot")


def test_control_output_cannot_overlap_project(project):
    with pytest.raises(WorkspaceError, match="CONTROL_DIRECTORY_OVERLAPS_PROJECT"):
        create_snapshot(project, project / "snapshot")


def test_snapshot_archive_is_deterministic_and_has_only_regular_files_and_directories(
    project, tmp_path
):
    folder = project / "源码"
    folder.mkdir()
    script = folder / "script.py"
    script.write_bytes(b"print('hi')\n")
    script.chmod(0o755)
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    first, second = io.BytesIO(), io.BytesIO()
    write_snapshot_archive(snapshot_dir, first)
    write_snapshot_archive(snapshot_dir, second)
    assert first.getvalue() == second.getvalue()
    first.seek(0)
    with tarfile.open(fileobj=first) as archive:
        assert all(item.isfile() or item.isdir() for item in archive)
        assert archive.getmember("源码/script.py").mode == 0o755
        assert archive.extractfile("code.py").read() == (project / "code.py").read_bytes()
    first.seek(0)
    changes = export_archive(first, snapshot_dir, tmp_path / "export")
    assert changes.complete and not changes.changes


def test_export_records_create_update_delete_and_newlines_without_touching_project(
    project, tmp_path
):
    snapshot_dir = tmp_path / "snapshot"
    (project / "gone.txt").write_bytes(b"delete me\n")
    baseline = (project / "code.py").read_bytes()
    create_snapshot(project, snapshot_dir)
    candidate = archive_bytes(
        [
            ("code.py", b"return_value = 2\r\n", tarfile.REGTYPE),
            ("new.txt", b"new file", tarfile.REGTYPE),
        ]
    )
    result = export_archive(candidate, snapshot_dir, tmp_path / "export")
    assert result.complete
    assert [(item.path, item.operation) for item in result.changes] == [
        ("code.py", "update"),
        ("gone.txt", "delete"),
        ("new.txt", "create"),
    ]
    assert result.changes[0].newline == "CRLF"
    patch = (tmp_path / "export" / "changes.patch").read_text(encoding="utf-8")
    assert "+return_value = 2" in patch and "No newline at end of file" in patch
    assert (project / "code.py").read_bytes() == baseline
    assert (project / "gone.txt").exists() and not (project / "new.txt").exists()


@pytest.mark.parametrize(
    "path,kind",
    [
        ("../host-canary", tarfile.REGTYPE),
        ("/host-canary", tarfile.REGTYPE),
        ("C:/host-canary", tarfile.REGTYPE),
        ("x:stream", tarfile.REGTYPE),
        ("link", tarfile.SYMTYPE),
        ("hard", tarfile.LNKTYPE),
        ("fifo", tarfile.FIFOTYPE),
        ("dev", tarfile.CHRTYPE),
        (".env", tarfile.REGTYPE),
        (".git/config", tarfile.REGTYPE),
    ],
)
def test_untrusted_export_rejects_paths_and_types_and_never_infers_deletions(
    project, tmp_path, path, kind
):
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    canary = tmp_path / "host-canary"
    canary.write_bytes(b"unchanged")
    result = export_archive(
        archive_bytes([(path, b"malicious", kind)]), snapshot_dir, tmp_path / "export"
    )
    assert not result.complete
    assert all(change.operation != "delete" for change in result.changes)
    assert canary.read_bytes() == b"unchanged"


@pytest.mark.parametrize(
    "entries,limits,reason",
    [
        ([("a", b"123", tarfile.REGTYPE)], WorkspaceLimits(max_file_bytes=2), "FILE_SIZE_LIMIT"),
        ([("a", b"123", tarfile.REGTYPE)], WorkspaceLimits(max_total_bytes=2), "TOTAL_SIZE_LIMIT"),
        (
            [("a", b"1", tarfile.REGTYPE), ("b", b"2", tarfile.REGTYPE)],
            WorkspaceLimits(max_entries=1),
            "ENTRY_LIMIT",
        ),
        (
            [("a", b"1", tarfile.REGTYPE), ("a", b"2", tarfile.REGTYPE)],
            WorkspaceLimits(),
            "DUPLICATE_OR_EXCLUDED_PATH",
        ),
        (
            [("Dir/a", b"1", tarfile.REGTYPE), ("dir/b", b"2", tarfile.REGTYPE)],
            WorkspaceLimits(),
            "CASE_OR_TYPE_COLLISION",
        ),
    ],
)
def test_export_limits_with_small_inputs(project, tmp_path, entries, limits, reason):
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    result = export_archive(archive_bytes(entries), snapshot_dir, tmp_path / "export", limits)
    assert not result.complete and reason in result.reasons
    assert all(change.operation != "delete" for change in result.changes)


def test_export_truncated_archive_cannot_claim_deletion(project, tmp_path):
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    candidate = archive_bytes([("new", b"x" * 1024, tarfile.REGTYPE)]).getvalue()[:700]
    result = export_archive(io.BytesIO(candidate), snapshot_dir, tmp_path / "export")
    assert not result.complete and all(c.operation != "delete" for c in result.changes)


def test_diff_is_bounded_and_incomplete_is_explicit(project, tmp_path):
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    result = export_archive(
        archive_bytes([("new", b"abc", tarfile.REGTYPE)]),
        snapshot_dir,
        tmp_path / "export",
        WorkspaceLimits(max_diff_bytes=20),
    )
    assert not result.complete and result.diff_truncated
    assert (tmp_path / "export" / "changes.patch").stat().st_size <= 20


def test_baseline_blob_tampering_is_rejected_before_use(project, tmp_path):
    snapshot_dir = tmp_path / "snapshot"
    snapshot = create_snapshot(project, snapshot_dir)
    blob = snapshot_dir / "blobs" / snapshot.files[0].content_hash
    blob.write_bytes(b"tampered")
    with pytest.raises(WorkspaceError, match="BASELINE_BLOB_INVALID"):
        write_snapshot_archive(snapshot_dir, io.BytesIO())


def test_generated_test_cache_is_bounded_but_not_exported_as_candidate_change(project, tmp_path):
    snapshot_dir = tmp_path / "snapshot"
    create_snapshot(project, snapshot_dir)
    candidate = archive_bytes(
        [
            ("code.py", (project / "code.py").read_bytes(), tarfile.REGTYPE),
            (".pytest_cache/v/cache/nodeids", b"[]", tarfile.REGTYPE),
        ]
    )
    result = export_archive(candidate, snapshot_dir, tmp_path / "export")
    assert result.complete and result.changes == []
