import asyncio

import pytest

from coding_harness.contracts.types import PolicyContext, RunStatus, ToolCall, new_id
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.investigation_reads import DockerInvestigationReads
from coding_harness.tools.executor import Gateway

pytestmark = pytest.mark.docker


def tool(name, **arguments):
    return ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name=name,
        arguments=arguments,
    )


async def test_two_readonly_mounts_see_pending_parent_changes(docker_environment, monkeypatch):
    env = docker_environment
    parent, store, run = env["runner"], env["store"], env["run"]
    store.transition(run.run_id, RunStatus.RUNNING)
    ctx = PolicyContext(run_id=run.run_id, revision=run.policy_revision)
    writer = Gateway(parent, WorkspacePolicy(), store, guard=env["workspace"])
    path = "pending.py"
    result = await writer.execute(
        tool("edit_file", operation="create", path=path, content="parallel_read_marker = True\n"),
        ctx,
    )
    assert result.status == "succeeded"

    mounts = []
    original_call = parent.client.call

    async def observe_docker(arguments, **kwargs):
        if arguments[0] == "create":
            mounts.extend(value for value in arguments if "dst=/workspace" in value)
        return await original_call(arguments, **kwargs)

    monkeypatch.setattr(parent.client, "call", observe_docker)
    reader = DockerInvestigationReads(parent, store)
    content, matches = await asyncio.gather(
        reader(run.run_id, tool("read_file", path=path)),
        reader(run.run_id, tool("search", query="parallel_read_marker")),
    )
    assert content.data["content"] == "parallel_read_marker = True\n"
    assert matches.data["matches"][0]["path"] == path
    assert len(mounts) == 2 and all("readonly" in mount.split(",") for mount in mounts)
    assert len(set(mounts)) == 1
    assert not (env["project"] / path).exists()
    assert not parent.uncertain_launches
    for unsafe in ("edit_file", "run_command", "investigate"):
        with pytest.raises(ValueError):
            await reader(run.run_id, tool(unsafe))
    outside = await reader(run.run_id, tool("read_file", path="../escape"))
    assert outside.error.code == "INVALID_TOOL_ARGUMENTS"
    assert len(mounts) == 2
