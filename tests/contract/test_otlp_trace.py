"""Verify OTLP projection of local audit history without Docker or a collector."""

import json
import re
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.contracts.types import (
    Budget,
    ErrorInfo,
    ModelBudgetProfile,
    ModelReservation,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.testing import InMemoryRunner

pytestmark = pytest.mark.contract


def invoke(state, run_id, *, format="otlp-json"):
    return CliRunner().invoke(app, ["--state-dir", str(state), "trace", run_id, "--format", format])


def attributes(span):
    return {field["key"]: next(iter(field["value"].values())) for field in span["attributes"]}


def read_spans(state, run_id):
    result = invoke(state, run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    (resource,) = json.loads(result.stdout)["resourceSpans"]
    assert attributes(resource["resource"])["service.name"] == "coding-harness"
    (scope,) = resource["scopeSpans"]
    spans = scope["spans"]
    root, *children = spans
    assert root["name"] == "run" and "parentSpanId" not in root
    assert re.fullmatch(r"[a-f0-9]{32}", root["traceId"])
    by_id = {s["spanId"]: s for s in spans}
    assert len(by_id) == len(spans)
    for span in children:
        assert re.fullmatch(r"[a-f0-9]{16}", span["spanId"])
        assert span["traceId"] == root["traceId"]
        parent = by_id[span["parentSpanId"]]
        start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
        assert int(parent["startTimeUnixNano"]) <= start <= end <= int(parent["endTimeUnixNano"])
        assert all(start <= int(e["timeUnixNano"]) <= end for e in span["events"])
    return spans


def test_demo_projection_is_repeatable_and_preserves_existing_timeline(tmp_path):
    state = tmp_path / "control"
    demo = CliRunner().invoke(app, ["--state-dir", str(state), "demo", "--json"])
    assert demo.exit_code == 0, demo.output
    key = json.loads(demo.stdout)["run"]["run_id"]
    before = invoke(state, key, format="jsonl")
    first = read_spans(state, key)
    second = read_spans(state, key)
    assert first == second
    assert [s["name"] for s in first].count("model.request") == 4
    assert [s["name"] for s in first].count("tool.attempt") == 3
    assert [s["name"] for s in first].count("policy.decision") == 3
    assert first[0]["status"]["code"] == 1
    assert invoke(state, key, format="jsonl").stdout == before.stdout
    assert not (state / "trace").exists()


def test_projection_omits_raw_payloads_and_keeps_compaction_reference(tmp_path, store):
    canary = "PRIVATE_API_KEY_FIXTURE_7582"
    run = Application.initialize_run(store, canary, Budget(), "script", "project", "docker")
    key = run.run_id
    store.transition(key, RunStatus.RUNNING)
    store.event(
        key,
        "workspace.prepare_intent",
        {"source_root_ref": f"/project/{canary}", "image_id": "sha256:" + "a" * 64},
    )
    store.event(key, "workspace.prepared", {"exception": canary})
    record_hash = "a" * 64
    store.event(
        key,
        "context.compacted",
        {"record_hash": record_hash, "record": {"old_messages": [canary]}},
    )
    turn = new_id("turn")
    store.start_model(key, turn)
    store.record_model_failure(key, turn, canary)
    store.transition(
        key, RunStatus.FAILED, error=ErrorInfo(code=canary, message=canary, layer="model")
    )
    state = tmp_path / "control"
    before = list(store.db.iterdump())
    spans = read_spans(state, key)
    dumped = json.dumps(spans)
    assert canary not in dumped and "source_root_ref" not in dumped and "old_messages" not in dumped
    assert attributes(spans[0])["harness.error.code_hash"] == content_hash(canary)
    (summary,) = [span for span in spans if span["name"] == "context.compaction"]
    assert attributes(summary)["harness.context.record_hash"] == record_hash
    assert list(store.db.iterdump()) == before


def test_pending_reservation_is_reported_as_open_and_retains_same_span_id(tmp_path, store):
    state = tmp_path / "control"
    profile = ModelBudgetProfile(
        model="private-model-alias",
        endpoint_hash="a" * 64,
        configuration_hash="b" * 64,
        context_window_tokens=1024,
        max_output_tokens=64,
        output_token_field="max_tokens",
    )
    run = Application.initialize_run(
        store, "fixture", Budget(max_total_tokens=2500), profile.identity_hash, "project", "docker"
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    turn = new_id("turn")
    store.start_model(run.run_id, turn, ModelReservation(profile=profile, prompt_hash="c" * 64))
    (root, model) = read_spans(state, run.run_id)
    assert root["status"]["code"] == model["status"]["code"] == 0
    assert attributes(root)["harness.observation.incomplete"] is True
    assert attributes(model)["harness.observation.incomplete"] is True
    assert attributes(model)["harness.model.accounting_status"] == "RESERVED"
    assert attributes(model)["harness.model.accounted_tokens"] == "1088"
    assert "gen_ai.usage.input_tokens" not in attributes(model)
    assert profile.model not in json.dumps(model)

    store.record_model_failure(run.run_id, turn, "MODEL_REQUEST_TIMEOUT")
    store.transition(run.run_id, RunStatus.FAILED)
    (closed, settled) = read_spans(state, run.run_id)
    assert model["spanId"] == settled["spanId"]
    assert attributes(settled)["harness.observation.incomplete"] is False
    assert attributes(settled)["harness.model.accounting_status"] == "FAILED"
    assert {e["name"] for e in settled["events"]} == {
        "model.reserved",
        "model.started",
        "model.accounted",
        "model.failed",
    }
    assert closed["status"]["code"] == settled["status"]["code"] == 2


def test_clock_correction_keeps_parent_and_child_temporal_bounds(tmp_path, store):
    run = Application.initialize_run(store, "fixture", Budget(), "script", "project", "simulated")
    key = run.run_id
    store.transition(key, RunStatus.RUNNING)
    turn = new_id("turn")
    store.start_model(key, turn)
    store.record_model_failure(key, turn, "MODEL_REQUEST_TIMEOUT")
    store.transition(key, RunStatus.FAILED)
    event = next(e for e in store.events(key) if e.kind == "model.failed")
    updated = event.model_copy(update={"timestamp": event.timestamp - timedelta(seconds=25)})
    store.db.execute(
        "UPDATE events SET data=? WHERE run_id=? AND seq=?",
        (updated.model_dump_json(), key, event.seq),
    )
    root, model = read_spans(tmp_path / "control", key)
    assert root["startTimeUnixNano"] == model["startTimeUnixNano"]
    assert root["status"]["code"] == 2


async def test_repeated_identical_actions_have_distinct_spans_and_model_links(tmp_path, system):
    command = ["pytest", "-q"]
    turns = [
        _tool("run_command", {"argv": command}),
        _tool("run_command", {"argv": command}),
        [TextDelta(text="Two tool attempts."), TurnCompleted(stop_reason=StopReason.END)],
    ]
    runner = InMemoryRunner({}, {tuple(command): (9, "", "synthetic tool failure")})
    application, _, _, run = system(turns, runner=runner)
    assert (await application.execute(run.run_id)).run.status == RunStatus.COMPLETED
    spans = read_spans(tmp_path / "control", run.run_id)
    tools = [span for span in spans if span["name"] == "tool.attempt"]
    models = [span for span in spans if span["name"] == "model.request"]
    assert len(tools) == len(runner.executions) == 2
    assert [attributes(span)["harness.tool.attempt_id"] for span in tools] == [
        request.attempt_id for request in runner.executions
    ]
    assert len({attributes(span)["harness.tool.arguments_hash"] for span in tools}) == 1
    assert [span["links"][0]["spanId"] for span in tools] == [s["spanId"] for s in models[:2]]
    assert all(span["status"]["code"] == 2 for span in tools)


def test_missing_trace_never_creates_control_state(tmp_path):
    state = tmp_path / "missing"
    assert invoke(state, new_id("run")).exit_code == 2
    assert invoke(state, "../outside").exit_code == 2
    assert not state.exists()
