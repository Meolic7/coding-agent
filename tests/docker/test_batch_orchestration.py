"""Real scripted batch and independent grading acceptance; no model service is called."""

import asyncio
import os
from pathlib import Path

import pytest

from coding_harness.bootstrap import _tool
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.reporting import EvaluationPlan, TrialSlot
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.evaluation.batch import (
    ScriptedBatch,
    ScriptedBatchRunner,
    ScriptedTrialInput,
    prepare_batch,
)
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.registry import prepare_registration
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import TrialRegistry

pytestmark = pytest.mark.docker
FIXTURES = Path(__file__).resolve().parents[2] / "evals/local10"


async def test_real_scripted_batch_keeps_independent_failed_tests_in_its_denominator(tmp_path):
    config = Config(sandbox=SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE")))
    fixtures = FIXTURES
    bundle = await asyncio.to_thread(load_fixture, fixtures / "F01", "F01")
    report = await asyncio.to_thread(docker_report, config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    grader_report = await asyncio.to_thread(
        docker_report, config.sandbox.model_copy(update={"image": bundle.manifest.image_ref})
    )
    if grader_report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail(
            "BLOCKED_GRADER_ENVIRONMENT: " + ", ".join(grader_report.blockers), pytrace=False
        )
    task = "SCRIPTED_BATCH_READ_ONLY_NOT_MODEL_PERFORMANCE"
    script = ScriptDefinition(
        turns=[
            _tool("read_file", {"path": "pagination.py"}),
            [
                TextDelta(text="Read only; no fix was attempted."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    )
    plan = EvaluationPlan(
        plan_id="real-scripted-batch",
        declared_harness_commit="0" * 40,
        declared_prompt_hash=content_hash("external-not-attested"),
        declared_parameter_hash=content_hash("external-not-attested"),
        trials=[
            TrialSlot(
                trial_id=f"read-{i}",
                fixture_id="F01",
                fixture_version=bundle.manifest.version,
                fixture_manifest_hash=content_hash(bundle.manifest.model_dump_json()),
                repetition=i,
                expected_config_revision=config.revision,
                expected_model_config_hash=content_hash(
                    f"scripted:{script.digest}:{config.revision}"
                ),
                expected_budget_hash=content_hash(config.run.model_dump_json()),
                expected_task_hash=content_hash(task),
                expected_policy_revision=config.policy_revision,
                expected_agent_image_id=report.image_id,
            )
            for i in range(1, 3)
        ],
    )
    state = tmp_path / "control"
    store = SQLiteStore(state / "state.sqlite3")
    registry = TrialRegistry(store)
    registry.register(prepare_registration(plan, fixtures))
    definition = ScriptedBatch(
        plan_id=plan.plan_id,
        registered_plan_hash=content_hash(plan.model_dump_json()),
        inputs=[
            ScriptedTrialInput(trial_id=t.trial_id, task=task, config=config, script=script)
            for t in plan.trials
        ],
    )
    runner = ScriptedBatchRunner(prepare_batch(definition, fixtures, state))
    try:
        result = await runner.run()
        assert result.status == "FINISHED" and result.live_model_requests == 0
        assert result.report.summary.planned == 2 and result.report.summary.passed == 0
        assert result.report.summary.outcomes == {"FAILED_TESTS": 2}
        bindings = registry.bindings(plan.plan_id)
        assert len({b.session_id for b in bindings}) == 4
        assert all(store.model_requests(b.run_id) == [] for b in bindings)
    finally:
        try:
            for run_id in runner.agent_ids:
                workspace = DockerWorkspace(
                    DockerRunner(
                        config.sandbox, report, run_id, DockerCLI(), LocalArtifacts(state, run_id)
                    ),
                    state,
                    store,
                )
                await workspace.cleanup()
        finally:
            store.close()
