"""Offline semantic context coverage with the real wire adapter and SQLite budget ledger."""

import asyncio
import json
import os
from collections import deque
from contextlib import closing

import httpx
import pytest
from test_cli_docker import ready, scenario
from test_cli_live import args as cli_args
from test_cli_live import config as live_config
from test_cli_live import environment
from test_context_views import persist, round_messages
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_live_batch_runner import response
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool, prepare_live_model
from coding_harness.cli.main import app
from coding_harness.context.structured import StructuredSummarizer
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.compaction import SUMMARY_PROMPT, StructuredCompactionRecord
from coding_harness.contracts.errors import ExecutionUncertain, HarnessError
from coding_harness.contracts.history import message_groups
from coding_harness.contracts.types import (
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def setup(
    store, monkeypatch, *, turns=20, tokens=150000, reply=None, window=18000, view_limit=7400
):
    environment(monkeypatch)
    config = live_config(
        model={
            "provider": "openai_compatible",
            "context_window_tokens": window,
            "max_output_tokens": 512,
            "supports_tools": True,
            "output_token_field": "max_completion_tokens",
        },
        context={
            "strategy": "structured_summary",
            "max_input_tokens": view_limit,
            "keep_recent_rounds": 1,
            "summary_max_input_tokens": 2000,
        },
        run={"max_model_turns": turns, "max_total_tokens": tokens, "max_cost_usd": "1"},
    )
    planner = prepare_live_model(config).planner
    run = Application.initialize_run(
        store,
        "Preserve the public unit tests",
        config.run,
        planner.profile.identity_hash,
        content_hash("project"),
        "docker",
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    requests = []

    def respond(request):
        body = json.loads(request.content)
        assert "tools" not in body
        assert body["messages"][0] == {"role": "system", "content": SUMMARY_PROMPT}
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        data = json.loads(body["messages"][1]["content"])
        requests.append(data)
        text = reply(data) if reply else json.dumps(answer(data))
        payloads = [
            {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        ]
        stream = (
            "".join(f"data: {json.dumps(payload)}\n\n" for payload in payloads) + "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(stream.encode()),
        )

    model = OpenAICompatibleModel(
        planner.settings, transport_factory=lambda: httpx.MockTransport(respond)
    )
    summarizer = StructuredSummarizer(store, config.context, model, planner)
    context = BoundedHistoryContext(
        store,
        config.context,
        [],
        "Trusted policy",
        context_window_tokens=window,
        max_output_tokens=512,
        summarizer=summarizer,
    )
    return run.run_id, context, requests


def answer(data):
    return {
        "goal": [{"text": "Preserve public tests", "source_ids": [data["task"][0]["id"]]}],
        "confirmed_facts": [
            {"text": "Read a file", "source_ids": [data["groups"][0][-1]["message_id"]]}
        ],
        "modified_files": [],
        "test_results": [],
        "failed_attempts": [],
        "next_steps": [],
    }


def populate(store, run_id, count=5):
    for number in range(count):
        persist(store, round_messages(run_id, f"fixture {number} " + "a" * 2300))
    return store.messages(run_id)


async def test_structured_summary_batches_and_reuses_without_rewriting(store, monkeypatch):
    run_id, context, requests = setup(store, monkeypatch)
    original = populate(store, run_id)
    original_groups = message_groups(original, run_id)
    view = await context.build(run_id)
    assert len(requests) >= 2
    assert view[0] == original[0] and view[2:] == original_groups[-1]
    assert view[1].content.startswith("UNTRUSTED HISTORICAL MODEL SUMMARY")
    assert message_groups(view, run_id)[-1] == original_groups[-1]
    expected = deque([[m.message_id for m in g] for g in original_groups[1:-1]])
    for index, data in enumerate(requests):
        assert (data["previous_summary"] is None) == (index == 0)
        for group in data["groups"]:
            assert [m["message_id"] for m in group] == expected.popleft()
    assert not expected
    assert original == store.messages(run_id)
    ledger = store.model_requests(run_id)
    assert len(requests) == len(ledger) == store.read_run(run_id).model_turns
    assert all(row.status == "SETTLED" and row.accounted_tokens == 12 for row in ledger)
    records = [
        StructuredCompactionRecord.model_validate(e.payload["record"])
        for e in store.events(run_id)
        if e.kind == "context.compacted"
    ]
    assert records[-1].covered_groups == len(original_groups) - 2
    assert records[-1].usage.cost_usd == "0.000028"
    assert records[-1].previous_record_hash == records[-2].record_hash
    assert await context.build(run_id) == view and len(requests) == len(ledger)
    populate(store, run_id, count=1)
    await context.build(run_id)
    assert len(requests) == len(ledger) + 1
    assert [m["message_id"] for m in requests[-1]["groups"][0]] == [
        m.message_id for m in original_groups[-1]
    ]


@pytest.mark.parametrize("malformation", ["forged_citation", "duplicate_keys", "extra_field"])
async def test_invalid_model_summary_is_settled_as_failed_without_history_change(
    store, monkeypatch, malformation
):
    def invalid(data):
        payload = answer(data)
        if malformation == "forged_citation":
            payload["goal"][0]["source_ids"] = ["not-a-message"]
        elif malformation == "extra_field":
            payload["tools_allowed"] = True
        else:
            return '{"goal": [], ' + json.dumps(payload)[1:]
        return json.dumps(payload)

    run_id, context, requests = setup(store, monkeypatch, reply=invalid)
    original = populate(store, run_id)
    with pytest.raises(HarnessError, match="CONTEXT_SUMMARY_INVALID"):
        await context.build(run_id)
    assert len(requests) == 1 and store.messages(run_id) == original
    (entry,) = store.model_requests(run_id)
    assert entry.status == "FAILED" and entry.accounted_tokens == entry.reservation.tokens
    assert (entry.usage.input_tokens, entry.usage.output_tokens) == (10, 2)
    assert entry.error_code == "CONTEXT_SUMMARY_INVALID"
    assert all(event.kind != "context.compacted" for event in store.events(run_id))


@pytest.mark.parametrize(
    ("limits", "error"),
    [({"turns": 1}, "MODEL_TURN_BUDGET"), ({"tokens": 20000}, "MODEL_TOKEN_BUDGET")],
)
async def test_summary_keeps_resources_for_an_agent_request(store, monkeypatch, limits, error):
    run_id, context, requests = setup(store, monkeypatch, **limits)
    populate(store, run_id)
    with pytest.raises(HarnessError) as caught:
        await context.build(run_id)
    assert caught.value.error.code == error
    assert requests == [] and store.usages(run_id) == [] and store.model_requests(run_id) == []


async def test_short_and_unresolved_history_do_not_dispatch_model_requests(store, monkeypatch):
    run_id, context, requests = setup(store, monkeypatch)
    original = populate(store, run_id, count=1)
    assert await context.build(run_id) == original
    persist(store, round_messages(run_id, "pending")[:1])
    with pytest.raises(ExecutionUncertain, match="CONTEXT_HISTORY_UNRESOLVED"):
        await context.build(run_id)
    assert requests == []


async def test_cancellation_settles_interrupted_summary_reservation(store, monkeypatch):
    run_id, context, _ = setup(store, monkeypatch)
    entered = asyncio.Event()

    class Interrupted:
        async def stream(self, request):
            entered.set()
            await asyncio.Future()
            yield

    context.summarizer.model = Interrupted()
    populate(store, run_id)
    active = asyncio.create_task(context.build(run_id))
    await asyncio.wait_for(entered.wait(), timeout=2)
    active.cancel()
    with pytest.raises(asyncio.CancelledError):
        await active
    (entry,) = store.model_requests(run_id)
    assert entry.status == "FAILED" and entry.error_code == "CONTEXT_SUMMARY_INTERRUPTED"
    assert entry.accounted_tokens == entry.reservation.tokens


@pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader")
@pytest.mark.parametrize("interrupted", [False, True])
def test_cli_dispatches_and_traces_summary_while_preserving_frozen_workflow(
    tmp_path, monkeypatch, interrupted
):
    project, _, _ = scenario(tmp_path)
    original = 'VALUE = "' + "b" * 2850 + '"\n'
    (project / "code.py").write_text(original, encoding="utf-8")
    if interrupted:
        docker = ReopenDocker()
        monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: docker)
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor",
            lambda sandbox: {
                "docker": report()
                .model_copy(update={"image_reference": sandbox.image})
                .model_dump()
            },
        )
    else:
        ready(monkeypatch)
    environment(monkeypatch)
    config = live_config(
        model={
            "provider": "openai_compatible",
            "context_window_tokens": 24000,
            "max_output_tokens": 512,
            "supports_tools": True,
            "output_token_field": "max_completion_tokens",
        },
        context={
            "strategy": "structured_summary",
            "max_input_tokens": 11000,
            "keep_recent_rounds": 1,
            "summary_max_input_tokens": 2000,
        },
        run={"max_model_turns": 20, "max_total_tokens": 100000, "max_cost_usd": "1"},
    )
    monkeypatch.setattr("coding_harness.cli.main.Options.config", lambda _: config)
    agent_requests = []
    summary_requests = []

    def respond(request):
        body = json.loads(request.content)
        if body["messages"][0]["content"] == SUMMARY_PROMPT:
            assert "tools" not in body
            data = json.loads(body["messages"][1]["content"])
            summary_requests.append(data)
            turn = [
                TextDelta(text=json.dumps(answer(data))),
                TurnCompleted(stop_reason=StopReason.END),
            ]
        else:
            agent_requests.append(body)
            turn = (
                _tool("read_file", {"path": "code.py"})
                if len(agent_requests) <= 4
                else [
                    TextDelta(text="Checked the fixture."),
                    TurnCompleted(stop_reason=StopReason.END),
                ]
            )
        return response([event.model_dump() for event in turn])

    monkeypatch.setattr(
        "coding_harness.bootstrap.OpenAICompatibleModel",
        lambda settings: OpenAICompatibleModel(
            settings, transport_factory=lambda: httpx.MockTransport(respond)
        ),
    )
    state = tmp_path / "control"
    if interrupted:

        async def interrupt(*_):
            raise OSError("fixture interrupted before export")

        with monkeypatch.context() as patch:
            patch.setattr(DockerWorkspace, "finalize", interrupt)
            stopped = CliRunner().invoke(app, cli_args(state, project))
        assert stopped.exit_code == 6, (stopped.output, stopped.exception)
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
            (run_id,) = store.db.execute("SELECT run_id FROM runs").fetchone()
            initial_ledger = store.model_requests(run_id)
        observation = reconcile(state, run_id)
        result = continue_run(state, run_id, observation["observation_hash"])
        with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
            assert store.model_requests(run_id) == initial_ledger
    else:
        result = CliRunner().invoke(app, cli_args(state, project))
    assert result.exit_code == 0, (result.output, result.exception)
    output = json.loads(result.stdout)
    assert output["run"]["status"] == "COMPLETED"
    assert output["run"]["model_turns"] == len(agent_requests) + len(summary_requests)
    assert len(summary_requests) >= 1 and len(agent_requests) == 5
    assert output["run"]["final_output"] == "Checked the fixture."
    assert any(
        message["content"].startswith("UNTRUSTED HISTORICAL MODEL SUMMARY")
        for message in agent_requests[-1]["messages"]
        if message["role"] == "assistant"
    )
    assert (project / "code.py").read_text(encoding="utf-8") == original
    trace = CliRunner().invoke(
        app, ["--state-dir", str(state), "trace", output["run"]["run_id"], "--format", "otlp-json"]
    )
    assert trace.exit_code == 0, trace.output
    assert trace.stdout.count('"context_summary"') == len(summary_requests)
    assert "Preserve public tests" not in trace.stdout
