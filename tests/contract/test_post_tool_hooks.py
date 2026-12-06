"""Contract tests for PostToolUse hooks and edit-time Python syntax feedback."""

import json

import pytest
from test_docker_runner import FakeDocker, report

from coding_harness.config import SandboxConfig
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.types import (
    Budget,
    ExecutionIdentity,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway
from coding_harness.tools.hooks import PythonSyntaxHook

pytestmark = pytest.mark.contract


def _tool_turn(name: str, args: dict[str, object]):
    return [
        ToolCallDelta(index=0, tool_name=name, arguments_json=json.dumps(args)),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]


async def test_python_syntax_hook_feeds_error_back_and_allows_immediate_hash_bound_repair(
    store, tmp_path
):
    original = "def add(a, b):\n    total = a + b\n    return total\n"
    runner = InMemoryRunner({"calc.py": original}, {})
    turns = [
        _tool_turn("read_file", {"path": "calc.py"}),
        # Introduce an IndentationError; hook should report it while preserving the new file hash.
        _tool_turn(
            "edit_file",
            {
                "path": "calc.py",
                "operation": "replace",
                "edits": [{"old_text": "    return total", "new_text": "      return total"}],
            },
        ),
        # Next turn omits expected_hash and fixes the broken line directly against the last write.
        _tool_turn(
            "edit_file",
            {
                "path": "calc.py",
                "operation": "replace",
                "edits": [{"old_text": "      return total", "new_text": "    return total + 1"}],
            },
        ),
        [TextDelta(text="Fixed syntax and logic."), TurnCompleted(stop_reason=StopReason.END)],
    ]
    model = ScriptedModel(turns)
    gateway = Gateway(
        runner,
        WorkspacePolicy(),
        store,
        post_tool_hooks=(PythonSyntaxHook(runner),),
    )
    app = Application(
        model,
        HistoryContext(store),
        gateway,
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
    )
    run = app.create_demo("fix calc", Budget(), content_hash("hook-script"))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert runner.files["calc.py"] == "def add(a, b):\n    total = a + b\n    return total + 1\n"

    tool_results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    bad_edit = tool_results[1]
    fixed_edit = tool_results[2]

    assert bad_edit.status == "succeeded"
    assert bad_edit.data["content_hash"] == content_hash(
        "def add(a, b):\n    total = a + b\n      return total\n"
    )
    assert bad_edit.data["syntax_check"]["status"] == "failed"
    assert bad_edit.data["syntax_check"]["path"] == "calc.py"
    assert bad_edit.data["syntax_check"]["line"] == 3
    assert "IndentationError" in bad_edit.data["syntax_check"]["message"]
    assert "Fix the syntax error" in bad_edit.data["guidance"]

    # Happy path emits no extra syntax_check clutter into the model context.
    assert fixed_edit.status == "succeeded"
    assert "syntax_check" not in fixed_edit.data

    hook_events = [e for e in store.events(run.run_id) if e.kind == "hook.post_tool"]
    assert len(hook_events) == 1
    assert hook_events[0].payload["hook"] == "python_syntax"
    assert hook_events[0].payload["syntax_check"]["line"] == 3


async def test_python_syntax_hook_checks_shebang_scripts_and_skips_non_python(store, tmp_path):
    runner = InMemoryRunner({}, {})
    turns = [
        _tool_turn(
            "edit_file",
            {"path": "notes.md", "operation": "create", "content": "def broken(:\n"},
        ),
        _tool_turn(
            "edit_file",
            {
                "path": "cli",
                "operation": "create",
                "content": "#!/usr/bin/env python3\ndef broken(:\n",
            },
        ),
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    model = ScriptedModel(turns)
    gateway = Gateway(
        runner,
        WorkspacePolicy(),
        store,
        post_tool_hooks=(PythonSyntaxHook(runner),),
    )
    app = Application(
        model,
        HistoryContext(store),
        gateway,
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
    )
    run = app.create_demo("create files", Budget(), content_hash("shebang-script"))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    assert "syntax_check" not in results[0].data
    assert results[1].data["syntax_check"]["status"] == "failed"
    assert results[1].data["syntax_check"]["line"] == 2
    assert "SyntaxError" in results[1].data["syntax_check"]["message"]


async def test_post_tool_hook_failure_does_not_abort_committed_edit(store, tmp_path):
    class FailingHook:
        name = "failing_hook"

        async def after_tool(self, action, result, context):
            raise TimeoutError("hook timed out")

    runner = InMemoryRunner({}, {})
    turns = [
        _tool_turn(
            "edit_file",
            {"path": "app.py", "operation": "create", "content": "x = 1\n"},
        ),
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    model = ScriptedModel(turns)
    gateway = Gateway(
        runner,
        WorkspacePolicy(),
        store,
        post_tool_hooks=(FailingHook(),),
    )
    app = Application(
        model,
        HistoryContext(store),
        gateway,
        store,
        lambda run_id: run_lock(tmp_path / "locks", run_id),
        lambda _: None,
    )
    run = app.create_demo("create app", Budget(), content_hash("fail-open"))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert runner.files["app.py"] == "x = 1\n"


async def test_docker_runner_check_python_syntax_parses_project_interpreter_output(tmp_path):
    run_id = "run_" + "1" * 32
    transport = FakeDocker(run_id)
    runner = DockerRunner(
        SandboxConfig(image=report().image_id),
        report(),
        run_id,
        transport,
        LocalArtifacts(tmp_path, run_id),
    )
    # Without an active task container, check is a safe no-op.
    assert await runner.check_python_syntax("a.py", "0" * 64) is None

    runner.task_mode = True
    runner.task_container = ExecutionIdentity(
        backend="docker",
        execution_id="c" * 64,
        container_name="harness-task",
        run_id=run_id,
        attempt_id="attempt_1",
    )
    transport.exec_result = DockerOutput(
        0,
        json.dumps(
            {
                "ok": False,
                "version": "3.9.25",
                "line": 37,
                "message": "IndentationError: unexpected indent",
            }
        ).encode(),
        b"",
    )
    diag = await runner.check_python_syntax("sympy/physics/units/prefixes.py", "a" * 64)
    assert diag is not None
    assert diag.line == 37
    assert diag.python_version == "3.9.25"
    assert "IndentationError" in diag.message

    # Valid syntax or non-syntax exec output returns None cleanly.
    transport.exec_result = DockerOutput(0, b'{"ok": true}', b"")
    assert await runner.check_python_syntax("a.py", "a" * 64) is None
    transport.exec_result = DockerOutput(0, b'{"bytes": 10, "entries": 1}', b"")
    assert await runner.check_python_syntax("a.py", "a" * 64) is None
