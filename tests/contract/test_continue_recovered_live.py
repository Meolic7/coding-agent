"""Resume live-model runs with fake Docker and MockTransport, without real requests."""

import asyncio
import json
import os
from datetime import UTC, datetime

import httpx
import pytest
from test_cli_live import SECRET, environment
from test_cli_live import config as live_config
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_live_batch_runner import response

from coding_harness.bootstrap import _tool, build_live_run, prepare_live_model
from coding_harness.contracts.types import (
    ModelReservation,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
    new_id,
)
from coding_harness.models.openai_compatible import OpenAICompatibleModel

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]

FINAL = "Completed with the original tool result."


def interrupted_live(
    tmp_path,
    monkeypatch,
    store,
    *,
    pending=True,
    usage=True,
    tokens=10000,
    cost="1",
    fail_next=False,
):
    environment(monkeypatch)
    state = tmp_path / "control"
    project = tmp_path / "project"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\n")
    first = _tool("run_command", {"argv": ["append-marker"]})
    if pending:
        read = _tool("read_file", {"path": "marker.txt"})
        first = [
            *first[:-1],
            *[event.model_copy(update={"index": 1}) for event in read[:-1]],
            first[-1],
        ]
    turns = [first, [TextDelta(text=FINAL), TurnCompleted(stop_reason=StopReason.END)]]
    received = []

    def respond(request):
        received.append((request.headers["authorization"], json.loads(request.content)))
        index = len(received) - 1
        if fail_next and index == 1:
            return httpx.Response(429, text="synthetic rate limit")
        return response([event.model_dump() for event in turns[index]], usage=usage or index > 0)

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        ),
    )
    config = live_config(
        run={"max_model_turns": 2, "max_total_tokens": tokens, "max_cost_usd": cost}
    )
    docker = ReopenDocker()
    base = report()
    application, run, _ = build_live_run(
        state,
        config,
        prepare_live_model(config),
        project,
        "fixture",
        lambda _: None,
        store,
        base,
        client=docker,
    )

    def crash(*_):
        raise OSError("synthetic crash before committing tool result")

    with monkeypatch.context() as patch:
        patch.setattr(store, "finish_attempt", crash)
        with pytest.raises(OSError, match="before committing tool result"):
            asyncio.run(application.execute(run.run_id))
    assert len(received) == 1 and received[0][0] == f"Bearer {SECRET}"
    assert docker.volume["marker.txt"] == b"M"
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: docker)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": base.model_copy(update={"image_reference": sandbox.image}).model_dump()
        },
    )
    return state, run.run_id, project, docker, received


@pytest.mark.parametrize(("pending", "usage"), [(False, True), (True, False)])
def test_live_recovery_dispatches_a_new_request_with_original_history_and_ledger(
    tmp_path, monkeypatch, store, pending, usage
):
    state, run_id, project, docker, received = interrupted_live(
        tmp_path, monkeypatch, store, pending=pending, usage=usage, tokens=2124 if usage else 4224
    )
    observation = reconcile(state, run_id)
    original = store.model_requests(run_id)[0]
    attempt = store.attempts(run_id)[0]
    assert attempt.result.exit_code == 0
    assert original.accounted_tokens == (12 if usage else original.reservation.tokens)
    key = "synthetic-rotated-key"
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", key)
    before = len(docker.calls)
    finished = continue_run(state, run_id, observation["observation_hash"], live=True)
    assert finished.exit_code == 0, (finished.output, finished.exception)
    summary = json.loads(finished.stdout)
    assert summary["run"]["status"] == "COMPLETED" and summary["run"]["run_id"] == run_id
    assert summary["run"]["final_output"] == FINAL and summary["run"]["model_turns"] == 2
    assert SECRET not in finished.output and key not in finished.output
    assert len(received) == 2 and received[-1][0] == f"Bearer {key}"
    _, request = received[-1]
    assert request["model"] == "cli-fixture" and request["max_completion_tokens"] == 64
    assert sum(message["role"] == "tool" for message in request["messages"]) == (
        2 if pending else 1
    )
    first_tool = next(message for message in request["messages"] if message["role"] == "tool")
    assert first_tool["tool_call_id"] == attempt.tool_call_id
    if pending:
        assert json.loads(request["messages"][-1]["content"])["data"]["content"] == "M"
    rows = store.model_requests(run_id)
    assert rows[0] == original and rows[1].reservation.profile == original.reservation.profile
    assert rows[1].model_turn_id != original.model_turn_id and rows[1].status == "SETTLED"
    assert rows[1].accounted_tokens == 12 and rows[1].accounted_cost_usd == "0.000028"
    assert store.attempts(run_id)[0] == attempt
    assert docker.volume["marker.txt"] == b"M" and not (project / "marker.txt").exists()
    assert not any("append-marker" in call for call in docker.calls[before:])
    events = store.events(run_id)
    resumed = next(e for e in events if e.kind == "run.recovery_continuing")
    assert resumed.payload["dispatch_live"] is True
    assert [e.payload["model_turn_id"] for e in events if e.kind == "model.started"] == [
        original.model_turn_id,
        rows[1].model_turn_id,
    ]
    assert continue_run(state, run_id, observation["observation_hash"], live=True).exit_code == 2
    assert len(received) == 2


@pytest.mark.parametrize(
    ("fault", "expected", "exit_code"),
    [
        ("opt_in", "RECOVERY_LIVE_OPT_IN_REQUIRED", 2),
        ("token_budget", "RECOVERY_BUDGET_EXHAUSTED", 5),
        ("unknown_usage_budget", "RECOVERY_BUDGET_EXHAUSTED", 5),
        ("cost_budget", "RECOVERY_BUDGET_EXHAUSTED", 5),
        ("pending_request", "RECOVERY_MODEL_HISTORY_UNSETTLED", 2),
        ("price_date", "MODEL_PRICE_NOT_CURRENT", 2),
        ("preflight", "STRICT_DOCKER_PREFLIGHT_REQUIRED", 4),
        ("profile_changed", "CONTINUATION_MODEL_CONFIGURATION_CHANGED", 2),
        ("missing_key", "MODEL_API_KEY_MISSING", 2),
    ],
)
def test_live_recovery_refuses_before_dispatch_and_keeps_original_state(
    tmp_path, monkeypatch, store, fault, expected, exit_code
):
    state, run_id, _, docker, received = interrupted_live(
        tmp_path,
        monkeypatch,
        store,
        usage=fault != "unknown_usage_budget",
        tokens={"token_budget": 2123, "unknown_usage_budget": 4223}.get(fault, 10000),
        cost="0.004379" if fault == "cost_budget" else "1",
    )
    if fault == "pending_request":
        old = store.model_requests(run_id)[0]
        store.start_model(
            run_id,
            new_id("turn"),
            ModelReservation(
                profile=old.reservation.profile, prompt_hash=content_hash("in flight")
            ),
        )
    if fault == "price_date":
        monkeypatch.setattr(
            "coding_harness.models.budget.utc_now", lambda: datetime(2100, 1, 1, tzinfo=UTC)
        )
    observation = reconcile(state, run_id)
    if fault == "preflight":
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor",
            lambda _: {"docker": {"status": "BLOCKED_ENVIRONMENT"}},
        )
    if fault == "profile_changed":
        monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://different-loop.invalid/v1")
    if fault == "missing_key":
        monkeypatch.delenv("HARNESS_MODEL_API_KEY")
    if fault not in {"profile_changed", "missing_key"}:
        monkeypatch.setattr(
            "coding_harness.bootstrap.resolve_model",
            lambda _: pytest.fail("Credential reads too early"),
        )
    calls = list(docker.calls)
    database = list(store.db.iterdump())
    refused = continue_run(state, run_id, observation["observation_hash"], live=fault != "opt_in")
    assert refused.exit_code == exit_code, (refused.output, refused.exception)
    assert json.loads(refused.stdout)["error_code"] == expected
    assert docker.calls == calls and len(received) == 1
    assert list(store.db.iterdump()) == database


def test_failed_new_request_retains_conservative_cost_and_cannot_be_replayed(
    tmp_path, monkeypatch, store
):
    state, run_id, _, docker, received = interrupted_live(
        tmp_path, monkeypatch, store, fail_next=True
    )
    observation = reconcile(state, run_id)
    first = store.model_requests(run_id)[0]
    result = continue_run(state, run_id, observation["observation_hash"], live=True)
    assert result.exit_code == 7, (result.output, result.exception)
    assert json.loads(result.stdout)["run"]["status"] == RunStatus.FAILED
    old, failed = store.model_requests(run_id)
    assert old == first and failed.status == "FAILED"
    assert failed.accounted_tokens == failed.reservation.tokens
    assert failed.accounted_cost_usd == "0.004352"
    assert failed.usage.input_tokens is None and failed.usage.cost_usd is None
    assert docker.volume["marker.txt"] == b"M"
    assert continue_run(state, run_id, observation["observation_hash"], live=True).exit_code == 2
    assert len(received) == 2 and store.model_requests(run_id) == [old, failed]
