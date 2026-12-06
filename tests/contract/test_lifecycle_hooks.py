import pytest

from coding_harness.bootstrap import _tool
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.hooks import PreToolDecision, PythonSyntaxHook, UnresolvedSyntaxStopHook

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("exception", [False, True])
async def test_pre_hook_denial_and_exception_never_launch_runner(system, exception):
    class Block:
        name = "block"

        async def before_tool(self, action, context):
            if exception:
                raise RuntimeError("private diagnostic")
            return PreToolDecision(effect="deny", reason="not allowed")

    turns = [
        _tool("list_files", {}),
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, runner, _, run = system(turns)
    app.loop.tools.pre_tool_hooks = (Block(),)
    result = await app.execute(run.run_id)
    assert result.attempts[0].result.status == "denied"
    assert not runner.executions
    assert any(e.kind == "hook.pre_tool" for e in app.store.events(run.run_id))


async def test_unresolved_syntax_retries_exactly_twice(system):
    end = [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)]
    turns = [
        _tool("edit_file", {"operation": "create", "path": "bad.py", "content": "if (:"}),
        end,
        end,
        end,
    ]
    runner = InMemoryRunner({}, {})
    app, _, _, run = system(turns, runner=runner)
    app.loop.tools.post_tool_hooks = (PythonSyntaxHook(runner),)
    app.loop.stop_hooks = (UnresolvedSyntaxStopHook(app.store),)
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED" and result.run.model_turns == 4
    assert [
        e.payload["decision"] for e in app.store.events(run.run_id) if e.kind == "hook.stop"
    ] == ["retry", "retry", "limit"]


async def test_allow_hook_cannot_authorize_readonly_denial(system):
    class Allow:
        name = "allow"

        async def before_tool(self, action, context):
            pytest.fail("A denied action reached the hook")

    from coding_harness.contracts.types import PolicyContext, RunStatus, ToolCall, new_id

    app, runner, _, run = system([])
    app.store.transition(run.run_id, RunStatus.RUNNING)
    app.loop.tools.pre_tool_hooks = (Allow(),)
    result = await app.loop.tools.execute(
        ToolCall(
            tool_call_id=new_id("call"),
            model_turn_id=new_id("turn"),
            tool_name="run_command",
            arguments={"argv": ["pwd"]},
        ),
        PolicyContext(run_id=run.run_id, revision=run.policy_revision, profile="readonly"),
    )
    assert result.status == "denied" and not runner.executions


async def test_stop_hook_releases_after_successful_repair(system):
    end = [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)]
    turns = [
        _tool("edit_file", {"operation": "create", "path": "bad.py", "content": "if (:"}),
        end,
        _tool(
            "edit_file", {"path": "bad.py", "edits": [{"old_text": "if (:", "new_text": "pass"}]}
        ),
        end,
    ]
    runner = InMemoryRunner({}, {})
    app, _, _, run = system(turns, runner=runner)
    app.loop.tools.post_tool_hooks = (PythonSyntaxHook(runner),)
    app.loop.stop_hooks = (UnresolvedSyntaxStopHook(app.store),)
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED"
    assert runner.files["bad.py"] == "pass"
    assert [
        e.payload["decision"] for e in app.store.events(run.run_id) if e.kind == "hook.stop"
    ] == ["retry", "allow"]


async def test_optional_ruff_hook_returns_only_reported_issues(system):
    from coding_harness.tools.hooks import RuffDiagnosticHook

    class Backend:
        async def ruff_diagnostics(self, path, digest):
            assert path == "mod.py" and len(digest) == 64
            return ["F821 line 1"]

    app, _, _, run = system(
        [
            _tool(
                "edit_file", {"operation": "create", "path": "mod.py", "content": "print(missing)"}
            ),
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    app.loop.tools.post_tool_hooks = (RuffDiagnosticHook(Backend()),)
    summary = await app.execute(run.run_id)
    assert summary.attempts[0].result.data["ruff_diagnostics"] == ["F821 line 1"]
