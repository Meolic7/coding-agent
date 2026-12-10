import json

import pytest

from coding_harness.contracts.types import ToolCall, ToolResult, new_id
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.file_pages import file_page
from coding_harness.tools.schema import ReadFile

pytestmark = pytest.mark.contract


def call(name, **kwargs):
    return ToolCall(tool_call_id="call_1", model_turn_id="turn_1", tool_name=name, arguments=kwargs)


@pytest.fixture
def snapshots(tmp_path):
    return LocalArtifacts(tmp_path, new_id("run"))


@pytest.mark.parametrize("length", [48, 150])
def test_initial_read_continues_exact_original_snapshot(snapshots, length):
    raw = "".join(f"第{i}行\n" for i in range(length)).encode()
    params = ReadFile(path="code.py")
    result = file_page(params, raw, "call_1", snapshots.save_read, simulated=False)
    format = CompactResults(snapshots)
    view = format.present(call("read_file", path="code.py"), result)
    assert view.truncated and view.data["next_line"] == 33
    assert view.data["content_hash"] == result.data["content_hash"]
    saved = snapshots.load_read("code.py", view.data["read_ref"])
    tail = file_page(
        ReadFile(path="code.py", start_line=33, max_lines=length),
        saved,
        "next",
        None,
        simulated=False,
    )
    assert (view.data["content"] + tail.data["content"]).encode() == raw
    assert format.present(call("read_file", path="code.py", max_lines=100), result) is result


def test_listing_and_commands_expand_without_reexecution(snapshots):
    format = CompactResults(snapshots)
    paths = [f"文件 {i}.txt" for i in range(60)]
    original = ToolResult(tool_call_id="call_1", status="succeeded", data={"paths": paths})
    view = format.present(call("list_files"), original)
    assert view.data["paths"] == paths[:24]
    ref = view.data["read_remaining"]
    assert snapshots.load_read(ref["path"], ref["read_ref"]).decode().splitlines() == paths
    assert format.present(call("list_files", limit=60), original) is original
    text = "论文" * 2000 + "\ncompleted"
    result = ToolResult(
        tool_call_id="call_1",
        status="succeeded",
        exit_code=0,
        stdout_preview=text,
        stderr_preview="warning",
    )
    view = format.present(call("run_command"), result)
    assert (
        view.exit_code == 0
        and view.stdout_preview.endswith("completed")
        and view.stderr_preview == "warning"
    )
    ref = view.data["read_stdout_preview"]
    assert snapshots.load_read(ref["path"], ref["read_ref"]).decode() == text
    failure = result.model_copy(update={"status": "failed", "exit_code": 1})
    assert format.present(call("run_command"), failure) is failure


def test_full_result_survives_archive_quota(snapshots):
    snapshots.max_bytes = 0
    result = ToolResult(tool_call_id="call_1", status="succeeded", stdout_preview="x" * 3000)
    assert CompactResults(snapshots).present(call("run_command"), result) is result


@pytest.mark.parametrize("compact", [False, True])
async def test_only_model_history_is_compacted(system, snapshots, store, compact):
    from coding_harness.contracts.types import StopReason, ToolCallDelta, TurnCompleted
    from coding_harness.testing import InMemoryRunner

    def listing():
        return [
            ToolCallDelta(index=0, tool_name="list_files", arguments_json="{}"),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]

    files = {f"f{i}.py": "pass" for i in range(48)}
    app, _, model, run = system(
        [listing(), listing(), [TurnCompleted(stop_reason=StopReason.END)]],
        runner=InMemoryRunner(files, {}),
    )
    if compact:
        app.loop.tools.compact_results = CompactResults(snapshots)
    await app.execute(run.run_id)
    first = next(m for m in model.requests[1].messages if m.role == "tool")
    later = next(m for m in model.requests[2].messages if m.role == "tool")
    assert len(model.requests[0].tools) == 5
    assert first.model_dump_json() == later.model_dump_json()
    from coding_harness.config import OpenAIModelConfig
    from coding_harness.models.configuration import resolve_model
    from coding_harness.models.openai_compatible import request_body

    config = OpenAIModelConfig(
        provider="openai_compatible",
        supports_tools=True,
        output_token_field="max_tokens",
        context_window_tokens=2048,
        max_output_tokens=64,
    )
    settings = resolve_model(
        config,
        {
            "HARNESS_MODEL_BASE_URL": "https://model.example",
            "HARNESS_MODEL_ID": "test",
            "HARNESS_MODEL_API_KEY": "fixture",
        },
    )

    wire = json.loads(request_body(model.requests[1], settings))
    tool = next(m for m in wire["messages"] if m["role"] == "tool")
    assert tool["tool_call_id"] == first.tool_result.tool_call_id
    assert json.loads(tool["content"])["data"]["paths"] == sorted(files)[: 24 if compact else 48]
    assert first.tool_result == store.attempts(run.run_id)[0].result
    if compact:
        assert tool["content"] == first.content
        assert "artifact_refs" not in json.loads(first.content)
        assert "tool_result" not in first.context_record()
    else:
        assert tool["content"] == first.tool_result.model_dump_json()
    assert len(store.attempts(run.run_id)[0].result.data["paths"]) == 48


def test_wire_search_context_and_command_diagnostics():
    from coding_harness.contracts.types import ErrorInfo
    from coding_harness.tools.result_text import compact_tool_text

    hit = {
        "path": "src/a.py",
        "line": 8,
        "text": "return n",
        "before": ["", "if n:"],
        "after": ["end"],
    }
    search = ToolResult(
        tool_call_id="search-1",
        status="succeeded",
        data={"matches": [hit], "simulated": False},
        truncated=True,
    )
    wire = json.loads(compact_tool_text("search", {}, search))
    assert wire["truncated"] and wire["data"]["matches"] == [
        "src/a.py:8: return n\n6| \n7| if n:\n9| end"
    ]
    failure = ToolResult(
        tool_call_id="cmd",
        status="failed",
        error=ErrorInfo(code="TIMEOUT", layer="tool", message="time limit"),
        stdout_preview="partial",
        stderr_preview="timed out",
        exit_code=124,
        data={"verification_guidance": "retry with one test"},
    )
    wire = json.loads(compact_tool_text("run_command", {}, failure))
    assert wire["exit_code"] == 124 and wire["status"] == "failed"
    assert wire["stdout_preview"] == "partial" and wire["stderr_preview"] == "timed out"
    assert wire["data"] == failure.data and wire["error"] == failure.error.model_dump()


def test_balanced_mode_keeps_read_page_and_bounds_listings_and_failed_commands(snapshots):
    from coding_harness.config import OpenAIModelConfig

    cfg = OpenAIModelConfig(
        provider="openai_compatible",
        supports_tools=True,
        output_token_field="max_tokens",
        context_window_tokens=32768,
        max_output_tokens=2048,
        tool_result_format="balanced",
    )
    assert cfg.model_dump()["tool_result_format"] == "balanced"

    balanced = CompactResults(snapshots, mode="balanced")

    # 1. Default read_file keeps the full 200-line / 16 KiB default page untouched.
    raw = "".join(f"line_{i:03d} = {i}\n" for i in range(150)).encode()
    read_res = file_page(
        ReadFile(path="code.py"), raw, "call_r", snapshots.save_read, simulated=False
    )
    assert balanced.present(call("read_file", path="code.py"), read_res) is read_res

    # 2. Default list_files caps at 40 paths with a continuation reference.
    paths = [f"mod_{i:03d}.py" for i in range(65)]
    list_res = ToolResult(tool_call_id="call_l", status="succeeded", data={"paths": paths})
    list_view = balanced.present(call("list_files"), list_res)
    assert list_view.truncated and list_view.data["paths"] == paths[:40]
    assert list_view.data["listed_paths"] == 65
    ref = list_view.data["read_remaining"]
    assert ref["start_line"] == 41
    assert snapshots.load_read(ref["path"], ref["read_ref"]).decode().splitlines() == paths

    # 3. Failed run_command output > 4 KiB uses tail-biased head/tail compaction (1 KiB + 3 KiB).
    header = "HEADER_START " + ("H" * 1200) + "\n"
    middle = "M" * 6000 + "\n"
    tail_tb = "Traceback (most recent call last):\n" + ("T" * 2400) + "\nAssertionError: boom"
    big_out = header + middle + tail_tb
    failed_cmd = ToolResult(
        tool_call_id="call_c",
        status="failed",
        exit_code=1,
        stdout_preview=big_out,
        stderr_preview="short err",
    )
    cmd_view = balanced.present(call("run_command"), failed_cmd)
    assert cmd_view.status == "failed" and cmd_view.exit_code == 1 and cmd_view.truncated
    assert cmd_view.stdout_preview.startswith("HEADER_START ")
    assert "AssertionError: boom" in cmd_view.stdout_preview
    assert len(cmd_view.stdout_preview.encode("utf-8")) < 4200
    assert cmd_view.stderr_preview == "short err"
    out_ref = cmd_view.data["read_stdout_preview"]
    assert snapshots.load_read(out_ref["path"], out_ref["read_ref"]).decode() == big_out
