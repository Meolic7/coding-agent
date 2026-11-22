"""Real container recovery after a controller dies during creation, execution or commit."""

import asyncio
import json
import os
import signal
import sqlite3
import sys
from contextlib import closing

import httpx
import pytest

from coding_harness.bootstrap import (
    _tool,
    build_checkpoint_run,
    build_live_run,
    build_recovered_continuation,
    prepare_live_model,
)
from coding_harness.config import Config
from coding_harness.contracts.recovery import observation_hash
from coding_harness.contracts.types import (
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.recovery import RecoveryCoordinator
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.checkpoints import inspect_checkpoint
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.recovered_export import finish_recovered_export
from coding_harness.runtime.recovered_workspace import capture_workspace
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.runtime.run_setup import load_setup
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.recovered_runs import RecoveredRuns
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker

_CONTROLLER = r"""
import asyncio, os, sys
from pathlib import Path
from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore
root, project, image = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
window = sys.argv[4] if len(sys.argv) > 4 else 'result'
if window == 'active':
    print(os.getpid(), flush=True)
config = Config.model_validate({'sandbox':{'image':image}})
store = SQLiteStore(root/'state.sqlite3')
payload = "with open('marker.txt','a') as stream: stream.write('M'); print('MARKER_WRITTEN')"
if window == 'active':
    payload = (
        "import time\nwith open('marker.txt','a') as stream:\n"
        "    for index in range(300):\n"
        "        stream.write('M')\n        stream.flush()\n"
        "        if index == 0: print('MARKER_WRITTEN', flush=True)\n"
        "        time.sleep(0.2)\n"
    )
append = _tool('run_command', {'argv':[
    'python','-c', payload
]})
turns = [append]
final_reply = [
    TextDelta(text='Finished with the existing marker.'),
    TurnCompleted(stop_reason=StopReason.END),
]
if window == 'continue':
    readback = _tool('read_file', {'path':'marker.txt'})
    turns = [
        [
            *append[:-1],
            *[event.model_copy(update={'index':1}) for event in readback[:-1]],
            append[-1],
        ],
        final_reply,
    ]
elif window in {'final_reply', 'partial_export', 'frozen_export'}:
    turns.append(final_reply)
script = ScriptDefinition(turns=turns)
application, run, workspace = build_docker_run(
    root, config, script, project, 'REC01 append marker', lambda _:None,
    store, docker_report(config.sandbox),
)
def crash(*args):
    os._exit(91)
if window in {'result','continue'}:
    store.finish_attempt = crash
elif window == 'create':
    store.start_attempt = crash
elif window == 'final_reply':
    record_turn = store.record_turn
    def crash_after_reply(message, usage):
        record_turn(message, usage)
        if not message.tool_calls:
            crash()
    store.record_turn = crash_after_reply
elif window == 'partial_export':
    copy_out = workspace.runner.client.copy_out
    async def crash_after_copy(arguments, destination, **kwargs):
        await copy_out(arguments, destination, **kwargs)
        if destination.name == 'candidate.tar':
            crash()
    workspace.runner.client.copy_out = crash_after_copy
elif window == 'frozen_export':
    record_event = store.event
    def crash_after_export(run_id, kind, payload=None):
        record_event(run_id, kind, payload)
        if kind == 'workspace.exported':
            crash()
    store.event = crash_after_export
asyncio.run(application.execute(run.run_id))
"""


async def cleanup_owned(root, config, preflight):
    database = root / "state.sqlite3"
    if not database.is_file():
        return
    store = SQLiteStore(database)
    try:
        row = store.db.execute("SELECT run_id FROM runs ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return
        run = store.read_run(row[0])
        client = DockerCLI()
        with run_lock(root / "locks", run.run_id):
            observed = await DockerReconciler(client).reconcile(
                run, store.attempts(run.run_id), store.events(run.run_id)
            )
            runner = DockerRunner(
                config, preflight, run.run_id, client, LocalArtifacts(root, run.run_id)
            )
            removed_ids = set()
            for observation in observed.observations:
                if observation.identity is not None:
                    runner.identities[observation.identity.attempt_id] = observation.identity
            # Only verified records are eligible, even in test cleanup.
            for identity in list(runner.identities.values()):
                if identity.execution_id not in removed_ids:
                    await runner.result_committed(identity)
                    removed_ids.add(identity.execution_id)
                else:
                    del runner.identities[identity.attempt_id]
            if observed.workspace == "AVAILABLE":
                workspace = DockerWorkspace(runner, root, store)
                workspace.ready = True
                await workspace.cleanup()
    finally:
        store.close()


@pytest.mark.parametrize("window", ["create", "active"], ids=["REC02", "REC03"])
async def test_reconcile_container_creation_or_live_writer(docker_environment, tmp_path, window):
    env = docker_environment
    root = tmp_path / "interrupted-controller"
    config, preflight = env["runner"].config, env["runner"].report
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _CONTROLLER,
        str(root),
        str(env["project"]),
        config.image,
        window,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    database = root / "state.sqlite3"
    client = DockerCLI()
    try:
        if window == "create":
            async with asyncio.timeout(150):
                stdout, stderr = await process.communicate()
            assert process.returncode == 91, (stdout, stderr)
        else:
            # Wait until stdout confirms that the first marker was written by the running tool.
            async with asyncio.timeout(150):
                while True:
                    assert process.returncode is None
                    if database.is_file():
                        try:
                            with closing(SQLiteStore.read_only(database)) as reader:
                                row = reader.db.execute("SELECT run_id FROM runs").fetchone()
                                attempts = reader.attempts(row[0]) if row else []
                        except (OSError, ValueError, sqlite3.Error):
                            attempts = []
                        if attempts and attempts[0].execution_identity:
                            identity = attempts[0].execution_identity
                            marker = await client.call(
                                [
                                    "exec",
                                    identity.execution_id,
                                    "test",
                                    "-s",
                                    "/workspace/marker.txt",
                                ]
                            )
                            if marker.returncode == 0:
                                break
                    await asyncio.sleep(0.2)
            # A Windows venv launcher may have a different PID from its interpreter.
            assert process.stdout is not None
            controller_pid = int(await asyncio.wait_for(process.stdout.readline(), 5))
            os.kill(controller_pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
            await process.communicate()
        with closing(SQLiteStore(database)) as store:
            (run_id,) = store.db.execute("SELECT run_id FROM runs").fetchone()
            original = store.attempts(run_id)[0]
            assert original.status == ("PREPARED" if window == "create" else "STARTED")
            coordinator = RecoveryCoordinator(
                store,
                DockerReconciler(client),
                lambda key: run_lock(root / "locks", key),
                DockerResultCapture(root / "runs", artifact_root=root),
            )
            report = await coordinator.reconcile(run_id, recover_results=True)
            observed = next(o for o in report.observations if o.attempt_id == original.attempt_id)
            if window == "create":
                # A shared container exists for the earlier workspace check,
                # but this tool has not durably acquired an execution identity.
                assert observed.state == "ABSENT" and observed.identity is None
                physical = next(
                    o.identity for o in report.observations if o.reason == "TASK_CONTAINER_SETTLED"
                )
            else:
                assert observed.state == "STOPPED_BY_RECOVERY"
                physical = observed.identity
            assert physical is not None
            inspect = ["inspect", "--format", "{{json .State}}", physical.execution_id]
            first = await client.call(inspect)
            assert first.returncode == 0
            assert json.loads(first.stdout)["Status"] == "exited"
            await coordinator.reconcile(run_id, recover_results=True)
            assert await client.call(inspect) == first
            (stored,) = store.attempts(run_id)
            assert stored.status == "UNKNOWN" and stored.result is None
            assert stored.execution_identity == observed.identity
            assert not (env["project"] / "marker.txt").exists()
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
        await cleanup_owned(root, config, preflight)


@pytest.mark.parametrize(
    "recovery_action",
    [
        "baseline",
        "result",
        "workspace",
        "same_run",
        "final_reply",
        "partial_export",
        "frozen_export",
    ],
)
async def test_container_marker_is_not_repeated_after_controller_crashes_before_commit(
    docker_environment, tmp_path, recovery_action
):
    env = docker_environment  # Enforces actual mandatory Docker preflight.
    root = tmp_path / "crashed-controller"
    config, preflight = env["runner"].config, env["runner"].report
    reply_saved = recovery_action in {"final_reply", "partial_export", "frozen_export"}
    window = (
        recovery_action
        if reply_saved
        else "continue"
        if recovery_action == "same_run"
        else "result"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _CONTROLLER,
        str(root),
        str(env["project"]),
        config.image,
        window,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        try:
            async with asyncio.timeout(150):
                stdout, stderr = await child.communicate()
        except BaseException:
            if child.returncode is None:
                child.kill()
            await child.communicate()
            raise
        assert child.returncode == 91, (stdout, stderr)
        store = SQLiteStore(root / "state.sqlite3")
        try:
            run_id = store.db.execute("SELECT run_id FROM runs").fetchone()[0]
            assert store.attempts(run_id)[0].status == ("SUCCEEDED" if reply_saved else "STARTED")
            coordinator = RecoveryCoordinator(
                store,
                DockerReconciler(DockerCLI()),
                lambda identity: run_lock(root / "locks", identity),
                DockerResultCapture(root / "runs", artifact_root=root),
            )
            for _ in range(2):
                report = await coordinator.reconcile(run_id)
                assert report.workspace == "AVAILABLE"
                assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
                assert store.attempts(run_id)[0].status == (
                    "SUCCEEDED" if reply_saved else "UNKNOWN"
                )
                assert (store.attempts(run_id)[0].result is not None) == reply_saved

            if recovery_action == "same_run" or reply_saved:
                if not reply_saved:
                    await coordinator.reconcile(run_id, recover_results=True)
                observed = next(
                    e for e in reversed(store.events(run_id)) if e.kind == "recovery.observed"
                )
                plan = RecoveredRuns(store).inspect(run_id, observation_hash(observed))
                setup = load_setup(store, root, run_id)
                original_usage = store.usages(run_id)
                workspace_root = root / "runs" / run_id
                partial_tar = None
                if recovery_action == "partial_export":
                    (previous,) = plan.export_attempts
                    saved = workspace_root / "recovery-exports" / previous / "candidate.tar"
                    partial_tar = saved.read_bytes()
                if plan.frozen is not None:
                    assert recovery_action == "frozen_export"
                    summary = await finish_recovered_export(root, store, setup, plan)
                else:
                    assert recovery_action != "frozen_export"
                    application, _, workspace = build_recovered_continuation(
                        root, setup, plan, lambda _: None, store, preflight
                    )
                    summary = await application.continue_recovered(run_id)
                    assert workspace.root == workspace_root
                assert summary.run.run_id == run_id and summary.run.status == RunStatus.COMPLETED
                assert summary.run.final_output == "Finished with the existing marker."
                assert summary.attempts[0].result.stdout_preview == "MARKER_WRITTEN\n"
                if reply_saved:
                    assert len(summary.attempts) == 1 and summary.usage == original_usage
                else:
                    assert summary.attempts[1].result.data["content"] == "M"
                changes = json.loads((workspace_root / "changes" / "changes.json").read_bytes())
                marker = next(
                    change for change in changes["changes"] if change["path"] == "marker.txt"
                )
                assert (
                    workspace_root / "changes" / "blobs" / marker["new_hash"]
                ).read_bytes() == b"M"
                assert not (env["project"] / "marker.txt").exists()
                if partial_tar is not None:
                    assert saved.read_bytes() == partial_tar
                    last = [e for e in store.events(run_id) if e.kind == "workspace.export_intent"][
                        -1
                    ]
                    assert last.payload["retry_of"] == previous
                    assert last.payload["preserved"] == ["candidate.tar"]
                return
            observed = next(
                e for e in reversed(store.events(run_id)) if e.kind == "recovery.observed"
            )
            runner = DockerRunner(
                config, preflight, run_id, DockerCLI(), LocalArtifacts(root, run_id)
            )
            workspace = DockerWorkspace(runner, root, store)
            workspace.ready = True
            # The test knows the crash point was after the original start RPC settled.
            # Product resume deliberately does not export an uncertain execution.
            with run_lock(root / "locks", run_id):
                await workspace.export()
            changes = json.loads(
                (workspace.root / "changes" / "changes.json").read_text(encoding="utf-8")
            )
            marker = next(change for change in changes["changes"] if change["path"] == "marker.txt")
            assert (workspace.root / "changes" / "blobs" / marker["new_hash"]).read_bytes() == b"M"
            assert not (env["project"] / "marker.txt").exists()
            assert sum(event.kind == "tool.unknown" for event in store.events(run_id)) == 1

            if recovery_action == "result":
                identity = store.attempts(run_id)[0].execution_identity
                captured = DockerResultCapture(root / "runs", artifact_root=root).read(identity)
                assert captured is not None and captured.result.exit_code == 0
                assert captured.result.stdout_preview == "MARKER_WRITTEN\n"
                client = DockerCLI()
                inspect = ["inspect", "--format", "{{json .State}}", identity.execution_id]
                before = await client.call(inspect)
                for _ in range(2):
                    await coordinator.reconcile(run_id, recover_results=True)
                assert store.attempts(run_id)[0].result == captured.result
                assert sum(e.kind == "tool.result_recovered" for e in store.events(run_id)) == 1
                after = await client.call(inspect)
                assert before == after and after.returncode == 0
                assert json.loads(after.stdout)["Status"] == "exited"
                return

            current_workspace = recovery_action == "workspace"
            if current_workspace:
                captured_workspace = await capture_workspace(
                    root, store, run_id, observation_hash(observed), config, preflight
                )
                assert captured_workspace.file_count >= 2
                read_path = "marker.txt"
            else:
                choice = await coordinator.abandon(
                    run_id, observation_hash(observed), "Abandon this crashed REC01 test run"
                )
                assert choice.unknown_results_resolved is False
                assert store.read_run(run_id).cancel_requested
                read_path = "calculator.py"
            source = store.read_run(run_id)
            assert source.status == RunStatus.RECOVERY_REQUIRED
            with run_lock(root / "locks", run_id):
                checkpoint = await inspect_checkpoint(
                    root, run_id, current_workspace=current_workspace
                )
                _, application, restarted, new_workspace = build_checkpoint_run(
                    root,
                    Config(sandbox=config),
                    ScriptDefinition(
                        turns=[
                            _tool("read_file", {"path": read_path}),
                            [
                                TextDelta(text="Checked the recovery snapshot."),
                                TurnCompleted(stop_reason=StopReason.END),
                            ],
                        ]
                    ),
                    checkpoint,
                    content_hash("real REC01 checkpoint restart"),
                    "Read the recovery snapshot",
                    lambda _: None,
                    store,
                    preflight,
                    on_created=lambda _: None,
                )
            try:
                summary = await application.execute(restarted.run_id)
                assert summary.run.status == RunStatus.COMPLETED
                assert summary.attempts[0].status == "SUCCEEDED"
                if current_workspace:
                    assert summary.attempts[0].result.data["content"] == "M"
                restarted_changes = json.loads(
                    (new_workspace.root / "changes" / "changes.json").read_text(encoding="utf-8")
                )
                assert restarted_changes["complete"] and restarted_changes["changes"] == []
                assert store.read_run(run_id) == source
                assert store.attempts(run_id)[0].status == "UNKNOWN"
                assert (
                    workspace.root / "changes" / "blobs" / marker["new_hash"]
                ).read_bytes() == b"M"
            finally:
                if new_workspace.volume_created:
                    with run_lock(root / "locks", restarted.run_id):
                        await new_workspace.cleanup()
        finally:
            store.close()
    finally:
        await cleanup_owned(root, config, preflight)


async def test_recovered_live_run_uses_real_docker_and_mock_transport(
    docker_environment, tmp_path, monkeypatch
):
    env = docker_environment
    root = tmp_path / "live-controller"
    sandbox, preflight = env["runner"].config, env["runner"].report
    config = Config.model_validate(
        {
            "sandbox": sandbox.model_dump(),
            "run": {"max_model_turns": 2, "max_total_tokens": 6000},
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 4096,
                "max_output_tokens": 128,
                "output_token_field": "max_tokens",
                "supports_tools": True,
            },
        }
    )
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_ID", "fixture")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", "synthetic-recovery-key")
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            args = {
                "argv": [
                    "python",
                    "-c",
                    "with open('marker.txt','a') as stream: stream.write('M'); print('written')",
                ]
            }
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "append-once",
                        "type": "function",
                        "function": {"name": "run_command", "arguments": json.dumps(args)},
                    }
                ]
            }
            stop = "tool_calls"
        else:
            assert len(requests) == 2 and requests[-1]["messages"][-1]["role"] == "tool"
            delta, stop = {"content": "Recovered without repeating the append."}, "stop"
        body = [
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": stop}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        ]
        raw = "".join(f"data: {json.dumps(event)}\n\n" for event in body) + "data: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=httpx.ByteStream(raw.encode()),
        )

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        ),
    )
    try:
        with closing(SQLiteStore(root / "state.sqlite3")) as store:
            application, run, _ = build_live_run(
                root,
                config,
                prepare_live_model(config),
                env["project"],
                "fixture",
                lambda _: None,
                store,
                preflight,
            )

            def interrupt(*_):
                raise OSError("fixture interrupted before result commit")

            with monkeypatch.context() as patch:
                patch.setattr(store, "finish_attempt", interrupt)
                with pytest.raises(OSError, match="fixture interrupted"):
                    await application.execute(run.run_id)
            assert len(requests) == 1
            coordinator = RecoveryCoordinator(
                store,
                DockerReconciler(DockerCLI()),
                lambda identity: run_lock(root / "locks", identity),
                DockerResultCapture(root / "runs", artifact_root=root),
            )
            await coordinator.reconcile(run.run_id, recover_results=True)
            observed = next(
                e for e in reversed(store.events(run.run_id)) if e.kind == "recovery.observed"
            )
            setup = load_setup(store, root, run.run_id)
            plan = RecoveredRuns(store, setup.model_profile, allow_live=True).inspect(
                run.run_id, observation_hash(observed)
            )
            first = store.model_requests(run.run_id)[0]
            resumed, _, workspace = build_recovered_continuation(
                root, setup, plan, lambda _: None, store, preflight
            )
            summary = await resumed.continue_recovered(run.run_id)
            assert summary.run.status == RunStatus.COMPLETED and len(requests) == 2
            assert (
                len(summary.attempts) == 1
                and summary.attempts[0].result.stdout_preview == "written\n"
            )
            assert len(summary.model_requests) == 2 and summary.model_requests[0] == first
            changes = json.loads((workspace.root / "changes" / "changes.json").read_bytes())
            marker = next(change for change in changes["changes"] if change["path"] == "marker.txt")
            assert (workspace.root / "changes" / "blobs" / marker["new_hash"]).read_bytes() == b"M"
            assert not (env["project"] / "marker.txt").exists()
    finally:
        await cleanup_owned(root, sandbox, preflight)
