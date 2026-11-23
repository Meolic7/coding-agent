"""Lifecycle tests use an independent fake transport, never claim real Docker isolation."""

import asyncio
import json

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.contracts.types import (
    ExecutionRequest,
    PolicyContext,
    RunStatus,
    ToolCall,
    ToolResult,
    new_id,
)
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.tools.executor import Gateway
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract
IMAGE = "sha256:" + "d" * 64
CONTAINER = "e" * 64


def report():
    return DockerReport(
        status="PREFLIGHT_READY_NOT_VERIFIED",
        daemon_reachable=True,
        server_os="linux",
        memory_limit=True,
        pids_limit=True,
        cpu_limit=True,
        seccomp=True,
        image_status="AVAILABLE",
        image_id=IMAGE,
        blockers=[],
    )


class FakeDocker:
    def __init__(self, run_id):
        self.run_id = run_id
        self.attempt_id = None
        self.status = "created"
        self.calls = []
        self.exit_code = 0
        self.hang = False
        self.stop_event = asyncio.Event()
        self.started = asyncio.Event()
        self.wrong_owner = False
        self.fail_create = False
        self.fail_stop = False
        self.create_check = lambda: None
        self.start_check = lambda: None
        self.remove_check = lambda: None
        self.command = []
        self.exec_result = DockerOutput(0, b'{"bytes":10,"entries":1}', b"")
        self.attach_exit_override = None

    async def call(self, arguments, *, input_bytes=None, **kwargs):
        self.calls.append(arguments)
        operation = arguments[0]
        if operation == "volume":
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "name": f"harness-{self.run_id}",
                        "labels": {
                            "com.coding-harness.managed": "true",
                            "com.coding-harness.run": self.run_id,
                        },
                    }
                ).encode(),
                b"",
            )
        if operation == "create":
            self.create_check()
            if self.fail_create:
                raise TimeoutError("create reply lost")
            self.stop_event.clear()
            self.attempt_id = next(
                arg.split("=", 1)[1]
                for arg in arguments
                if arg.startswith("com.coding-harness.attempt=")
            )
            self.status, self.exit_code = "created", 0
            self.command = arguments[arguments.index(IMAGE) + 1 :]
            return DockerOutput(0, CONTAINER.encode(), b"")
        if operation == "inspect":
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "id": CONTAINER,
                        "name": f"/harness-{self.attempt_id}",
                        "labels": {
                            "com.coding-harness.managed": "true",
                            "com.coding-harness.run": "other" if self.wrong_owner else self.run_id,
                            "com.coding-harness.attempt": self.attempt_id,
                        },
                        "state": {
                            "Status": self.status,
                            "Running": self.status == "running",
                            "Paused": False,
                            "ExitCode": self.exit_code,
                        },
                    }
                ).encode(),
                b"",
            )
        if operation == "start":
            self.start_check()
            self.status = "running"
            self.started.set()
            if self.hang:
                await self.stop_event.wait()
            else:
                self.status = "exited"
            if input_bytes:
                execution = ExecutionRequest.model_validate_json(input_bytes)
                output = (
                    ToolResult(
                        tool_call_id=execution.tool_call_id,
                        status="succeeded",
                        data={"simulated": True},
                    )
                    .model_dump_json()
                    .encode()
                )
            else:
                output = b"preset output"
            return DockerOutput(
                self.exit_code if self.attach_exit_override is None else self.attach_exit_override,
                output,
                b"preset stderr",
            )
        if operation in {"kill", "stop"}:
            if not self.fail_stop:
                self.status, self.exit_code = "exited", 137
                self.stop_event.set()
            return DockerOutput(0, b"", b"")
        if operation == "rm":
            self.remove_check()
            assert self.status != "running"
            self.status = "removed"
            return DockerOutput(0, b"", b"")
        if operation == "exec":
            return self.exec_result
        if operation == "ps":
            return DockerOutput(
                0, CONTAINER.encode() if self.attempt_id and self.status != "removed" else b"", b""
            )
        raise AssertionError(arguments)


def build_runner(tmp_path, run_id):
    transport = FakeDocker(run_id)
    runner = DockerRunner(
        SandboxConfig(), report(), run_id, transport, LocalArtifacts(tmp_path / "runs", run_id)
    )
    return runner, transport


class NoopGuard:
    """This file tests transport ordering; volume monitoring has separate contract tests."""

    async def check(self, run_id, attempt_id, stage):
        pass


def execution(run_id, *, name="run_command", args=None):
    return ExecutionRequest(
        run_id=run_id,
        attempt_id=new_id("attempt"),
        tool_call_id=new_id("call"),
        action=normalize(name, args or {"argv": ["pytest", "-q"]}),
    )


async def test_gateway_orders_intent_identity_start_result_and_removal(system, store, tmp_path):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner, transport = build_runner(tmp_path, run.run_id)
    capture = DockerResultCapture(tmp_path / "runs")
    commit = store.finish_attempt

    def created():
        assert store.attempts(run.run_id)[0].status == "PREPARED"

    def started():
        attempt = store.attempts(run.run_id)[0]
        assert attempt.status == "STARTED"
        assert attempt.execution_identity.execution_id == CONTAINER

    def removed():
        attempt = store.attempts(run.run_id)[0]
        assert attempt.result.status == "succeeded"
        assert capture.read(attempt.execution_identity) is None

    def finish(attempt_id, result):
        attempt = store.attempts(run.run_id)[0]
        assert capture.read(attempt.execution_identity).result == result
        commit(attempt_id, result)

    transport.create_check, transport.start_check, transport.remove_check = (
        created,
        started,
        removed,
    )
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["pytest", "-q"]},
    )
    store.finish_attempt = finish
    result = await Gateway(
        runner, WorkspacePolicy(), store, guard=NoopGuard(), result_capture=capture
    ).execute(call, PolicyContext(run_id=run.run_id, revision=run.policy_revision))
    assert result.exit_code == 0 and result.stdout_preview == "preset output"
    assert len(result.artifact_refs) == 2 and transport.status == "removed"


async def test_lost_create_reply_keeps_intent_and_never_starts(system, store, tmp_path):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner, transport = build_runner(tmp_path, run.run_id)
    transport.fail_create = True
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["pytest"]},
    )
    with pytest.raises(ExecutionUncertain):
        await Gateway(runner, WorkspacePolicy(), store, guard=NoopGuard()).execute(
            call, PolicyContext(run_id=run.run_id, revision=run.policy_revision)
        )
    assert store.attempts(run.run_id)[0].status == "PREPARED"
    assert not any(args[0] == "start" for args in transport.calls)


async def test_result_write_failure_retains_stopped_container(system, store, tmp_path, monkeypatch):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner, transport = build_runner(tmp_path, run.run_id)

    def fail(*args):
        raise OSError("injected state failure")

    monkeypatch.setattr(store, "finish_attempt", fail)
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["pytest"]},
    )
    with pytest.raises(OSError):
        await Gateway(runner, WorkspacePolicy(), store, guard=NoopGuard()).execute(
            call, PolicyContext(run_id=run.run_id, revision=run.policy_revision)
        )
    assert transport.status == "exited"
    assert not any(args[0] == "rm" for args in transport.calls)


async def test_existing_execution_cannot_be_replayed(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    request = execution(run_id)
    await runner.prepare_execution(request)
    await runner.execute(request)
    with pytest.raises(ExecutionUncertain, match="replay"):
        await runner.execute(request)


async def test_attach_disagreement_cannot_produce_a_completed_result(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    request = execution(run_id)
    await runner.prepare_execution(request)
    transport.attach_exit_override = 125
    with pytest.raises(ExecutionUncertain, match="attach and exited state did not agree"):
        await runner.execute(request)
    assert transport.status == "exited"
    assert sum(args[0] == "start" for args in transport.calls) == 1


async def test_file_tool_result_identity_is_validated(tmp_path):
    run_id = new_id("run")
    runner, _ = build_runner(tmp_path, run_id)
    request = execution(run_id, name="read_file", args={"path": "source.py"})
    await runner.prepare_execution(request)
    result = await runner.execute(request)
    assert result.tool_call_id == request.tool_call_id and result.status == "succeeded"


async def test_timeout_confirms_container_stop_and_start_rpc(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    transport.hang = True
    request = execution(run_id, args={"argv": ["pytest"], "timeout_seconds": 1})
    await runner.prepare_execution(request)
    result = await runner.execute(request)
    assert result.error.code == "COMMAND_TIMEOUT" and transport.status == "exited"
    assert any(args[0] in {"stop", "kill"} for args in transport.calls)


async def test_owner_mismatch_does_not_kill_foreign_container(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    identity = await runner.prepare_execution(execution(run_id))
    transport.status, transport.wrong_owner = "running", True
    result = await runner.cancel(identity)
    assert not result.stopped and not any(args[0] == "kill" for args in transport.calls)


async def test_failed_stop_is_never_reported_as_cancelled(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    identity = await runner.prepare_execution(execution(run_id))
    transport.status, transport.fail_stop = "running", True
    assert not (await runner.cancel(identity)).stopped


async def test_graceful_stop_failure_uses_kill_and_verifies_exit(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    identity = await runner.prepare_execution(execution(run_id))
    transport.status = "running"
    call = transport.call

    async def ignore_grace(arguments, **kwargs):
        if arguments[0] == "stop":
            transport.calls.append(arguments)
            return DockerOutput(1, b"", b"synthetic graceful stop failure")
        return await call(arguments, **kwargs)

    transport.call = ignore_grace
    result = await runner.cancel(identity)
    assert result.stopped and transport.status == "exited"
    operations = [args[0] for args in transport.calls]
    assert operations.index("stop") < operations.index("kill")


async def test_nonrunning_but_restarting_state_is_not_a_stop_confirmation(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    identity = await runner.prepare_execution(execution(run_id))
    transport.status = "restarting"
    result = await runner.cancel(identity)
    assert not result.stopped


async def test_controller_interruption_stops_container_and_preserves_attempt(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    transport.hang = True
    request = execution(run_id)
    await runner.prepare_execution(request)
    task = asyncio.create_task(runner.execute(request))
    await transport.started.wait()
    task.cancel()
    with pytest.raises(ExecutionUncertain):
        await task
    assert transport.status == "exited" and not any(args[0] == "rm" for args in transport.calls)


async def test_action_mutation_after_preparation_is_never_started(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    request = execution(run_id)
    await runner.prepare_execution(request)
    request.action.arguments["argv"] = ["touch", "/different-action"]
    with pytest.raises(ExecutionUncertain, match="changed"):
        await runner.execute(request)
    assert not any(args[0] == "start" for args in transport.calls)


async def test_unavailable_sandbox_returns_not_executed_without_any_docker_rpc(
    system, store, tmp_path
):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner, transport = build_runner(tmp_path, run.run_id)
    runner.report = report().model_copy(update={"memory_limit": False})
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["pytest"]},
    )
    result = await Gateway(runner, WorkspacePolicy(), store, guard=NoopGuard()).execute(
        call, PolicyContext(run_id=run.run_id, revision=run.policy_revision)
    )
    assert result.status == "not_executed"
    assert result.error.code == "STRICT_DOCKER_PREFLIGHT_REQUIRED"
    assert not transport.calls


async def test_running_command_is_stopped_when_soft_monitor_detects_oversize_workspace(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    runner.monitor_interval_seconds = 0.01
    transport.hang = True
    transport.exec_result = DockerOutput(0, b'{"bytes":209715201,"entries":1}', b"")
    call = execution(run_id)
    await runner.prepare_execution(call)
    result = await runner.execute(call)
    assert result.error.code == "WORKSPACE_SIZE_LIMIT"
    assert result.error.layer == "budget"
    assert transport.status == "exited"
    assert any(args[0] == "exec" for args in transport.calls)
    assert any(args[0] in {"stop", "kill"} for args in transport.calls)
