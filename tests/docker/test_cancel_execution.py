"""CAN01 and CAN02: cancel real containers with child processes or a pending start."""

import asyncio
import json
import sys
from contextlib import closing

import pytest
from test_crash_recovery import cleanup_owned

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import ExecutionRequest, RunStatus, new_id
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.docker
_CLI = "from coding_harness.cli.main import app; app()"
_WRITER = (
    "import time\n"
    "with open('marker.txt','a') as stream: stream.write('M')\n"
    "print('READY',flush=True)\n"
    "while True:\n"
    "    with open('marker.txt','a') as stream: stream.write('M')\n"
    "    time.sleep(0.05)\n"
)
_CHILD_WRITER = (
    f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {_WRITER!r}], check=True)\n"
)


async def launch(*arguments):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _CLI,
        *arguments,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def ready_run(root):
    client = DockerCLI()
    async with asyncio.timeout(20):
        while True:
            database = root / "state.sqlite3"
            if database.is_file():
                store = SQLiteStore(database)
                try:
                    row = store.db.execute("SELECT run_id FROM runs").fetchone()
                    if row is not None:
                        run_id = row[0]
                        attempts = store.attempts(run_id)
                        if attempts and attempts[0].execution_identity is not None:
                            identity = attempts[0].execution_identity
                            marker = await client.call(
                                [
                                    "exec",
                                    identity.execution_id,
                                    "test",
                                    "-s",
                                    "/workspace/marker.txt",
                                ],
                                timeout_seconds=5,
                                limit=1024,
                            )
                            if marker.returncode == 0:
                                return run_id
                finally:
                    store.close()
            await asyncio.sleep(0.05)


async def read_marker(root, config, preflight, store, run_id):
    # A fixed read-only acceptance probe, not a resumed model/tool batch.
    runner = DockerRunner(
        config,
        preflight,
        run_id,
        DockerCLI(),
        LocalArtifacts(root, run_id),
        readonly=True,
    )
    request = ExecutionRequest(
        run_id=run_id,
        attempt_id=new_id("attempt"),
        tool_call_id=new_id("probe"),
        action=normalize("read_file", {"path": "marker.txt", "max_bytes": 4096}),
    )
    with run_lock(root / "locks", run_id):
        store.event(run_id, "workspace.monitor_intent", {"attempt_id": request.attempt_id})
        identity = await runner.prepare_execution(request)
        store.event(run_id, "workspace.execution_created", identity.model_dump())
        result = await runner.execute(request)
        assert result.status == "succeeded"
        await runner.result_committed(identity)
        return result.data["content"]


async def assert_stopped(root, config, preflight, run_id):
    with closing(SQLiteStore(root / "state.sqlite3")) as store:
        run = store.read_run(run_id)
        assert run.status == RunStatus.CANCELLED and run.cleanup_status == "WORKSPACE_RETAINED"
        (observed,) = [e for e in store.events(run_id) if e.kind == "cancel.observed"]
        assert observed.payload["stopped"] is True and observed.payload["blockers"] == []
        first = await read_marker(root, config, preflight, store, run_id)
        await asyncio.sleep(0.2)
        second = await read_marker(root, config, preflight, store, run_id)
        assert first and first == second
    active = await DockerCLI().call(
        [
            "ps",
            "--filter",
            "status=running",
            "--filter",
            f"label=com.coding-harness.run={run_id}",
            "--format",
            "{{.ID}}",
        ]
    )
    assert active.returncode == 0 and not active.truncated and active.stdout.strip() == b""


async def test_cli_cancel_confirms_stop_and_marker_does_not_change(docker_environment, tmp_path):
    env = docker_environment
    root = tmp_path / "cancel-controller"
    config, preflight = env["runner"].config, env["runner"].report
    script = tmp_path / "cancel-script.json"
    script.write_text(
        ScriptDefinition(
            turns=[
                _tool("run_command", {"argv": ["python", "-c", _CHILD_WRITER]}),
            ]
        ).model_dump_json(),
        encoding="utf-8",
    )
    child = await launch(
        "--state-dir",
        str(root),
        "run",
        "--project",
        str(env["project"]),
        "--task",
        "CAN01 child process marker writer",
        "--script",
        str(script),
        "--image",
        config.image,
        "--json",
    )
    cancellation = None
    try:
        run_id = await ready_run(root)
        cancellation = await launch("--state-dir", str(root), "cancel", run_id, "--json")
        async with asyncio.timeout(20):
            cancel_stdout, cancel_stderr = await cancellation.communicate()
            stdout, stderr = await child.communicate()
        assert cancellation.returncode in {6, 130}, (cancel_stdout, cancel_stderr)
        cancel_output = json.loads(cancel_stdout)
        if cancellation.returncode == 6:
            assert cancel_output["cancellation_confirmed"] is False
        assert child.returncode == 130, (stdout, stderr)
        result = json.loads(stdout)
        assert result["run"]["status"] == "CANCELLED"
        assert result["run"]["cleanup_status"] == "WORKSPACE_RETAINED"
        await assert_stopped(root, config, preflight, run_id)
        assert not (env["project"] / "marker.txt").exists()
    finally:
        if cancellation is not None and cancellation.returncode is None:
            cancellation.kill()
            await cancellation.communicate()
        if child.returncode is None:
            child.kill()
            await child.communicate()
        await cleanup_owned(root, config, preflight)


async def test_cli_cancel_during_pending_start_waits_and_stops_late_launch(
    docker_environment, tmp_path, monkeypatch
):
    env = docker_environment
    root, project = tmp_path / "pending-start-controller", env["project"]
    sandbox, preflight = env["runner"].config, env["runner"].report
    config = Config(sandbox=sandbox)
    (project / "marker.txt").write_bytes(b"original")
    command = ["python", "-c", _WRITER]
    script = ScriptDefinition(turns=[_tool("run_command", {"argv": command})])
    client = DockerCLI()
    original = client.call
    pending, release, inspected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    target = None
    dispatches = 0

    async def delay_target_start(arguments, **kwargs):
        nonlocal target, dispatches
        if arguments[0] == "exec" and arguments[-len(command) :] == command:
            target = workspace.runner.task_container.execution_id
            pending.set()
            await release.wait()
            dispatches += 1
        result = await original(arguments, **kwargs)
        if (
            arguments[0] == "inspect"
            and arguments[-1] == target
            and pending.is_set()
            and not release.is_set()
            and workspace.runner.cancel_requested
        ):
            assert (
                result.returncode == 0 and json.loads(result.stdout)["state"]["Status"] == "running"
            )
            inspected.set()
        return result

    with closing(SQLiteStore(root / "state.sqlite3")) as store:
        application, run, workspace = build_docker_run(
            root,
            config,
            script,
            project,
            "CAN02 pending Docker start",
            lambda _: None,
            store,
            preflight,
            client=client,
        )
        monkeypatch.setattr(client, "call", delay_target_start)
        # The independent cancellation watcher must discover the late start.
        workspace.runner.monitor_interval_seconds = 20
        controller = asyncio.create_task(application.execute(run.run_id))
        cancel_cli = None
        try:
            await asyncio.wait_for(pending.wait(), 30)
            cancel_cli = await launch("--state-dir", str(root), "cancel", run.run_id, "--json")
            async with asyncio.timeout(10):
                stdout, stderr = await cancel_cli.communicate()
                await inspected.wait()
            assert cancel_cli.returncode == 6, (stdout, stderr)
            assert json.loads(stdout)["cancellation_confirmed"] is False
            during = store.read_run(run.run_id)
            assert during.status == RunStatus.RUNNING and during.cancel_requested
            assert not controller.done() and dispatches == 0
            release.set()
            result = await asyncio.wait_for(asyncio.shield(controller), 12)
            assert result.run.status == RunStatus.CANCELLED and dispatches == 1
            await assert_stopped(root, sandbox, preflight, run.run_id)
            assert (project / "marker.txt").read_bytes() == b"original"
        finally:
            release.set()
            if cancel_cli is not None and cancel_cli.returncode is None:
                cancel_cli.kill()
                await cancel_cli.communicate()
            if not controller.done():
                controller.cancel()
            await asyncio.gather(controller, return_exceptions=True)
            await cleanup_owned(root, sandbox, preflight)
