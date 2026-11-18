import json
import sqlite3

import pytest
from filelock import Timeout
from typer.testing import CliRunner

from coding_harness.bootstrap import demo_turns
from coding_harness.cli.main import app as cli
from coding_harness.cli.main import safe_text
from coding_harness.contracts.types import RunStatus
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
cli_runner = CliRunner()


def test_cli_json_demo_status_trace_are_persistent_and_parseable(tmp_path):
    prefix = ["--state-dir", str(tmp_path / "控制 状态")]
    result = cli_runner.invoke(cli, [*prefix, "demo", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert result.stderr == ""
    run_id = data["run"]["run_id"]
    status = cli_runner.invoke(cli, [*prefix, "status", run_id, "--json"])
    assert json.loads(status.stdout)["run"]["execution_mode"] == "simulated"
    trace = cli_runner.invoke(cli, [*prefix, "trace", run_id, "--format", "jsonl"])
    events = [json.loads(line) for line in trace.stdout.splitlines()]
    assert events[0]["kind"] == "run.created" and events[-1]["kind"] == "run.completed"


@pytest.mark.parametrize(
    "scenario,exit_code,status",
    [
        ("denied", 0, "COMPLETED"),
        ("budget", 5, "BUDGET_EXCEEDED"),
        ("model-error", 7, "FAILED"),
        ("stream-interrupted", 7, "FAILED"),
    ],
)
def test_cli_failure_exit_codes_are_not_silent_success(tmp_path, scenario, exit_code, status):
    result = cli_runner.invoke(
        cli, ["--state-dir", str(tmp_path), "demo", "--scenario", scenario, "--json"]
    )
    assert result.exit_code == exit_code, result.output
    assert json.loads(result.stdout)["run"]["status"] == status


def test_real_run_does_not_use_demo_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor", lambda _: {"docker": {"status": "blocked"}}
    )
    project = tmp_path / "项目"
    project.mkdir()
    canary = project / "canary.txt"
    canary.write_bytes(b"untouched\r\n")
    state = tmp_path / "state"
    result = cli_runner.invoke(
        cli,
        ["--state-dir", str(state), "run", "--project", str(project), "--task", "fix", "--json"],
    )
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout)["status"] == "BLOCKED_ENVIRONMENT"
    assert canary.read_bytes() == b"untouched\r\n"
    assert not state.exists()


def test_doctor_json_and_required_preflight_exit(monkeypatch):
    monkeypatch.setattr("coding_harness.runtime.doctor.docker_executable", lambda: None)
    result = cli_runner.invoke(cli, ["doctor", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["docker"]["status"] == "BLOCKED_ENVIRONMENT"
    assert cli_runner.invoke(cli, ["doctor", "--json", "--require-docker"]).exit_code == 4


def test_untrusted_text_cannot_emit_terminal_control_or_bidi_sequences():
    escaped = safe_text("[bold]x[/bold]\x1b[2J\r\x9b\u202e")
    assert "\x1b" not in escaped and "\r" not in escaped and "\x9b" not in escaped
    assert "\u202e" not in escaped


async def test_terminal_state_cannot_be_overwritten_or_executed_again(system, store):
    app, runner, _, run = system(demo_turns("success"))
    await app.execute(run.run_id)
    with pytest.raises(ValueError, match="transition"):
        store.transition(run.run_id, RunStatus.FAILED)
    with pytest.raises(ValueError, match="transition"):
        await app.execute(run.run_id)
    assert len(runner.executions) == 3


async def test_state_transition_and_event_roll_back_together(system, store, monkeypatch):
    _, _, _, run = system([])
    before = len(store.events(run.run_id))

    def fail_event(*_):
        raise RuntimeError("injected event failure")

    monkeypatch.setattr(store, "_event", fail_event)
    with pytest.raises(RuntimeError):
        store.transition(run.run_id, RunStatus.RUNNING)
    assert store.read_run(run.run_id).status == RunStatus.CREATED
    assert len(store.events(run.run_id)) == before


async def test_run_lock_blocks_second_controller_before_it_starts(system, tmp_path, store):
    app, runner, _, run = system(demo_turns("success"))
    with run_lock(tmp_path / "locks", run.run_id):
        with pytest.raises(Timeout):
            await app.execute(run.run_id)
    assert runner.executions == []
    assert store.read_run(run.run_id).status == RunStatus.CREATED


async def test_reopened_database_retains_events_and_result_pairs(system, store, tmp_path):
    app, _, _, run = system(demo_turns("success"))
    await app.execute(run.run_id)
    second = SQLiteStore(tmp_path / "control" / "state.sqlite3")
    try:
        assert second.read_run(run.run_id).status == RunStatus.COMPLETED
        assert len(second.attempts(run.run_id)) == 3
        assert second.events(run.run_id) == store.events(run.run_id)
    finally:
        second.close()


def test_future_schema_is_rejected_without_creating_m0_tables(tmp_path):
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE schema_migrations(version INTEGER)")
        db.execute("INSERT INTO schema_migrations VALUES(99)")
    with pytest.raises(ValueError, match="schema"):
        SQLiteStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("schema_migrations",)
        ]
