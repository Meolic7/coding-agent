"""Real ScriptedModel tool flow followed by independent grading; no live model request."""

import shutil

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_scripted_agent_candidate_is_graded_in_a_new_volume_without_changing_source(
    tmp_path, local10_fixtures
):
    root = local10_fixtures / "F01"
    fixture = load_fixture(root, "F01")
    config = Config.model_validate({"sandbox": {"image": fixture.manifest.image_ref}})
    report = docker_report(config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    project = tmp_path / "visible"
    shutil.copytree(root / "agent_visible", project)
    original = next(item for item in fixture.original.files if item.entry.path == "pagination.py")
    fixed = next(item for item in fixture.reference.files if item.entry.path == "pagination.py")
    script = ScriptDefinition(
        turns=[
            _tool(
                "edit_file",
                {
                    "path": "pagination.py",
                    "operation": "update",
                    "expected_hash": original.entry.content_hash,
                    "content": fixed.data.decode(),
                },
            ),
            [
                TextDelta(text="Scripted candidate ready; independent grading still required."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    )
    state = tmp_path / "control"
    store = SQLiteStore(state / "state.sqlite3")
    workspace = None
    try:
        application, source_run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            "Scripted plumbing acceptance only",
            lambda _: None,
            store,
            report,
        )
        summary = await application.execute(source_run.run_id)
        assert summary.run.status == RunStatus.COMPLETED
        candidate, source = load_agent_candidate(fixture, state, store, source_run.run_id)
        before = store.read_run(source_run.run_id), store.events(source_run.run_id)
        grade = await DockerGrader(state, config.sandbox, report, store).evaluate(
            fixture,
            candidate,
            "candidate",
            source=source,
        )
        assert grade.status == "PASSED" and grade.source.provider == "scripted"
        assert grade.run_id != source_run.run_id and grade.model_requests == 0
        assert summary.run.cleanup_status == "CLEANED"
        assert store.read_run(grade.run_id).cleanup_status == "CLEANED"
        assert (store.read_run(source_run.run_id), store.events(source_run.run_id)) == before
        assert (project / "pagination.py").read_bytes() == original.data
    finally:
        run_ids = [row[0] for row in store.db.execute("SELECT run_id FROM runs")]
        for run_id in run_ids:
            run = store.read_run(run_id)
            if run.status != RunStatus.COMPLETED:
                continue  # Retain uncertain execution evidence.
            if run.purpose == "agent" and workspace is not None:
                await workspace.cleanup()
            else:
                runner = DockerRunner(
                    config.sandbox, report, run_id, DockerCLI(), LocalArtifacts(state, run_id)
                )
                await DockerWorkspace(runner, state, store).cleanup()
        store.close()
