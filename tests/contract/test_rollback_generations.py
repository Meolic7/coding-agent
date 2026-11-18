"""Multi-generation rollbacks preserve every confirmed prefix and retained version."""

import json
import os
import sys
from contextlib import closing

import pytest
from test_apply_review import source
from test_rollback_continuation import approve, partial
from test_windows_apply_execution import approve as approve_apply
from test_windows_rollback_execution import approve as approve_windows
from test_windows_rollback_execution import windows_host as windows_host
from test_windows_rollback_execution import windows_rollback as windows_rollback

from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply
from coding_harness.applying.rollback import prepare_rollback, prepare_rollback_continuation
from coding_harness.applying.rollback_execute import execute_rollback, rollback_in_worker
from coding_harness.applying.rollback_recovery import rollback_recovery_in_worker
from coding_harness.contracts.rollback import RollbackContinuationPlan, continuation_changes
from coding_harness.state.rollback import RollbackOperations
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
linux = pytest.mark.skipif(sys.platform != "linux", reason="Native Linux atomic rollback")


def read_view(state, key):
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        return RollbackOperations(store).view(key)


def stop_after_one(state, operation, monkeypatch):
    real = RollbackOperations.file_restored

    def request_stop(operations, key, **result):
        real(operations, key, **result)
        operations.request_cancel(key)

    with monkeypatch.context() as patch:
        patch.setattr(RollbackOperations, "file_restored", request_stop)
        current = execute_rollback(state, operation.rollback_id)
    assert current.status == "ROLLBACK_CANCELLED" and current.files_written == 1
    return current


async def next_operation(state, project, predecessor):
    pending = await prepare_rollback_continuation(state, predecessor.rollback_id, project)
    assert pending.status == "WAITING_APPROVAL"
    operation = pending.operation
    assert isinstance(operation.plan, RollbackContinuationPlan)
    assert operation.plan.parent_plan == predecessor.plan
    assert operation.approval_id != predecessor.approval_id
    approve(state, operation.plan.source.plan.source_run_id, operation)
    return operation


async def finish_chain(state, project, first, monkeypatch):
    history = [first]
    parent = first.operation
    for remaining in (3, 2):
        child = await next_operation(state, project, parent)
        assert len(child.plan.changes) == remaining
        history.append(stop_after_one(state, child, monkeypatch))
        parent = child
    last = await next_operation(state, project, parent)
    result = await rollback_in_worker(state, last.rollback_id)
    assert result.status == "ROLLED_BACK" and result.files_written == 1
    assert all(read_view(state, item.operation.rollback_id) == item for item in history)
    reviewed = await rollback_recovery_in_worker(state, last.rollback_id, project)
    assert reviewed.status == "REVIEWED_NOT_AUTHORIZED" and reviewed.confirmed_file_results == 1
    assert [entry.assessment for entry in reviewed.entries] == ["UNCHANGED_UNSELECTED"] * 3 + [
        "RECORDED_RESTORE_OBSERVED"
    ]
    assert [len(entry.ancestor_counters) for entry in reviewed.entries] == [1, 2, 3, 3]
    for entry in reviewed.entries:
        expected = [
            item.operation.rollback_id
            for item in history
            if any(
                change.source_index == entry.source_index for change in item.operation.plan.changes
            )
        ]
        assert [version.anchor.rollback_id for version in entry.ancestor_counters] == expected
        assert all(version.matches_plan for version in entry.ancestor_counters)
    return history, last


@linux
async def test_native_linux_continues_through_three_independent_approvals(tmp_path, monkeypatch):
    state, _, project, _, parent = await partial(tmp_path, count=4)
    history, last = await finish_chain(
        state, project, read_view(state, parent.rollback_id), monkeypatch
    )
    for entry, operation in zip("abcd", [item.operation for item in history] + [last], strict=True):
        assert (project / entry).read_bytes() == f"old {entry}".encode()
        assert (project / operation.slot_path(0)).read_bytes() == f"new {entry}".encode()


async def assert_windows_chain(tmp_path, monkeypatch):
    state, run, project, _ = source(
        tmp_path,
        original={"b.txt": b"old b\r\n", "d.txt": b"old d\r\n"},
        proposed={"a.txt": b"new a\r\n", "c.txt": b"new c\r\n"},
    )
    apply = await prepare_apply(state, run.run_id, project)
    approve_apply(state, apply)
    applied = await apply_in_worker(state, apply.operation.operation_id)
    assert applied.status == "APPLIED"
    proposal = await prepare_rollback(state, applied.operation.operation_id, project)
    approve_windows(state, proposal.operation)
    first = stop_after_one(state, proposal.operation, monkeypatch)
    history, _ = await finish_chain(state, project, first, monkeypatch)
    assert not (project / "a.txt").exists() and not (project / "c.txt").exists()
    assert (project / "b.txt").read_bytes() == b"old b\r\n"
    assert (project / "d.txt").read_bytes() == b"old d\r\n"
    assert (project / history[0].operation.slot_path(0)).read_bytes() == b"new a\r\n"
    assert (project / history[2].operation.slot_path(0)).read_bytes() == b"new c\r\n"


async def test_windows_simulation_continues_across_multiple_generations(
    tmp_path, windows_rollback, monkeypatch
):
    await assert_windows_chain(tmp_path, monkeypatch)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Native Windows rollback generation acceptance")
async def test_native_windows_continues_across_multiple_generations(tmp_path, monkeypatch):
    await assert_windows_chain(tmp_path, monkeypatch)


@linux
@pytest.mark.parametrize("changed", ["file", "control"])
async def test_earliest_generation_change_rejects_before_new_approval_is_consumed(
    tmp_path, monkeypatch, changed
):
    state, _, project, _, parent = await partial(tmp_path, count=3)
    first = await next_operation(state, project, parent)
    first_result = stop_after_one(state, first, monkeypatch)
    second = await next_operation(state, project, first)
    if changed == "file":
        counter = project / parent.slot_path(0)
        replacement = counter.with_name("replacement")
        replacement.write_bytes(counter.read_bytes())
        replacement.replace(counter)
    else:
        with closing(SQLiteStore(state / "state.sqlite3")) as store, store.transaction():
            raw = store.db.execute(
                "SELECT data FROM approvals WHERE approval_id=?", (parent.approval_id,)
            ).fetchone()[0]
            changed_approval = json.loads(raw)
            changed_approval["expires_at"] = "2030-01-01T00:00:00Z"
            store.db.execute(
                "UPDATE approvals SET data=? WHERE approval_id=?",
                (json.dumps(changed_approval), parent.approval_id),
            )
    reviewed = await rollback_recovery_in_worker(state, first.rollback_id, project)
    assert reviewed.status == "REQUIRES_ATTENTION"
    assert reviewed.source_control_matches_plan == (changed == "file")
    if changed == "file":
        assert not reviewed.entries[0].ancestor_counters[0].matches_plan
    result = await rollback_in_worker(state, second.rollback_id)
    assert result.status == "ROLLBACK_CONFLICT" and result.files_written == 0
    assert result.approval.approval.consumed_at is None
    assert (project / "c").read_bytes() == b"new c"
    assert read_view(state, first.rollback_id) == first_result


@linux
async def test_nested_approval_cannot_omit_an_earlier_version_anchor(tmp_path, monkeypatch):
    state, _, project, _, parent = await partial(tmp_path, count=3)
    first = await next_operation(state, project, parent)
    stop_after_one(state, first, monkeypatch)
    report = await rollback_recovery_in_worker(state, first.rollback_id, project)
    changed = report.entries[0].model_copy(update={"ancestor_counters": []})
    report = report.model_copy(update={"entries": [changed, *report.entries[1:]]})
    with pytest.raises(ValueError, match="ROLLBACK_CONTINUATION_SCOPE_MISMATCH"):
        continuation_changes(first.plan, report)
