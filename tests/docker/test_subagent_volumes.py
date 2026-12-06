import asyncio

import pytest

from coding_harness.contracts.types import ExecutionRequest, ToolCall, new_id
from coding_harness.runtime.subagent_workspace import DockerSubagents
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.docker


async def test_isolated_candidate_conflict_and_apply(docker_environment):
    env = docker_environment
    parent, store = env["runner"], env["store"]
    space = DockerSubagents(parent, store, parent.artifacts)

    async def parent_call(name, args):
        req = ExecutionRequest(
            run_id=parent.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=new_id("call"),
            action=normalize(name, args),
        )
        ident = await parent.prepare_execution(req)
        result = await parent.execute(req)
        await parent.result_committed(ident)
        return result

    async def candidate(content):
        helper = new_id("helper")
        await space.open(helper, "implementer")
        try:
            call = ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=new_id("turn"),
                tool_name="edit_file",
                arguments={"path": "result.txt", "operation": "create", "content": content},
            )
            out = await space.execute(helper, call, normalize(call.tool_name, call.arguments))
            assert out.status == "succeeded", out
            if content == "two":
                extra = call.model_copy(
                    update={
                        "tool_call_id": new_id("call"),
                        "arguments": {
                            "path": "a-untouched.txt",
                            "operation": "create",
                            "content": "must not land",
                        },
                    }
                )
                assert (
                    await space.execute(helper, extra, normalize(extra.tool_name, extra.arguments))
                ).status == "succeeded"
            frozen = await space.freeze(helper)
            expected = ["a-untouched.txt", "result.txt"] if content == "two" else ["result.txt"]
            assert frozen["files"] == expected and frozen["patch_ref"]
        finally:
            await space.close(helper)
        return helper

    one = await candidate("one")
    two = await candidate("two")
    original = await parent_call("list_files", {})
    assert "result.txt" not in original.data["paths"]
    applied = await space.apply(one, new_id("call"))
    assert applied.status == "succeeded" and applied.data["applied"] == ["result.txt"]
    conflict = await space.apply(two, new_id("call"))
    assert conflict.status == "failed" and conflict.data["conflicts"] == ["result.txt"]
    read = await parent_call("read_file", {"path": "result.txt"})
    assert read.data["content"] == "one"
    final = await parent_call("list_files", {})
    assert "a-untouched.txt" not in final.data["paths"]


async def test_readonly_reviewer_and_cancelled_clone_are_cleaned(docker_environment, monkeypatch):
    env = docker_environment
    parent, store = env["runner"], env["store"]
    space = DockerSubagents(parent, store, parent.artifacts)

    async def command(helper, argv):
        call = ToolCall(
            tool_call_id=new_id("call"),
            model_turn_id=new_id("turn"),
            tool_name="run_command",
            arguments={"argv": argv},
        )
        return await space.execute(helper, call, normalize(call.tool_name, call.arguments))

    reviewer = new_id("helper")
    await space.open(reviewer, "reviewer")
    try:
        result = await command(reviewer, ["touch", "reviewer-write"])
        assert result.exit_code != 0 and result.status == "failed"
    finally:
        await space.close(reviewer)
    helper = new_id("helper")
    await space.open(helper, "implementer")
    session = space.sessions[helper]
    running = asyncio.Event()
    original = session.runner._measure

    async def measure(identity, *, active):
        if active:
            running.set()
        return await original(identity, active=active)

    monkeypatch.setattr(session.runner, "_measure", measure)
    job = asyncio.create_task(command(helper, ["sleep", "60"]))
    try:
        await asyncio.wait_for(running.wait(), 30)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await space.close(helper)
    for args in (
        ["volume", "ls", "--format", "{{.Name}}", "--filter", "name=^" + session.volume + "$"],
        ["ps", "-aq", "--filter", "label=com.coding-harness.run=" + session.runner.run_id],
    ):
        result = await parent.client.call(args)
        assert result.returncode == 0 and not result.stdout.strip()
