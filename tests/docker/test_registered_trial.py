"""Real preregistered CLI repetitions; scripted reads only, no target code or model service."""

import asyncio
import json
import os

import pytest
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.reporting import EvaluationPlan, TrialSlot
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import TrialRegistry

pytestmark = pytest.mark.docker


def test_real_registered_repetitions_have_fresh_sessions_and_keep_all_slots(
    tmp_path, local10_fixtures
):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = docker_report(sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    config = Config(sandbox=sandbox)
    fixtures = local10_fixtures
    bundle = load_fixture(fixtures / "F01", "F01")
    task = "REGISTERED_READ_ONLY_SMOKE_NOT_GRADED"
    script = ScriptDefinition(
        turns=[
            _tool("read_file", {"path": "pagination.py"}),
            [
                TextDelta(text="Scripted read only; not graded."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    )
    plan = EvaluationPlan(
        plan_id="real-registration-smoke",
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
            for i in range(1, 4)
        ],
    )
    control, plan_dir = tmp_path / "control", tmp_path / "plan"
    plan_dir.mkdir()
    (plan_dir / "plan.json").write_text(plan.model_dump_json())
    script_file, config_file = tmp_path / "script.json", tmp_path / "config.toml"
    script_file.write_text(script.model_dump_json())
    config_file.write_text(f'[sandbox]\nimage = "{sandbox.image}"\n')
    prefix = ["--state-dir", str(control)]
    registered = CliRunner().invoke(
        app,
        [
            *prefix,
            "eval",
            "register",
            "--plan-dir",
            str(plan_dir),
            "--fixtures",
            str(fixtures),
            "--json",
        ],
    )
    assert registered.exit_code == 0, registered.output
    store = SQLiteStore(control / "state.sqlite3")
    created = []
    try:
        for i in range(1, 3):
            result = CliRunner().invoke(
                app,
                [
                    *prefix,
                    "--config",
                    str(config_file),
                    "run",
                    "--project",
                    str(fixtures / "F01/agent_visible"),
                    "--task",
                    task,
                    "--script",
                    str(script_file),
                    "--registered-plan",
                    plan.plan_id,
                    "--trial-id",
                    f"read-{i}",
                    "--json",
                ],
            )
            data = json.loads(result.stdout)
            if isinstance(data.get("run"), dict):
                created.append(data["run"]["run_id"])
            assert result.exit_code == 0, result.output
        bindings = TrialRegistry(store).bindings(plan.plan_id)
        assert len({b.session_id for b in bindings}) == len({b.run_id for b in bindings}) == 2
        for binding in bindings:
            assert store.model_requests(binding.run_id) == []
            usage = store.usages(binding.run_id)
            assert len(usage) == store.read_run(binding.run_id).model_turns > 0
            assert all(item.source == "unknown" and item.cost is None for item in usage)
        result = CliRunner().invoke(
            app,
            [
                *prefix,
                "eval",
                "report",
                "--registered-plan",
                plan.plan_id,
                "--fixtures",
                str(fixtures),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["summary"]["planned"] == 3 and data["summary"]["passed"] == 0
        assert data["summary"]["outcomes"] == {"NOT_GRADED": 2, "NOT_RUN": 1}
    finally:
        try:
            for run_id in created:
                workspace = DockerWorkspace(
                    DockerRunner(
                        sandbox, report, run_id, DockerCLI(), LocalArtifacts(control, run_id)
                    ),
                    control,
                    store,
                )
                asyncio.run(workspace.cleanup())
        finally:
            store.close()
