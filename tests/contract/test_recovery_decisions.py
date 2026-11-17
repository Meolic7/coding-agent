"""User-directed abandonment preserves uncertainty; fake resources never execute target code."""

import json

import pytest
from filelock import Timeout
from test_recovery import RecoveryDocker, controller, interrupted
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.history import history_hash
from coding_harness.contracts.recovery import (
    RecoveryDecisionRejected,
    attempts_hash,
    observation_hash,
)
from coding_harness.contracts.types import RunStatus, ToolResult
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


async def prepared(store, tmp_path, *, complete=False):
    run, attempt = interrupted(store, complete=complete)
    transport = RecoveryDocker(run.run_id, [attempt])
    coordinator = controller(store, transport, tmp_path)
    await coordinator.reconcile(run.run_id)
    observed = next(e for e in reversed(store.events(run.run_id)) if e.kind == "recovery.observed")
    return run, transport, coordinator, observation_hash(observed)


async def test_abandon_binds_observed_state_and_preserves_unknown_evidence_after_reopen(
    store, tmp_path
):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    messages, attempts, usage = (
        store.messages(run.run_id),
        store.attempts(run.run_id),
        store.usages(run.run_id),
    )
    decision = await coordinator.abandon(
        run.run_id, digest, "  Stop this attempt; inspect manually  "
    )
    assert decision.observation_hash == digest and decision.action == "ABANDON"
    assert decision.reason == "Stop this attempt; inspect manually"
    assert decision.source_history_hash == history_hash(messages)
    assert decision.source_attempts_hash == attempts_hash(attempts)
    assert not decision.unknown_results_resolved and not decision.continuation_authorized
    current = store.read_run(run.run_id)
    assert current.status == RunStatus.RECOVERY_REQUIRED and current.cancel_requested
    assert current.phase == "recovery_abandoned" and current.cleanup_status == "INCOMPLETE"
    assert current.error.code == "RECOVERY_ABANDONED_UNCONFIRMED"
    assert store.messages(run.run_id) == messages and store.attempts(run.run_id) == attempts
    assert store.usages(run.run_id) == usage and store.model_requests(run.run_id) == []
    with pytest.raises(ValueError, match="explicit recovery decision"):
        store.finish_attempt(
            attempts[0].attempt_id,
            ToolResult(tool_call_id=attempts[0].tool_call_id, status="succeeded"),
        )
    assert not any(call[0] in {"create", "start", "exec", "cp", "rm"} for call in transport.calls)
    connection = SQLiteStore(tmp_path / "control" / "state.sqlite3")
    try:
        assert connection.recovery_decision(run.run_id) == decision
        assert connection.read_run(run.run_id).cancel_requested
    finally:
        connection.close()


async def test_completed_results_are_retained_and_abandonment_does_not_forge_missing_results(
    store, tmp_path
):
    run, _, coordinator, digest = await prepared(store, tmp_path, complete=True)
    attempts, messages = store.attempts(run.run_id), store.messages(run.run_id)
    await coordinator.abandon(run.run_id, digest, "End work")
    assert store.attempts(run.run_id) == attempts and store.messages(run.run_id) == messages
    assert attempts[0].status == "SUCCEEDED" and attempts[0].result.status == "succeeded"


async def test_duplicate_choice_is_idempotent_and_resume_keeps_the_abandonment(store, tmp_path):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    first = await coordinator.abandon(run.run_id, digest, "End work")
    count, calls = len(store.events(run.run_id)), list(transport.calls)
    assert await coordinator.abandon(run.run_id, digest, "End work") == first
    assert len(store.events(run.run_id)) == count and transport.calls == calls
    await coordinator.reconcile(run.run_id)
    assert store.recovery_decision(run.run_id) == first
    assert store.read_run(run.run_id).phase == "recovery_abandoned"
    assert await coordinator.abandon(run.run_id, digest, "End work") == first


@pytest.mark.parametrize("change", ["reason", "hash"])
async def test_recorded_choice_cannot_be_replaced(store, tmp_path, change):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    first = await coordinator.abandon(run.run_id, digest, "End work")
    calls = list(transport.calls)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_DECISION_ALREADY_RECORDED"):
        await coordinator.abandon(
            run.run_id,
            "0" * 64 if change == "hash" else digest,
            "Different choice" if change == "reason" else "End work",
        )
    assert transport.calls == calls and store.recovery_decision(run.run_id) == first


async def test_stale_observation_is_rejected_before_new_rpcs_or_cancel_intent(store, tmp_path):
    run, transport, coordinator, old = await prepared(store, tmp_path)
    await coordinator.reconcile(run.run_id)
    calls, events = list(transport.calls), store.events(run.run_id)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_OBSERVATION_STALE"):
        await coordinator.abandon(run.run_id, old, "End work")
    assert not store.read_run(run.run_id).cancel_requested
    assert store.events(run.run_id) == events and transport.calls == calls


async def test_observation_from_another_run_cannot_authorize_a_choice(store, tmp_path):
    _, _, _, foreign = await prepared(store, tmp_path)
    run, transport, coordinator, _ = await prepared(store, tmp_path)
    calls = list(transport.calls)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_OBSERVATION_STALE"):
        await coordinator.abandon(run.run_id, foreign, "End work")
    assert transport.calls == calls and store.recovery_decision(run.run_id) is None


async def test_corrupt_observation_run_binding_is_rejected_before_decision(store, tmp_path):
    run, transport, coordinator, _ = await prepared(store, tmp_path)
    latest = next(e for e in reversed(store.events(run.run_id)) if e.kind == "recovery.observed")
    payload = {**latest.payload, "run_id": "run_" + "0" * 32}
    store.event(run.run_id, "recovery.observed", payload)
    calls = list(transport.calls)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_OBSERVATION_INVALID"):
        await coordinator.abandon(run.run_id, "0" * 64, "End work")
    assert transport.calls == calls and not store.read_run(run.run_id).cancel_requested


async def test_choice_requires_a_recovery_observation(store, tmp_path):
    run, attempt = interrupted(store)
    store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
    transport = RecoveryDocker(run.run_id, [attempt])
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_OBSERVATION_REQUIRED"):
        await controller(store, transport, tmp_path).abandon(run.run_id, "0" * 64, "End work")
    assert transport.calls == [] and not store.read_run(run.run_id).cancel_requested


@pytest.mark.parametrize(
    "status",
    [
        RunStatus.CREATED,
        RunStatus.RUNNING,
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.BUDGET_EXCEEDED,
        RunStatus.CANCELLED,
        RunStatus.WAITING_APPROVAL,
    ],
)
async def test_choice_cannot_override_other_states(store, tmp_path, status):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    store._save_run(store.read_run(run.run_id).model_copy(update={"status": status}))
    calls = list(transport.calls)
    with pytest.raises(RecoveryDecisionRejected, match="RUN_NOT_AWAITING_RECOVERY_DECISION"):
        await coordinator.abandon(run.run_id, digest, "End work")
    assert store.read_run(run.run_id).status == status and transport.calls == calls


@pytest.mark.parametrize("reason,digest", [(" ", None), ("x" * 513, None), ("End", "invalid")])
async def test_invalid_choice_input_is_rejected_without_observation_or_intent(
    store, tmp_path, reason, digest
):
    run, transport, coordinator, actual = await prepared(store, tmp_path)
    calls, before = list(transport.calls), store.events(run.run_id)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_DECISION_INPUT_INVALID"):
        await coordinator.abandon(run.run_id, digest or actual, reason)
    assert store.events(run.run_id) == before and transport.calls == calls


async def test_controller_lock_prevents_decision_before_any_rpcs_or_state_changes(store, tmp_path):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    calls, before = list(transport.calls), store.events(run.run_id)
    with run_lock(tmp_path / "locks", run.run_id), pytest.raises(Timeout):
        await coordinator.abandon(run.run_id, digest, "End work")
    assert store.events(run.run_id) == before and transport.calls == calls


async def test_atomic_decision_failure_rolls_back_cancel_flag_and_prevents_rpcs(
    store, tmp_path, monkeypatch
):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    original = store._event
    before, calls, current = (
        store.events(run.run_id),
        list(transport.calls),
        store.read_run(run.run_id),
    )

    def fail_decision(run_id, kind, payload=None):
        if kind == "recovery.decision_recorded":
            raise RuntimeError("Synthetic disk failure")
        original(run_id, kind, payload)

    monkeypatch.setattr(store, "_event", fail_decision)
    with pytest.raises(RuntimeError, match="disk failure"):
        await coordinator.abandon(run.run_id, digest, "End work")
    assert store.read_run(run.run_id) == current and store.events(run.run_id) == before
    assert transport.calls == calls


async def test_decision_is_durable_before_interrupted_resource_query(store, tmp_path):
    run, _, coordinator, digest = await prepared(store, tmp_path)

    class InterruptedBackend:
        async def reconcile(self, current, *_):
            assert store.recovery_decision(current.run_id) is not None
            assert store.read_run(current.run_id).cancel_requested
            raise OSError("Synthetic daemon failure")

    coordinator.backend = InterruptedBackend()
    decision = await coordinator.abandon(run.run_id, digest, "End work")
    assert store.recovery_decision(run.run_id) == decision
    assert store.read_run(run.run_id).phase == "recovery_abandoned"
    report = next(e for e in reversed(store.events(run.run_id)) if e.kind == "recovery.observed")
    assert report.payload["blockers"] == ["RECONCILIATION_INTERRUPTED"]
    assert not decision.execution_stopped_claimed


async def test_existing_cancel_intent_is_not_duplicated_or_reset(store, tmp_path):
    run, _, coordinator, digest = await prepared(store, tmp_path)
    store.request_cancel(run.run_id)
    await coordinator.abandon(run.run_id, digest, "End work")
    assert sum(e.kind == "run.cancel_requested" for e in store.events(run.run_id)) == 1


async def test_simulated_mode_is_not_accepted_as_a_docker_recovery_choice(store, tmp_path):
    run, _, coordinator, digest = await prepared(store, tmp_path)
    store._save_run(store.read_run(run.run_id).model_copy(update={"execution_mode": "simulated"}))
    with pytest.raises(RecoveryDecisionRejected, match="RUN_NOT_AWAITING_RECOVERY_DECISION"):
        await coordinator.abandon(run.run_id, digest, "End work")


async def test_unreconciled_attempt_change_requires_another_observation(store, tmp_path):
    run, transport, coordinator, digest = await prepared(store, tmp_path)
    attempt = store.attempts(run.run_id)[0]
    store._save_attempt(attempt.model_copy(update={"status": "STARTED"}))
    calls = list(transport.calls)
    with pytest.raises(RecoveryDecisionRejected, match="RECOVERY_STATE_DIVERGED"):
        await coordinator.abandon(run.run_id, digest, "End work")
    assert transport.calls == calls and not store.read_run(run.run_id).cancel_requested


async def test_ordinary_execution_and_approval_continuation_still_reject_abandoned_run(
    store, tmp_path, system
):
    run, _, coordinator, digest = await prepared(store, tmp_path)
    await coordinator.abandon(run.run_id, digest, "End work")
    application, runner, model, _ = system([])
    with pytest.raises(ValueError):
        await application.execute(run.run_id)
    with pytest.raises(ValueError):
        await application.continue_approval(run.run_id)
    assert runner.executions == [] and model.requests == []


def test_missing_state_abandonment_creates_no_database_or_docker_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "coding_harness.cli.main.build_recovery", lambda *_: pytest.fail("No backend")
    )
    state = tmp_path / "missing"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "abandon",
            "unknown",
            "--observation-hash",
            "0" * 64,
            "--reason",
            "End work",
            "--json",
        ],
    )
    assert result.exit_code == 2 and not state.exists()


def test_cli_requires_a_reason_and_observation_hash_before_creating_state(tmp_path):
    state = tmp_path / "missing"
    result = CliRunner().invoke(app, ["--state-dir", str(state), "abandon", "unknown", "--json"])
    assert result.exit_code == 2 and not state.exists()


def test_unknown_run_in_existing_state_is_an_input_error_before_backend_construction(
    tmp_path, monkeypatch
):
    state = tmp_path / "control"
    store = SQLiteStore(state / "state.sqlite3")
    store.close()
    monkeypatch.setattr(
        "coding_harness.cli.main.build_recovery", lambda *_: pytest.fail("No backend")
    )
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "abandon",
            "unknown",
            "--observation-hash",
            "0" * 64,
            "--reason",
            "End work",
            "--json",
        ],
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error_code"] == "RUN_NOT_FOUND"


def test_cli_resume_then_abandon_retains_uncertainty_and_never_replays(tmp_path, monkeypatch):
    state = tmp_path / "control"
    store = SQLiteStore(state / "state.sqlite3")
    run, attempt = interrupted(store)
    store.close()
    transport = RecoveryDocker(run.run_id, [attempt])
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
    cli = CliRunner()
    resumed = cli.invoke(app, ["--state-dir", str(state), "resume", run.run_id, "--json"])
    assert resumed.exit_code == 6, resumed.output
    observed = json.loads(resumed.stdout)
    assert observed["decision"] is None
    arguments = [
        "--state-dir",
        str(state),
        "abandon",
        run.run_id,
        "--observation-hash",
        observed["observation_hash"],
        "--reason",
        "End work",
        "--json",
    ]
    for _ in range(2):
        decided = cli.invoke(app, arguments)
        assert decided.exit_code == 6, decided.output
        result = json.loads(decided.stdout)
        assert result["status"] == "ABANDONED_RECOVERY_REQUIRED"
        assert result["run"]["status"] == "RECOVERY_REQUIRED"
        assert not result["execution_stopped_claimed"] and not result["resources_deleted"]
    store = SQLiteStore(state / "state.sqlite3")
    try:
        assert store.attempts(run.run_id)[0].status == "UNKNOWN"
        assert len(store.messages(run.run_id)) == 2
        assert sum(e.kind == "recovery.decision_recorded" for e in store.events(run.run_id)) == 1
    finally:
        store.close()
    assert not any(c[0] in {"create", "start", "exec", "cp", "rm"} for c in transport.calls)
