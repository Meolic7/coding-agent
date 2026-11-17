"""Candidate source is synthetic and the scoring backend is injected; no task code executes."""

import json
import os

import pytest
from test_candidate_source import ROOT, synthetic_source
from test_fixture_validation import SyntheticBackend, ready
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.types import RunStatus
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="Candidate adapter needs POSIX"),
]


def arguments(state, source_run_id):
    return [
        "--state-dir",
        str(state),
        "eval",
        "grade-candidate",
        source_run_id,
        "--fixtures",
        str(ROOT),
        "--fixture",
        "F01",
        "--json",
    ]


@pytest.mark.parametrize(
    "behavior,code,status",
    [
        ("candidate_pass", 0, "PASSED"),
        ("", 7, "FAILED_TESTS"),
    ],
)
def test_cli_grades_frozen_source_in_separate_run_and_preserves_source_usage(
    tmp_path,
    monkeypatch,
    behavior,
    code,
    status,
):
    state, store, source_run, _, _ = synthetic_source(tmp_path)
    before = store.read_run(source_run.run_id), store.events(source_run.run_id)
    store.close()
    ready(monkeypatch)
    monkeypatch.setattr(SyntheticBackend, "created", [])
    monkeypatch.setattr(SyntheticBackend, "behavior", behavior)
    result = CliRunner().invoke(app, arguments(state, source_run.run_id))
    assert result.exit_code == code, result.output
    report = json.loads(result.stdout)
    grade = report["grading"]
    assert grade["status"] == status and grade["run_id"] != source_run.run_id
    assert grade["source"]["run_id"] == source_run.run_id
    assert grade["source"]["run_status"] == "COMPLETED"
    assert report["source_usage"][0]["cost"] is None
    assert report["source_model_turns"] == 1 and report["grading_model_requests"] == 0
    reopened = SQLiteStore(state / "state.sqlite3")
    try:
        assert (reopened.read_run(source_run.run_id), reopened.events(source_run.run_id)) == before
        assert reopened.read_run(grade["run_id"]).purpose == "grader"
    finally:
        reopened.close()


def test_valid_source_still_requires_strict_preflight_before_creating_a_grading_run(
    tmp_path,
    monkeypatch,
):
    state, store, source_run, _, _ = synthetic_source(tmp_path)
    store.close()
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda _: {
            "docker": {"status": "BLOCKED_ENVIRONMENT", "blockers": ["PIDS_LIMIT_UNAVAILABLE"]}
        },
    )
    result = CliRunner().invoke(app, arguments(state, source_run.run_id))
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout)["graded_jobs"] == 0
    reopened = SQLiteStore(state / "state.sqlite3")
    try:
        assert reopened.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    finally:
        reopened.close()


def test_tampered_or_unknown_source_is_rejected_before_docker_probe(tmp_path, monkeypatch):
    state, store, source_run, _, root = synthetic_source(tmp_path)
    store.close()
    candidate = root / "changes/changes.json"
    raw = json.loads(candidate.read_text())
    raw["changes"] = []
    raw["changeset_hash"] = manifest_hash([])
    candidate.write_text(json.dumps(raw))

    def forbidden(*args):
        raise AssertionError("Invalid source must be rejected before Docker")

    monkeypatch.setattr("coding_harness.cli.main.doctor", forbidden)
    result = CliRunner().invoke(app, arguments(state, source_run.run_id))
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error_code"] == "SOURCE_AUDIT_MISMATCH"


def test_source_in_recovery_cannot_be_scored_or_replayed(tmp_path, monkeypatch):
    state, store, source_run, _, _ = synthetic_source(tmp_path, status=RunStatus.RECOVERY_REQUIRED)
    store.close()
    ready(monkeypatch)
    result = CliRunner().invoke(app, arguments(state, source_run.run_id))
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["error_code"] == "SOURCE_RUN_NOT_GRADABLE"
