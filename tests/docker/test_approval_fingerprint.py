"""Real fingerprint protocol/volume acceptance; no model or target project code is executed."""

import os

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.contracts.types import Budget, RunStatus, content_hash
from coding_harness.core.application import Application
from coding_harness.runtime.docker_approvals import DockerApprovalBinder
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("empty", [True, False])
async def test_real_fingerprint_is_stable_and_keeps_imported_project_unchanged(tmp_path, empty):
    # Only an explicitly configured immutable image is selected; no implicit build or pull.
    config = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = docker_report(config)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    if report.workspace_fingerprint_version != "1":
        pytest.fail("WORKSPACE_FINGERPRINT_UNAVAILABLE", pytrace=False)
    project, control = tmp_path / "project", tmp_path / "control"
    project.mkdir()
    data = b"raise RuntimeError('fingerprint must never import project files')\n"
    if not empty:
        (project / "inert.py").write_bytes(data)
    store = SQLiteStore(control / "state.sqlite3")
    run = Application.initialize_run(
        store,
        "TRUSTED_FINGERPRINT_SMOKE_NOT_GRADED",
        Budget(),
        content_hash("no-model"),
        content_hash(str(project)),
        "docker",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    runner = DockerRunner(
        config, report, run.run_id, DockerCLI(), LocalArtifacts(control, run.run_id)
    )
    workspace = DockerWorkspace(runner, control, store)
    try:
        with run_lock(control / "locks", run.run_id):
            try:
                await workspace.prepare(project)
                binder = DockerApprovalBinder(workspace)
                action = normalize("run_command", {"argv": ["pytest", "-q"]})
                first = await binder.bind(run.run_id, "fingerprint-smoke", action)
                second = await binder.bind(run.run_id, "fingerprint-smoke", action)
                assert first == second
                assert (
                    (list(project.iterdir()) == [])
                    if empty
                    else (project / "inert.py").read_bytes() == data
                )
                assert store.model_requests(run.run_id) == [] and store.usages(run.run_id) == []
            finally:
                if workspace.ready:
                    await workspace.cleanup()
    finally:
        store.close()
