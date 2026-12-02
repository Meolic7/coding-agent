"""Minimized incident replays through CLI, HTTP adapter, ledger, export and desktop trace.

Only the provider stream and Docker daemon are substituted. See docs/EVALUATION.md.
"""

import json
from pathlib import Path

import httpx
import pytest
from test_cli_docker import ready
from test_cli_live import args, config, environment
from test_openai_protocol import Bytes, choice, usage, wire
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.runtime.desktop_trace import read_trace

pytestmark = pytest.mark.contract


def edit(arguments, *, input_tokens=10):
    call = {"index": 0, "function": {"name": "edit_file", "arguments": arguments}}
    return Bytes(
        wire(
            choice({"tool_calls": [call]}, "tool_calls"),
            usage(prompt_tokens=input_tokens, total_tokens=input_tokens + 2),
        )
    )


CREATE = json.dumps({"operation": "create", "path": "result.txt", "content": "verified\n"})


@pytest.fixture
def replay(tmp_path, monkeypatch):
    state, project = tmp_path / "state", tmp_path / "project"
    project.mkdir()
    ready(monkeypatch)
    environment(monkeypatch)

    def execute(streams, *, limit=50000, guard=False, expected_exit=0):
        cfg = config(
            run={"max_total_tokens": limit},
            model={
                **config().model.model_dump(),
                "context_window_tokens": 32768,
                "max_input_tokens": 32000,
                "conservative_balance_guard": guard,
            },
        )
        monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: cfg)
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=streams[len(requests) - 1],
            )

        monkeypatch.setattr(
            "coding_harness.bootstrap.OpenAICompatibleModel",
            lambda settings: OpenAICompatibleModel(
                settings, transport_factory=lambda: httpx.MockTransport(respond)
            ),
        )
        result = CliRunner().invoke(app, args(state, project))
        assert result.exit_code == expected_exit, result.output[-2000:]
        summary = json.loads(result.stdout)
        assert len(requests) == len(streams) and all(s.closed for s in streams)
        assert not list(project.iterdir())
        return summary, read_trace(state, summary["run"]["run_id"]), requests

    return execute


def final():
    return Bytes(wire(choice({"content": "Done"}, "stop"), usage()))


def test_invalid_tool_json_repaired_edit_executes_once(replay):
    bad = '{"operation":"create","path":"result.txt","content":\n}'
    summary, trace, requests = replay([edit(bad), edit(CREATE), final()])
    feedback = requests[1]["messages"][-1]
    assert feedback["role"] == "user"
    assert all(
        s in feedback["content"] for s in ["INVALID_TOOL_JSON", "edit_file", "第 2 行，第 1 列"]
    )
    assert [a["status"] for a in summary["attempts"]] == ["SUCCEEDED"]
    assert summary["run"]["status"] == "COMPLETED"
    assert any(s.detail == feedback["content"] for s in trace.steps)
    assert any("重试第 1 轮" in s.title for s in trace.steps)
    assert "+verified" in Path(summary["artifacts"]["patch"]).read_text(encoding="utf-8")


def test_stream_timeouts_without_receipts_release_room_for_retry(replay):
    stalls = [
        Bytes(wire(choice({"content": "partial"}), done=False), failure=httpx.ReadTimeout("replay"))
        for _ in range(2)
    ]
    summary, trace, requests = replay([*stalls, final()], limit=20000)
    ledger = summary["model_requests"]
    assert [r["error_code"] for r in ledger] == ["MODEL_REQUEST_TIMEOUT"] * 2 + [None]
    for record in ledger[:2]:
        receipt = record["usage"]
        assert receipt["input_tokens"] is receipt["output_tokens"] is None
        assert record["accounted_tokens"] == receipt["unconfirmed_estimate"] > 0
    assert trace.tokens.pending == 0 and trace.tokens.confirmed == 12
    assert trace.tokens.uncertain == sum(r["accounted_tokens"] for r in ledger[:2])
    assert trace.tokens.missing_receipts == 2
    assert "读取后续流数据" in "\n".join(s.detail for s in trace.steps)
    assert "MODEL_REQUEST_TIMEOUT" in requests[-1]["messages"][-1]["content"]
    assert summary["run"]["status"] == "COMPLETED"


def test_next_token_reservation_denied_after_edit_preserves_candidate(replay):
    summary, trace, _ = replay(
        [edit(CREATE, input_tokens=9000)], limit=20000, guard=True, expected_exit=5
    )
    run = summary["run"]
    assert run["status"] == "BUDGET_EXCEEDED" and run["error"]["code"] == "MODEL_TOKEN_BUDGET"
    assert "conservative wire bound" in run["error"]["message"]
    assert trace.tokens.confirmed == 9002 and trace.tokens.pending == 0
    assert trace.exported and trace.acceptance.files == [("create", "result.txt")]
    assert summary["verification"] == "NOT_GRADED"
    assert "+verified" in Path(summary["artifacts"]["patch"]).read_text(encoding="utf-8")
