"""Cancellation contracts use fixed fake resources, never target project processes."""

import asyncio
import json

import pytest
from filelock import Timeout
from test_cli_docker import ready, scenario
from test_docker_runner import build_runner, execution, report
from test_docker_workspace import VolumeDocker
from test_recovery import RecoveryDocker, interrupted
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool, build_docker_run, demo_turns
from coding_harness.cli.main import app as cli
from coding_harness.cli.main import execute_cli_run
from coding_harness.config import Config
from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain
from coding_harness.contracts.types import RunCancellation, RunStatus, content_hash, new_id
from coding_harness.core.cancellation import CancellationCoordinator
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


class NoRecovery:
    async def reconcile(self, *_):
        raise AssertionError("No recovery work should be dispatched")


def cancels(store, tmp_path, backend=None):
    return CancellationCoordinator(
        store, backend or NoRecovery(), lambda run_id: run_lock(tmp_path / "locks", run_id)
    )


async def test_cancel_before_start_never_requests_model_or_prepares_resources(system, store):
    application, runner, model, run = system(demo_turns("success"))
    store.request_cancel(run.run_id)
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.CANCELLED
    assert result.run.cleanup_status == "NOT_REQUIRED"
    assert not model.requests and not runner.executions
    assert sum(event.kind == "run.cancel_requested" for event in store.events(run.run_id)) == 1
    with pytest.raises(ValueError, match="transition"):
        await application.execute(run.run_id)


async def test_unexpected_resource_records_prevent_created_run_shortcut(system, store):
    application, _, _, run = system([])
    store.event(run.run_id, "workspace.prepare_intent", {"attempt_id": new_id("attempt")})
    store.request_cancel(run.run_id)
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.RECOVERY_REQUIRED


@pytest.mark.parametrize("source", ["independent", "terminal"])
async def test_cancellation_interrupts_model_and_confirms_only_after_wait_ends(
    system, store, tmp_path, source
):
    started, ended = asyncio.Event(), asyncio.Event()

    class WaitingModel:
        async def stream(self, request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()
            if False:
                yield

    application, runner, _, run = system([], model=WaitingModel())
    task = asyncio.create_task(execute_cli_run(application, run.run_id))
    await asyncio.wait_for(started.wait(), 2)
    connection = SQLiteStore(tmp_path / "control" / "state.sqlite3")
    try:
        if source == "terminal":
            task.cancel()
        else:
            with pytest.raises(Timeout):
                await cancels(connection, tmp_path).cancel(run.run_id)
    finally:
        connection.close()
    result = await asyncio.wait_for(task, 2)
    assert ended.is_set() and result.run.status == RunStatus.CANCELLED
    assert store.read_run(run.run_id).cancel_requested
    assert not runner.executions
    assert len(result.usage) == 1 and result.usage[0].input_tokens is None


async def test_cancel_in_batch_pairs_remaining_call_without_executing_it(system, store):
    class CancelAfterRead(InMemoryRunner):
        async def execute(self, request):
            result = await super().execute(request)
            store.request_cancel(request.run_id)
            return result

    runner = CancelAfterRead({"calculator.py": "original"}, {})
    application, _, model, run = system(demo_turns("success"), runner=runner)
    # Two calls in one message, rather than a fresh model request for the second action.
    model.turns[0] = [
        *[event for event in _tool("read_file", {"path": "calculator.py"})[:-1]],
        *[
            event.model_copy(update={"index": 1})
            for event in _tool(
                "edit_file",
                {
                    "path": "calculator.py",
                    "operation": "delete",
                    "expected_hash": content_hash("original"),
                },
            )[:-1]
        ],
        _tool("read_file", {"path": "calculator.py"})[-1],
    ]
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.CANCELLED
    assert [attempt.status for attempt in result.attempts] == ["SUCCEEDED", "NOT_EXECUTED"]
    assert runner.files["calculator.py"] == "original" and len(runner.executions) == 1
    assert len(model.requests) == 1


@pytest.mark.parametrize("boundary", ["prepare_attempt", "start_attempt"])
async def test_cancel_at_sql_dispatch_boundary_cannot_launch_and_does_not_drop_call(
    system, store, monkeypatch, boundary
):
    application, runner, _, run = system(demo_turns("success"))
    original = getattr(store, boundary)

    def cancel_before_intent(*args, **kwargs):
        store.request_cancel(run.run_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, boundary, cancel_before_intent)
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.CANCELLED
    assert result.attempts[0].status == "NOT_EXECUTED" and not runner.executions


async def test_preparation_rpc_is_allowed_to_settle_before_confirming_cancel(system, store):
    entered, signalled, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    application, _, model, run = system([])

    class Preparation:
        async def prepare(self, run_id):
            entered.set()
            await settled.wait()  # Represents a known in-flight RPC.
            raise CancellationRequested()

    class Canceller:
        async def request_cancel(self, run_id):
            signalled.set()

        async def confirm_cancel(self, run_id):
            assert settled.is_set()
            return RunCancellation(run_id=run_id, stopped=True, cleanup_status="WORKSPACE_RETAINED")

    application.preparer, application.canceller = Preparation(), Canceller()
    task = asyncio.create_task(application.execute(run.run_id))
    await asyncio.wait_for(entered.wait(), 2)
    store.request_cancel(run.run_id)
    await asyncio.wait_for(signalled.wait(), 2)
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    settled.set()
    result = await asyncio.wait_for(task, 2)
    assert result.run.status == RunStatus.CANCELLED and not model.requests


async def test_model_dispatch_intent_rejects_a_prior_durable_cancel(system, store, monkeypatch):
    application, _, model, run = system(demo_turns("success"))
    start = store.start_model

    def request_before_model(*args):
        store.request_cancel(run.run_id)
        return start(*args)

    monkeypatch.setattr(store, "start_model", request_before_model)
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.CANCELLED and not model.requests
    assert result.usage == [] and result.attempts == []


async def test_unconfirmed_stop_keeps_recovery_required(system, store):
    entered = asyncio.Event()
    application, _, _, run = system([])

    class Preparation:
        async def prepare(self, run_id):
            entered.set()
            store.request_cancel(run_id)
            raise CancellationRequested()

    class Uncertain:
        async def request_cancel(self, run_id):
            pass

        async def confirm_cancel(self, run_id):
            return RunCancellation(
                run_id=run_id,
                stopped=False,
                cleanup_status="INCOMPLETE",
                blockers=["START_RPC_OUTCOME_UNKNOWN"],
            )

    application.preparer, application.canceller = Preparation(), Uncertain()
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.RECOVERY_REQUIRED
    assert result.run.cleanup_status == "INCOMPLETE" and entered.is_set()


@pytest.mark.parametrize("phase", ["request", "confirmation"])
def test_cancel_flags_terminal_state_and_events_commit_atomically(
    system, store, monkeypatch, phase
):
    _, _, _, run = system([])
    if phase == "confirmation":
        store.request_cancel(run.run_id)
    before = store.read_run(run.run_id), store.events(run.run_id)

    def fail(*_):
        raise RuntimeError("injected write failure")

    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(RuntimeError):
        if phase == "request":
            store.request_cancel(run.run_id)
        else:
            store.record_cancel(
                RunCancellation(
                    run_id=run.run_id,
                    stopped=True,
                    cleanup_status="NOT_REQUIRED",
                )
            )
    assert (store.read_run(run.run_id), store.events(run.run_id)) == before


def test_confirmation_requires_a_request_and_consistent_observations(system, store):
    _, _, _, run = system([])
    with pytest.raises(ValueError, match="durable request"):
        store.record_cancel(
            RunCancellation(
                run_id=run.run_id,
                stopped=True,
                cleanup_status="NOT_REQUIRED",
            )
        )
    store.request_cancel(run.run_id)
    with pytest.raises(ValueError, match="contradicts"):
        store.record_cancel(
            RunCancellation(
                run_id=run.run_id,
                stopped=True,
                cleanup_status="INCOMPLETE",
                blockers=["PENDING_RPC"],
            )
        )


def test_cli_created_cancel_is_confirmed_without_docker_and_is_idempotent(system, store, tmp_path):
    _, _, model, run = system([])
    prefix = ["--state-dir", str(tmp_path / "control"), "cancel", run.run_id, "--json"]
    for _ in range(2):
        result = CliRunner().invoke(cli, prefix)
        assert result.exit_code == 130, result.output
        assert json.loads(result.stdout)["cancellation_confirmed"] is True
    assert store.read_run(run.run_id).status == RunStatus.CANCELLED and not model.requests
    assert sum(event.kind == "run.cancel_requested" for event in store.events(run.run_id)) == 1


def test_cli_busy_lock_records_request_but_reports_pending(system, store, tmp_path):
    _, _, _, run = system([])
    with run_lock(tmp_path / "control" / "locks", run.run_id):
        result = CliRunner().invoke(
            cli,
            [
                "--state-dir",
                str(tmp_path / "control"),
                "cancel",
                run.run_id,
                "--json",
            ],
        )
    assert result.exit_code == 6, result.output
    output = json.loads(result.stdout)
    assert output["status"] == "CANCEL_PENDING" and output["cancellation_confirmed"] is False
    assert store.read_run(run.run_id).cancel_requested


@pytest.mark.parametrize("command", ["demo", "run", "resume", "cancel"])
def test_interrupted_controller_never_uses_confirmed_cancel_exit_code(
    system, tmp_path, monkeypatch, command
):
    _, _, _, run = system([])
    if command == "run":
        project, script, _ = scenario(tmp_path)
        monkeypatch.setattr(
            "coding_harness.cli.main.user_config_path", lambda _: tmp_path / "config"
        )
        ready(monkeypatch)
        arguments = [
            "run",
            "--project",
            str(project),
            "--task",
            "fixture",
            "--script",
            str(script),
            "--json",
        ]
    else:
        arguments = [command, *([] if command == "demo" else [run.run_id]), "--json"]

    def interrupted(coroutine):
        coroutine.close()
        raise KeyboardInterrupt

    monkeypatch.setattr("coding_harness.cli.main.asyncio.run", interrupted)
    result = CliRunner().invoke(cli, ["--state-dir", str(tmp_path / "control"), *arguments])
    assert result.exit_code == 6, result.output
    output = json.loads(result.stdout)
    assert output["status"] == "CONTROLLER_INTERRUPTED"
    assert output["cancellation_confirmed"] is False and output["run_id"].startswith("run_")


async def test_completed_run_cannot_be_relabelled_cancelled(system, store, tmp_path):
    application, _, _, run = system(demo_turns("success"))
    await application.execute(run.run_id)
    before = store.read_run(run.run_id), store.events(run.run_id)
    returned = await cancels(store, tmp_path).cancel(run.run_id)
    assert returned.status == RunStatus.COMPLETED
    assert (store.read_run(run.run_id), store.events(run.run_id)) == before


async def test_cancel_committed_before_completion_wins_without_overwriting_a_terminal_run(
    system, store, monkeypatch
):
    application, _, _, run = system(demo_turns("success"))
    transition = store.transition

    def request_before_completion(run_id, status, **updates):
        if status == RunStatus.COMPLETED:
            store.request_cancel(run_id)
        return transition(run_id, status, **updates)

    monkeypatch.setattr(store, "transition", request_before_completion)
    result = await application.execute(run.run_id)
    assert result.run.status == RunStatus.CANCELLED
    assert not any(event.kind == "run.completed" for event in store.events(run.run_id))


async def test_orphan_controller_is_stopped_but_unknown_rpc_prevents_cancel_confirmation(
    store, tmp_path
):
    run, attempt = interrupted(store)
    transport = RecoveryDocker(run.run_id, [attempt])
    transport.containers[f"harness-{attempt.attempt_id}"]["state"] = {
        "Status": "running",
        "Running": True,
        "Paused": False,
    }
    result = await cancels(store, tmp_path, DockerReconciler(transport)).cancel(run.run_id)
    assert result.status == RunStatus.RECOVERY_REQUIRED and result.cancel_requested
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    assert transport.containers[f"harness-{attempt.attempt_id}"]["state"]["Running"] is False


async def test_cancel_after_create_before_identity_commit_never_starts_container(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    transport.create_check = lambda: setattr(runner, "cancel_requested", True)
    request = execution(run_id)
    with pytest.raises(CancellationRequested):
        await runner.prepare_execution(request)
    identity = runner.identities[request.attempt_id]
    assert (await runner.cancel(identity)).stopped
    assert not any(args[0] == "start" for args in transport.calls)


async def test_cancel_waits_for_delayed_start_rpc_and_stops_it_after_it_arrives(tmp_path):
    run_id = new_id("run")
    runner, transport = build_runner(tmp_path, run_id)
    # Only the cancellation observer can discover the late start within the test deadline.
    runner.monitor_interval_seconds = 10
    transport.hang = True
    start_rpc, release, observed_created = asyncio.Event(), asyncio.Event(), asyncio.Event()
    call = transport.call

    async def delayed(arguments, **kwargs):
        if arguments[0] == "start":
            start_rpc.set()
            await release.wait()
        response = await call(arguments, **kwargs)
        if arguments[0] == "inspect" and start_rpc.is_set() and not release.is_set():
            assert transport.status == "created"
            observed_created.set()
        return response

    transport.call = delayed
    request = execution(run_id)
    identity = await runner.prepare_execution(request)
    execution_task = asyncio.create_task(runner.execute(request))
    await asyncio.wait_for(start_rpc.wait(), 2)
    runner.cancel_requested = True
    cancellation = asyncio.create_task(runner.cancel(identity))
    try:
        await asyncio.wait_for(observed_created.wait(), 2)
        assert not cancellation.done()
        release.set()
        stopped = await asyncio.wait_for(asyncio.shield(cancellation), 2)
        result = await asyncio.wait_for(execution_task, 2)
        assert stopped.stopped and result.status == "cancelled"
        assert transport.status == "exited" and not runner.active
        assert sum(args[0] == "start" for args in transport.calls) == 1
    finally:
        release.set()
        transport.stop_event.set()
        await asyncio.gather(cancellation, execution_task, return_exceptions=True)


async def test_unknown_create_reply_prevents_workspace_cancellation_confirmation(store, tmp_path):
    run, _ = interrupted(store, started=False)
    runner, transport = build_runner(tmp_path, run.run_id)
    workspace = DockerWorkspace(runner, tmp_path / "state", store)
    transport.fail_create = True
    with pytest.raises(ExecutionUncertain):
        await runner.prepare_execution(execution(run.run_id))
    store.request_cancel(run.run_id)
    await workspace.request_cancel(run.run_id)
    proof = await workspace.confirm_cancel(run.run_id)
    assert proof.stopped is False and "CONTROL_RPC_OUTCOME_UNKNOWN" in proof.blockers


async def test_unrecorded_resource_in_final_inventory_prevents_confirmation(store, tmp_path):
    run, _ = interrupted(store, started=False)
    runner, transport = build_runner(tmp_path, run.run_id)
    workspace = DockerWorkspace(runner, tmp_path / "state", store)
    workspace.ready = True
    transport.attempt_id, transport.status = new_id("attempt"), "running"
    store.request_cancel(run.run_id)
    await workspace.request_cancel(run.run_id)
    proof = await workspace.confirm_cancel(run.run_id)
    assert not proof.stopped and "UNRECORDED_EXECUTION_RESOURCE" in proof.blockers
    assert not any(args[0] in {"stop", "kill"} for args in transport.calls)


async def test_production_composition_cancels_fake_command_and_retains_workspace(store, tmp_path):
    project, state = tmp_path / "project", tmp_path / "state"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\n")
    transport = VolumeDocker("unbound")
    entered = asyncio.Event()

    def starting():
        transport.hang = transport.command == ["long-command"]
        if transport.hang:
            entered.set()

    transport.start_check = starting
    script = ScriptDefinition(turns=[_tool("run_command", {"argv": ["long-command"]})])
    application, run, workspace = build_docker_run(
        state,
        Config(),
        script,
        project,
        "cancel fixture",
        lambda _: None,
        store,
        report(),
        client=transport,
    )
    workspace.runner.monitor_interval_seconds = 0.01
    task = asyncio.create_task(application.execute(run.run_id))
    # Snapshot and archive start real worker processes before cancellation can be tested.
    await asyncio.wait_for(entered.wait(), 30)
    store.request_cancel(run.run_id)
    result = await asyncio.wait_for(task, 3)
    assert result.run.status == RunStatus.CANCELLED
    assert result.run.cleanup_status == "WORKSPACE_RETAINED"
    assert result.attempts[0].status == "CANCELLED"
    assert result.attempts[0].result.exit_code == 137
    assert transport.volume_exists and (project / "code.py").read_bytes() == b"original\n"


async def test_lost_copy_reply_is_recovery_required_and_never_launches_model(store, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "code.py").write_text("original\n")
    transport = VolumeDocker("unbound")
    copy_started, release = asyncio.Event(), asyncio.Event()
    copy_in = transport.copy_in

    async def lost_reply(*args, **kwargs):
        copy_started.set()
        await release.wait()
        await copy_in(*args, **kwargs)
        raise DockerRPCError("synthetic lost import reply")

    transport.copy_in = lost_reply
    application, run, _ = build_docker_run(
        tmp_path / "state",
        Config(),
        ScriptDefinition(turns=demo_turns("success")),
        project,
        "lost copy",
        lambda _: None,
        store,
        report(),
        client=transport,
    )
    task = asyncio.create_task(application.execute(run.run_id))
    await asyncio.wait_for(copy_started.wait(), 30)
    store.request_cancel(run.run_id)
    release.set()
    result = await asyncio.wait_for(task, 3)
    assert result.run.status == RunStatus.RECOVERY_REQUIRED
    assert result.run.cleanup_status == "INCOMPLETE" and result.run.cancel_requested
    assert application.loop.model.index == 0
