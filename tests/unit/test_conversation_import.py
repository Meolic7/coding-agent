import io
import tarfile

import pytest

from coding_harness.contracts.errors import HarnessError
from coding_harness.runtime.frozen_export import write_conversation_import
from coding_harness.runtime.workspaces import create_snapshot, export_archive


@pytest.mark.unit
def test_followup_merges_pending_files_and_detects_overlapping_host_edits(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "removed").write_bytes(b"original")
    parent = tmp_path / "parent"
    parent.mkdir()
    create_snapshot(project, parent / "snapshot")
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        member = tarfile.TarInfo("draft")
        member.size = 3
        tar.addfile(member, io.BytesIO(b"one"))
    stream.seek(0)
    export_archive(stream, parent / "snapshot", parent / "changes")

    child = tmp_path / "child"
    child.mkdir()
    (project / "unrelated").write_bytes(b"local")
    create_snapshot(project, child / "snapshot")
    archive = child / "import.tar"
    write_conversation_import(child, parent, archive)
    with tarfile.open(archive) as tar:
        assert tar.extractfile("project/draft").read() == b"one"
        assert tar.extractfile("project/unrelated").read() == b"local"
        assert "project/removed" not in tar.getnames()
    assert not (project / "draft").exists()
    assert (project / "removed").exists()

    conflict = tmp_path / "conflict"
    conflict.mkdir()
    (project / "draft").write_bytes(b"user edit")
    create_snapshot(project, conflict / "snapshot")
    with pytest.raises(HarnessError, match="SESSION_FILE_CONFLICT"):
        write_conversation_import(conflict, parent, conflict / "import.tar")
    assert (project / "draft").read_bytes() == b"user edit"
