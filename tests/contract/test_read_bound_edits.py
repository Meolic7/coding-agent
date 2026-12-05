import pytest
from test_agent import final_turn, tool_turn
from test_session_context import follow

from coding_harness.contracts.types import (
    Budget,
    PolicyContext,
    RunStatus,
    ToolCall,
    content_hash,
    new_id,
)
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import definitions

pytestmark = pytest.mark.contract
PATH = "file.txt"
EDIT = {"path": PATH, "edits": [{"old_text": "before", "new_text": "after"}]}


async def test_optional_version_binds_actual_read_and_keeps_model_arguments(system, store):
    app, runner, _, run = system(
        [tool_turn(args={"path": PATH}), tool_turn("edit_file", EDIT), final_turn()],
        runner=InMemoryRunner({PATH: "before\n"}, {}),
    )
    assert (await app.execute(run.run_id)).run.status == RunStatus.COMPLETED
    read, write = store.attempts(run.run_id)
    assert write.action.arguments["expected_hash"] == read.result.data["content_hash"]
    assert write.action.arguments["operation"] == "replace"
    assert write.result.status == "succeeded" and runner.files[PATH] == "after\n"
    call = next(
        c for m in store.messages(run.run_id) for c in m.tool_calls if c.tool_name == "edit_file"
    )
    assert call.arguments == EDIT
    schema = next(t.parameters for t in definitions() if t.name == "edit_file")
    assert "operation" not in schema["required"]


async def test_stale_file_needs_fresh_read_and_ambiguous_text_is_never_written(system, store):
    runner = InMemoryRunner({PATH: "before\n"}, {})
    app, _, _, run = system([], runner=runner)
    store.transition(run.run_id, RunStatus.RUNNING)
    gateway = app.loop.tools
    context = PolicyContext(run_id=run.run_id, revision=run.policy_revision)

    async def request(name, args):
        return await gateway.execute(
            ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=new_id("turn"),
                tool_name=name,
                arguments=args,
            ),
            context,
        )

    assert (await request("edit_file", EDIT)).error.code == "EDIT_REQUIRES_READ"
    await request("read_file", {"path": PATH})
    runner.files[PATH] = "before\nbefore\n"
    conflict = await request("edit_file", EDIT)
    assert conflict.error.code == "FILE_CONFLICT" and "read_file" in conflict.error.message
    await request("read_file", {"path": "./" + PATH})
    assert (await request("edit_file", EDIT)).error.code == "EDIT_TEXT_AMBIGUOUS"
    assert runner.files[PATH] == "before\nbefore\n"
    unique = {"path": PATH, "edits": [{"old_text": "before\nbefore", "new_text": "after"}]}
    assert (await request("edit_file", unique)).status == "succeeded"
    assert runner.files[PATH] == "after\n"


async def test_inherit_read_only_along_same_chat_and_path(system, store):
    app, _, _, root = system(
        [tool_turn(args={"path": PATH}), final_turn()], runner=InMemoryRunner({PATH: "before"}, {})
    )
    await app.execute(root.run_id)
    child = follow(store, root, "continue")
    assert store.latest_read_hash(child.run_id, PATH) == content_hash("before")
    assert store.latest_read_hash(child.run_id, "other.txt") is None
    _, _, _, other = system([])
    assert store.latest_read_hash(other.run_id, PATH) is None


async def test_approval_reuses_the_reviewed_version(system, store, tmp_path, monkeypatch):
    from test_tool_approval import AskWrites, MemoryBinding, application, approve

    from coding_harness.models.scripted import ScriptedModel
    from coding_harness.policy.approvals import ApprovalService

    runner = InMemoryRunner({PATH: "before"}, {})
    model = ScriptedModel(
        [tool_turn(args={"path": PATH}), tool_turn("edit_file", EDIT), final_turn()]
    )
    service = ApprovalService(store)
    app = application(store, tmp_path, runner, model, AskWrites(), MemoryBinding(runner), service)

    run = app.create_demo("approval", Budget(), content_hash("script"))
    assert (await app.execute(run.run_id)).run.status == RunStatus.WAITING_APPROVAL
    action = store.attempts(run.run_id)[-1].action
    assert action.arguments["expected_hash"] == content_hash("before")
    approve(service, run.run_id)
    monkeypatch.setattr(
        store, "latest_read_hash", lambda *_: pytest.fail("must use the approved hash")
    )
    assert (await app.continue_approval(run.run_id)).run.status == RunStatus.COMPLETED
    assert runner.files[PATH] == "after"


async def test_explicit_hashes_and_whole_file_operations_keep_original_guards(system, store):
    runner = InMemoryRunner({PATH: "before"}, {})
    calls = [
        tool_turn(args={"path": PATH}),
        tool_turn("edit_file", {**EDIT, "expected_hash": content_hash("another version")}),
        tool_turn("edit_file", {**EDIT, "expected_hash": content_hash("before")}),
        tool_turn("edit_file", {"path": PATH, "operation": "update", "content": "overwrite"}),
        tool_turn("edit_file", {"path": PATH, "operation": "delete"}),
        final_turn(),
    ]
    app, _, _, run = system(calls, runner=runner)
    await app.execute(run.run_id)
    outcomes = [a.result for a in store.attempts(run.run_id)]
    assert [r.error.code if r.error else r.status for r in outcomes] == [
        "succeeded",
        "FILE_CONFLICT",
        "succeeded",
        "INVALID_TOOL_ARGUMENTS",
        "INVALID_TOOL_ARGUMENTS",
    ]
    assert runner.files[PATH] == "after"
