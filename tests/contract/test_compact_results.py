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
    assert len(first.tool_result.data["paths"]) == (24 if compact else 48)
    assert len(store.attempts(run.run_id)[0].result.data["paths"]) == 48
