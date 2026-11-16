"""CAN01: real CLI cancellation leaves no running task or later marker writes."""

import asyncio
import json
import sys

import pytest
from test_crash_recovery import cleanup_owned

from coding_harness.bootstrap import _tool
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
                            logs = await client.call(
                                ["logs", "--tail", "1", identity.execution_id],
                                timeout_seconds=5,
                                limit=1024,
                            )
                            if logs.returncode == 0 and logs.stdout.strip() == b"READY":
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


async def test_cli_cancel_confirms_stop_and_marker_does_not_change(docker_environment, tmp_path):
    env = docker_environment
    root = tmp_path / "cancel-controller"
    config, preflight = env["runner"].config, env["runner"].report
    script = tmp_path / "cancel-script.json"
    script.write_text(
        ScriptDefinition(
            turns=[
                _tool("run_command", {"argv": ["python", "-c", _WRITER]}),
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
        "CAN01 fixed marker writer",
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
        store = SQLiteStore(root / "state.sqlite3")
        try:
            assert store.read_run(run_id).status == RunStatus.CANCELLED
            first = await read_marker(root, config, preflight, store, run_id)
            await asyncio.sleep(0.2)
            second = await read_marker(root, config, preflight, store, run_id)
            assert first and first == second
            assert not (env["project"] / "marker.txt").exists()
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
            assert active.returncode == 0 and active.stdout.strip() == b""
        finally:
            store.close()
    finally:
        if cancellation is not None and cancellation.returncode is None:
            cancellation.kill()
            await cancellation.communicate()
        if child.returncode is None:
            child.kill()
            await child.communicate()
        await cleanup_owned(root, config, preflight)
