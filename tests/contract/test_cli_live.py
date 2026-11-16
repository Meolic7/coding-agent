import json
import os
from pathlib import Path

import httpx
import pytest
from test_cli_docker import ready, scenario
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.models.openai_compatible import OpenAICompatibleModel

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd, reason="Docker entry requires POSIX snapshot adapter"
    ),
]
SECRET = "synthetic-live-secret"


def config(**changes):
    return Config.model_validate(
        {
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 2048,
                "max_output_tokens": 64,
                "output_token_field": "max_completion_tokens",
                "supports_tools": True,
            },
            "run": {"max_total_tokens": 10000, "max_cost_usd": "1"},
            "pricing": {
                "model": "cli-fixture",
                "input_per_million": "2",
                "output_per_million": "4",
                "source": "synthetic-test-only",
                "valid_from": "2020-01-01",
                "valid_until": "2099-12-31",
            },
            **changes,
        }
    )


def environment(monkeypatch):
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_ID", "cli-fixture")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", SECRET)


def args(state, project):
    return [
        "--state-dir",
        str(state),
        "run",
        "--project",
        str(project),
        "--task",
        "repair",
        "--json",
    ]


def test_live_cli_assembles_model_budget_docker_workspace_and_frozen_diff(tmp_path, monkeypatch):
    project, script_path, original = scenario(tmp_path)
    script = json.loads(script_path.read_text())
    transport = ready(monkeypatch)
    environment(monkeypatch)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config())
    requests = []

    def respond(request):
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        requests.append(body)
        assert body["max_completion_tokens"] == 64 and body["model"] == "cli-fixture"
        assert SECRET not in str(body)
        turn = script["turns"][len(requests) - 1]
        events = []
        for event in turn:
            if event["kind"] == "tool_call_delta":
                delta = {
                    "tool_calls": [
                        {
                            "index": event["index"],
                            "id": "vendor-call",
                            "type": "function",
                            "function": {
                                "name": event.get("tool_name") or "",
                                "arguments": event.get("arguments_json", ""),
                            },
                        }
                    ]
                }
                # ID/type belong only to the first fragment.
                if event.get("tool_name") is None:
                    delta["tool_calls"][0].pop("id")
                    delta["tool_calls"][0].pop("type")
            elif event["kind"] == "text_delta":
                delta = {"content": event["text"]}
            else:
                continue
            events.append({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
        events.append(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": turn[-1]["stop_reason"]
                        if turn[-1]["stop_reason"] == "tool_calls"
                        else "stop",
                    }
                ]
            }
        )
        events.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        raw = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=httpx.ByteStream((raw + "data: [DONE]\n\n").encode()),
        )

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        ),
    )
    state = tmp_path / "live-state"
    result = CliRunner().invoke(app, args(state, project))
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["run"]["status"] == "COMPLETED" and summary["verification"] == "NOT_GRADED"
    assert len(requests) == len(summary["model_requests"]) == 4
    assert all(row["status"] == "SETTLED" for row in summary["model_requests"])
    assert all(row["accounted_tokens"] == 12 for row in summary["model_requests"])
    assert all(row["cost_usd"] == "0.000028" for row in summary["usage"])
    assert requests[1]["messages"][-1]["role"] == "tool"
    assert requests[1]["messages"][-1]["tool_call_id"].startswith("call_")
    assert transport.volume["code.py"] == b"return_value = 2\n"
    assert (project / "code.py").read_text() == original
    assert Path(summary["artifacts"]["patch"]).is_file()
    profile = state / summary["run"]["run_id"] / "model-profile.json"
    assert json.loads(profile.read_text())["profile"]["price"]["source"] == "synthetic-test-only"
    assert SECRET not in result.stdout and SECRET not in profile.read_text()
    assert "https://fixture.invalid" not in profile.read_text()
    assert not (profile.parent / "run-script.json").exists()
    status = CliRunner().invoke(
        app, ["--state-dir", str(state), "status", summary["run"]["run_id"], "--json"]
    )
    assert json.loads(status.stdout)["model_requests"] == summary["model_requests"]
    assert result.stderr == ""


@pytest.mark.parametrize(
    "changes,code,exit_code",
    [
        ({"run": {}}, "MODEL_TOKEN_BUDGET_REQUIRED", 2),
        ({"run": {"max_total_tokens": 2111}}, "MODEL_TOKEN_BUDGET", 5),
        ({"pricing": None}, "MODEL_PRICE_REQUIRED", 2),
        (
            {"run": {"max_total_tokens": 10000, "max_cost_usd": "0.00000001"}},
            "MODEL_COST_BUDGET",
            5,
        ),
        ({"model": None}, "MODEL_CONFIGURATION_REQUIRED", 2),
    ],
)
def test_live_invalid_configuration_or_budget_creates_no_state_or_workspace(
    tmp_path,
    monkeypatch,
    changes,
    code,
    exit_code,
):
    project, _, _ = scenario(tmp_path)
    transport = ready(monkeypatch)
    environment(monkeypatch)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config(**changes))
    state = tmp_path / "live-state"
    result = CliRunner().invoke(app, args(state, project))
    assert result.exit_code == exit_code, result.output
    assert json.loads(result.stdout)["error_code"] == code
    assert not state.exists() and transport.calls == []
    assert SECRET not in result.output


def test_script_selection_never_resolves_model_credentials(tmp_path, monkeypatch):
    project, script, _ = scenario(tmp_path)
    ready(monkeypatch)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config())

    def forbidden(_):
        raise AssertionError("Scripted runs must not read live model environment")

    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", forbidden)
    result = CliRunner().invoke(app, [*args(tmp_path / "state", project), "--script", str(script)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["model_requests"] == []


def test_docker_preflight_blocks_live_environment_resolution(tmp_path, monkeypatch):
    project, _, _ = scenario(tmp_path)
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config())
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor", lambda _: {"docker": {"status": "BLOCKED_ENVIRONMENT"}}
    )

    def forbidden(_):
        raise AssertionError("Preflight must run before credential resolution")

    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", forbidden)
    state = tmp_path / "state"
    result = CliRunner().invoke(app, args(state, project))
    assert result.exit_code == 4, result.output
    assert not state.exists()
