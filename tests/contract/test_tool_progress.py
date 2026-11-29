import pytest
from test_agent import final_turn, tool_turn

from coding_harness.contracts.types import Budget
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


async def test_model_and_desktop_receive_one_hint_for_repeated_observations(system, tmp_path):
    calls = [tool_turn("read_file", {"path": "calculator.py"}) for _ in range(6)]
    app, runner, model, run = system([*calls, final_turn("回答问题")])
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED" and len(runner.executions) == 6
    warnings = [a.result for a in summary.attempts if a.result and "progress_hint" in a.result.data]
    assert (
        len(warnings) == 1
        and warnings[0].data["previous_observation"] == summary.attempts[2].tool_call_id
    )
    assert model.requests[4].messages[-1].tool_result == warnings[0]
    assert warnings[0].data["run_budget"]["tool_calls_remaining"] == run.budget.max_tool_calls - 4
    trace = read_trace(tmp_path / "control", run.run_id, -1)
    assert [s.status for s in trace.steps if s.title == "调查进度提示"] == ["结果重复"]
    assert not trace.progress_hint


async def test_distinct_read_ranges_and_new_empty_queries_remain_quiet(system):
    calls = [
        tool_turn("read_file", {"path": "doc", "start_line": i, "max_lines": 1})
        for i in range(1, 8)
    ]
    calls += [tool_turn("search", {"query": f"missing{i}"}) for i in range(5)]
    runner = InMemoryRunner({"doc": "same\n" * 15}, {})
    app, _, _, run = system(
        [*calls, final_turn()], runner=runner, budget=Budget(max_tool_calls=20, max_model_turns=20)
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED" and summary.run.tool_calls == 12
    assert all("progress_hint" not in a.result.data for a in summary.attempts)


async def test_varied_commands_with_identical_output_and_a_subsequent_edit(system):
    probes = {("probe", str(i)): (0, "same observation", "") for i in range(4)}
    calls = [tool_turn("run_command", {"argv": list(argv)}) for argv in probes]
    edit = tool_turn("edit_file", {"path": "notes", "operation": "create", "content": "new"})
    app, runner, _, run = system(
        [*calls, edit, calls[0], final_turn()], runner=InMemoryRunner({}, probes)
    )
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED" and runner.files["notes"] == "new"
    assert [i for i, a in enumerate(summary.attempts) if "progress_hint" in a.result.data] == [3]
