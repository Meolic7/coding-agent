"""Synthetic validation evidence and CLI boundaries; no fixture code or Docker execution."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coding_harness import __version__
from coding_harness.cli.main import app
from coding_harness.contracts.evaluation import GradingResult
from coding_harness.contracts.evaluation import TestObservation as Observation
from coding_harness.contracts.types import RunCancellation, RunStatus, content_hash
from coding_harness.core.application import Application
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.validation import validate_fixture

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="Fixture adapter requires POSIX"),
]
ROOT = Path(__file__).resolve().parents[2] / "evals/local10"


class SyntheticBackend:
    created = []
    behavior = ""

    def __init__(self, state_dir, config, report, store, *, on_created=None, trial=None):
        assert trial is None, "Registered trials require the actual allocator, not this stub"
        self.store, self.on_created = store, on_created

    async def evaluate(self, bundle, candidate, case, *, source=None):
        metadata = bundle.manifest
        run = Application.initialize_run(
            self.store,
            "Synthetic validation evidence only",
            metadata.budget,
            content_hash("synthetic"),
            metadata.baseline_manifest_hash,
            "docker",
            purpose="grader",
        )
        self.created.append(run.run_id)
        if self.on_created:
            self.on_created(run.run_id)
        self.store.transition(run.run_id, RunStatus.RUNNING)
        if self.behavior == "interrupt":
            raise KeyboardInterrupt
        failed = case != "reference"
        if self.behavior == "candidate_pass" and case == "candidate":
            failed = False
        if self.behavior == f"{case}_unexpected":
            failed = not failed
        status = "FAILED_TESTS" if failed else "PASSED"
        error = None
        if self.behavior in {"infra", "unknown"}:
            status, error = (
                "INFRA_ERROR",
                (
                    "GRADING_EXECUTION_UNCERTAIN"
                    if self.behavior == "unknown"
                    else "GRADING_REPORT_MISSING"
                ),
            )
        if self.behavior == "cancel":
            status, error = "CANCELLED", "CANCEL_REQUESTED"
        tests = [
            Observation(node_id=node_id, outcome="FAILED" if failed else "PASSED")
            for node_id in metadata.fail_to_pass
        ] + [Observation(node_id=node_id, outcome="PASSED") for node_id in metadata.pass_to_pass]
        if self.behavior == "reference_false_pass" and case == "reference":
            tests = [test.model_copy(update={"outcome": "FAILED"}) for test in tests]
        result = GradingResult(
            run_id=run.run_id,
            fixture_id=metadata.fixture_id,
            fixture_version=metadata.version,
            case=case,
            status=status,
            image_id=metadata.image_ref,
            sandbox_config_hash=content_hash("synthetic"),
            effective_timeout_seconds=30,
            manifest_hash=content_hash(metadata.model_dump_json()),
            final_manifest_hash=candidate.review.final_manifest_hash,
            exit_code=1 if failed else 0,
            tests=tests,
            error_code=error,
            preparation_seconds=0.0,
            execution_seconds=0.0,
            total_seconds=0.0,
            package_version=__version__,
            source=source,
        )
        if self.behavior == "cancel":
            self.store.request_cancel(run.run_id)
            self.store.record_cancel(
                RunCancellation(
                    run_id=run.run_id,
                    stopped=True,
                    cleanup_status="NOT_REQUIRED",
                )
            )
        else:
            self.store.transition(
                run.run_id,
                RunStatus.RECOVERY_REQUIRED if self.behavior == "unknown" else RunStatus.COMPLETED,
                final_output=result.model_dump_json(),
            )
        return result


@pytest.fixture(autouse=True)
def reset_backend(monkeypatch):
    monkeypatch.setattr(SyntheticBackend, "created", [])
    monkeypatch.setattr(SyntheticBackend, "behavior", "")


@pytest.mark.parametrize(
    "behavior,expected",
    [
        ("", "VALIDATED"),
        ("original_unexpected", "INVALID"),
        ("reference_unexpected", "INVALID"),
        ("empty_unexpected", "INVALID"),
        ("reference_false_pass", "INVALID"),
        ("infra", "INFRA_ERROR"),
        ("cancel", "CANCELLED"),
    ],
)
async def test_original_reference_and_empty_require_separate_consistent_evidence(
    store,
    behavior,
    expected,
):
    fixture = load_fixture(ROOT / "F01", "F01")
    SyntheticBackend.behavior = behavior
    result = await validate_fixture(fixture, SyntheticBackend(None, None, None, store))
    assert result.status == expected
    if expected in {"INFRA_ERROR", "CANCELLED"}:
        assert result.not_run_cases == ["reference", "empty"]
        assert len(result.results) == 1
    else:
        assert [row.case for row in result.results] == ["original", "reference", "empty"]
        assert len({row.run_id for row in result.results}) == 3
    assert all(row.model_requests == 0 for row in result.results)


def ready(monkeypatch):
    from test_docker_runner import report

    def doctor(config):
        return {
            "docker": report()
            .model_copy(
                update={
                    "image_reference": config.image,
                    "image_id": config.image,
                }
            )
            .model_dump(mode="json")
        }

    monkeypatch.setattr("coding_harness.cli.main.doctor", doctor)
    monkeypatch.setattr("coding_harness.cli.main.DockerGrader", SyntheticBackend)


@pytest.mark.parametrize(
    "behavior,exit_code,status,jobs",
    [
        ("", 0, "VALIDATED", 30),
        ("reference_unexpected", 7, "VALIDATION_FAILED", 30),
        ("infra", 7, "INCOMPLETE", 1),
        ("unknown", 6, "INCOMPLETE", 1),
        ("cancel", 130, "CANCELLED", 1),
    ],
)
def test_cli_reports_all_planned_jobs_and_stops_on_infrastructure_or_cancel(
    tmp_path,
    monkeypatch,
    behavior,
    exit_code,
    status,
    jobs,
):
    ready(monkeypatch)
    SyntheticBackend.behavior = behavior
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "eval",
            "validate-fixtures",
            "--fixtures",
            str(ROOT),
            "--suite",
            "local10",
            "--json",
        ],
    )
    assert result.exit_code == exit_code, result.output
    report = json.loads(result.stdout)
    assert report["status"] == status and report["planned_grading_jobs"] == 30
    assert report["graded_jobs"] == jobs
    assert len(SyntheticBackend.created) == jobs
    assert report["model_requests"] == 0
    if jobs == 1:
        assert report["not_run_fixtures"] == [f"F{number:02d}" for number in range(2, 11)]


def test_preflight_blocks_before_state_or_grading_backend_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda _: {
            "docker": {"status": "BLOCKED_ENVIRONMENT", "blockers": ["MEMORY_LIMIT_UNAVAILABLE"]}
        },
    )
    state = tmp_path / "state"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "eval",
            "validate-fixtures",
            "--fixtures",
            str(ROOT),
            "--json",
        ],
    )
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout)["graded_jobs"] == 0
    assert not state.exists() and not SyntheticBackend.created


def test_interrupted_grader_reports_known_run_without_confirming_cancellation(
    tmp_path, monkeypatch
):
    ready(monkeypatch)
    SyntheticBackend.behavior = "interrupt"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "eval",
            "validate-fixtures",
            "--fixtures",
            str(ROOT),
            "--json",
        ],
    )
    assert result.exit_code == 6, result.output
    report = json.loads(result.stdout)
    assert report["status"] == "CONTROLLER_INTERRUPTED"
    assert report["run_id"] == SyntheticBackend.created[0]
    assert report["cancellation_confirmed"] is False
