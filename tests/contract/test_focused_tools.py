import json

import pytest

from coding_harness.contracts.types import StopReason, TextDelta, ToolCallDelta, TurnCompleted
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


def test_focused_read_defaults_preserve_action_identity():
    for name, args, optional in [
        ("search", {"query": "a"}, {"context_lines": 0}),
        ("read_file", {"path": "a"}, {"max_lines": None}),
    ]:
        action = normalize(name, args)
        assert action == normalize(name, {**args, **optional})
        assert not optional.keys() & action.arguments.keys()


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
