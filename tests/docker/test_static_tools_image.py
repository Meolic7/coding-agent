import pytest

from coding_harness.contracts.types import ExecutionRequest, new_id
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.docker


async def test_static_tools_in_existing_image(docker_environment):
    runner = docker_environment["runner"]

    async def call(name, args):
        req = ExecutionRequest(
            run_id=runner.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=new_id("call"),
            action=normalize(name, args, code_intelligence=True),
        )
        ident = await runner.prepare_execution(req)
        result = await runner.execute(req)
        await runner.result_committed(ident)
        return result

    outline = await call("repo_map", {})
    assert outline.status == "succeeded", outline
    filename = next(s for s in outline.data["outline"].splitlines() if s.endswith(".py"))
    result = await call("diagnostics", {"paths": [filename]})
    assert result.status == "succeeded", result
    assert result.data["status"] in {"unavailable", "ok", "partial"} and "issues" in result.data

    clean = await call("workspace_diff", {})
    assert clean.status == "succeeded", clean
    assert clean.data["modified_files"] == []
    assert clean.data["added_files"] == []
    assert clean.data["deleted_files"] == []
    assert clean.data["diff"] == ""

    created = await call(
        "edit_file",
        {"path": "tmp_probe.py", "operation": "create", "content": "x = 42\n"},
    )
    assert created.status == "succeeded", created
    after_create = await call("workspace_diff", {})
    assert after_create.status == "succeeded", after_create
    assert after_create.data["added_files"] == ["tmp_probe.py"]
    assert "+x = 42" in str(after_create.data["diff"])

    deleted = await call(
        "edit_file",
        {
            "path": "tmp_probe.py",
            "operation": "delete",
            "expected_hash": created.data["content_hash"],
        },
    )
    assert deleted.status == "succeeded", deleted
    restored = await call("workspace_diff", {})
    assert restored.status == "succeeded", restored
    assert restored.data["added_files"] == []
    assert restored.data["diff"] == ""
