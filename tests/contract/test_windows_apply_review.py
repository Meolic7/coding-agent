"""Exercise the Windows reader and the trusted review protocol without a Docker daemon."""

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_apply_review import source, sql_facts
from test_windows_snapshot import FixtureHandles
from typer.testing import CliRunner

from coding_harness.applying import prepare, review
from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.windows_project import WindowsProjectReader
from coding_harness.cli.main import app
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.runtime.docker_client import DockerOutput

pytestmark = pytest.mark.contract


def project_handles(*, content=b"old\r\n", links=1):
    files = FixtureHandles()
    files.add(1, "src", 2, directory=True)
    files.add(2, "main.py", 3, raw=content, links=links)
    return files


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("size", "FILE_LIMIT"),
        ("total", "TOTAL_LIMIT"),
        ("entries", "ENTRY_LIMIT"),
        ("hardlink", "TYPE_INVALID"),
        ("directory_reparse", "TYPE_INVALID"),
        ("volume", "CHANGED"),
        ("file_version", "CHANGED"),
        ("directory_version", "CHANGED"),
        ("case", "CASE_COLLISION"),
    ],
)
def test_affected_windows_path_rejects_unsafe_or_changed_evidence(fault, code):
    files = project_handles(links=2 if fault == "hardlink" else 1)
    if fault == "directory_reparse":
        files.nodes[2] = replace(files.nodes[2], attributes=0x410)
    if fault == "volume":
        files.nodes[3] = replace(files.nodes[3], volume=321)
    if fault == "file_version":
        files.late_change = 3
    if fault == "directory_version":
        original_read = files.read

        def changed(handle, length):
            files.nodes[2] = replace(files.nodes[2], changed=555)
            return original_read(handle, length)

        files.read = changed
    if fault == "case":
        files.add(2, "MAIN.py", 4, raw=b"other file")

    reader = WindowsProjectReader(files, 1)
    reader.limits = WorkspaceLimits(
        max_file_bytes=1 if fault == "size" else 100,
        max_total_bytes=1 if fault == "total" else 100,
        max_entries=1 if fault == "entries" else 100,
    )
    with pytest.raises(ApplyReviewRejected, match=f"APPLY_REVIEW_TARGET_{code}$"):
        reader.read("src/main.py")
    if fault not in {"file_version", "directory_version"}:
        assert not files.reads


def test_absent_names_cannot_hide_aliases_or_use_stale_directory_entries():
    files = project_handles()
    original_child = files.child

    def child(parent, name, *, directory):
        return original_child(
            parent, "main.py" if name == "MAIN~1.PY" else name, directory=directory
        )

    files.child = child
    reader = WindowsProjectReader(files, 1)
    assert reader.read("src/absent.py") == (None, 0, None)
    with pytest.raises(ApplyReviewRejected, match="TARGET_CASE_COLLISION"):
        reader.read("src/MAIN~1.PY")
    files.nodes[2] = replace(files.nodes[2], changed=12345)
    with pytest.raises(ApplyReviewRejected, match="TARGET_CHANGED"):
        reader.read("src/absent.py")
    assert not files.reads


@pytest.mark.parametrize("changed_root", [False, True])
async def test_worker_review_binds_canonical_project_and_windows_file_identity(
    tmp_path, monkeypatch, changed_root
):
    state, run, project, _ = source(tmp_path)
    facts = sql_facts(state, run.run_id)
    alias = tmp_path / "project alias"
    files = project_handles()
    files.add(1, "old.txt", 4, raw=b"delete\n")
    selected = []

    @contextmanager
    def open_project(path):
        selected.append(path)
        yield (project, 1) if path == alias else (path, 1)

    files.project = open_project
    monkeypatch.setattr(review, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(review, "WindowsFiles", lambda: files)

    async def work(_, arguments, **kwargs):
        assert arguments[-1] == str(alias) and kwargs["timeout_seconds"] == 30
        result = review.inspect_apply(state, run.run_id, alias)
        payload = {"review": result.model_dump(mode="json"), "review_hash": result.review_hash}
        if changed_root:
            files.nodes[1] = replace(files.nodes[1], file_id=b"z" * 16)
        return DockerOutput(0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(review.BoundedProcess, "call", work)
    if changed_root:
        with pytest.raises(ApplyReviewRejected, match="APPLY_REVIEW_WORKER_BINDING_MISMATCH"):
            await review.review_in_worker(state, run.run_id, alias)
    else:
        result = await review.review_in_worker(state, run.run_id, alias)
        assert result.project_id == content_hash(str(project))
        assert result.status == "REVIEWED_NOT_AUTHORIZED" and result.files_written == 0
        assert all(entry.current_mode is None for entry in result.entries)
        assert {entry.status for entry in result.entries} == {"BASELINE_MATCH_AT_REVIEW"}
    assert selected == [state, alias] * 2 and sql_facts(state, run.run_id) == facts
    assert (project / "src/main.py").read_bytes() == b"old\r\n"


def test_windows_prepare_cannot_persist_a_posix_writer_approval(tmp_path, monkeypatch):
    state, run, project, _ = source(tmp_path)
    before = sql_facts(state, run.run_id)
    monkeypatch.setattr(prepare, "os", SimpleNamespace(name="nt"))
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "prepare-apply",
            run.run_id,
            "--project",
            str(project),
            "--json",
        ],
    )
    assert result.exit_code == 4
    assert json.loads(result.stdout)["error_code"] == "APPLY_PREPARATION_PLATFORM_UNSUPPORTED"
    assert sql_facts(state, run.run_id) == before
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
