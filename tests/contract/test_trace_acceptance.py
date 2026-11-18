"""TRC01 and TRC02 with a local trace, mock model transport and fake Docker."""

import json
import os

import httpx
import pytest
from test_cli_docker import ready, scenario
from test_cli_live import SECRET, args, config, environment
from test_live_batch_runner import response
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.models.openai_compatible import OpenAICompatibleModel

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]


def test_failed_model_and_tool_are_correlated_without_leaking_credentials(
    tmp_path, monkeypatch, caplog
):
    project, _, original = scenario(tmp_path)
    transport = ready(monkeypatch)
    environment(monkeypatch)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config())
    command = ["python", "-c", "raise SystemExit(9)"]

    def fail_tool():
        if transport.command == command:
            transport.exit_code = 9

    transport.start_check = fail_tool
    turn = [event.model_dump(mode="json") for event in _tool("run_command", {"argv": command})]
    requests = []

    def provider(request):
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        requests.append(request)
        if len(requests) == 1:
            return response(turn)
        raise httpx.ReadError(f"Synthetic network failure containing {SECRET}")

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(provider)
        ),
    )
    state = tmp_path / "control"
    cli = CliRunner()
    result = cli.invoke(app, args(state, project))
    assert result.exit_code == 7, result.output
    output = json.loads(result.stdout)
    run = output["run"]
    assert run["status"] == "FAILED" and run["error"]["code"] == "MODEL_TRANSPORT_ERROR"
    assert len(requests) == len(output["usage"]) == 2
    assert [row["accounted_tokens"] for row in output["model_requests"]] == [12, 2112]
    assert output["usage"][1]["input_tokens"] is None
    (attempt,) = output["attempts"]
    assert attempt["status"] == "FAILED" and attempt["result"]["exit_code"] == 9
    assert (project / "code.py").read_text(encoding="utf-8") == original

    trace_args = ["--state-dir", str(state), "trace", run["run_id"]]
    jsonl = cli.invoke(app, [*trace_args, "--format", "jsonl"])
    timeline = cli.invoke(app, trace_args)
    assert jsonl.exit_code == timeline.exit_code == 0
    assert all(
        SECRET not in text for text in (result.output, jsonl.output, timeline.output, caplog.text)
    )
    events = [json.loads(line) for line in jsonl.stdout.splitlines()]
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert {event["run_id"] for event in events} == {run["run_id"]}
    assert len({event["event_id"] for event in events}) == len(events)
    model_events = [e for e in events if e["kind"] == "model.accounted"]
    assert [
        (e["payload"]["model_turn_id"], e["payload"]["accounted_tokens"]) for e in model_events
    ] == [(row["model_turn_id"], row["accounted_tokens"]) for row in output["model_requests"]]
    (failed_model,) = [e for e in events if e["kind"] == "model.failed"]
    assert failed_model["payload"]["model_turn_id"] == output["model_requests"][1]["model_turn_id"]
    assert failed_model["payload"]["error_code"] == run["error"]["code"]
    (started_tool,) = [e for e in events if e["kind"] == "tool.started"]
    (failed_tool,) = [e for e in events if e["kind"] == "tool.failed"]
    assert started_tool["seq"] < failed_tool["seq"] < failed_model["seq"]
    assert (
        started_tool["payload"]["attempt_id"]
        == failed_tool["payload"]["attempt_id"]
        == attempt["attempt_id"]
    )
    assert failed_tool["payload"]["tool_call_id"] == attempt["tool_call_id"]
    assert failed_tool["payload"]["exit_code"] == 9

    exported = cli.invoke(app, [*trace_args, "--format", "otlp-json"])
    assert exported.exit_code == 0 and SECRET not in exported.output
    (resource,) = json.loads(exported.stdout)["resourceSpans"]
    (scope,) = resource["scopeSpans"]
    root, *spans = scope["spans"]
    assert root["name"] == "run" and root["status"]["code"] == 2

    def attributes(span):
        return {field["key"]: next(iter(field["value"].values())) for field in span["attributes"]}

    models = [span for span in spans if span["name"] == "model.request"]
    assert [attributes(span)["harness.model.accounted_tokens"] for span in models] == ["12", "2112"]
    assert [span["status"]["code"] for span in models] == [1, 2]
    assert "gen_ai.usage.input_tokens" not in attributes(models[1])
    assert attributes(models[1])["error.type"] == run["error"]["code"]
    (tool,) = [span for span in spans if span["name"] == "tool.attempt"]
    assert attributes(tool)["harness.tool.attempt_id"] == attempt["attempt_id"]
    assert attributes(tool)["harness.tool.exit_code"] == "9"
    assert "harness.tool.arguments_hash" in attributes(tool)
    assert tool["links"] == [{"traceId": root["traceId"], "spanId": models[0]["spanId"]}]
    (policy,) = [span for span in spans if span["name"] == "policy.decision"]
    assert policy["parentSpanId"] == tool["spanId"]
    (workspace,) = [span for span in spans if span["name"] == "workspace.prepare"]
    assert workspace["parentSpanId"] == root["spanId"] and workspace["status"]["code"] == 1
    for event in tool["events"]:
        assert attributes(event)["harness.event.id"] in {e["event_id"] for e in events}
