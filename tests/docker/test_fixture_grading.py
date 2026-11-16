"""Explicit local10 runtime validation. Missing constraints fail setup before any task runs."""

from pathlib import Path

import pytest

from coding_harness.config import SandboxConfig
from coding_harness.evaluation.catalog import inspect_suite, load_fixture
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.evaluation.validation import validate_fixture
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker
ROOT = Path(__file__).resolve().parents[2] / "evals/local10"


async def test_local10_original_reference_and_empty_in_fresh_grading_volumes(tmp_path):
    inspected = inspect_suite(ROOT)
    bundles = [load_fixture(ROOT / item.fixture_id, item.fixture_id) for item in inspected.fixtures]
    config = SandboxConfig(image=bundles[0].manifest.image_ref)
    report = docker_report(config)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    state = tmp_path / "grading-control"
    store = SQLiteStore(state / "state.sqlite3")
    try:
        grader = DockerGrader(state, config, report, store)
        results = [await validate_fixture(bundle, grader) for bundle in bundles]
        assert all(result.status == "VALIDATED" for result in results), results
        runs = [grade.run_id for validation in results for grade in validation.results]
        assert len(runs) == len(set(runs)) == 30
        assert all(
            grade.model_requests == 0 for validation in results for grade in validation.results
        )
    finally:
        # Explicit acceptance teardown only. Unknown/recovery resources are retained for inspection.
        run_ids = [row[0] for row in store.db.execute("SELECT run_id FROM runs")]
        for run_id in run_ids:
            if store.read_run(run_id).status.value == "COMPLETED":
                runner = DockerRunner(
                    config, report, run_id, DockerCLI(), LocalArtifacts(state, run_id)
                )
                workspace = DockerWorkspace(runner, state, store)
                await workspace.cleanup()
        store.close()
