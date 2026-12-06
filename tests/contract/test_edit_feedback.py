import pytest

from coding_harness.contracts.types import ExecutionRequest, content_hash, new_id
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


async def test_fuzzy_edit_feedback_and_hash_binding():
    runner = InMemoryRunner({"a.py": "    a\n        b\n"}, {})
    args = {
        "path": "a.py",
        "expected_hash": content_hash(runner.files["a.py"]),
        "operation": "replace",
        "edits": [{"old_text": "a\n    b", "new_text": "c\n    d"}],
    }
    request = ExecutionRequest(
        run_id=new_id("run"),
        attempt_id=new_id("attempt"),
        tool_call_id=new_id("call"),
        action=normalize("edit_file", args),
    )
    result = await runner.execute(request)
    assert result.data["match_mode"] == "indent_adjusted"
    assert "@@ -" in result.data["diff_preview"]
    assert result.data["content_hash"] == content_hash("    c\n        d\n")
