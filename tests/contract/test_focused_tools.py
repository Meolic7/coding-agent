import json

import pytest

from coding_harness.contracts.types import (
    Budget,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize
from coding_harness.tools.search_context import merge_search_context

pytestmark = pytest.mark.contract


def test_focused_read_defaults_preserve_action_identity():
    for name, args, optional in [
        ("search", {"query": "a"}, {"context_lines": 0}),
        ("read_file", {"path": "a"}, {"max_lines": None}),
    ]:
        action = normalize(name, args)
        assert action == normalize(name, {**args, **optional})
        assert not optional.keys() & action.arguments.keys()


async def test_overlapping_search_returns_each_source_line_once(system):
    lines = ["begin", "hit 2", "hit 3", "", "gap", "hit 6", "end"]
    runner = InMemoryRunner({"a": "\n".join(lines), "b": "hit b\nlast"}, {})
    app, _, model, run = system(
        [
            [
                ToolCallDelta(
                    index=0, tool_name="search", arguments_json='{"query":"hit","context_lines":2}'
                ),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        runner=runner,
    )
    await app.execute(run.run_id)
    result = model.requests[-1].messages[-1].tool_result
    assert result == merge_search_context(result)
    hits = result.data["matches"]
    assert [(h["path"], h["line"]) for h in hits] == [("a", 2), ("a", 3), ("a", 6), ("b", 1)]
    shown = [
        (h["path"], i, text)
        for h in hits
        for i, text in enumerate(
            [*h["before"], h["text"], *h["after"]], h["line"] - len(h["before"])
        )
    ]
    assert shown == [("a", i, s) for i, s in enumerate(lines, 1)] + [
        ("b", 1, "hit b"),
        ("b", 2, "last"),
    ]


async def test_repeated_command_diagnostic_reaches_next_model_turn(system):
    commands = [("check", "one"), ("check", "two")]
    runner = InMemoryRunner({}, {cmd: (1, "", "Runtime component unavailable") for cmd in commands})
    turns = [
        [
            ToolCallDelta(
                index=0, tool_name="run_command", arguments_json=json.dumps({"argv": cmd})
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for cmd in commands
    ]
    turns.append(
        [TextDelta(text="Verification blocked"), TurnCompleted(stop_reason=StopReason.END)]
    )
    app, _, model, run = system(turns, runner=runner)
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    assert "repeated_diagnostic" not in results[0].data
    assert (
        results[1].data["repeated_diagnostic"]["previous_tool_call_id"] == results[0].tool_call_id
    )


@pytest.mark.parametrize("repeat", [False, True])
async def test_command_failure_limit_tracks_repeated_checks(system, repeat):
    checks = {
        ("check", "import"): (1, "", "ImportError"),
        ("check", "installed"): (1, "", ""),
        ("check", "behavior"): (1, "first case passed", "AssertionError"),
    }
    commands = [next(iter(checks))] * 3 if repeat else list(checks)
    turns = [
        [
            ToolCallDelta(
                index=0, tool_name="run_command", arguments_json=json.dumps({"argv": cmd})
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for cmd in commands
    ]
    turns.append([TextDelta(text="Reviewed results"), TurnCompleted(stop_reason=StopReason.END)])
    app, _, model, run = system(turns, runner=InMemoryRunner({}, checks))
    result = await app.execute(run.run_id)
    if repeat:
        assert result.run.status == "COMPLETED"
        assert (
            "已失败 3 次" in model.requests[-1].messages[-1].tool_result.data["verification_stop"]
        )
    else:
        assert result.run.status == "COMPLETED"
        assert model.requests[-1].messages[-1].tool_result.stderr_preview == "AssertionError"


async def test_identical_replacement_reports_unchanged_content(system):
    args = {
        "path": "sample.txt",
        "operation": "replace",
        "expected_hash": content_hash("original"),
        "edits": [{"old_text": "original", "new_text": "original"}],
    }
    turns = [
        [
            ToolCallDelta(index=0, tool_name="edit_file", arguments_json=json.dumps(args)),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Verified"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, runner=InMemoryRunner({"sample.txt": "original"}, {}))
    summary = await app.execute(run.run_id)
    result = model.requests[-1].messages[-1].tool_result
    assert summary.run.status == "COMPLETED"
    assert result.data["changed"] is False and result.data["content_hash"] == args["expected_hash"]


async def test_invalid_siblings_get_one_chance_to_correct_after_a_command_failure(system):
    batch = [
        ToolCallDelta(index=index, tool_name="read_file", arguments_json=json.dumps({"path": path}))
        for index, path in enumerate(["/external/a", "/external/b", "/external/c"])
    ]
    end_tools = TurnCompleted(stop_reason=StopReason.TOOLS)
    turns = [
        [
            ToolCallDelta(index=0, tool_name="run_command", arguments_json='{"argv":["probe"]}'),
            end_tools,
        ],
        [*batch, end_tools],
        [TextDelta(text="Adjusted scope"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, runner, model, run = system(
        turns,
        runner=InMemoryRunner({}, {("probe",): (1, "", "")}),
        budget=Budget(max_repeated_failures=2),
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert len(runner.executions) == 1
    assert [m.tool_result.status for m in model.requests[-1].messages[-3:]] == ["denied"] * 3


async def test_last_model_turn_receives_remaining_budget(system):
    turns = [
        [
            ToolCallDelta(index=0, tool_name="list_files", arguments_json="{}"),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, budget=Budget(max_model_turns=2, max_tool_calls=5))
    summary = await app.execute(run.run_id)
    budget = model.requests[-1].messages[-1].tool_result.data["run_budget"]
    assert budget["model_turns_remaining"] == 1 and budget["tool_calls_remaining"] == 4
    assert summary.run.status == "COMPLETED"


async def test_verification_limit_survives_successful_edits(system, tmp_path):
    check = ["python3", "tests/regression.py"]
    runner = InMemoryRunner({}, {tuple(check): (1, "", "AssertionError"), ("other",): (0, "", "")})
    steps = []
    for i in range(4):
        steps.append(("run_command", {"argv": check, "timeout_seconds": 10 + i}))
        steps.append(("edit_file", {"operation": "create", "path": f"file{i}", "content": "ok"}))
    steps.append(("run_command", {"argv": ["other"]}))
    turns = [
        [
            ToolCallDelta(index=0, tool_name=name, arguments_json=json.dumps(args)),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for name, args in steps
    ]
    turns.append([TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)])
    app, _, model, run = system(turns, runner=runner, budget=Budget(max_model_turns=12))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert sum(r.action.arguments.get("argv") == check for r in runner.executions) == 3
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    assert results[6].status == "not_executed"
    assert results[6].error.code == "VERIFICATION_RETRY_LIMIT"
    assert results[-1].status == "succeeded"
    trace = read_trace(tmp_path / "control", run.run_id)
    assert any(s.title == "停止此项验证" and "tests/regression.py" in s.detail for s in trace.steps)


async def test_missing_tools_report_only_absent_dependencies(system, tmp_path):
    cmd = ("which", "node", "python3", "npm")
    runner = InMemoryRunner({}, {cmd: (1, "/usr/bin/python3\n", "")})
    turns = [
        [
            ToolCallDelta(
                index=0, tool_name="run_command", arguments_json=json.dumps({"argv": cmd})
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, _, model, run = system(turns, runner=runner)
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    result = model.requests[-1].messages[-1].tool_result
    assert "缺少依赖 node, npm" in result.data["verification_stop"]
    assert "substitute interpreter" in result.data["verification_guidance"]
    trace = read_trace(tmp_path / "control", run.run_id)
    assert result.data["verification_stop"] in trace.verification
    assert any(s.detail == result.data["verification_stop"] for s in trace.steps)


async def test_passing_check_clears_prior_verification_note(system, tmp_path):
    cmd = ("node", "check.js")

    class RepairedRunner(InMemoryRunner):
        async def execute(self, request):
            result = await super().execute(request)
            self.command_results[cmd] = (0, "passed", "")
            return result

    runner = RepairedRunner({}, {cmd: (127, "", "[Errno 2] No such file or directory: 'node'")})
    check = [
        ToolCallDelta(index=0, tool_name="run_command", arguments_json=json.dumps({"argv": cmd})),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]
    app, _, _, run = system(
        [check, check, [TextDelta(text="Passed"), TurnCompleted(stop_reason=StopReason.END)]],
        runner=runner,
    )
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED"
    trace = read_trace(tmp_path / "control", run.run_id)
    assert any(s.title == "停止此项验证" and "缺少依赖 node" in s.detail for s in trace.steps)
    assert trace.verification == ""


async def test_verification_limit_resets_when_command_failure_output_changes(system):
    cmd = ["pytest", "-q", "tests/test_bug.py"]
    outcomes = iter(
        [
            (1, "", "AssertionError: step 1"),
            (1, "", "AssertionError: step 2"),
            (1, "", "AssertionError: step 3"),
            (0, "1 passed\n", ""),
        ]
    )

    class ProgressRunner(InMemoryRunner):
        async def execute(self, request):
            if request.action.tool_name == "run_command":
                self.command_results[tuple(cmd)] = next(outcomes)
            return await super().execute(request)

    steps = []
    for i in range(4):
        steps.append(("run_command", {"argv": cmd}))
        if i < 3:
            steps.append(
                ("edit_file", {"operation": "create", "path": f"step{i}.py", "content": "x = 1\n"})
            )
    turns = [
        [
            ToolCallDelta(index=0, tool_name=name, arguments_json=json.dumps(args)),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for name, args in steps
    ]
    turns.append([TextDelta(text="All green"), TurnCompleted(stop_reason=StopReason.END)])
    runner = ProgressRunner({}, {tuple(cmd): (1, "", "placeholder")})
    app, _, model, run = system(turns, runner=runner, budget=Budget(max_model_turns=12))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert sum(r.action.arguments.get("argv") == cmd for r in runner.executions) == 4
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    assert results[-1].status == "succeeded"
    assert not any("verification_stop" in r.data for r in results)


async def test_mid_budget_convergence_nudge_fires_once_without_prior_edits(system):
    runner = InMemoryRunner({f"f{i}.py": f"v = {i}\n" for i in range(8)}, {})
    turns = [
        [
            ToolCallDelta(
                index=0, tool_name="read_file", arguments_json=json.dumps({"path": f"f{i}.py"})
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]
        for i in range(8)
    ]
    turns.append([TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)])
    app, _, model, run = system(turns, runner=runner, budget=Budget(max_model_turns=12))
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    nudged = [
        index
        for index, r in enumerate(results)
        if isinstance(r.data.get("run_budget"), dict)
        and "convergence_guidance" in r.data["run_budget"]
    ]
    # Fires exactly once at turn 6 (half of 12 turns) without spamming subsequent turns.
    assert nudged == [5]
