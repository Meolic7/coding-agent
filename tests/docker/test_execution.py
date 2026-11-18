import json
from contextlib import nullcontext

import pytest

from coding_harness.bootstrap import _tool
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.types import (
    PolicyContext,
    RunStatus,
    StopReason,
    TextDelta,
    ToolCall,
    TurnCompleted,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.tools.executor import Gateway

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("docker_environment", ["f01", "f04"], indirect=True)
async def test_scripted_coding_loop_exports_only_after_real_tools_stop(docker_environment):
    env = docker_environment
    relative = "calculator.py" if env["run"].task_text.endswith("f01") else "app/formatting.py"
    original = (env["project"] / relative).read_bytes().decode("utf-8")
    fixed = (
        original.replace("return a - b", "return a + b")
        if relative == "calculator.py"
        else (
            "from .names import normalize_name"
            + ("\r\n" if "\r\n" in original else "\n") * 3
            + original.replace("  # noqa: F821 -- intentional fixture defect", "")
        )
    )
    model = ScriptedModel(
        [
            _tool("read_file", {"path": relative}),
            _tool("search", {"query": "return"}),
            _tool(
                "edit_file",
                {
                    "path": relative,
                    "operation": "update",
                    "expected_hash": content_hash(original),
                    "content": fixed,
                },
            ),
            _tool("run_command", {"argv": ["python", "-m", "pytest", "-q"]}),
            [
                TextDelta(text="Candidate edited and public tests executed."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    )
    app = Application(
        model,
        HistoryContext(env["store"]),
        Gateway(env["runner"], WorkspacePolicy(), env["store"], guard=env["workspace"]),
        env["store"],
        lambda run_id: nullcontext(),  # The fixture owns the run lock for its entire lifecycle.
        lambda _: None,
        finalizer=env["workspace"],
    )
    result = await app.execute(env["run"].run_id)
    assert result.run.status == RunStatus.COMPLETED and result.verification == "NOT_GRADED"
    assert result.attempts[-1].result.exit_code == 0
    assert (env["project"] / relative).read_bytes() == original.encode("utf-8")
    changes = json.loads((env["workspace"].root / "changes" / "changes.json").read_text("utf-8"))
    assert changes["complete"] and [item["path"] for item in changes["changes"]] == [relative]
    kinds = [event.kind for event in env["store"].events(env["run"].run_id)]
    assert kinds.index("workspace.exported") < kinds.index("run.completed")


async def command(env, argv, timeout_seconds=60):
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": argv, "timeout_seconds": timeout_seconds},
    )
    return await Gateway(
        env["runner"], WorkspacePolicy(), env["store"], guard=env["workspace"]
    ).execute(call, PolicyContext(run_id=env["run"].run_id, revision=env["run"].policy_revision))


async def test_image_boundary_nonroot_no_control_secret_no_socket(docker_environment, monkeypatch):
    env = docker_environment
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    monkeypatch.setenv("HARNESS_TEST_CONTROL_SECRET", "synthetic-control-canary")
    result = await command(
        env,
        [
            "python",
            "-c",
            "import os,json,socket; print(json.dumps({'uid':os.getuid(),"
            "'secret':os.getenv('HARNESS_TEST_CONTROL_SECRET'),"
            "'socket':os.path.exists('/var/run/docker.sock'),"
            "'interfaces':[name for _,name in socket.if_nameindex()]}))",
        ],
    )
    assert result.exit_code == 0
    actual = json.loads(result.stdout_preview)
    assert actual == {"uid": 10001, "secret": None, "socket": False, "interfaces": ["lo"]}


async def test_real_command_timeout_and_bounded_output(docker_environment):
    env = docker_environment
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    timed = await command(env, ["python", "-c", "import time; time.sleep(30)"], timeout_seconds=1)
    assert timed.error.code == "COMMAND_TIMEOUT"
    output = await command(env, ["python", "-c", "import sys; sys.stdout.write('x' * 2097152)"])
    assert output.exit_code == 0 and output.truncated
    assert len(output.stdout_preview.encode()) + len(output.stderr_preview.encode()) <= 32768
