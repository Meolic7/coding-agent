"""Cross-platform unit tests for read-only monitor jitter recovery and control isolation."""

import json

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import (
    Budget,
    ExecutionIdentity,
    ExecutionRequest,
    Run,
    RunStatus,
    Session,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.unit

_IMAGE = "sha256:" + "a" * 64


def _report() -> DockerReport:
    return DockerReport(
        status="PREFLIGHT_READY_NOT_VERIFIED",
        daemon_reachable=True,
        server_version="28.0.0",
        server_os="linux",
        memory_limit=True,
        pids_limit=True,
        cpu_limit=True,
        seccomp=True,
        image_status="AVAILABLE",
        image_id=_IMAGE,
        image_reference=_IMAGE,
        worker_protocol="1",
        workspace_fingerprint_version="1",
        blockers=[],
    )


class _FakeDocker:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.calls: list[list[str]] = []
        self.inspect_timeouts = 0
        self.container_id = "c" * 64
        self.container_name = ""

    async def call(self, arguments, *, input_bytes=None, timeout_seconds=10, limit=1024 * 1024):
        self.calls.append(list(arguments))
        cmd = arguments[0]
        if cmd == "volume":
            vol = {
                "name": f"harness-{self.run_id}",
                "labels": {
                    "com.coding-harness.managed": "true",
                    "com.coding-harness.run": self.run_id,
                    "com.coding-harness.volume-layout": "project",
                },
            }
            return DockerOutput(0, json.dumps(vol).encode(), b"")
        if cmd == "create":
            self.container_name = arguments[arguments.index("--name") + 1]
            return DockerOutput(0, (self.container_id + "\n").encode(), b"")
        if cmd == "inspect":
            if self.inspect_timeouts > 0:
                self.inspect_timeouts -= 1
                raise TimeoutError("transient inspect timeout")
            payload = {
                "id": self.container_id,
                "name": "/" + self.container_name,
                "labels": {
                    "com.coding-harness.managed": "true",
                    "com.coding-harness.run": self.run_id,
                    "com.coding-harness.attempt": self.container_name.removeprefix("harness-"),
                    "com.coding-harness.task-container": "true",
                },
                "state": {"Status": "running", "Running": True, "Paused": False, "ExitCode": 0},
            }
            return DockerOutput(0, json.dumps(payload).encode(), b"")
        if cmd == "exec":
            return DockerOutput(0, b'{"bytes": 128, "entries": 2}', b"")
        return DockerOutput(0, b"", b"")

    async def copy_in(self, *args, **kwargs):
        return None

    async def copy_out(self, *args, **kwargs):
        return None


def _seed(tmp_path) -> tuple[SQLiteStore, Run]:
    store = SQLiteStore(tmp_path / "state.sqlite3")
    session = Session(session_id=new_id("session"), project_id=content_hash("proj"))
    store.create_session(session)
    run = Run(
        run_id=new_id("run"),
        session_id=session.session_id,
        task_text="Fix bug",
        execution_mode="docker",
        model_config_hash=content_hash("m"),
        budget=Budget(),
    )
    store.create_run(run)
    store.transition(run.run_id, RunStatus.RUNNING)
    return store, run


async def test_workspace_control_skips_audit_and_inspect_retries_once(tmp_path):
    store, run = _seed(tmp_path)
    try:
        client = _FakeDocker(run.run_id)
        runner = DockerRunner(
            SandboxConfig(image=_IMAGE, persistent_shell=True),
            _report(),
            run.run_id,
            client,
            LocalArtifacts(tmp_path / "state", run.run_id),
        )
        runner.task_mode = True
        req = ExecutionRequest(
            run_id=run.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=new_id("call"),
            action=normalize(
                "run_command",
                {
                    "argv": [
                        "python",
                        "-I",
                        "-m",
                        "coding_harness.runtime.sandbox_worker",
                        "measure",
                    ]
                },
            ),
        )
        identity = await runner.prepare_execution(req)
        client.inspect_timeouts = 1
        result = await runner.execute(req, workspace_control=True)
        assert result.status == "succeeded"
        assert client.inspect_timeouts == 0
        # No post-command audit or /proc cleanup probe was fired for workspace_control=True.
        exec_calls = [args for args in client.calls if args[0] == "exec"]
        assert len(exec_calls) == 1
        await runner.result_committed(identity)
    finally:
        store.close()


async def test_before_workspace_check_retries_once_while_after_fails_closed(tmp_path):
    store, run = _seed(tmp_path)
    try:
        client = _FakeDocker(run.run_id)
        runner = DockerRunner(
            SandboxConfig(image=_IMAGE),
            _report(),
            run.run_id,
            client,
            LocalArtifacts(tmp_path / "state", run.run_id),
        )
        workspace = DockerWorkspace(runner, tmp_path / "state", store)
        workspace.ready = True

        attempts = {"before": 0}

        async def fake_prepare(request):
            return ExecutionIdentity(
                backend="docker",
                execution_id="e" * 64,
                run_id=run.run_id,
                attempt_id=request.attempt_id,
                container_name="harness-" + request.attempt_id,
            )

        async def fake_execute(request, *, workspace_control=False):
            attempts["before"] += 1
            if attempts["before"] == 1:
                raise TimeoutError("transient before measure timeout")
            return ToolResult(
                tool_call_id=request.tool_call_id,
                status="succeeded",
                exit_code=0,
                stdout_preview='{"bytes": 100, "entries": 1}',
            )

        async def fake_commit(identity):
            return None

        runner.prepare_execution = fake_prepare  # type: ignore[method-assign]
        runner.execute = fake_execute  # type: ignore[method-assign]
        runner.result_committed = fake_commit  # type: ignore[method-assign]

        await workspace.check(run.run_id, "attempt_parent_1", "before")
        assert attempts["before"] == 2

        async def always_timeout(request, *, workspace_control=False):
            raise TimeoutError("after timeout must fail closed")

        runner.execute = always_timeout  # type: ignore[method-assign]
        with pytest.raises(TimeoutError, match="after timeout must fail closed"):
            await workspace.check(run.run_id, "attempt_parent_2", "after")
    finally:
        store.close()
