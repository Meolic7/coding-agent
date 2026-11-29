import pytest
from test_context_views import initialize, persist, round_messages
from test_structured_summary import populate, setup

from coding_harness.config import ContextConfig
from coding_harness.context.history import HistoryContext
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.history import message_groups
from coding_harness.contracts.types import Message, RunStatus, new_id
from coding_harness.core.application import Application
from coding_harness.runtime.desktop_trace import session_history

pytestmark = pytest.mark.contract


def follow(store, parent, task):
    run = Application.initialize_run(
        store,
        task,
        parent.budget,
        parent.model_config_hash,
        store.read_session(parent.session_id).project_id,
        parent.execution_mode,
        parent=parent,
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    return run


def test_desktop_sessions_group_runs_and_delete_the_whole_chat(store, tmp_path):
    root = initialize(store)
    store.transition(root.run_id, RunStatus.RUNNING)
    store.transition(root.run_id, RunStatus.COMPLETED)
    child = follow(store, root, "Second message")
    other = initialize(store)
    state = tmp_path / "control"
    assert session_history(state)[root.session_id] == [
        (child.run_id, child.task_text),
        (root.run_id, root.task_text),
    ]
    with pytest.raises(ValueError, match="进行中"):
        store.delete_session(root.session_id)
    store.transition(child.run_id, RunStatus.COMPLETED)
    store.delete_session(root.session_id)
    assert list(session_history(state)) == [other.session_id]
    assert store.messages(child.run_id)[0].content == child.task_text
    with pytest.raises(ValueError, match="会话已删除"):
        follow(store, child, "stale window")


@pytest.mark.parametrize("strategy", ["none", "recent_only", "evidence_summary"])
async def test_followup_applies_strategy_to_actual_ancestor_messages(store, strategy):
    parent = initialize(store)
    store.transition(parent.run_id, RunStatus.RUNNING)
    old = round_messages(parent.run_id, content="first-observation " + "x" * 14000)
    latest = round_messages(parent.run_id, content="last-observation")
    persist(store, old + latest)
    store.transition(parent.run_id, RunStatus.COMPLETED)
    sibling = follow(store, parent, "Independent branch")
    child = follow(store, parent, "Continue the draft")
    context = BoundedHistoryContext(
        store,
        ContextConfig(
            strategy=strategy,
            keep_recent_rounds=1,
            max_input_tokens=100000 if strategy == "none" else 10000,
            summary_max_input_tokens=4096 if strategy == "evidence_summary" else None,
        ),
        [],
        "trusted",
    )
    selected = await context.build(child.run_id)
    assert [m.content for m in selected if m.role == "user"] == [parent.task_text, child.task_text]
    assert all(m.run_id == child.run_id for m in selected)
    groups = message_groups(selected, child.run_id)
    assert groups[-2][-1].tool_result == latest[-1].tool_result
    ids = {m.message_id for m in selected}
    assert (old[-1].message_id in ids) == (strategy == "none")
    assert any(m.message_id.startswith("evidence_view_") for m in selected) == (
        strategy == "evidence_summary"
    )
    assert store.messages(sibling.run_id)[0].message_id not in ids
    assert len(store.messages(child.run_id)) == 1
    assert store.messages(parent.run_id)[-1] == latest[-1]


async def test_structured_followup_summarizes_ancestor_tools_with_both_user_requests(
    store, monkeypatch
):
    rid, context, requests = setup(store, monkeypatch)
    parent = store.read_run(rid)
    populate(store, rid)
    store.transition(rid, RunStatus.COMPLETED)
    child = follow(store, parent, "Use that previous result")
    selected = await context.build(child.run_id)
    assert requests and requests[0]["groups"][0][-1]["role"] == "tool"
    assert [u["text"] for u in requests[0]["task"]] == [parent.task_text, child.task_text]
    assert selected[1].message_id.startswith("summary_view_")
    assert selected[-1].content == child.task_text


async def test_legacy_transcript_and_interrupted_batch_are_replayed_from_records(store):
    root = initialize(store)
    store.transition(root.run_id, RunStatus.RUNNING)
    store.transition(root.run_id, RunStatus.COMPLETED)
    legacy = root.model_copy(
        update={
            "run_id": new_id("run"),
            "parent_run_id": root.run_id,
            "task_text": "Second task",
        }
    )
    store.create_run(legacy)
    first = Message(
        run_id=legacy.run_id, role="user", content="legacy clipped transcript\nSecond task"
    )
    persist(store, [first])
    calls, result, missing = round_messages(legacy.run_id, count=2)
    persist(store, [calls, result])
    store.transition(legacy.run_id, RunStatus.RUNNING)
    store.transition(legacy.run_id, RunStatus.FAILED)
    child = follow(store, legacy, "Continue after interruption")
    context = HistoryContext(store)
    selected = await context.build(child.run_id)
    assert [m.content for m in selected if m.role == "user"] == [
        root.task_text,
        legacy.task_text,
        child.task_text,
    ]
    replayed = next(m for m in selected if m.tool_calls)
    assert replayed.tool_calls == calls.tool_calls[:1]
    assert result.tool_result in [m.tool_result for m in selected]
    assert missing.tool_result not in [m.tool_result for m in selected]
    assert "FAILED" in selected[-2].content
    assert store.messages(legacy.run_id)[0] == first
