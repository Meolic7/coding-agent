"""Explicit real Docker acceptance fails preflight, never silently skips missing prerequisites."""

import os
import shutil
from pathlib import Path

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import Budget, Message, Run, Session, content_hash, new_id
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

_FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


@pytest.fixture
def local10_fixtures():
    """Choose an explicitly versioned suite, preserving the historical default."""
    default = Path(__file__).resolve().parents[2] / "evals/local10"
    return Path(os.environ.get("HARNESS_TEST_LOCAL10", default)).resolve()


@pytest.fixture
async def docker_environment(tmp_path, request):
    config = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = docker_report(config)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    fixture = getattr(request, "param", "f01")
    source = _FIXTURES / fixture / "agent_visible"
    project = tmp_path / "项目 with spaces"
    shutil.copytree(source, project)
    root = tmp_path / "control"
    store = SQLiteStore(root / "state.sqlite3")
    session = Session(session_id=new_id("session"), project_id=content_hash(str(project)))
    store.create_session(session)
    run = Run(
        run_id=new_id("run"),
        session_id=session.session_id,
        task_text=f"Repair {fixture}",
        execution_mode="docker",
        model_config_hash=content_hash("scripted-docker-fixture-v1"),
        budget=Budget(),
    )
    store.create_run(run)
    store.append_message(Message(run_id=run.run_id, role="user", content=run.task_text))
    client = DockerCLI()
    runner = DockerRunner(config, report, run.run_id, client, LocalArtifacts(root, run.run_id))
    workspace = DockerWorkspace(runner, root, store)
    try:
        with run_lock(root / "locks", run.run_id):
            try:
                await workspace.prepare(project)
                yield {
                    "project": project,
                    "store": store,
                    "run": run,
                    "runner": runner,
                    "workspace": workspace,
                    "root": root,
                }
            finally:
                if workspace.ready:
                    await workspace.cleanup()
    finally:
        store.close()
