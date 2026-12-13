import json

import pytest

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.types import (
    StopReason,
    TextDelta,
    ToolCall,
    ToolCallDelta,
    TurnCompleted,
    new_id,
)
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.schema import ReadFile

pytestmark = pytest.mark.contract


def read_call(**kwargs):
    return ToolCall(
        tool_call_id="call_1",
        model_turn_id="turn_1",
        tool_name="read_file",
        arguments={"path": "code.py", **kwargs},
    )


def test_lean_requires_explicit_configuration():
    settings = OpenAIModelConfig(
        provider="openai_compatible",
        supports_tools=True,
        output_token_field="max_tokens",
        context_window_tokens=32768,
        max_output_tokens=2048,
    )
    assert settings.tool_result_format == "full"
    profile = settings.model_dump()
    assert "tool_result_format" not in profile
    profile["tool_result_format"] = "lean"
    assert OpenAIModelConfig.model_validate(profile).model_dump() == profile


def test_lean_large_explicit_range_keeps_exact_utf8_cursor_and_allows_full_continuation(tmp_path):
    snapshots = LocalArtifacts(tmp_path, new_id("run"))
    lean = CompactResults(snapshots, mode="lean")
    text = "界" * 4000
    raw = ("first\nX" + text + "\nlast\n").encode()
    call = read_call(start_line=2, start_column=2, max_lines=1)
    result = file_page(
        ReadFile(**call.arguments), raw, call.tool_call_id, snapshots.save_read, simulated=False
    )
    view = lean.present(call, result)
    assert view.data["content"] == text[:1365]
    assert view.truncated and view.data["next_line"] == 2 and view.data["next_column"] == 1367
    assert view.data["read_ref"] == result.data["read_ref"]
    assert view.data["content_hash"] == result.data["content_hash"]
    saved = snapshots.load_read("code.py", view.data["read_ref"])
    assert saved == raw
    more = read_call(
        start_line=view.data["next_line"],
        start_column=view.data["next_column"],
        read_ref=view.data["read_ref"],
    )
    tail = file_page(
        ReadFile(**more.arguments), saved, more.tool_call_id, snapshots.save_read, simulated=False
    )
    assert lean.present(more, tail, batch_reads=3) is tail
    assert view.data["content"] + tail.data["content"] == text + "\nlast\n"
    assert result.data["content"] == text + "\n"
    assert CompactResults(snapshots, mode="balanced").present(call, result) is result


def test_lean_never_truncates_when_continuation_cannot_be_retained(tmp_path):
    snapshots = LocalArtifacts(tmp_path, new_id("run"), max_bytes=0)
    lean = CompactResults(snapshots, mode="lean")
    raw = b"x" * 5000
    whole = file_page(ReadFile(path="code.py"), raw, "call_1", None, simulated=False)
    assert lean.present(read_call(), whole) is whole
    suffix = file_page(
        ReadFile(path="code.py", start_column=2), raw, "call_1", None, simulated=False
    )
    snapshots.max_bytes = 10240
    assert lean.present(read_call(start_column=2), suffix) is suffix


async def test_lean_parallel_read_shares_preview_budget_and_preserves_ledger(
    system, store, tmp_path
):
    files = {f"{i}.py": (f"line_{i} = " + "3" * 39 + "\n") * 120 for i in range(3)}
    batch = [
        ToolCallDelta(index=i, tool_name="read_file", arguments_json=json.dumps({"path": path}))
        for i, path in enumerate(files)
    ]
    app, _, model, run = system(
        [
            [
                *batch,
                ToolCallDelta(index=3, tool_name="list_files", arguments_json="{}"),
                TurnCompleted(stop_reason=StopReason.TOOLS),
            ],
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        runner=InMemoryRunner(files, {}),
    )
    snapshots = LocalArtifacts(tmp_path, run.run_id)
    app.loop.tools.compact_results = CompactResults(snapshots, mode="lean")
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    messages = [m for m in model.requests[1].messages if m.role == "tool"]
    attempts = store.attempts(run.run_id)
    for index, (path, source) in enumerate(files.items()):
        wire = json.loads(messages[index].content)
        assert wire["truncated"] is True
        data = wire["data"]
        assert 2000 <= len(data["content"].encode()) <= 2048
        assert data["content"].endswith("\n") and data["next_column"] == 1
        assert snapshots.load_read(path, data["read_ref"]) == source.encode()
        assert attempts[index].result.data["content"] == source
        assert messages[index].tool_result == attempts[index].result
    assert json.loads(messages[-1].content)["data"]["paths"] == sorted(files)
