"""Real rollback observations, retained files and crash windows; execution sources are synthetic."""

import asyncio
import json
import os
import shutil
import sys

import pytest
from test_apply_recovery_review import database_dump
from test_rollback_cancel import _PAUSED
from test_rollback_execution import _CRASH, inspect_rollback, prepared
from typer.testing import CliRunner

from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import rollback_in_worker, settle_rollback_after_exit
from coding_harness.applying.rollback_recovery import (
    RollbackRecoveryRejected,
    inspect_rollback_recovery,
    rollback_recovery_in_worker,
)
from coding_harness.cli.main import app
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.rollback import RollbackOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux rollback recovery observations"),
]


async def restored(tmp_path, **kwargs):
    values = await prepared(tmp_path, **kwargs)
    await rollback_in_worker(values[0], values[4].rollback_id)
    return values


async def test_real_worker_observes_full_inverse_scope_and_both_versions_without_mutation(tmp_path):
    state, _, project, _, operation = await restored(tmp_path)
    before = database_dump(state)
    files = {str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.status == "REVIEWED_NOT_AUTHORIZED"
    assert review.operation_status == "ROLLED_BACK" and review.recorded_files_written == 3
    assert review.confirmed_file_results == 3 and review.files_written == 0
    assert not review.continuation_authorized and not review.consistent_project_snapshot_claimed
    assert review.source_control_matches_plan
    assert [e.current_state for e in review.entries] == ["RESTORED"] * 3
    assert [e.counter_state for e in review.entries] == [
        "EXPECTED_CANDIDATE",
        "MISSING",
        "EXPECTED_CANDIDATE",
    ]
    assert all(e.assessment == "RECORDED_RESTORE_OBSERVED" for e in review.entries)
    assert all(e.original_matches_plan for e in review.entries)
    assert len(review.observation_hash) == 64
    assert before == database_dump(state)
    assert files == {
        str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize(
    "changed", ["current", "original", "counter", "missing_counter", "current_mode"]
)
async def test_later_edits_are_reported_without_relabelling_historical_success(tmp_path, changed):
    state, _, project, source, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    if changed == "current":
        (project / "data").write_bytes(b"later user edit")
    elif changed == "original":
        (project / source.slot_path(0)).write_bytes(b"late original editor")
    elif changed == "counter":
        (project / operation.slot_path(0)).write_bytes(b"late candidate editor")
    elif changed == "missing_counter":
        (project / operation.slot_path(0)).unlink()
    else:
        (project / "data").chmod(0o640)
    before = database_dump(state)
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.status == "REQUIRES_ATTENTION" and review.entries[0].assessment == "DIVERGED"
    assert review.operation_status == "ROLLED_BACK" and review.recorded_files_written == 1
    assert inspect_rollback(state, operation.rollback_id).status == "ROLLED_BACK"
    assert before == database_dump(state)


@pytest.mark.parametrize("inverse", ["create", "update", "delete"])
@pytest.mark.parametrize("boundary", ["before", "after"])
async def test_real_crash_never_turns_observed_bytes_into_a_missing_result(
    tmp_path, inverse, boundary
):
    original = {} if inverse == "delete" else {"data": b"old"}
    proposed = {} if inverse == "create" else {"data": b"new"}
    state, _, project, _, operation = await prepared(tmp_path, original=original, proposed=proposed)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _CRASH, str(state), operation.rollback_id, boundary
    )
    assert await asyncio.wait_for(child.wait(), 15) == 91
    await asyncio.to_thread(settle_rollback_after_exit, state, operation.rollback_id)
    before = database_dump(state)
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.status == "REQUIRES_ATTENTION"
    assert (
        review.operation_status == "ROLLBACK_INCOMPLETE" and review.recorded_files_written is None
    )
    assert review.confirmed_file_results == 0
    entry = review.entries[0]
    assert entry.journal_state == "INTENT" and entry.assessment == "UNRESOLVED_INTENT"
    assert entry.current_state == ("BEFORE_ROLLBACK" if boundary == "before" else "RESTORED")
    expected = (
        ("MISSING" if inverse == "delete" else "RESTORE_STAGING")
        if boundary == "before"
        else "MISSING"
        if inverse == "create"
        else "EXPECTED_CANDIDATE"
    )
    assert entry.counter_state == expected and entry.original_matches_plan
    assert before == database_dump(state)


async def test_cancelled_partial_rollback_distinguishes_confirmed_and_remaining_files(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PAUSED,
        str(state),
        operation.rollback_id,
        "committed",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 15) == b"READY\n"
        assert cancel_rollback(state, operation.rollback_id).status == "CANCEL_PENDING"
        child.stdin.write(b"continue\n")
        await child.stdin.drain()
        _, stderr = await asyncio.wait_for(child.communicate(), 15)
        assert child.returncode == 0, stderr
        before = database_dump(state)
        review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
        assert (
            review.status == "REVIEWED_NOT_AUTHORIZED"
            and review.operation_status == "ROLLBACK_CANCELLED"
        )
        assert review.recorded_files_written == review.confirmed_file_results == 1
        assert [e.journal_state for e in review.entries] == ["RESTORED", "NOT_DISPATCHED"]
        assert [e.assessment for e in review.entries] == [
            "RECORDED_RESTORE_OBSERVED",
            "NOT_DISPATCHED",
        ]
        assert before == database_dump(state)
        assert (project / "a").read_bytes() == b"old a" and (project / "b").read_bytes() == b"new b"
    finally:
        if child.returncode is None:
            child.kill()
        await child.communicate()


async def test_unselected_original_scope_remains_observed_after_a_partial_source_apply(
    tmp_path, monkeypatch
):
    from test_apply_execution import approved

    from coding_harness.applying.execute import execute_apply
    from coding_harness.applying.rollback import prepare_rollback
    from coding_harness.state.apply import ApplyOperations

    state, run, project, _, source = await approved(
        tmp_path, original={"a": b"old a", "b": b"old b"}, proposed={"a": b"new a", "b": b"new b"}
    )
    real = ApplyOperations.file_completed

    def stop_after_first(self, operation_id, status):
        real(self, operation_id, status)
        self.request_cancel(operation_id)

    with monkeypatch.context() as patch:
        patch.setattr(ApplyOperations, "file_completed", stop_after_first)
        assert execute_apply(state, source.operation_id).status == "CANCELLED"
    operation = (await prepare_rollback(state, source.operation_id, project)).operation
    store = SQLiteStore(state / "state.sqlite3")
    ApprovalService(store).decide(run.run_id, operation.approval_id, True)
    store.close()
    await rollback_in_worker(state, operation.rollback_id)
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.entries[1].journal_state == "NOT_SELECTED"
    assert review.entries[1].assessment == "UNCHANGED_UNSELECTED"
    assert review.entries[1].counter is None and review.entries[1].original is None
    (project / "b").write_bytes(b"user b edit")
    changed = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert changed.entries[1].assessment == "DIVERGED" and changed.status == "REQUIRES_ATTENTION"
    assert changed.recorded_files_written == changed.confirmed_file_results == 1


async def test_unstarted_cancel_has_no_counter_but_unlogged_artifact_requires_attention(tmp_path):
    state, _, project, _, operation = await prepared(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cancel_rollback(state, operation.rollback_id)
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.status == "REVIEWED_NOT_AUTHORIZED" and review.confirmed_file_results == 0
    assert review.entries[0].journal_state == "NOT_DISPATCHED"
    assert review.entries[0].counter_state == "MISSING"
    assert not (project / ".harness" / operation.rollback_id).exists()
    slot = project / operation.slot_path(0)
    slot.parent.mkdir(mode=0o700)
    slot.write_bytes(b"old")
    changed = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert changed.status == "REQUIRES_ATTENTION"
    assert changed.entries[0].journal_state == "NOT_DISPATCHED"
    assert changed.entries[0].counter_state == "RESTORE_STAGING"


@pytest.mark.parametrize("active", [False, True])
async def test_unsettled_operations_are_rejected_without_opening_project(
    tmp_path, monkeypatch, active
):
    state, _, project, _, operation = await prepared(tmp_path)
    if active:
        store = SQLiteStore(state / "state.sqlite3")
        RollbackOperations(store).begin(operation.rollback_id)
        store.close()

    def forbidden(*args):
        pytest.fail("Unsettled review cannot open the project")

    monkeypatch.setattr("coding_harness.evaluation.files.EvaluationDirectory.__enter__", forbidden)
    with pytest.raises(RollbackRecoveryRejected, match="NOT_SETTLED"):
        inspect_rollback_recovery(state, operation.rollback_id, project)


@pytest.mark.parametrize(
    "kind", ["current_symlink", "original_symlink", "counter_hardlink", "counter_fifo"]
)
async def test_unsafe_paths_never_follow_or_expose_external_bytes(tmp_path, kind):
    state, _, project, source, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    canary = tmp_path / "external"
    canary.write_bytes(b"external private canary")
    path = project / (
        "data"
        if kind == "current_symlink"
        else source.slot_path(0)
        if kind == "original_symlink"
        else operation.slot_path(0)
    )
    path.unlink()
    if kind.endswith("symlink"):
        path.symlink_to(canary)
    elif kind == "counter_hardlink":
        os.link(canary, path)
    else:
        os.mkfifo(path)
    with pytest.raises(RollbackRecoveryRejected) as failure:
        await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert "external private" not in str(failure.value)
    assert canary.read_bytes() == b"external private canary"


@pytest.mark.parametrize("changed", ["project", "root", "parent"])
async def test_explicit_project_and_recorded_parent_identities_cannot_be_replaced(
    tmp_path, changed
):
    state, _, project, _, operation = await restored(
        tmp_path, original={"src/data": b"old"}, proposed={"src/data": b"new"}
    )
    selected = project
    if changed == "project":
        selected = tmp_path / "other"
        shutil.copytree(project, selected)
    else:
        directory = project if changed == "root" else project / "src"
        directory.rename(tmp_path / "saved")
        shutil.copytree(tmp_path / "saved", directory)
    with pytest.raises(RollbackRecoveryRejected, match="PROJECT_MISMATCH|IDENTITY_CHANGED"):
        await rollback_recovery_in_worker(state, operation.rollback_id, selected)


async def test_missing_frozen_blobs_do_not_prevent_observation_of_actual_versions(tmp_path):
    state, _, project, source, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    root = state / "runs" / source.plan.source_run_id
    shutil.rmtree(root / "snapshot")
    shutil.rmtree(root / "changes")
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert review.status == "REVIEWED_NOT_AUTHORIZED" and review.entries[0].original_matches_plan
    assert not review.continuation_authorized


async def test_changed_source_control_is_a_finding_not_a_rewritten_rollback_result(tmp_path):
    state, _, project, source, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    store = SQLiteStore(state / "state.sqlite3")
    data = json.loads(
        store.db.execute(
            "SELECT data FROM approvals WHERE approval_id=?", (source.approval_id,)
        ).fetchone()[0]
    )
    data["expires_at"] = "2030-01-01T00:00:00Z"
    store.db.execute(
        "UPDATE approvals SET data=? WHERE approval_id=?", (json.dumps(data), source.approval_id)
    )
    store.close()
    review = await rollback_recovery_in_worker(state, operation.rollback_id, project)
    assert not review.source_control_matches_plan and review.status == "REQUIRES_ATTENTION"
    assert review.operation_status == "ROLLED_BACK" and review.recorded_files_written == 1


async def test_concurrent_approval_change_invalidates_the_combined_control_observation(
    tmp_path, monkeypatch
):
    state, run, project, _, operation = await prepared(
        tmp_path, grant=False, original={"data": b"old"}, proposed={"data": b"new"}
    )
    cancel_rollback(state, operation.rollback_id)
    import coding_harness.applying.rollback_recovery as recovery

    real = recovery.inspect_entry

    def change_control(*args):
        result = real(*args)
        store = SQLiteStore(state / "state.sqlite3")
        ApprovalService(store).decide(run.run_id, operation.approval_id, True)
        store.close()
        return result

    monkeypatch.setattr(recovery, "inspect_entry", change_control)
    with pytest.raises(RollbackRecoveryRejected, match="CONTROL_CHANGED"):
        inspect_rollback_recovery(state, operation.rollback_id, project)
    assert inspect_rollback(state, operation.rollback_id).status == "ROLLBACK_CANCELLED"


@pytest.mark.parametrize("changed", ["current", "parent", "counter_directory"])
async def test_replacement_during_a_file_observation_is_rejected(tmp_path, monkeypatch, changed):
    state, _, project, _, operation = await restored(
        tmp_path, original={"src/data": b"old"}, proposed={"src/data": b"new"}
    )
    import coding_harness.applying.rollback_recovery as recovery
    from coding_harness.applying.rollback_files import Retained

    real_observe, real_read = recovery.observe, Retained.read
    changed_once = False
    if changed == "counter_directory":

        def replaced(self):
            result = real_read(self)
            if any(name == operation.rollback_id for _, name, _ in self.links):
                directory = (project / operation.slot_path(0)).parent
                directory.rename(tmp_path / "saved-counter")
                directory.mkdir(mode=0o700)
            return result

        monkeypatch.setattr(Retained, "read", replaced)
    else:

        def replaced(parent, name):
            nonlocal changed_once
            result = real_observe(parent, name)
            if not changed_once:
                changed_once = True
                if changed == "current":
                    (project / "src/data").write_bytes(b"new user edit")
                else:
                    (project / "src").rename(tmp_path / "saved-parent")
                    (project / "src").mkdir()
            return result

        monkeypatch.setattr(recovery, "observe", replaced)
    with pytest.raises(ValueError):
        inspect_rollback_recovery(state, operation.rollback_id, project)


@pytest.mark.parametrize(
    "failure", ["timeout", "truncated", "foreign_id", "foreign_project", "hash", "stderr"]
)
async def test_worker_rejects_unbound_or_incomplete_output(tmp_path, monkeypatch, failure):
    state, _, project, _, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    review = inspect_rollback_recovery(state, operation.rollback_id, project)

    async def fake_call(self, arguments, **kwargs):
        assert arguments[:3] == ["-I", "-m", "coding_harness.applying.rollback_recovery"]
        assert kwargs == {"timeout_seconds": 30, "limit": 1024 * 1024}
        if failure == "timeout":
            raise TimeoutError()
        foreign = (
            review.model_copy(update={"rollback_id": "rollback_" + "0" * 32})
            if failure == "foreign_id"
            else review.model_copy(update={"project_id": "0" * 64})
            if failure == "foreign_project"
            else review
        )
        payload = {
            "review": foreign.model_dump(mode="json"),
            "observation_hash": "0" * 64 if failure == "hash" else foreign.observation_hash,
        }
        return DockerOutput(
            0,
            json.dumps(payload).encode(),
            b"private" if failure == "stderr" else b"",
            failure == "truncated",
        )

    monkeypatch.setattr("coding_harness.applying.rollback_recovery.BoundedProcess.call", fake_call)
    with pytest.raises(RollbackRecoveryRejected):
        await rollback_recovery_in_worker(state, operation.rollback_id, project)


async def test_cancel_propagates_to_the_bounded_reader(tmp_path, monkeypatch):
    started, ended = asyncio.Event(), asyncio.Event()

    async def fake_call(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr("coding_harness.applying.rollback_recovery.BoundedProcess.call", fake_call)
    task = asyncio.create_task(
        rollback_recovery_in_worker(
            tmp_path / "state", "rollback_" + "0" * 32, tmp_path / "project"
        )
    )
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


async def test_cli_observes_and_reports_attention_without_authorizing_or_writing(tmp_path):
    state, _, project, _, operation = await restored(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    args = [
        "--state-dir",
        str(state),
        "review-rollback-recovery",
        operation.rollback_id,
        "--project",
        str(project),
        "--json",
    ]
    cli = CliRunner()
    result = await asyncio.to_thread(cli.invoke, app, args)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["review"]["continuation_authorized"]
    (project / "data").write_bytes(b"user edit")
    result = await asyncio.to_thread(cli.invoke, app, args)
    assert (
        result.exit_code == 6
        and json.loads(result.stdout)["review"]["status"] == "REQUIRES_ATTENTION"
    )
    assert (project / "data").read_bytes() == b"user edit"


def test_missing_control_creates_no_database_or_lock(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "review-rollback-recovery",
            "rollback_" + "0" * 32,
            "--project",
            str(tmp_path / "project"),
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()
