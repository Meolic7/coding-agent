"""Real trusted byte readers and synthetic source audits; never executes target modules."""

import asyncio
import io
import json
import os
import tarfile

import pytest
from typer.testing import CliRunner

from coding_harness.applying.project import ApplyReviewRejected, ProjectReader
from coding_harness.applying.review import inspect_apply, review_in_worker
from coding_harness.cli.main import app
from coding_harness.contracts.types import Budget, RunStatus, content_hash
from coding_harness.contracts.workspace import WorkspaceLimits
from coding_harness.core.application import Application
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.workspaces import create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.name != "nt" and os.open not in os.supports_dir_fd,
        reason="A secure project reader is required",
    ),
]


def source(tmp_path, *, original=None, proposed=None, mode=False, status=RunStatus.COMPLETED):
    original = (
        original if original is not None else {"src/main.py": b"old\r\n", "old.txt": b"delete\n"}
    )
    proposed = (
        proposed if proposed is not None else {"src/main.py": b"new\r\n", "new.txt": b"create\n"}
    )
    project, state = tmp_path / "project 中文 space", tmp_path / "state"
    project.mkdir()
    project = project.resolve(strict=True)
    for name, data in original.items():
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    store = SQLiteStore(state / "state.sqlite3")
    run = Application.initialize_run(
        store,
        "Synthetic review source",
        Budget(),
        content_hash("script"),
        content_hash(str(project)),
        "docker",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    root = state / "runs" / run.run_id
    snapshot = create_snapshot(project, root / "snapshot")
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, data in proposed.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o755 if mode else 0o644
            archive.addfile(entry, io.BytesIO(data))
    raw.seek(0)
    changes = export_archive(raw, root / "snapshot", root / "changes")
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": "sha256:" + "1" * 64,
        },
    )
    store.event(
        run.run_id,
        "workspace.exported",
        {
            "complete": changes.complete,
            "reasons": changes.reasons,
            "changeset_hash": changes.changeset_hash,
        },
    )
    store.transition(run.run_id, status)
    store.close()
    return state, run, project, root


def sql_facts(state, run_id):
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return (
            store.read_run(run_id),
            store.messages(run_id),
            store.events(run_id),
            store.usages(run_id),
        )
    finally:
        store.close()


async def test_worker_observes_create_update_delete_without_changing_project_or_source(tmp_path):
    state, run, project, _ = source(tmp_path)
    (project / "unrelated.txt").write_bytes(b"private unrelated data")
    before = sql_facts(state, run.run_id)
    review = await review_in_worker(state, run.run_id, project)
    assert review.status == "REVIEWED_NOT_AUTHORIZED" and not review.apply_authorized
    assert not review.consistent_project_snapshot_claimed and review.files_written == 0
    assert {e.operation for e in review.entries} == {"create", "update", "delete"}
    assert all(e.status == "BASELINE_MATCH_AT_REVIEW" for e in review.entries)
    assert (project / "src/main.py").read_bytes() == b"old\r\n"
    assert (project / "old.txt").read_bytes() == b"delete\n" and not (project / "new.txt").exists()
    assert (project / "unrelated.txt").read_bytes() == b"private unrelated data"
    assert "private unrelated data" not in review.model_dump_json()
    assert sql_facts(state, run.run_id) == before
    assert not (state / "apply").exists()


def test_current_files_already_equal_to_result_are_reported_without_writing(tmp_path):
    state, run, project, _ = source(tmp_path)
    (project / "src/main.py").write_bytes(b"new\r\n")
    (project / "old.txt").unlink()
    (project / "new.txt").write_bytes(b"create\n")
    review = inspect_apply(state, run.run_id, project)
    assert all(e.status == "ALREADY_RESULT_AT_REVIEW" for e in review.entries)
    assert review.status == "REVIEWED_NOT_AUTHORIZED" and review.files_written == 0


@pytest.mark.parametrize(
    "change",
    [
        "content",
        pytest.param("mode", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")),
        "missing",
        "new_exists",
    ],
)
def test_current_edits_and_executable_bit_changes_are_conflicts(tmp_path, change):
    state, run, project, _ = source(tmp_path)
    if change == "content":
        (project / "src/main.py").write_bytes(b"local user change\n")
    elif change == "mode":
        (project / "src/main.py").chmod(0o755)
    elif change == "missing":
        (project / "src/main.py").unlink()
    else:
        (project / "new.txt").write_bytes(b"another user file\n")
    review = inspect_apply(state, run.run_id, project)
    assert review.status == "CONFLICT" and not review.apply_authorized
    changed = next(e for e in review.entries if e.status == "CONFLICT")
    assert changed.conflict_code == ("MODE_CHANGED" if change == "mode" else "CONTENT_CHANGED")


@pytest.mark.parametrize(
    "unsafe",
    [
        "symlink",
        "parent_symlink",
        "hardlink",
        pytest.param(
            "fifo", marks=pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
        ),
        "directory",
    ],
)
def test_affected_links_and_special_files_are_rejected_without_reading_targets(tmp_path, unsafe):
    state, run, project, _ = source(tmp_path)
    canary = tmp_path / "canary"
    canary.write_bytes(b"SECRET_CANARY")
    target = project / "src/main.py"
    target.unlink()
    if unsafe in {"symlink", "parent_symlink"}:
        try:
            if unsafe == "symlink":
                target.symlink_to(canary)
            else:
                target.parent.rmdir()
                target.parent.symlink_to(tmp_path, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Symlink creation unavailable on this Windows runner")
            raise
    elif unsafe == "hardlink":
        os.link(canary, target)
    elif unsafe == "fifo":
        os.mkfifo(target)
    else:
        target.mkdir()
    with pytest.raises(ApplyReviewRejected) as caught:
        inspect_apply(state, run.run_id, project)
    assert "SECRET_CANARY" not in str(caught.value) and canary.read_bytes() == b"SECRET_CANARY"


@pytest.mark.parametrize("case", ["leaf", "parent"])
def test_target_case_collisions_are_rejected(tmp_path, case):
    state, run, project, _ = source(tmp_path)
    if os.name == "nt":
        original = project / ("src/main.py" if case == "leaf" else "src")
        temporary = original.rename(original.with_name("temporary"))
        temporary.rename(original.with_name(original.name.upper()))
    elif case == "leaf":
        (project / "src/MAIN.py").write_text("another file")
    else:
        (project / "SRC").mkdir()
    with pytest.raises(ApplyReviewRejected, match="TARGET_CASE_COLLISION"):
        inspect_apply(state, run.run_id, project)


@pytest.mark.parametrize("binary", [b"bad\x00text", b"bad\xfftext"])
@pytest.mark.parametrize("side", ["old", "new"])
def test_binary_changes_are_rejected_even_when_declared_as_text(tmp_path, binary, side):
    original = {"data.txt": binary if side == "old" else b"old\n"}
    proposed = {"data.txt": binary if side == "new" else b"new\n"}
    state, run, project, _ = source(tmp_path, original=original, proposed=proposed)
    with pytest.raises(ApplyReviewRejected, match="TEXT_ONLY"):
        inspect_apply(state, run.run_id, project)


def test_exported_executable_mode_change_is_not_accepted_as_a_text_edit(tmp_path):
    state, run, project, _ = source(tmp_path, mode=True)
    with pytest.raises(ApplyReviewRejected, match="MODE_CHANGE_UNSUPPORTED"):
        inspect_apply(state, run.run_id, project)


def test_case_only_rename_is_not_accepted_as_independent_create_and_delete(tmp_path):
    state, run, project, _ = source(
        tmp_path, original={"one.txt": b"old"}, proposed={"ONE.txt": b"new"}
    )
    with pytest.raises(ApplyReviewRejected, match="CHANGE_PATH_COLLISION"):
        inspect_apply(state, run.run_id, project)


@pytest.mark.parametrize(
    "status", [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED]
)
def test_known_stopped_source_can_be_reviewed_without_claiming_a_passing_grade(tmp_path, status):
    state, run, project, _ = source(tmp_path, status=status)
    review = inspect_apply(state, run.run_id, project)
    assert review.verification == "NOT_GRADED" and not review.apply_authorized


@pytest.mark.parametrize(
    "update",
    [
        {"status": RunStatus.RECOVERY_REQUIRED},
        {"execution_mode": "simulated"},
        {"purpose": "grader"},
        {"cancel_requested": True},
        {"cleanup_status": "INCOMPLETE"},
    ],
)
def test_unresolved_or_other_execution_sources_are_rejected(tmp_path, update):
    state, run, project, _ = source(tmp_path)
    store = SQLiteStore(state / "state.sqlite3")
    try:
        store._save_run(store.read_run(run.run_id).model_copy(update=update))
    finally:
        store.close()
    with pytest.raises(ApplyReviewRejected, match="SOURCE_REQUIRES_ATTENTION"):
        inspect_apply(state, run.run_id, project)


def test_other_project_and_control_overlap_are_rejected_before_current_file_reads(tmp_path):
    state, run, _, _ = source(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ApplyReviewRejected, match="PROJECT_MISMATCH"):
        inspect_apply(state, run.run_id, other)
    with pytest.raises(ApplyReviewRejected, match="CONTROL_OVERLAP"):
        inspect_apply(state, run.run_id, state)


@pytest.mark.parametrize("tamper", ["blob", "baseline", "incomplete", "hash", "audit"])
async def test_tampered_or_incomplete_source_is_rejected_by_real_worker(tmp_path, tamper):
    state, run, project, root = source(tmp_path)
    if tamper == "blob":
        next((root / "changes/blobs").iterdir()).write_bytes(b"tampered")
    elif tamper == "baseline":
        next((root / "snapshot/blobs").iterdir()).unlink()
    elif tamper == "audit":
        store = SQLiteStore(state / "state.sqlite3")
        store.event(run.run_id, "workspace.exported", {"complete": True})
        store.close()
    else:
        path = root / "changes/changes.json"
        data = json.loads(path.read_text())
        data["complete" if tamper == "incomplete" else "changeset_hash"] = (
            False if tamper == "incomplete" else "0" * 64
        )
        path.write_text(json.dumps(data))
    with pytest.raises(ApplyReviewRejected):
        await review_in_worker(state, run.run_id, project)


def test_no_changes_is_explicit_and_never_means_apply_authorized(tmp_path):
    state, run, project, _ = source(
        tmp_path, original={"a.txt": b"same"}, proposed={"a.txt": b"same"}
    )
    review = inspect_apply(state, run.run_id, project)
    assert review.status == "NO_CHANGES" and review.entries == [] and not review.apply_authorized


@pytest.mark.skipif(os.name == "nt", reason="POSIX reader used directly")
@pytest.mark.parametrize("limit", ["file", "entries", "total"])
def test_current_file_and_enumeration_budgets_are_enforced(tmp_path, limit):
    state, run, project, _ = source(tmp_path)
    with EvaluationDirectory(project) as directory:
        reader = ProjectReader(directory)
        reader.limits = WorkspaceLimits(
            max_file_bytes=2 if limit == "file" else 100,
            max_entries=1 if limit == "entries" else 100,
            max_total_bytes=2 if limit == "total" else 100,
        )
        with pytest.raises(ApplyReviewRejected, match="LIMIT"):
            reader.read("src/main.py")


def test_missing_state_cli_does_not_create_state_or_invoke_worker(tmp_path, monkeypatch):
    async def forbidden(*_):
        pytest.fail("No worker should be invoked")

    monkeypatch.setattr("coding_harness.cli.main.review_in_worker", forbidden)
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "review-apply",
            "unknown",
            "--project",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor substitution")
def test_file_changed_after_read_is_rejected_and_user_edit_is_preserved(tmp_path, monkeypatch):
    _, _, project, _ = source(tmp_path)
    real_stat = os.stat
    target = project / "src/main.py"

    def changed(path, *args, **kwargs):
        if path == "main.py" and "dir_fd" in kwargs:
            target.write_bytes(b"concurrent user change")
        return real_stat(path, *args, **kwargs)

    with EvaluationDirectory(project) as directory:
        reader = ProjectReader(directory)
        monkeypatch.setattr("coding_harness.applying.project.os.stat", changed)
        with pytest.raises(ApplyReviewRejected, match="TARGET_CHANGED"):
            reader.read("src/main.py")
    assert target.read_bytes() == b"concurrent user change"


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor substitution")
def test_parent_directory_replaced_during_read_cannot_produce_a_matching_review(
    tmp_path, monkeypatch
):
    _, _, project, _ = source(tmp_path)
    real_stat = os.stat

    def replaced(path, *args, **kwargs):
        if path == "src" and "dir_fd" in kwargs:
            (project / "src").rename(project / "detached")
            (project / "src").mkdir()
            (project / "src/main.py").write_bytes(b"new parent contents")
        return real_stat(path, *args, **kwargs)

    with EvaluationDirectory(project) as directory:
        reader = ProjectReader(directory)
        monkeypatch.setattr("coding_harness.applying.project.os.stat", replaced)
        with pytest.raises(ApplyReviewRejected, match="TARGET_CHANGED"):
            reader.read("src/main.py")


def test_output_limit_returns_a_rejection_without_a_partial_review(tmp_path, monkeypatch, capsys):
    import coding_harness.applying.review as module

    state, run, project, _ = source(tmp_path)
    monkeypatch.setattr(module, "OUTPUT_LIMIT", 256)
    monkeypatch.setattr("sys.argv", ["review", str(state), run.run_id, str(project)])
    assert module.main() == 7
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "APPLY_REVIEW_OUTPUT_LIMIT" and "review" not in result


def test_nonexistent_or_invalid_run_cli_returns_an_input_error(tmp_path):
    state, _, project, _ = source(tmp_path)
    for run_id in ("run_" + "0" * 32, "../../outside"):
        result = CliRunner().invoke(
            app,
            [
                "--state-dir",
                str(state),
                "review-apply",
                run_id,
                "--project",
                str(project),
                "--json",
            ],
        )
        assert result.exit_code == 2, result.output


def test_cli_success_and_conflict_are_read_only_and_have_distinct_exit_codes(tmp_path):
    state, run, project, _ = source(tmp_path)
    cli = CliRunner()
    arguments = [
        "--state-dir",
        str(state),
        "review-apply",
        run.run_id,
        "--project",
        str(project),
        "--json",
    ]
    result = cli.invoke(app, arguments)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["review"]["files_written"] == 0 and len(data["review_hash"]) == 64
    (project / "src/main.py").write_bytes(b"user changed")
    result = cli.invoke(app, arguments)
    assert result.exit_code == 7 and json.loads(result.stdout)["review"]["status"] == "CONFLICT"
    assert (project / "src/main.py").read_bytes() == b"user changed"


@pytest.mark.parametrize("failure", ["timeout", "truncated", "foreign"])
async def test_worker_failure_and_cross_run_output_never_produce_a_review(
    tmp_path, monkeypatch, failure
):
    state, run, project, _ = source(tmp_path)
    review = inspect_apply(state, run.run_id, project)

    async def fake_call(self, arguments, **kwargs):
        assert arguments[:3] == ["-I", "-m", "coding_harness.applying.review"]
        assert kwargs["timeout_seconds"] == 30
        if failure == "timeout":
            raise TimeoutError()
        payload = {"review": review.model_dump(mode="json"), "review_hash": review.review_hash}
        if failure == "foreign":
            payload["review"]["run_id"] = "run_" + "0" * 32
        return DockerOutput(0, json.dumps(payload).encode(), b"", failure == "truncated")

    monkeypatch.setattr("coding_harness.applying.review.BoundedProcess.call", fake_call)
    with pytest.raises(ApplyReviewRejected):
        await review_in_worker(state, run.run_id, project)


async def test_cancel_propagates_to_the_bounded_worker(tmp_path, monkeypatch):
    state, run, project, _ = source(tmp_path)
    started, ended = asyncio.Event(), asyncio.Event()

    async def fake_call(*_, **__):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr("coding_harness.applying.review.BoundedProcess.call", fake_call)
    task = asyncio.create_task(review_in_worker(state, run.run_id, project))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()
