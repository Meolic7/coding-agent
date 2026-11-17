"""All runs, grades and prices here are synthetic; no target code or model is executed."""

import io
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.evaluation import GradingResult
from coding_harness.contracts.evaluation import TestObservation as Observation
from coding_harness.contracts.reporting import EvaluationPlan, TrialSlot
from coding_harness.contracts.types import (
    Budget,
    ErrorInfo,
    Message,
    ModelBudgetProfile,
    ModelPrice,
    ModelReservation,
    RunStatus,
    Usage,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.evaluation.candidates import CandidateRejected, write_candidate_archive
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.reporting import load_plan, summarize_plan
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.runtime.workspaces import create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX secure reads required"),
]
FIXTURES = Path(__file__).resolve().parents[2] / "evals/local10"
runner = CliRunner()


def profile():
    return ModelBudgetProfile(
        model="synthetic-model",
        endpoint_hash=content_hash("fixture.invalid"),
        configuration_hash=content_hash("config"),
        context_window_tokens=128,
        max_output_tokens=8,
        output_token_field="max_tokens",
        price=ModelPrice(
            model="synthetic-model",
            input_per_million="2",
            output_per_million="4",
            cached_input_per_million="1",
            source="synthetic-not-a-commercial-price",
            valid_from="2020-01-01",
            valid_until="2099-12-31",
        ),
    )


def recorded(
    tmp_path,
    *,
    status=RunStatus.COMPLETED,
    grade_status="PASSED",
    live_ledger=False,
    unsettled=False,
    record_usage=True,
    error=None,
    state_override=None,
):
    bundle = load_fixture(FIXTURES / "F01", "F01")
    project, state = tmp_path / "project", state_override or tmp_path / "state"
    shutil.copytree(FIXTURES / "F01/agent_visible", project)
    store = SQLiteStore(state / "state.sqlite3")
    model_profile = profile()
    run = Application.initialize_run(
        store,
        "SYNTHETIC trial only",
        Budget(max_total_tokens=10000),
        model_profile.identity_hash if live_ledger else content_hash("model"),
        content_hash(str(project)),
        "docker",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    store.event(
        run.run_id,
        "model.configured",
        {
            "provider": "openai_compatible" if live_ledger else "scripted",
            "profile_hash": run.model_config_hash,
        },
    )
    root = state / "runs" / run.run_id
    store.event(run.run_id, "workspace.prepare_intent", {})
    snapshot = create_snapshot(project, root / "snapshot")
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": bundle.manifest.image_ref,
        },
    )
    turn = new_id("turn")
    reservation = (
        ModelReservation(profile=model_profile, prompt_hash=content_hash("body"))
        if live_ledger
        else None
    )
    store.start_model(run.run_id, turn, reservation)
    if record_usage:
        usage = Usage(input_tokens=10, output_tokens=2, cached_input_tokens=3, source="provider")
        if unsettled:
            store.record_model_failure(run.run_id, turn, "SYNTHETIC_FAILURE", usage)
        else:
            store.record_turn(
                Message(
                    run_id=run.run_id,
                    role="assistant",
                    model_turn_id=turn,
                    content="SYNTHETIC claimed completion",
                ),
                usage,
            )
    archive = io.BytesIO()
    write_candidate_archive(bundle.reference, archive)
    archive.seek(0)
    changes = export_archive(archive, root / "snapshot", root / "changes")
    store.event(
        run.run_id,
        "workspace.exported",
        {"complete": changes.complete, "changeset_hash": changes.changeset_hash},
    )
    store.transition(run.run_id, status, error=error)
    slot = TrialSlot(
        trial_id="F01-1",
        fixture_id="F01",
        fixture_version=bundle.manifest.version,
        fixture_manifest_hash=content_hash(bundle.manifest.model_dump_json()),
        repetition=1,
        expected_model_config_hash=run.model_config_hash,
        expected_budget_hash=content_hash(run.budget.model_dump_json()),
        expected_task_hash=content_hash(run.task_text),
        expected_policy_revision=run.policy_revision,
        expected_agent_image_id=bundle.manifest.image_ref,
        agent_run_id=run.run_id,
    )
    if grade_status is not None:
        candidate, source = load_agent_candidate(bundle, state, store, run.run_id)
        grading = Application.initialize_run(
            store,
            "SYNTHETIC independent grading",
            Budget(),
            content_hash("no-model"),
            content_hash("independent-project"),
            "docker",
            purpose="grader",
        )
        store.transition(grading.run_id, RunStatus.RUNNING)
        tests = [
            Observation(
                node_id=node,
                outcome="FAILED" if grade_status == "FAILED_TESTS" and index == 0 else "PASSED",
            )
            for index, node in enumerate(
                bundle.manifest.fail_to_pass + bundle.manifest.pass_to_pass
            )
        ]
        grade = GradingResult(
            run_id=grading.run_id,
            fixture_id="F01",
            fixture_version=slot.fixture_version,
            case="candidate",
            status=grade_status,
            image_id=bundle.manifest.image_ref,
            sandbox_config_hash=content_hash("sandbox"),
            effective_timeout_seconds=30,
            manifest_hash=slot.fixture_manifest_hash,
            final_manifest_hash=candidate.review.final_manifest_hash,
            exit_code=0 if grade_status == "PASSED" else 1,
            tests=tests,
            preparation_seconds=0.1,
            execution_seconds=0.2,
            total_seconds=0.4,
            package_version="0.1.0a0",
            source=source,
        )
        store.transition(grading.run_id, RunStatus.COMPLETED, final_output=grade.model_dump_json())
        slot = slot.model_copy(update={"grading_run_id": grading.run_id})
    return store, state, slot


def plan(*slots):
    return EvaluationPlan(
        plan_id="synthetic-development",
        declared_harness_commit="a" * 40,
        declared_prompt_hash=content_hash("template"),
        declared_parameter_hash=content_hash("params"),
        trials=list(slots),
    )


def test_all_declared_attempts_stay_in_denominator_and_reads_do_not_modify_state(tmp_path):
    store, state, slot = recorded(tmp_path, live_ledger=True)
    second = slot.model_copy(
        update={"trial_id": "F01-2", "repetition": 2, "agent_run_id": None, "grading_run_id": None}
    )
    missing = slot.model_copy(
        update={
            "trial_id": "F01-3",
            "repetition": 3,
            "agent_run_id": new_id("run"),
            "grading_run_id": None,
        }
    )
    try:
        before = store.db.iterdump()
        before = "\n".join(before)
        report = summarize_plan(plan(slot, second, missing), FIXTURES, state)
        assert report.summary.planned == 3 and report.summary.passed == 1
        assert report.summary.end_to_end_success_rate == 1 / 3
        assert report.summary.outcomes == {"PASSED": 1, "NOT_RUN": 1, "EVIDENCE_ERROR": 1}
        assert report.by_task[f"F01@{slot.fixture_version}:baseline"].planned == 3
        assert report.by_provider["openai_compatible"].passed == 1
        assert (
            report.usage.input_tokens.reported_sum == 10 and report.usage.input_tokens.total is None
        )
        assert report.usage.output_tokens.reported_sum == 2
        assert (
            report.usage.cached_input_tokens.reported_sum == 3
        )  # Subset, never added to input twice.
        assert report.usage.known_cost_usd_subtotal == "0.000025"
        assert report.usage.cost_usd_total is None and report.usage.unavailable_trials == 2
        assert report.plan_provenance == "EXTERNAL_DECLARATION_NOT_ATTESTED"
        assert report.model_requests_in_report == 0
        assert "\n".join(store.db.iterdump()) == before
    finally:
        store.close()


@pytest.mark.parametrize(
    "grade,outcome",
    [
        ("PASSED", "PASSED"),
        ("FAILED_TESTS", "FAILED_TESTS"),
        ("INFRA_ERROR", "INFRA_ERROR"),
        ("TIMEOUT", "TIMEOUT"),
        ("INVALID_CHANGESET", "INVALID_CHANGESET"),
    ],
)
def test_grade_controls_outcome_and_retains_complete_source_usage(tmp_path, grade, outcome):
    store, state, slot = recorded(tmp_path, grade_status=grade, live_ledger=True)
    try:
        report = summarize_plan(plan(slot), FIXTURES, state)
        trial = report.trials[0]
        assert trial.outcome == outcome
        assert trial.agent_status == RunStatus.COMPLETED
        assert trial.model == "synthetic-model" and trial.request_prompt_hashes == [
            content_hash("body")
        ]
        assert report.usage.cost_usd_total == "0.000025"
        assert report.usage.input_tokens.total == 10
        assert trial.grading_total_seconds == 0.4
        assert trial.agent_preparation_seconds_estimated is not None
        assert report.summary.completed_agent_failed_tests == int(
            grade in {"FAILED_TESTS", "INVALID_CHANGESET"}
        )
    finally:
        store.close()


@pytest.mark.parametrize(
    "status,error,outcome",
    [
        (
            RunStatus.FAILED,
            ErrorInfo(code="MODEL_FAILURE", message="synthetic", layer="model"),
            "MODEL_ERROR",
        ),
        (
            RunStatus.FAILED,
            ErrorInfo(code="STREAM_PROTOCOL", message="synthetic", layer="protocol"),
            "MODEL_ERROR",
        ),
        (
            RunStatus.FAILED,
            ErrorInfo(code="MODEL_REQUEST_TIMEOUT", message="synthetic", layer="model"),
            "TIMEOUT",
        ),
        (RunStatus.BUDGET_EXCEEDED, None, "BUDGET_EXCEEDED"),
        (RunStatus.RECOVERY_REQUIRED, None, "INCOMPLETE"),
        (RunStatus.COMPLETED, None, "NOT_GRADED"),
    ],
)
def test_ungraded_failures_keep_expenses_and_distinct_stop_categories(
    tmp_path, status, error, outcome
):
    store, state, slot = recorded(tmp_path, grade_status=None, status=status, error=error)
    try:
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.trials[0].outcome == outcome
        assert report.usage.model_turns == 1 and report.usage.reported_request_count == 1
        assert report.usage.input_tokens.total == 10 and report.usage.cost_usd_total is None
        assert report.usage.unknown_cost_records == 1
    finally:
        store.close()


@pytest.mark.parametrize("unsettled,record_usage", [(True, True), (False, False)])
def test_unknown_or_unsettled_accounting_never_becomes_a_complete_bill(
    tmp_path, unsettled, record_usage
):
    store, state, slot = recorded(
        tmp_path, live_ledger=True, unsettled=unsettled, record_usage=record_usage
    )
    try:
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.usage.unsettled_model_requests == 1
        assert report.usage.cost_usd_total is None
        if record_usage:
            assert report.usage.known_cost_usd_subtotal == "0.000025"
        else:
            assert report.usage.input_tokens.total is None
            assert report.usage.unreported_model_turns == 1
    finally:
        store.close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("expected_model_config_hash", "0" * 64),
        ("expected_budget_hash", "0" * 64),
        ("expected_task_hash", "0" * 64),
        ("expected_policy_revision", "wrong"),
        ("expected_agent_image_id", "sha256:" + "0" * 64),
    ],
)
def test_plan_bindings_cannot_substitute_a_different_experiment(tmp_path, field, value):
    store, state, slot = recorded(tmp_path)
    try:
        report = summarize_plan(plan(slot.model_copy(update={field: value})), FIXTURES, state)
        assert report.summary.passed == 0 and report.trials[0].outcome == "EVIDENCE_ERROR"
        assert report.usage.model_turns == 1  # Failed matching does not erase actual usage.
    finally:
        store.close()


@pytest.mark.parametrize(
    "tamper",
    [
        "wrong_source",
        "missing_tests",
        "wrong_exit",
        "uncommitted",
        "cancelled",
        "model_started",
        "shared_session",
    ],
)
def test_forged_or_unconfirmed_grading_does_not_count_as_pass(tmp_path, tamper):
    store, state, slot = recorded(tmp_path)
    try:
        grading = store.read_run(slot.grading_run_id)
        raw = grading.model_dump(mode="json")
        grade = json.loads(raw["final_output"])
        if tamper == "wrong_source":
            grade["source"]["task_hash"] = "0" * 64
        elif tamper == "missing_tests":
            grade["tests"] = []
        elif tamper == "wrong_exit":
            grade["exit_code"] = 1
        elif tamper == "uncommitted":
            raw["status"] = "RECOVERY_REQUIRED"
        elif tamper == "model_started":
            store.event(grading.run_id, "model.started", {"model_turn_id": "synthetic-unsettled"})
        elif tamper == "shared_session":
            raw["session_id"] = store.read_run(slot.agent_run_id).session_id
        else:
            raw["status"] = "CANCELLED"
        raw["final_output"] = json.dumps(grade)
        store.db.execute("UPDATE runs SET data=? WHERE run_id=?", (json.dumps(raw), grading.run_id))
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.summary.passed == 0
        assert report.trials[0].outcome == (
            "INCOMPLETE"
            if tamper == "uncommitted"
            else "CANCELLED"
            if tamper == "cancelled"
            else "EVIDENCE_ERROR"
        )
    finally:
        store.close()


def test_duplicate_ids_repetitions_and_run_bindings_cannot_inflate_attempts(tmp_path):
    store, _, slot = recorded(tmp_path)
    try:
        with pytest.raises(ValidationError):
            plan(slot, slot)
        with pytest.raises(ValidationError):
            plan(slot, slot.model_copy(update={"trial_id": "new", "repetition": 2}))
        with pytest.raises(ValidationError):
            plan(slot.model_copy(update={"agent_run_id": None}))
    finally:
        store.close()


def test_cli_report_is_read_only_and_needs_neither_daemon_nor_model(tmp_path, monkeypatch):
    store, state, slot = recorded(tmp_path)
    directory = tmp_path / "plan"
    directory.mkdir()
    (directory / "plan.json").write_text(plan(slot).model_dump_json())

    def forbidden(*args, **kwargs):
        raise AssertionError("report must not inspect Docker or resolve model credentials")

    monkeypatch.setattr("coding_harness.cli.main.doctor", forbidden)
    monkeypatch.setattr("coding_harness.cli.main.prepare_live_model", forbidden)
    try:
        result = runner.invoke(
            app,
            [
                "--state-dir",
                str(state),
                "eval",
                "report",
                "--plan-dir",
                str(directory),
                "--fixtures",
                str(FIXTURES),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["summary"]["passed"] == 1
        readonly = SQLiteStore.read_only(state / "state.sqlite3")
        try:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                readonly.db.execute("DELETE FROM events")
        finally:
            readonly.close()
    finally:
        store.close()


def test_missing_state_and_invalid_plan_inputs_do_not_create_control_state(tmp_path):
    store, _, slot = recorded(tmp_path)
    store.close()
    unbound = slot.model_copy(update={"agent_run_id": None, "grading_run_id": None})
    directory = tmp_path / "plan"
    directory.mkdir()
    path = directory / "plan.json"
    path.write_text(plan(unbound).model_dump_json())
    state = tmp_path / "new-state"
    report = summarize_plan(load_plan(directory), FIXTURES, state)
    assert report.summary.outcomes == {"NOT_RUN": 1}
    assert not state.exists()
    path.write_text('{"plan_id":"one","plan_id":"two"}')
    with pytest.raises(CandidateRejected, match="EVALUATION_PLAN_INVALID"):
        load_plan(directory)


def test_failed_trials_contribute_exact_cost_and_cached_input_is_not_double_counted(tmp_path):
    first, state, slot = recorded(tmp_path / "first", live_ledger=True)
    second, _, slot2 = recorded(
        tmp_path / "second", live_ledger=True, grade_status="FAILED_TESTS", state_override=state
    )
    try:
        slot2 = slot2.model_copy(update={"trial_id": "F01-2", "repetition": 2})
        report = summarize_plan(plan(slot, slot2), FIXTURES, state)
        assert report.summary.planned == 2 and report.summary.passed == 1
        assert report.usage.cost_usd_total == "0.00005"
        assert report.usage.input_tokens.total == 20
        assert report.usage.output_tokens.total == 4
        assert report.usage.cached_input_tokens.total == 6
        assert report.usage.reported_request_count == report.usage.model_requests_started == 2
    finally:
        first.close()
        second.close()


def test_preparation_failure_is_a_failure_without_requiring_a_prepared_workspace(tmp_path):
    store, state, slot = recorded(tmp_path)
    try:
        original = store.read_run(slot.agent_run_id)
        failed = Application.initialize_run(
            store,
            original.task_text,
            original.budget,
            original.model_config_hash,
            content_hash("project"),
            "docker",
        )
        store.transition(failed.run_id, RunStatus.RUNNING)
        store.transition(
            failed.run_id,
            RunStatus.FAILED,
            error=ErrorInfo(
                code="WORKSPACE_PREPARE_FAILURE", message="synthetic", layer="environment"
            ),
        )
        slot = slot.model_copy(update={"agent_run_id": failed.run_id, "grading_run_id": None})
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.trials[0].outcome == "INFRA_ERROR"
        assert report.usage.model_requests_started == 0
        assert report.usage.cost_usd_total == "0"
    finally:
        store.close()


def test_read_only_report_does_not_migrate_version_three_state(tmp_path):
    store, state, slot = recorded(tmp_path)
    store.db.execute("DROP TABLE memories")
    store.db.execute("DELETE FROM schema_migrations WHERE version>=4")
    store.close()
    report = summarize_plan(plan(slot), FIXTURES, state)
    assert report.summary.passed == 1
    with sqlite3.connect(state / "state.sqlite3") as db:
        assert db.execute("SELECT version FROM schema_migrations").fetchall() == [(1,), (2,), (3,)]
        assert db.execute("SELECT name FROM sqlite_master WHERE name='memories'").fetchall() == []


def test_fixture_version_and_hash_are_pinned_before_report_state_reads(tmp_path):
    store, state, slot = recorded(tmp_path)
    try:
        with pytest.raises(CandidateRejected, match="EVALUATION_PLAN_FIXTURE_MISMATCH"):
            summarize_plan(
                plan(slot.model_copy(update={"fixture_manifest_hash": "0" * 64})), FIXTURES, state
            )
    finally:
        store.close()


@pytest.mark.parametrize("missing", ["cost_source", "price_revision", "cost_usd"])
def test_legacy_or_unattributed_prices_are_not_invented_from_other_ledger_data(tmp_path, missing):
    store, state, slot = recorded(tmp_path, live_ledger=True)
    try:
        row = store.db.execute(
            "SELECT ordinal, data FROM usages WHERE run_id=?", (slot.agent_run_id,)
        ).fetchone()
        usage = json.loads(row[1])
        usage[missing] = "unknown" if missing == "cost_source" else None
        store.db.execute("UPDATE usages SET data=? WHERE ordinal=?", (json.dumps(usage), row[0]))
        report = summarize_plan(plan(slot), FIXTURES, state)
        assert report.usage.known_cost_usd_subtotal == "0"
        assert report.usage.cost_usd_total is None
        assert report.usage.unknown_cost_records == 1
    finally:
        store.close()
