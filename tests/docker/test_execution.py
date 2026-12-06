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
from coding_harness.runtime.desktop_trace import read_trace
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
    pipeline = {"argv": ["bash", "-lc", "python -m pytest -q 2>&1 | tail -n 5"]}
    model = ScriptedModel(
        [
            _tool("run_command", pipeline),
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
            _tool("run_command", pipeline),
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
    failed = model.requests[1].messages[-1].tool_result
    passed = model.requests[-1].messages[-1].tool_result
    assert (failed.status, failed.exit_code) == ("failed", 1)
    assert "FAILED " in failed.stdout_preview
    assert (passed.status, passed.exit_code) == ("succeeded", 0)
    assert "passed" in passed.stdout_preview
    trace = read_trace(env["root"], result.run.run_id)
    checks = [step for step in trace.steps if step.title == "run_command"]
    assert [(s.key, s.status) for s in checks] == [
        (failed.tool_call_id, "FAILED"),
        (passed.tool_call_id, "SUCCEEDED"),
    ]
    assert '"exit_code": 1' in checks[0].detail and "FAILED " in checks[0].detail
    assert (env["project"] / relative).read_bytes() == original.encode("utf-8")
    changes = json.loads((env["workspace"].root / "changes" / "changes.json").read_text("utf-8"))
    assert changes["complete"] and [item["path"] for item in changes["changes"]] == [relative]
    kinds = [event.kind for event in env["store"].events(env["run"].run_id)]
    assert kinds.index("workspace.exported") < kinds.index("run.completed")


async def call_tool(env, name, arguments):
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name=name,
        arguments=arguments,
    )
    return await Gateway(
        env["runner"], WorkspacePolicy(), env["store"], guard=env["workspace"]
    ).execute(call, PolicyContext(run_id=env["run"].run_id, revision=env["run"].policy_revision))


async def command(env, argv, timeout_seconds=60):
    return await call_tool(env, "run_command", {"argv": argv, "timeout_seconds": timeout_seconds})


async def test_python_symbols_in_existing_worker_image(docker_environment):
    env = docker_environment
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    result = await call_tool(env, "search", {"mode": "definition", "query": "add"})
    assert result.status == "succeeded", result
    assert any(hit["symbol"] == "calculator.add" for hit in result.data["matches"])
    await call_tool(
        env,
        "edit_file",
        {
            "path": "client.py",
            "operation": "create",
            "content": "from calculator import add as plus\nplus(1, 2)\n",
        },
    )
    result = await call_tool(
        env, "search", {"mode": "references", "query": "calculator.add", "path": "client.py"}
    )
    assert result.status == "succeeded", result
    assert [(h["kind"], h["line"]) for h in result.data["matches"]] == [
        ("import", 1),
        ("reference", 2),
    ]


async def test_consecutive_edits_detect_intervening_command(docker_environment):
    env = docker_environment
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    path = "calculator.py"

    async def replace(old, new):
        return await call_tool(
            env, "edit_file", {"path": path, "edits": [{"old_text": old, "new_text": new}]}
        )

    await call_tool(env, "read_file", {"path": path})
    assert (await replace("a - b", "a + b")).status == "succeeded"
    assert (await replace("a + b", "a * b")).status == "succeeded"
    external = await command(env, ["sh", "-c", "echo '# outside edit' >> calculator.py"])
    assert external.status == "succeeded"
    conflict = await replace("a * b", "a / b")
    assert conflict.error.code == "FILE_CONFLICT"
    current = await call_tool(env, "read_file", {"path": path})
    assert "return a * b" in current.data["content"] and "# outside edit" in current.data["content"]
    assert (await replace("a * b", "a / b")).status == "succeeded"


async def test_project_tool_path_across_shells(docker_environment, monkeypatch):
    env = docker_environment
    runner = env["runner"]
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    project_bin = "/workspace/tool bin [local]"
    shell_init = "/workspace/bash init"
    docker_call = runner.client.call

    async def with_image_env(argv, **kwargs):
        # Supply the environment a derived worker image would declare.
        if argv[0] == "create" and "com.coding-harness.task-container=true" in argv:
            argv = [
                "create",
                "--env",
                f"HARNESS_PROJECT_BIN={project_bin}",
                "--env",
                f"BASH_ENV={shell_init}",
                *argv[1:],
            ]
        return await docker_call(argv, **kwargs)

    monkeypatch.setattr(runner.client, "call", with_image_env)
    setup = await command(
        env,
        [
            "sh",
            "-ec",
            """mkdir -- "$HARNESS_PROJECT_BIN"
            tool="$HARNESS_PROJECT_BIN/uname"
            printf '%s\\n' '#!/bin/sh' 'echo "$0"' > "$tool"
            chmod +x "$tool"
            echo 'export IMAGE_INIT=loaded' > "$1"
            """,
            "setup",
            shell_init,
        ],
    )
    assert setup.status == "succeeded", setup
    # A same-named system executable also exists, so this checks PATH precedence.
    for argv in (
        ["uname"],
        ["bash", "-c", 'test "$IMAGE_INIT" = loaded && uname'],
        ["bash", "-lc", 'test "$IMAGE_INIT" = loaded && uname'],
        ["bash", "-c", "exec bash -lc uname"],
    ):
        result = await command(env, argv)
        assert result.exit_code == 0, (argv, result)
        assert result.stdout_preview.strip() == f"{project_bin}/uname"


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


async def test_task_reuses_container_and_reaps_detached_writer(docker_environment):
    env = docker_environment
    run_id = env["run"].run_id
    env["store"].transition(run_id, RunStatus.RUNNING)
    # Leave stdout inherited as well as starting a separate process session.
    child = "import time; from pathlib import Path; time.sleep(2); Path('late').touch()"
    spawn = (
        "import subprocess,sys; "
        f"subprocess.Popen([sys.executable,'-c',{child!r}],start_new_session=True)"
    )
    first = await command(env, ["python", "-c", spawn])
    second = await command(
        env,
        [
            "python",
            "-c",
            "import time; from pathlib import Path; time.sleep(2.1); "
            "assert not Path('late').exists()",
        ],
    )
    assert first.exit_code == second.exit_code == 0
    attempts = env["store"].attempts(run_id)
    assert len(attempts) == 2
    assert len({a.attempt_id for a in attempts}) == 2
    assert len({a.execution_identity.execution_id for a in attempts}) == 1
    assert all(a.result.status == "succeeded" for a in attempts)


async def test_fuzzy_edit_uses_current_worker_on_existing_image(docker_environment):
    env = docker_environment
    env["store"].transition(env["run"].run_id, RunStatus.RUNNING)
    created = await call_tool(
        env,
        "edit_file",
        {"operation": "create", "path": "sample.txt", "content": "    alpha\n        beta\n"},
    )
    assert created.status == "succeeded" and "diff_preview" in created.data
    edited = await call_tool(
        env,
        "edit_file",
        {
            "operation": "replace",
            "path": "sample.txt",
            "edits": [{"old_text": "alpha\n    beta", "new_text": "beta\n    gamma"}],
        },
    )
    assert edited.status == "succeeded"
    assert edited.data["match_mode"] == "indent_adjusted"
    assert "+        gamma" in edited.data["diff_preview"]
