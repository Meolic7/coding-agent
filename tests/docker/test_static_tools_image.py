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
