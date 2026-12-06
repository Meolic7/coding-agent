import pytest

from coding_harness.context.masking import mask_observations
from coding_harness.contracts.types import Message, ToolCall, ToolResult

pytestmark = pytest.mark.unit


def test_masked_observations_preserve_pairing_recent_round_and_original(store):
    saved = {}

    def save(r, p, b):
        saved[p] = b
        return "artifact_" + "1" * 32

    groups = []
    for i in range(2):
        call = ToolCall(
            tool_call_id=str(i), model_turn_id=str(i), tool_name="run_command", arguments={}
        )
        result = ToolResult(tool_call_id=str(i), status="failed", stdout_preview="A" * 5000)
        groups.append(
            [
                Message(run_id="r", role="assistant", tool_calls=[call]),
                Message(run_id="r", role="tool", tool_result=result),
            ]
        )
    source = sum(groups, [])
    view, bindings = mask_observations("r", source, groups, 1, save)
    assert view[-2:] == source[-2:] and len(bindings) == 1
    result = view[1].tool_result
    assert result.tool_call_id == "0" and result.status == "failed"
    assert saved[result.data["path"]] == source[1].tool_result.model_dump_json().encode()
