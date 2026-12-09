import asyncio
import json

import pytest
from pydantic import ValidationError

from coding_harness.contracts.types import (
    PolicyContext,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import definitions, normalize
from coding_harness.tools.workspace_diff import build_workspace_diff

pytestmark = pytest.mark.contract


def test_workspace_diff_requires_code_intelligence_and_normalizes_args():
    assert "workspace_diff" not in {t.name for t in definitions()}
    assert "workspace_diff" in {t.name for t in definitions(code_intelligence=True)}

    action = normalize("workspace_diff", {"paths": [], "max_bytes": 99999}, code_intelligence=True)
    assert action.arguments == {"max_bytes": 32768}

    with pytest.raises(ValidationError):
        normalize("workspace_diff", {"paths": ["../escape"]}, code_intelligence=True)
    with pytest.raises(ValidationError):
        normalize("workspace_diff", {"paths": [".git/HEAD"]}, code_intelligence=True)


def test_workspace_diff_is_allowed_in_readonly_and_ask_writes_policies():
    action = normalize("workspace_diff", {}, code_intelligence=True)
    ctx = PolicyContext(run_id="run_test", profile="readonly", revision="plan-only-v1")
    for policy in (
        WorkspacePolicy(plan_only=True),
        WorkspacePolicy(ask_writes=True),
        WorkspacePolicy(),
    ):
        decision = policy.evaluate(action, ctx)
        assert decision.effect == "ALLOW"


def test_build_workspace_diff_handles_binary_and_truncation():
    old_bin = b"\x00\x01\x02"
    new_bin = b"\x00\x01\x03"
    long_text = "".join(f"line {i:04d} payload\n" for i in range(400)).encode()

    data, truncated = build_workspace_diff(
        {"bin.dat": "a", "big.py": "b"},
        {"bin.dat": "c", "big.py": "d", "extra.py": "e"},
        lambda p: old_bin if p == "bin.dat" else b"x = 1\n",
        lambda p: new_bin if p == "bin.dat" else long_text,
        max_bytes=512,
    )
    assert truncated is True
    assert data["modified_files"] == ["big.py", "bin.dat"]
    assert data["added_files"] == ["extra.py"]
    assert data["deleted_files"] == []
    assert len(str(data["diff"]).encode("utf-8")) <= 512

    bin_only, bin_trunc = build_workspace_diff(
        {"bin.dat": "a"},
        {"bin.dat": "c"},
        lambda _: old_bin,
        lambda _: new_bin,
    )
    assert bin_trunc is False
    assert "Binary files a/bin.dat and b/bin.dat differ" in str(bin_only["diff"])


async def test_workspace_diff_tracks_edits_filters_paths_and_joins_parallel_reads(system):
    files = {
        "pkg/calc.py": "def add(a, b):\n    return a - b\n",
        "pkg/obsolete.py": "OLD = True\n",
        "README.md": "hello\n",
    }
    active = 0
    peak = 0

    class SlowReads(InMemoryRunner):
        async def execute(self, request):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(0.02)
                return await super().execute(request)
            finally:
                active -= 1

    def tool_turn(*calls: tuple[str, dict[str, object]]):
        return [
            *[
                ToolCallDelta(index=i, tool_name=name, arguments_json=json.dumps(args))
                for i, (name, args) in enumerate(calls)
            ],
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ]

    app, _, model, run = system(
        [
            tool_turn(("workspace_diff", {})),
            tool_turn(("read_file", {"path": "pkg/calc.py"})),
            tool_turn(
                (
                    "edit_file",
                    {
                        "path": "pkg/calc.py",
                        "operation": "replace",
                        "edits": [{"old_text": "return a - b", "new_text": "return a + b"}],
                    },
                )
            ),
            tool_turn(
                (
                    "edit_file",
                    {
                        "path": "tmp_debug.py",
                        "operation": "create",
                        "content": "print('debug')\n",
                    },
                )
            ),
            tool_turn(
                (
                    "edit_file",
                    {
                        "path": "pkg/obsolete.py",
                        "operation": "delete",
                        "expected_hash": content_hash(files["pkg/obsolete.py"]),
                    },
                )
            ),
            # Parallel read batch: workspace_diff (full), workspace_diff (filtered), read_file
            tool_turn(
                ("workspace_diff", {}),
                ("workspace_diff", {"paths": ["pkg"]}),
                ("read_file", {"path": "README.md"}),
            ),
            [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)],
        ],
        runner=SlowReads(files, {}),
    )
    app.loop.tools.code_intelligence = True
    summary = await app.execute(run.run_id)
    assert summary.run.status == "COMPLETED"
    assert peak >= 2

    tool_results = [m.tool_result for m in model.requests[-1].messages if m.tool_result]
    # First call: clean workspace
    assert tool_results[0].data["modified_files"] == []
    assert tool_results[0].data["added_files"] == []
    assert tool_results[0].data["deleted_files"] == []
    assert tool_results[0].data["diff"] == ""

    # Full workspace_diff after edits
    full_diff = tool_results[5]
    assert full_diff.status == "succeeded"
    assert full_diff.data["modified_files"] == ["pkg/calc.py"]
    assert full_diff.data["added_files"] == ["tmp_debug.py"]
    assert full_diff.data["deleted_files"] == ["pkg/obsolete.py"]
    diff_text = str(full_diff.data["diff"])
    assert "-    return a - b" in diff_text and "+    return a + b" in diff_text
    assert "+print('debug')" in diff_text
    assert "-OLD = True" in diff_text

    # Filtered workspace_diff for pkg/
    pkg_diff = tool_results[6]
    assert pkg_diff.data["modified_files"] == ["pkg/calc.py"]
    assert pkg_diff.data["added_files"] == []
    assert pkg_diff.data["deleted_files"] == ["pkg/obsolete.py"]
