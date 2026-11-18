"""Real CLI pause/approve/reopen acceptance, with a scripted model and inert project bytes."""

import asyncio
import json
import os
import shutil

import pytest
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


def test_real_cli_continues_decided_edit_without_reimporting_deleted_host_project(tmp_path):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = docker_report(sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    if report.workspace_fingerprint_version != "1":
        pytest.fail("WORKSPACE_FINGERPRINT_UNAVAILABLE", pytrace=False)
    project, control = tmp_path / "project", tmp_path / "control"
    project.mkdir()
    original = "raise RuntimeError('never execute target code')\n"
    (project / "inert.py").write_text(original, newline="\n")
    config = tmp_path / "ask.toml"
    config.write_text(f'[sandbox]\nimage = "{sandbox.image}"\n[policy]\nprofile = "ask_writes"\n')
    definition = ScriptDefinition(
        turns=[
            _tool(
                "edit_file",
                {
                    "path": "inert.py",
                    "operation": "update",
                    "expected_hash": content_hash(original),
                    "content": "# inert candidate\n",
                },
            ),
            [
                TextDelta(text="Scripted candidate; not graded."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    )
    script = tmp_path / "script.json"
    script.write_text(definition.model_dump_json())
    prefix = ["--state-dir", str(control)]
    run = CliRunner().invoke(
        app,
        [
            *prefix,
            "--config",
            str(config),
            "run",
            "--project",
            str(project),
            "--task",
            "CLI_CONTINUATION_SMOKE_NOT_GRADED",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert run.exit_code == 8, run.output
    run_id = json.loads(run.stdout)["run"]["run_id"]
    store = SQLiteStore(control / "state.sqlite3")
    workspace = DockerWorkspace(
        DockerRunner(sandbox, report, run_id, DockerCLI(), LocalArtifacts(control, run_id)),
        control,
        store,
    )
    try:
        grant = store.approvals(run_id)[0]
        decision = CliRunner().invoke(
            app, [*prefix, "approve", run_id, grant.approval_id, "--json"]
        )
        assert decision.exit_code == 0 and not json.loads(decision.stdout)["operation_executed"]
        assert (project / "inert.py").read_text() == original
        shutil.rmtree(project)
        continued = CliRunner().invoke(app, [*prefix, "continue", run_id, "--json"])
        assert continued.exit_code == 0, continued.output
        summary = json.loads(continued.stdout)
        assert summary["run"]["model_turns"] == 2 and summary["run"]["tool_calls"] == 1
        assert summary["attempts"][0]["status"] == "SUCCEEDED"
        assert summary["verification"] == "NOT_GRADED"
        assert store.approvals(run_id)[0].consumed_at is not None
        assert store.model_requests(run_id) == []
        usage = store.usages(run_id)
        assert len(usage) == 2
        assert all(item.source == "unknown" and item.cost is None for item in usage)
        assert sum(e.kind == "workspace.prepared" for e in store.events(run_id)) == 1
        assert sum(e.kind == "workspace.reopened" for e in store.events(run_id)) == 1
    finally:
        try:
            asyncio.run(workspace.cleanup())
        finally:
            store.close()
