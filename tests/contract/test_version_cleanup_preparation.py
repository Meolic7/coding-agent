"""Review and approve exact retained versions while protecting active dependencies."""

import asyncio
import json
import os
import sys
from contextlib import closing

import pytest
from test_apply_recovery_review import completed, database_dump
from test_apply_resume import interrupted_linux
from test_rollback_continuation import partial
from test_windows_rollback_execution import prepared as prepared_windows
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback
from typer.testing import CliRunner

from coding_harness.applying.prepare import prepare_apply_resume
from coding_harness.applying.rollback import prepare_rollback
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.version_cleanup import prepare_version_cleanup, review_version_cleanup
from coding_harness.cli.main import app
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.version_cleanup import VersionCleanupPlan
from coding_harness.policy.approvals import ApprovalService
from coding_harness.state.apply import ApplyOperations
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.version_cleanup import VersionCleanupOperations, VersionCleanupRejected

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux atomic apply/rollback")


@linux
async def test_cli_review_and_approval_keep_the_exact_version_and_source_history(tmp_path):
    state, run, project, _, source = await completed(tmp_path)
    cli = CliRunner()
    base = ["--state-dir", str(state)]

    def command(name, *rest):
        return [*base, name, source.operation_id, "--project", str(project), *rest, "--json"]

    database_before = database_dump(state)
    report = await asyncio.to_thread(cli.invoke, app, command("review-version-cleanup"))
    assert report.exit_code == 0, report.output
    reviewed = json.loads(report.output)
    assert database_dump(state) == database_before
    assert [row["status"] for row in reviewed["review"]["versions"]] == [
        "MISSING",
        "ELIGIBLE",
        "ELIGIBLE",
    ]
    selected = reviewed["review"]["versions"][1]
    slot = project / selected["slot_path"]
    original = (slot.stat().st_ino, slot.read_bytes())
    result = await asyncio.to_thread(
        cli.invoke,
        app,
        command(
            "prepare-version-cleanup",
            "--index",
            str(selected["index"]),
            "--review-hash",
            reviewed["review_hash"],
        ),
    )
    assert result.exit_code == 3, result.output
    prepared = json.loads(result.output)
    operation = prepared["operation"]
    assert prepared["execution_available"] and prepared["status"] == "NOT_STARTED"
    assert prepared["files_removed"] == 0
    assert operation["plan"]["review"]["versions"][1] == selected
    assert prepared["approval"]["approval"]["baseline_hash"] == reviewed["review_hash"]
    assert prepared["approval"]["approval"]["operation"] == "host.version-cleanup"
    approval = cli.invoke(app, [*base, "approve", run.run_id, operation["approval_id"], "--json"])
    assert approval.exit_code == 0, approval.output
    saved = cli.invoke(
        app, [*base, "inspect-version-cleanup", run.run_id, operation["cleanup_id"], "--json"]
    )
    assert saved.exit_code == 0, saved.output
    view = json.loads(saved.output)
    assert (
        view["approval"]["status"] == "APPROVED"
        and view["approval"]["approval"]["consumed_at"] is None
    )
    assert (slot.stat().st_ino, slot.read_bytes()) == original
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        current, _, digest = ApplyOperations(store).evidence(source.operation_id)
        assert current.status == "APPLIED" and digest == reviewed["review"]["control_evidence_hash"]


@linux
async def test_pending_rollback_blocks_cleanup_and_transaction_rechecks_new_references(tmp_path):
    state, run, project, _, source = await completed(tmp_path)
    first = await review_version_cleanup(state, source.operation_id, project)
    selected = next(item for item in first.versions if item.status == "ELIGIBLE")
    waiting = await prepare_rollback(state, source.operation_id, project)
    changed = await review_version_cleanup(state, source.operation_id, project)
    blocked = next(item for item in changed.versions if item.index == selected.index)
    assert blocked.status == "IN_USE" and blocked.referenced_by == [waiting.operation.rollback_id]
    with pytest.raises(VersionCleanupRejected, match="OBSERVATION_CHANGED"):
        await prepare_version_cleanup(
            state, source.operation_id, project, selected.index, first.review_hash
        )
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        before = store.events(run.run_id)
        with pytest.raises(VersionCleanupRejected, match="OBSERVATION_CHANGED"):
            VersionCleanupOperations(store).prepare(
                VersionCleanupPlan(review=first, index=selected.index)
            )
        assert store.events(run.run_id) == before
        ApprovalService(store).decide(run.run_id, waiting.operation.approval_id, False)
    clear = await review_version_cleanup(state, source.operation_id, project)
    assert clear.review_hash == first.review_hash


@linux
@pytest.mark.parametrize("same_bytes", [False, True])
async def test_cleanup_cannot_reuse_stale_review_for_changed_retention(tmp_path, same_bytes):
    state, _, project, _, source = await completed(
        tmp_path, original={"data": b"old"}, proposed={"data": b"new"}
    )
    before = await review_version_cleanup(state, source.operation_id, project)
    slot = project / before.versions[0].slot_path
    if same_bytes:
        replacement = slot.with_name("replacement")
        replacement.write_bytes(slot.read_bytes())
        replacement.chmod(slot.stat().st_mode & 0o777)
        replacement.replace(slot)
    else:
        slot.write_bytes(b"late user edit")
    fresh = await review_version_cleanup(state, source.operation_id, project)
    assert fresh.versions[0].status == ("ELIGIBLE" if same_bytes else "VERSION_CHANGED")
    assert fresh.versions[0].version.version_hash != before.versions[0].version.version_hash
    with pytest.raises(VersionCleanupRejected, match="OBSERVATION_CHANGED"):
        await prepare_version_cleanup(state, source.operation_id, project, 0, before.review_hash)
    if not same_bytes:
        with pytest.raises(VersionCleanupRejected, match="VERSION_NOT_ELIGIBLE"):
            await prepare_version_cleanup(state, source.operation_id, project, 0, fresh.review_hash)
    assert slot.read_bytes() == (b"old" if same_bytes else b"late user edit")


@linux
async def test_incomplete_apply_and_its_pending_resume_are_visible(tmp_path, monkeypatch):
    state, _, project, source, decision = await interrupted_linux(tmp_path, monkeypatch)
    resumed = await prepare_apply_resume(state, source.operation_id, project, decision.decision_id)
    review = await review_version_cleanup(state, source.operation_id, project)
    assert len(review.versions) == 2
    assert all(
        item.status == "RECOVERY_REQUIRED"
        and item.referenced_by == [resumed.operation.operation_id]
        for item in review.versions
    )


@linux
async def test_partial_rollback_and_pending_continuation_protect_ancestor_slots(tmp_path):
    from coding_harness.applying.rollback import prepare_rollback_continuation

    state, _, project, _, parent = await partial(tmp_path, count=3)
    continuation = await prepare_rollback_continuation(state, parent.rollback_id, project)
    checked = await review_version_cleanup(state, parent.rollback_id, project)
    first = checked.versions[0]
    assert first.status == "RECOVERY_REQUIRED" and first.referenced_by == [
        continuation.operation.rollback_id
    ]


async def assert_windows_counter(tmp_path):
    state, project, _, _, rollback = await prepared_windows(tmp_path)
    result = await rollback_in_worker(state, rollback.rollback_id)
    assert result.status == "ROLLED_BACK"
    review = await review_version_cleanup(state, rollback.rollback_id, project)
    candidate, empty = review.versions
    assert candidate.status == "ELIGIBLE" and empty.status == "MISSING"
    assert isinstance(candidate.version, WindowsObservedFile)
    pending = await prepare_version_cleanup(
        state, rollback.rollback_id, project, candidate.index, review.review_hash
    )
    assert pending.operation.plan.version == candidate and pending.files_removed == 0
    slot = project / candidate.slot_path
    clone = slot.with_name("replacement")
    clone.write_bytes(slot.read_bytes())
    clone.replace(slot)
    changed = await review_version_cleanup(state, rollback.rollback_id, project)
    assert changed.versions[0].status == "VERSION_CHANGED"


async def test_windows_simulated_cleanup_binds_the_journaled_counter_version(
    tmp_path, windows_rollback
):
    await assert_windows_counter(tmp_path)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows retained-version review")
async def test_native_windows_cleanup_binds_the_journaled_counter_version(tmp_path):
    await assert_windows_counter(tmp_path)
