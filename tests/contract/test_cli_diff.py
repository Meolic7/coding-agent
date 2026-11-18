"""View committed artifacts using real SQLite, snapshots and patch bytes."""

import io
import json
import os
import tarfile

import pytest
from test_cli_docker import ready, scenario
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.types import Budget, RunStatus, new_id
from coding_harness.core.application import Application
from coding_harness.runtime import diff
from coding_harness.runtime.workspaces import blocked_changeset, create_snapshot, export_archive

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]


def invoke(state, run_id, *, as_json=True):
    arguments = ["--state-dir", str(state), "diff", run_id]
    if as_json:
        arguments.append("--json")
    return CliRunner().invoke(app, arguments)


def fixture_export(tmp_path, store, mode="complete", *, publish=True):
    state = tmp_path / "control"
    project = tmp_path / "source"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\n")
    (project / "z_removed.py").write_bytes(b"old data\n")
    run = Application.initialize_run(store, "fixture", Budget(), "script", "project", "docker")
    store.transition(run.run_id, RunStatus.RUNNING)
    root = state / "runs" / run.run_id
    snapshot = create_snapshot(project, root / "snapshot")
    store.event(
        run.run_id,
        "workspace.prepared",
        {"snapshot_id": snapshot.snapshot_id, "manifest_hash": snapshot.manifest_hash},
    )
    target = root / "changes"
    if mode == "blocked":
        changes = blocked_changeset(root / "snapshot", target, "WORKSPACE_SIZE_LIMIT")
    else:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as output:
            data = b"a" * ((1 << 20) + 10) + b"\n" if mode == "truncated" else b"new\x1b[31m data\n"
            entry = tarfile.TarInfo("code.py")
            if mode == "empty":
                data = b"original\n"
            entry.size = len(data)
            output.addfile(entry, io.BytesIO(data))
            if mode == "empty":
                original = b"old data\n"
                entry = tarfile.TarInfo("z_removed.py")
                entry.size = len(original)
                output.addfile(entry, io.BytesIO(original))
            if mode == "archive":
                link = tarfile.TarInfo("unreadable")
                link.type = tarfile.SYMTYPE
                link.linkname = "elsewhere"
                output.addfile(link)
        archive.seek(0)
        changes = export_archive(archive, root / "snapshot", target)
    if publish:
        store.event(
            run.run_id,
            "workspace.exported",
            {
                "complete": changes.complete,
                "reasons": changes.reasons,
                "changeset_hash": changes.changeset_hash,
            },
        )
    return state, run.run_id, target, changes


def test_diff_view_uses_only_local_artifacts_after_run_and_cleanup(tmp_path, monkeypatch, store):
    state = tmp_path / "control"
    project, script, original = scenario(tmp_path)
    transport = ready(monkeypatch)
    finished = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "run",
            "--project",
            str(project),
            "--task",
            "edit",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert finished.exit_code == 0, finished.output
    key = json.loads(finished.stdout)["run"]["run_id"]
    target = state / "runs" / key / "changes"
    patch = (target / "changes.patch").read_bytes().decode()
    name = f"harness-{key}"
    transport.volume_exists = False
    store.record_cleanup(store.read_run(key), {"volume_name": name})
    assert (project / "code.py").read_text(encoding="utf-8") == original
    project.rename(tmp_path / "moved-project")
    before = list(store.db.iterdump())
    calls = list(transport.calls)
    result = invoke(state, key)
    assert result.exit_code == 0, (result.output, result.exception)
    output = json.loads(result.stdout)
    assert output["status"] == "FROZEN_DIFF" and output["patch"] == patch
    assert output["changeset"] == json.loads((target / "changes.json").read_bytes())
    assert [change["path"] for change in output["changeset"]["changes"]] == ["code.py"]
    assert list(store.db.iterdump()) == before and transport.calls == calls


@pytest.mark.parametrize(
    ("mode", "reason", "paths", "truncated"),
    [
        ("blocked", "WORKSPACE_SIZE_LIMIT", [], False),
        ("archive", "UNSUPPORTED_FILE_TYPE", ["code.py"], False),
        ("truncated", "DIFF_SIZE_LIMIT", ["code.py", "z_removed.py"], True),
    ],
)
def test_incomplete_diff_preserves_reason_and_available_patch(
    tmp_path,
    store,
    mode,
    reason,
    paths,
    truncated,
):
    state, key, target, changes = fixture_export(tmp_path, store, mode)
    result = invoke(state, key)
    assert result.exit_code == 0, (result.output, result.exception)
    report = json.loads(result.stdout)
    assert report["status"] == "INCOMPLETE_DIFF"
    assert report["changeset"] == changes.model_dump()
    assert report["changeset"]["reasons"] == [reason]
    assert report["changeset"]["diff_truncated"] is truncated
    assert [entry["path"] for entry in report["changeset"]["changes"]] == paths
    assert report["patch"] == (target / "changes.patch").read_bytes().decode()
    text = invoke(state, key, as_json=False)
    assert text.exit_code == 0 and "INCOMPLETE_DIFF" in text.stdout and reason in text.stdout


def test_diff_text_escapes_terminal_control_and_json_retains_patch(tmp_path, store):
    state, key, _, _ = fixture_export(tmp_path, store)
    text = invoke(state, key, as_json=False)
    assert text.exit_code == 0 and "\x1b" not in text.stdout
    assert r"\u001b[31m" in text.stdout and "update  code.py" in text.stdout
    structured = invoke(state, key)
    assert structured.exit_code == 0
    assert "\x1b[31m" in json.loads(structured.stdout)["patch"]


def test_empty_frozen_diff_is_distinct_from_missing_export(tmp_path, store):
    state, key, _, _ = fixture_export(tmp_path, store, "empty")
    result = invoke(state, key)
    assert result.exit_code == 0, (result.output, result.exception)
    report = json.loads(result.stdout)
    assert report["status"] == "FROZEN_DIFF" and report["changeset"]["changes"] == []
    assert report["patch"] == ""


@pytest.mark.parametrize(
    "damage", ["patch", "blob", "symlink", "export_event", "prepare_event", "duplicate"]
)
def test_diff_rejects_unverified_artifacts(tmp_path, store, damage):
    state, key, target, changes = fixture_export(tmp_path, store)
    path = target / "changes.patch"
    if damage == "patch":
        path.write_bytes(path.read_bytes() + b"extra")
    elif damage == "blob":
        (target / "blobs" / changes.changes[0].new_hash).write_bytes(b"tampered")
    elif damage == "symlink":
        path.unlink()
        other = tmp_path / "foreign"
        other.write_bytes(b"foreign content")
        path.symlink_to(other)
    elif damage == "duplicate":
        store.event(key, "workspace.exported", {})
    else:
        kind = "workspace.exported" if damage == "export_event" else "workspace.prepared"
        selected = next(event for event in store.events(key) if event.kind == kind)
        field = "changeset_hash" if damage == "export_event" else "manifest_hash"
        updated = selected.model_copy(update={"payload": {**selected.payload, field: "f" * 64}})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (updated.model_dump_json(), key, selected.seq),
        )
    state_before = list(store.db.iterdump())
    result = invoke(state, key)
    assert result.exit_code == 6, (result.output, result.exception)
    error = json.loads(result.stdout)
    code = (
        "DIFF_HISTORY_INVALID"
        if damage == "duplicate"
        else "DIFF_AUDIT_MISMATCH"
        if damage.endswith("_event")
        else "DIFF_ARTIFACT_INVALID"
    )
    assert error == {"status": "DIFF_UNAVAILABLE", "error_code": code}
    assert list(store.db.iterdump()) == state_before


def test_unpublished_files_are_not_displayed(tmp_path, store):
    state, key, _, _ = fixture_export(tmp_path, store, publish=False)
    result = invoke(state, key)
    assert result.exit_code == 6 and json.loads(result.stdout)["error_code"] == "DIFF_NOT_EXPORTED"


def test_worker_receipt_binds_displayed_bytes(tmp_path, monkeypatch, store):
    state, key, _, _ = fixture_export(tmp_path, store)
    job = diff.run_job

    async def changed_patch(*args):
        receipt = await job(*args)
        receipt["diff"]["patch_hash"] = "f" * 64
        return receipt

    monkeypatch.setattr(diff, "run_job", changed_patch)
    result = invoke(state, key)
    assert (
        result.exit_code == 6 and json.loads(result.stdout)["error_code"] == "DIFF_AUDIT_MISMATCH"
    )


def test_missing_or_invalid_run_does_not_create_state(tmp_path):
    state = tmp_path / "missing"
    assert invoke(state, new_id("run")).exit_code == 2
    assert invoke(state, "../outside").exit_code == 2
    assert not state.exists()
