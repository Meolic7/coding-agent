"""REC01 acceptance: a real container side effect precedes a controller process crash."""

import asyncio
import json
import sys

import pytest

from coding_harness.bootstrap import _tool, build_checkpoint_run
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
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.checkpoints import inspect_checkpoint
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker

_CONTROLLER = """
import asyncio, os, sys
from pathlib import Path
from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore
root, project, image = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
config = Config.model_validate({'sandbox':{'image':image}})
store = SQLiteStore(root/'state.sqlite3')
script = ScriptDefinition(turns=[_tool('run_command', {'argv':[
    'python','-c', "with open('marker.txt','a') as stream: stream.write('M')"
]})])
application, run, workspace = build_docker_run(
    root, config, script, project, 'REC01 append marker', lambda _:None,
    store, docker_report(config.sandbox),
)
def crash_before_result_commit(*args):
    os._exit(91)
store.finish_attempt = crash_before_result_commit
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
            for observation in observed.observations:
                if observation.identity is not None:
                    runner.identities[observation.identity.attempt_id] = observation.identity
            # Only verified records are eligible, even in test cleanup.
            for identity in list(runner.identities.values()):
                await runner.result_committed(identity)
            if observed.workspace == "AVAILABLE":
                workspace = DockerWorkspace(runner, root, store)
                workspace.ready = True
                await workspace.cleanup()
    finally:
        store.close()


async def test_container_marker_is_not_repeated_after_controller_crashes_before_commit(
    docker_environment, tmp_path
):
    env = docker_environment  # Enforces actual mandatory Docker preflight.
    root = tmp_path / "crashed-controller"
    config, preflight = env["runner"].config, env["runner"].report
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _CONTROLLER,
        str(root),
        str(env["project"]),
        config.image,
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
            assert store.attempts(run_id)[0].status == "STARTED"
            coordinator = RecoveryCoordinator(
                store,
                DockerReconciler(DockerCLI()),
                lambda identity: run_lock(root / "locks", identity),
            )
            for _ in range(2):
                report = await coordinator.reconcile(run_id)
                assert report.workspace == "AVAILABLE"
                assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
                assert store.attempts(run_id)[0].status == "UNKNOWN"
                assert store.attempts(run_id)[0].result is None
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

            decision = await coordinator.abandon(
                run_id, observation_hash(observed), "Abandon this crashed REC01 test run"
            )
            assert decision.unknown_results_resolved is False
            source = store.read_run(run_id)
            assert source.cancel_requested and source.status == RunStatus.RECOVERY_REQUIRED
            with run_lock(root / "locks", run_id):
                checkpoint = await inspect_checkpoint(root, run_id)
                _, application, restarted, new_workspace = build_checkpoint_run(
                    root,
                    Config(sandbox=config),
                    ScriptDefinition(
                        turns=[
                            _tool("read_file", {"path": "calculator.py"}),
                            [
                                TextDelta(text="Checked the original baseline."),
                                TurnCompleted(stop_reason=StopReason.END),
                            ],
                        ]
                    ),
                    checkpoint,
                    content_hash("real REC01 checkpoint restart"),
                    "Read the original baseline",
                    lambda _: None,
                    store,
                    preflight,
                    on_created=lambda _: None,
                )
            try:
                summary = await application.execute(restarted.run_id)
                assert summary.run.status == RunStatus.COMPLETED
                assert summary.attempts[0].status == "SUCCEEDED"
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
