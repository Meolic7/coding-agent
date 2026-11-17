"""Actual temporary host observations and crash windows; source runs remain synthetic."""

import asyncio
import json
import os
import shutil
import sys

import pytest
from test_apply_cancel import _PAUSED
from test_apply_execution import approved, inspect
from test_apply_review import source
from typer.testing import CliRunner

from coding_harness.applying.cancel import cancel_apply
from coding_harness.applying.execute import apply_in_worker, settle_after_exit
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.recovery import (
    ApplyRecoveryRejected,
    inspect_recovery,
    recovery_review_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux host apply observations"),
]


def database_dump(state):
    store = SQLiteStore.read_only(state / "state.sqlite3")
    try:
        return list(store.db.iterdump())
    finally:
        store.close()


async def completed(tmp_path, **kwargs):
    values = await approved(tmp_path, **kwargs)
    await apply_in_worker(values[0], values[4].operation_id)
    return values


async def test_real_worker_observes_create_update_delete_without_sql_or_file_writes(tmp_path):
    state, _, project, _, operation = await completed(tmp_path)
    before = database_dump(state)
    files = {str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    review = await recovery_review_in_worker(state, operation.operation_id, project)
    assert review.status == "REVIEWED_NOT_AUTHORIZED"
    assert review.operation_status == "APPLIED" and review.recorded_files_written == 3
    assert review.files_written == 0 and not review.restore_authorized
    assert not review.consistent_project_snapshot_claimed
    assert [e.current_state for e in review.entries] == ["RESULT"] * 3
    assert [e.retained_state for e in review.entries] == ["MISSING", "BASELINE", "BASELINE"]
    assert all(e.assessment == "RECORDED_RESULT_OBSERVED" for e in review.entries)
    assert all(e.parent_matches_journal for e in review.entries)
    assert len(review.observation_hash) == 64
    assert database_dump(state) == before
    assert files == {
        str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize("changed", ["current", "retained", "missing_retained", "mode"])
async def test_later_edits_are_observed_without_rewriting_historical_success(tmp_path, changed):
    state, _, project, _, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    current = project / "data"
    slot = project / operation.slot_path(0)
    if changed == "current":
        current.write_bytes(b"later user edit")
    elif changed == "retained":
        slot.write_bytes(b"late edit to displaced inode")
    elif changed == "missing_retained":
        slot.unlink()
    else:
        current.chmod(0o640)
    before = database_dump(state)
    review = await recovery_review_in_worker(state, operation.operation_id, project)
    assert review.status == "REQUIRES_ATTENTION"
    assert review.entries[0].assessment == "DIVERGED"
    assert review.operation_status == "APPLIED" and review.recorded_files_written == 1
    assert inspect(state, operation.operation_id).status == "APPLIED"
    assert database_dump(state) == before


async def test_open_displaced_inode_can_receive_a_late_editor_write(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    with (project / "data").open("r+b") as editor:
        await apply_in_worker(state, operation.operation_id)
        editor.seek(0)
        editor.write(b"editor late")
        editor.truncate()
        editor.flush()
        review = await recovery_review_in_worker(state, operation.operation_id, project)
    assert review.entries[0].retained_state == "OTHER"
    assert review.entries[0].assessment == "DIVERGED"
    assert (project / "data").read_bytes() == b"new"
    assert (project / operation.slot_path(0)).read_bytes() == b"editor late"


@pytest.mark.parametrize("boundary", ["before", "after", "committed"])
async def test_real_child_crash_does_not_turn_filesystem_observations_into_write_results(
    tmp_path, boundary
):
    state, _, project, _, operation = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        operation.operation_id,
        boundary,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 15) == b"READY\n"
        with pytest.raises(ApplyRecoveryRejected, match="NOT_SETTLED"):
            inspect_recovery(state, operation.operation_id, project)
        process.kill()
        await asyncio.wait_for(process.communicate(), 15)
        await asyncio.to_thread(settle_after_exit, state, operation.operation_id)
        before = database_dump(state)
        review = await recovery_review_in_worker(state, operation.operation_id, project)
        assert review.status == "REQUIRES_ATTENTION"
        assert (
            review.operation_status == "APPLY_INCOMPLETE" and review.recorded_files_written is None
        )
        first, second = review.entries
        assert second.assessment == "NOT_DISPATCHED" and second.current_state == "BASELINE"
        assert first.assessment == (
            "RECORDED_RESULT_OBSERVED" if boundary == "committed" else "UNRESOLVED_INTENT"
        )
        assert first.retained_state == ("CANDIDATE" if boundary == "before" else "BASELINE")
        assert first.current_state == ("BASELINE" if boundary == "before" else "RESULT")
        assert database_dump(state) == before and (project / "b").read_bytes() == b"old b"
    finally:
        if process.returncode is None:
            process.kill()
        await process.communicate()


async def test_cancelled_unstarted_operation_has_no_referenced_slots(tmp_path):
    state, _, project, _, operation = await approved(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cancel_apply(state, operation.operation_id)
    review = await recovery_review_in_worker(state, operation.operation_id, project)
    entry = review.entries[0]
    assert review.status == "REVIEWED_NOT_AUTHORIZED" and review.recorded_files_written == 0
    assert entry.assessment == "NOT_DISPATCHED" and entry.journal_state == "NOT_DISPATCHED"
    assert entry.retained_path is None and entry.retained is None
    assert entry.retained_state == "NOT_REFERENCED" and not (project / ".harness").exists()


async def test_skipped_result_is_distinct_from_an_applied_file(tmp_path):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    (project / "data").write_bytes(b"new")
    prepared = await prepare_apply(state, run.run_id, project)
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, prepared.operation.approval_id, True)
    store.close()
    await apply_in_worker(state, prepared.operation.operation_id)
    review = await recovery_review_in_worker(state, prepared.operation.operation_id, project)
    assert review.entries[0].assessment == "NO_WRITE_RECORDED"
    assert review.entries[0].current_state == "BASELINE_AND_RESULT"
    assert review.entries[0].retained_state == "NOT_REFERENCED"
    assert review.recorded_files_written == 0


@pytest.mark.parametrize(
    "kind",
    [
        "current_symlink",
        "slot_symlink",
        "slot_hardlink",
        "slot_fifo",
        "namespace_symlink",
        "operation_symlink",
        "namespace_mode",
        "operation_mode",
    ],
)
async def test_unsafe_paths_do_not_follow_or_expose_external_bytes(tmp_path, kind):
    state, _, project, _, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    canary = tmp_path / "external"
    canary.write_bytes(b"external private canary")
    slot = project / operation.slot_path(0)
    if kind == "current_symlink":
        (project / "data").unlink()
        (project / "data").symlink_to(canary)
    elif kind.startswith("slot_"):
        slot.unlink()
        if kind == "slot_symlink":
            slot.symlink_to(canary)
        elif kind == "slot_hardlink":
            os.link(canary, slot)
        else:
            os.mkfifo(slot)
    else:
        directory = project / ".harness" if kind.startswith("namespace") else slot.parent
        if kind.endswith("symlink"):
            moved = tmp_path / "private-original"
            directory.rename(moved)
            directory.symlink_to(moved, target_is_directory=True)
        else:
            directory.chmod(0o755)
    with pytest.raises(ApplyRecoveryRejected) as rejected:
        await recovery_review_in_worker(state, operation.operation_id, project)
    assert "external private" not in str(rejected.value)
    assert canary.read_bytes() == b"external private canary"


@pytest.mark.parametrize("changed", ["project", "root", "parent"])
async def test_project_or_recorded_parent_identity_cannot_be_substituted(tmp_path, changed):
    state, _, project, _, operation = await completed(
        tmp_path, original={"src/data": b"old"}, proposed={"src/data": b"new"}
    )
    selected = project
    if changed == "project":
        selected = tmp_path / "other"
        shutil.copytree(project, selected)
    else:
        target = project if changed == "root" else project / "src"
        moved = tmp_path / "saved"
        target.rename(moved)
        shutil.copytree(moved, target)
    with pytest.raises(ApplyRecoveryRejected, match="PROJECT_MISMATCH|IDENTITY_CHANGED"):
        await recovery_review_in_worker(state, operation.operation_id, selected)


async def test_source_blobs_are_not_required_to_observe_retained_inode_versions(tmp_path):
    state, _, project, root, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    shutil.rmtree(root / "snapshot")
    shutil.rmtree(root / "changes")
    review = await recovery_review_in_worker(state, operation.operation_id, project)
    assert review.entries[0].retained_state == "BASELINE"
    assert review.files_written == 0 and not review.restore_authorized


async def test_changed_control_snapshot_is_rejected_without_mutating_the_operation(
    tmp_path, monkeypatch
):
    state, run, project, _ = source(tmp_path, original={"data": b"old"}, proposed={"data": b"new"})
    prepared = await prepare_apply(state, run.run_id, project)
    operation = prepared.operation
    cancel_apply(state, operation.operation_id)
    import coding_harness.applying.recovery as recovery

    real = recovery.inspect_entry

    def change_control(*args):
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, operation.approval_id, True)
        store.close()
        return real(*args)

    monkeypatch.setattr(recovery, "inspect_entry", change_control)
    with pytest.raises(ApplyRecoveryRejected, match="CONTROL_CHANGED"):
        inspect_recovery(state, operation.operation_id, project)
    assert inspect(state, operation.operation_id).status == "CANCELLED"


@pytest.mark.parametrize("failure", ["timeout", "truncated", "foreign", "hash", "stderr"])
async def test_bounded_worker_rejects_invalid_or_unbound_results(tmp_path, monkeypatch, failure):
    state, _, project, _, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    review = inspect_recovery(state, operation.operation_id, project)

    async def fake_call(self, arguments, **kwargs):
        assert arguments[:3] == ["-I", "-m", "coding_harness.applying.recovery"]
        assert kwargs == {"timeout_seconds": 30, "limit": 1024 * 1024}
        if failure == "timeout":
            raise TimeoutError()
        data = review.model_dump(mode="json")
        if failure == "foreign":
            data["operation_id"] = "apply_" + "0" * 32
        payload = {
            "review": data,
            "observation_hash": "0" * 64 if failure == "hash" else review.observation_hash,
        }
        return DockerOutput(
            0,
            json.dumps(payload).encode(),
            b"private" if failure == "stderr" else b"",
            failure == "truncated",
        )

    monkeypatch.setattr("coding_harness.applying.recovery.BoundedProcess.call", fake_call)
    with pytest.raises(ApplyRecoveryRejected):
        await recovery_review_in_worker(state, operation.operation_id, project)


async def test_worker_cancellation_is_propagated(tmp_path, monkeypatch):
    started, ended = asyncio.Event(), asyncio.Event()

    async def fake_call(*_, **__):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr("coding_harness.applying.recovery.BoundedProcess.call", fake_call)
    task = asyncio.create_task(
        recovery_review_in_worker(tmp_path / "state", "apply_" + "0" * 32, tmp_path / "project")
    )
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


async def test_cli_reports_observations_and_divergence_without_restoration(tmp_path):
    state, _, project, _, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    args = [
        "--state-dir",
        str(state),
        "review-apply-recovery",
        operation.operation_id,
        "--project",
        str(project),
        "--json",
    ]
    cli = CliRunner()
    result = await asyncio.to_thread(cli.invoke, app, args)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["review"]["restore_authorized"]
    (project / "data").write_bytes(b"local edit")
    result = await asyncio.to_thread(cli.invoke, app, args)
    assert (
        result.exit_code == 6
        and json.loads(result.stdout)["review"]["status"] == "REQUIRES_ATTENTION"
    )
    assert (project / "data").read_bytes() == b"local edit"


def test_missing_control_is_read_only_and_does_not_create_a_database(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "review-apply-recovery",
            "apply_" + "0" * 32,
            "--project",
            str(tmp_path / "project"),
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()


@pytest.mark.parametrize("changed", ["current", "parent", "private"])
async def test_replacement_during_observation_is_rejected(tmp_path, monkeypatch, changed):
    state, _, project, _, operation = await completed(
        tmp_path, original={"src/data": b"old"}, proposed={"src/data": b"new"}
    )
    import coding_harness.applying.recovery as recovery

    real_retained = recovery.retained_observation
    real_observe = recovery.observe

    if changed == "private":
        slot = project / operation.slot_path(0)

        def change_slot(parent, name):
            result = real_observe(parent, name)
            if name.endswith(".original"):
                slot.parent.rename(tmp_path / "saved-private")
                slot.parent.mkdir(mode=0o700)
            return result

        monkeypatch.setattr(recovery, "observe", change_slot)
    else:

        def change_after_slot(*args):
            result = real_retained(*args)
            if changed == "current":
                (project / "src/data").write_bytes(b"new user edit")
            else:
                (project / "src").rename(tmp_path / "saved-parent")
                (project / "src").mkdir()
            return result

        monkeypatch.setattr(recovery, "retained_observation", change_after_slot)
    with pytest.raises(ApplyRecoveryRejected if changed != "parent" else ValueError):
        inspect_recovery(state, operation.operation_id, project)


async def test_missing_parent_anchor_is_not_treated_as_verified_retention(tmp_path):
    state, _, project, _, operation = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    try:
        for seq, raw in store.db.execute(
            "SELECT seq, data FROM apply_events WHERE kind LIKE 'file.%'"
        ).fetchall():
            data = json.loads(raw)
            data.pop("parent_identity_hash")
            store.db.execute("UPDATE apply_events SET data=? WHERE seq=?", (json.dumps(data), seq))
    finally:
        store.close()
    review = await recovery_review_in_worker(state, operation.operation_id, project)
    assert review.status == "REQUIRES_ATTENTION"
    assert review.entries[0].parent_matches_journal is None
    assert review.entries[0].retained_state == "BASELINE"
    assert review.entries[0].assessment == "DIVERGED"
