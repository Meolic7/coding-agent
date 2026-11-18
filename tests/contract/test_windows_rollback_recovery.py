"""Read-only Windows rollback observations and durable moved-file evidence."""

import json
import os
from contextlib import closing

import pytest
from test_windows_rollback_execution import prepared
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback
from typer.testing import CliRunner

from coding_harness.applying import rollback_recovery
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.cli.main import app
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.rollback import WindowsRollbackResult
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def control_dump(state):
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return list(store.db.iterdump())


async def assert_recovery(tmp_path):
    state, project, _, original, operation = await prepared(tmp_path)
    result = await rollback_in_worker(state, operation.rollback_id)
    assert result.status == "ROLLED_BACK"
    before = control_dump(state)
    checked = await rollback_recovery.rollback_recovery_in_worker(
        state, operation.rollback_id, project
    )
    assert checked.status == "REVIEWED_NOT_AUTHORIZED"
    assert checked.source_control_matches_plan and checked.operation_status == "ROLLED_BACK"
    assert checked.confirmed_file_results == checked.recorded_files_written == 2
    assert checked.files_written == 0 and not checked.continuation_authorized
    removed, restored = checked.entries
    assert [entry.assessment for entry in checked.entries] == ["RECORDED_RESTORE_OBSERVED"] * 2
    assert removed.current.content_hash is None and removed.counter_state == "EXPECTED_CANDIDATE"
    assert restored.current_state == "RESTORED" and restored.counter_state == "MISSING"
    assert restored.original_matches_plan is False and not original.exists()
    first, second = result.file_journal
    assert isinstance(first, WindowsRollbackResult) and first.windows_moved == removed.counter
    assert isinstance(second, WindowsRollbackResult) and second.windows_moved == restored.current
    assert isinstance(restored.current, WindowsObservedFile) and restored.current.mode is None
    assert control_dump(state) == before
    return state, project, operation


async def test_windows_rollback_review_checks_both_moved_versions_without_writes(
    tmp_path, windows_rollback
):
    await assert_recovery(tmp_path)


@pytest.mark.parametrize("side", ["restored", "counter"])
async def test_windows_rollback_review_detects_replacement_with_identical_bytes(
    tmp_path, windows_rollback, side
):
    state, project, operation = await assert_recovery(tmp_path)
    suspect = project / (operation.slot_path(0) if side == "counter" else "delete.txt")
    duplicate = suspect.with_name("replacement")
    duplicate.write_bytes(suspect.read_bytes())
    duplicate.replace(suspect)
    before = control_dump(state)
    result = await rollback_recovery.rollback_recovery_in_worker(
        state, operation.rollback_id, project
    )
    assert result.status == "REQUIRES_ATTENTION" and result.confirmed_file_results == 2
    first, second = result.entries
    changed = first if side == "counter" else second
    assert changed.assessment == "DIVERGED"
    assert changed.current_state == "RESTORED"
    assert control_dump(state) == before


def test_windows_cli_reports_legacy_journal_without_inventing_versions(tmp_path, windows_rollback):
    import asyncio

    state, project, operation = asyncio.run(assert_recovery(tmp_path))
    with closing(SQLiteStore(state / "state.sqlite3")) as store, store.transaction():
        events = store.db.execute(
            "SELECT seq, data FROM rollback_events WHERE rollback_id=? AND kind='file.restored'",
            (operation.rollback_id,),
        ).fetchall()
        for seq, raw in events:
            legacy = json.loads(raw)
            del legacy["windows_moved"]
            store.db.execute(
                "UPDATE rollback_events SET data=? WHERE rollback_id=? AND seq=?",
                (json.dumps(legacy, sort_keys=True), operation.rollback_id, seq),
            )
    before = control_dump(state)
    output = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "review-rollback-recovery",
            operation.rollback_id,
            "--project",
            str(project),
            "--json",
        ],
    )
    assert output.exit_code == 6
    review = json.loads(output.output)["review"]
    assert review["status"] == "REQUIRES_ATTENTION" and review["confirmed_file_results"] == 2
    assert [entry["assessment"] for entry in review["entries"]] == [
        "RECORDED_RESTORE_VERSION_UNKNOWN"
    ] * 2
    assert control_dump(state) == before


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows restore evidence and recovery worker")
async def test_native_windows_rollback_recovery_verifies_restored_identity(tmp_path):
    await assert_recovery(tmp_path)
