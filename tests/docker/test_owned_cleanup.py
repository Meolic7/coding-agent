"""Verify real Docker cleanup removes only the selected run's stopped resources."""

import asyncio
import json
from contextlib import closing

import pytest
from test_crash_recovery import cleanup_owned
from typer.testing import CliRunner

from coding_harness.bootstrap import build_docker_run
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.retained_export import recover_retained_export
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_cleanup_removes_only_the_selected_run_volume(docker_environment, tmp_path):
    fixture = docker_environment
    root, sandbox = tmp_path / "cleanup-case", fixture["runner"].config
    preflight = fixture["runner"].report
    client = DockerCLI()
    observer = DockerReconciler(client)
    script = ScriptDefinition(
        turns=[[TextDelta(text="Finished."), TurnCompleted(stop_reason=StopReason.END)]]
    )
    try:
        with closing(SQLiteStore(root / "state.sqlite3")) as store:
            application, run, workspace = build_docker_run(
                root,
                Config(sandbox=sandbox),
                script,
                fixture["project"],
                "cleanup fixture",
                lambda _: None,
                store,
                preflight,
                client=client,
            )
            assert (await application.execute(run.run_id)).run.status == RunStatus.COMPLETED
            assert await observer.workspace_presence(run.run_id) == "AVAILABLE"
            patch = (workspace.root / "changes" / "changes.patch").read_bytes()
            brief = store.read_run(run.run_id)

            arguments = ["--state-dir", str(root), "cleanup", "--run", run.run_id, "--json"]
            cleaned = await asyncio.to_thread(CliRunner().invoke, app, arguments)
            assert cleaned.exit_code == 0, (cleaned.output, cleaned.exception)
            assert json.loads(cleaned.stdout)["workspace"] == "REMOVED"
            assert await observer.workspace_presence(run.run_id) == "MISSING"
            assert await observer.workspace_presence(fixture["run"].run_id) == "AVAILABLE"
            assert (workspace.root / "changes" / "changes.patch").read_bytes() == patch
            assert store.read_run(run.run_id) == brief.model_copy(
                update={"cleanup_status": "CLEANED"}
            )
            review = await asyncio.to_thread(
                CliRunner().invoke, app, ["--state-dir", str(root), "diff", run.run_id, "--json"]
            )
            assert review.exit_code == 0, (review.output, review.exception)
            view = json.loads(review.stdout)
            assert view["status"] == "FROZEN_DIFF" and view["patch"].encode() == patch

            repeat = await asyncio.to_thread(CliRunner().invoke, app, arguments)
            assert repeat.exit_code == 0
            assert json.loads(repeat.stdout)["workspace"] == "ALREADY_CLEANED"
    finally:
        await cleanup_owned(root, sandbox, preflight)


async def test_terminal_and_recovered_export_retire_helpers_without_removing_volume(
    docker_environment, tmp_path, monkeypatch
):
    fixture = docker_environment
    root = tmp_path / "retained-case"
    sandbox, report = fixture["runner"].config, fixture["runner"].report
    client = DockerCLI()
    script = ScriptDefinition(
        turns=[[TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)]]
    )
    try:
        with closing(SQLiteStore(root / "state.sqlite3")) as store:
            application, run, workspace = build_docker_run(
                root,
                Config(sandbox=sandbox),
                script,
                fixture["project"],
                "cleanup test",
                lambda _: None,
                store,
                report,
                client=client,
            )

            async def leave_helper():
                request = workspace._helper_request(["true"])
                return await workspace.exporter.prepare_execution(request)

            async def fail_export():
                await leave_helper()
                raise OSError("simulated lost export")

            monkeypatch.setattr(workspace, "export", fail_export)
            assert (await application.execute(run.run_id)).run.status == RunStatus.FAILED
            observer = DockerReconciler(client)
            _, attached = await observer.volume_inventory(run.run_id)
            assert not attached
            assert any(e.kind == "container.removed" for e in store.events(run.run_id))

            # Simulate a helper left by an older controller. Recovery checks
            # for a stopped workspace before copying and removes it after verification.
            orphan = await leave_helper()
            diff = await recover_retained_export(root, run.run_id)
            assert diff.changeset.complete
            _, attached = await observer.volume_inventory(run.run_id)
            assert not attached
            assert any(
                e.kind == "container.removed" and e.payload["execution_id"] == orphan.execution_id
                for e in store.events(run.run_id)
            )
            assert await observer.workspace_presence(fixture["run"].run_id) == "AVAILABLE"
    finally:
        await cleanup_owned(root, sandbox, report)
