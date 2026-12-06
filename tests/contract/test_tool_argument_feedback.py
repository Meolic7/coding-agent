import pytest

from coding_harness.bootstrap import _tool
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "tool,arguments,expected",
    [
        ("list_files", {"glob": "**/*"}, ["glob", "*.js"]),
        (
            "read_file",
            {"start_line": 0, "extra": True},
            ["path", "start_line", "extra", "max_bytes"],
        ),
        ("search", {"query": ""}, ["query", "minLength"]),
        (
            "edit_file",
            {"path": "x", "content": "private body"},
            ["replace", "edits", "old_text/new_text", "omit content"],
        ),
        (
            "edit_file",
            {"path": "x", "operation": "invalid"},
            ["operation", "create", "update", "delete"],
        ),
        (
            "edit_file",
            {"path": "x", "operation": "delete", "content": "private body"},
            ["expected_hash", "64 lowercase hex", "content", "empty string"],
        ),
        ("run_command", {"argv": ["python", 3]}, ["argv[1]", "string"]),
    ],
)
async def test_argument_feedback_reaches_next_model_turn(system, tool, arguments, expected):
    app, runner, model, run = system(
        [
            _tool(tool, arguments),
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    summary = await app.execute(run.run_id)
    feedback = model.requests[1].messages[-1].tool_result.error
    assert feedback == summary.attempts[0].result.error
    assert feedback.retryable and feedback.code == "INVALID_TOOL_ARGUMENTS"
    assert all(item in feedback.message for item in expected)
    assert "private body" not in feedback.message
    assert not runner.executions


async def test_corrected_command_runs_after_validation_error(system):
    argv = ["pytest", "-q"]
    app, runner, model, run = system(
        [
            _tool("run_command", {"argv": argv, "cwd": "/workspace", "timeout_seconds": 301}),
            _tool("run_command", {"argv": argv}),
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert [a.status for a in summary.attempts] == ["DENIED", "SUCCEEDED"]
    feedback = model.requests[1].messages[-1].tool_result.error.message
    assert all(
        item in feedback
        for item in ("cwd", "project-relative", "timeout_seconds", "1", "300", "301")
    )
    assert len(runner.executions) == 1
    assert runner.executions[0].action.arguments["timeout_seconds"] == 60
