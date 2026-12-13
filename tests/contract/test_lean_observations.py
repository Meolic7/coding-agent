import json

import pytest

from coding_harness.contracts.types import ToolCall, ToolResult, new_id
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.tools.lean import lean_observation
from coding_harness.tools.result_text import compact_tool_text

pytestmark = pytest.mark.contract


@pytest.fixture
def snapshots(tmp_path):
    return LocalArtifacts(tmp_path, new_id("run"))


def observe(snapshots, name, result, **kwargs):
    call = ToolCall(
        tool_call_id=result.tool_call_id, model_turn_id="turn", tool_name=name, arguments=kwargs
    )
    before = result.model_dump_json()
    view = lean_observation(call, result, snapshots)
    assert result.model_dump_json() == before
    return json.loads(compact_tool_text(name, kwargs, view))


def expand(snapshots, view, key):
    ref = view["data"][key]
    return snapshots.load_read(ref["path"], ref["read_ref"]).decode()


def test_large_text_search_keeps_locations_and_exact_context(snapshots):
    hits = [
        {"path": "a.py", "line": n, "text": "hit", "before": ["邻" * 200]} for n in range(2, 22, 2)
    ]
    result = ToolResult(tool_call_id="s", status="succeeded", data={"matches": hits})
    view = observe(snapshots, "search", result)
    assert view["truncated"]
    assert view["data"]["matches"] == [f"a.py:{n}: hit" for n in range(2, 22, 2)]
    original = json.loads(compact_tool_text("search", {}, result))
    assert expand(snapshots, view, "read_matches") == "\n".join(original["data"]["matches"])
    hits[0]["symbol"] = "SomeClass"
    structured = result.model_copy(update={"data": {"matches": hits}})
    assert observe(snapshots, "search", structured)["data"]["matches"][0] == hits[0]


def test_edit_preview_keeps_version_warning_and_original_diff(snapshots):
    diff = "--- before\n+++ after\n@@ -1,2 +1,2 @@\n-old\n+new\n " + "x" * 1200
    result = ToolResult(
        tool_call_id="e",
        status="succeeded",
        data={"diff_preview": diff, "content_hash": "a" * 64, "hook_warnings": ["warning"]},
    )
    view = observe(snapshots, "edit_file", result, path="x", operation="replace")
    data = view["data"]
    assert data["diff_preview"] == "@@ -1,2 +1,2 @@\n-old\n+new"
    assert view["truncated"] and data["content_hash"] == "a" * 64
    assert data["hook_warnings"] == ["warning"] and data["path"] == "x"
    assert expand(snapshots, view, "read_diff_preview") == diff


@pytest.mark.parametrize("argv", [["pytest", "-q"], ["python", "-m", "pytest"]])
def test_only_direct_pytest_success_reduces_to_count(snapshots, argv):
    summary = "20 passed, 1 skipped in 1.23s"
    log = "." * 2000 + "\n" + summary
    result = ToolResult(tool_call_id="t", status="succeeded", stdout_preview=log, exit_code=0)
    view = observe(snapshots, "run_command", result, argv=argv)
    assert view["stdout_preview"] == summary and view["exit_code"] == 0
    assert expand(snapshots, view, "read_stdout_preview") == log
    plain = observe(snapshots, "run_command", result, argv=["cat", "log"])
    assert plain["stdout_preview"] == log


def test_failed_pytest_preserves_error_and_tail(snapshots):
    log = "x" * 4000 + "\nE   ValueError: 失败\n" + "y" * 4000 + "\nFAILED test_a.py::test_a"
    result = ToolResult(
        tool_call_id="t", status="failed", stdout_preview=log, exit_code=1, stderr_preview="notice"
    )
    view = observe(snapshots, "run_command", result, argv=["pytest"])
    assert view["status"] == "failed" and view["exit_code"] == 1
    assert "E   ValueError: 失败" in view["stdout_preview"]
    assert view["stdout_preview"].endswith("FAILED test_a.py::test_a")
    assert view["stderr_preview"] == "notice"
    assert expand(snapshots, view, "read_stdout_preview") == log
