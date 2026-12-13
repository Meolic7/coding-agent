from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from test_session_context import follow

from coding_harness.contracts.errors import CancellationRequested, HarnessError
from coding_harness.contracts.types import (
    Budget,
    Decision,
    ProposedAction,
    RunStatus,
    ToolAttempt,
    ToolResult,
    action_hash,
    content_hash,
    new_id,
)
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def allowed(run, tool, **args):
    digest = action_hash(tool, args)
    return (
        ProposedAction(tool_name=tool, arguments=args, arguments_hash=digest),
        Decision(
            effect="ALLOW",
            policy_revision=run.policy_revision,
            reason_code="WORKSPACE_AUTHORIZED",
            action_hash=digest,
        ),
    )


def prepare(store, run, tool="read_ptc", *, start=True, **args):
    action, decision = allowed(run, tool, **args)
    attempt = ToolAttempt(
        attempt_id=new_id("attempt"),
        run_id=run.run_id,
        tool_call_id=new_id("call"),
        status="PREPARED",
        action=action,
        decision=decision,
    )
    store.prepare_attempt(attempt)
    if start:
        store.start_attempt(attempt.attempt_id)
    return attempt


def finish(store, attempt, status="succeeded", **data):
    store.finish_attempt(
        attempt.attempt_id,
        ToolResult(tool_call_id=attempt.tool_call_id, status=status, data=data),
    )


@pytest.fixture
def active(system, store):
    *_, run = system([], budget=Budget(max_tool_calls=3))
    return store.transition(run.run_id, RunStatus.RUNNING)


def test_nested_reads_charge_once_without_extra_messages_or_attempts(store, active):
    parent = prepare(store, active).attempt_id
    messages = store.messages(active.run_id)
    search, decision = allowed(active, "search", query="x")
    store.start_ptc_tool(parent, "lookup", search, decision)
    assert store.events(active.run_id)[-1].payload == {
        "parent_attempt_id": parent,
        "attempt_id": "lookup",
        "tool_name": "search",
        "arguments_hash": search.arguments_hash,
        "arguments": search.arguments,
    }
    with pytest.raises(ValueError):
        store.start_ptc_tool(parent, "lookup", search, decision)
    read = allowed(active, "read_file", path="x.py")
    store.start_ptc_tool(parent, "first", *read)
    with pytest.raises(HarnessError, match="TOOL_CALL_BUDGET") as exc:
        store.start_ptc_tool(parent, "second", *read)
    assert exc.value.error.layer == "budget"
    assert store.read_run(active.run_id).tool_calls == 3
    assert len([e for e in store.events(active.run_id) if e.kind == "ptc.started"]) == 2
    assert store.messages(active.run_id) == messages
    assert [a.attempt_id for a in store.attempts(active.run_id)] == [parent]


def test_concurrent_nested_reads_cannot_overdraw_last_slot(store, active, tmp_path):
    parent = prepare(store, active).attempt_id
    store.start_ptc_tool(parent, "lookup", *allowed(active, "search", query="x"))
    barrier = Barrier(2)

    def charge(path):
        with closing(SQLiteStore(tmp_path / "control" / "state.sqlite3")) as other:
            barrier.wait(timeout=5)
            try:
                other.start_ptc_tool(parent, path, *allowed(active, "read_file", path=path))
            except HarnessError as exc:
                return exc.error.code
            return "STARTED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(charge, ["a", "b"])) == ["STARTED", "TOOL_CALL_BUDGET"]
    assert store.read_run(active.run_id).tool_calls == 3
    assert len([e for e in store.events(active.run_id) if e.kind == "ptc.started"]) == 2


@pytest.mark.parametrize("case", ["prepared", "wrong_tool", "finished", "inactive", "cancel"])
def test_nested_read_requires_active_parent(store, active, case):
    tool = "read_file" if case == "wrong_tool" else "read_ptc"
    parent = prepare(store, active, tool, start=case != "prepared")
    if case == "finished":
        finish(store, parent)
    if case == "inactive":
        store.transition(active.run_id, RunStatus.FAILED)
    if case == "cancel":
        store.request_cancel(active.run_id)
    with pytest.raises(CancellationRequested if case == "cancel" else ValueError):
        store.start_ptc_tool(parent.attempt_id, "child", *allowed(active, "search", query="x"))
    assert store.read_run(active.run_id).tool_calls == 1
    assert not any(e.kind == "ptc.started" for e in store.events(active.run_id))


def test_nested_read_rejects_unbound_decisions_and_other_tools_before_charging(store, active):
    parent = prepare(store, active).attempt_id
    action, decision = allowed(active, "search", query="x")
    for invalid in [
        allowed(active, "edit_file", path="a"),
        allowed(active, "read_ptc"),
        (action.model_copy(update={"arguments": {"query": "y"}}), decision),
        (action, decision.model_copy(update={"action_hash": content_hash("other")})),
        (action, decision.model_copy(update={"policy_revision": "stale"})),
        (action, decision.model_copy(update={"effect": "ASK"})),
        (action, decision.model_copy(update={"effect": "DENY"})),
    ]:
        with pytest.raises(ValueError):
            store.start_ptc_tool(parent, "child", *invalid)
    assert store.read_run(active.run_id).tool_calls == 1
    assert not any(e.kind == "ptc.started" for e in store.events(active.run_id))


def test_only_displayed_successful_snippets_grant_versions(store, active):
    shown = {"path": "shown", "content_hash": content_hash("whole file"), "content": "whole"}
    hidden = {**shown, "path": "hidden"}
    finish(
        store,
        prepare(store, active),
        snippets=[
            None,
            shown,
            {**hidden, "content": ""},
            {**hidden, "content": False},
            {**hidden, "content_hash": "invalid"},
        ],
        matches=[hidden],
    )
    finish(store, prepare(store, active), status="failed", snippets=[hidden])
    finish(store, prepare(store, active), snippets=hidden)
    assert store.latest_file_hash(active.run_id, "shown") == shown["content_hash"]
    assert store.latest_file_hash(active.run_id, "hidden") is None


def test_versions_survive_reopen_and_obey_history_order_and_deletion(store, active, tmp_path):
    first, second, third = (content_hash(x) for x in ("one", "two", "three"))
    finish(store, prepare(store, active, "read_file", path="a"), content_hash=first)
    snippet = {"path": "a", "content_hash": second, "content": "two"}
    finish(store, prepare(store, active), snippets=[snippet])
    store.transition(active.run_id, RunStatus.COMPLETED)
    child = follow(store, active, "continue")
    with closing(SQLiteStore(tmp_path / "control" / "state.sqlite3")) as reopened:
        assert reopened.latest_file_hash(child.run_id, "a") == second
    finish(store, prepare(store, child, "edit_file", path="a"), content_hash=third)
    finish(store, prepare(store, child), snippets=[{**snippet, "path": "b"}])
    assert store.latest_file_hash(child.run_id, "a") == third
    assert store.latest_file_hash(child.run_id, "b") == second
    finish(store, prepare(store, child, "edit_file", path="a", operation="delete"))
    assert store.latest_file_hash(child.run_id, "a") is None
