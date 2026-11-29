"""Exercise the live-model assembly with real Docker reads of an unapplied parent edit."""

import asyncio
from contextlib import closing

import pytest

from coding_harness.bootstrap import _tool, build_live_run, prepare_live_model
from coding_harness.config import Config
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, Usage, UsageEvent
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_two_readers_see_parent_edit_and_report_in_desktop_trace(
    docker_environment, tmp_path, monkeypatch
):
    env = docker_environment
    config = Config.model_validate(
        {
            "parallel_investigation": True,
            "sandbox": env["runner"].config.model_dump(),
            "run": {"max_total_tokens": 200000},
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 32000,
                "max_output_tokens": 2048,
                "output_token_field": "max_tokens",
                "supports_tools": True,
            },
        }
    )
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_ID", "fixture")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", "fixture")
    questions = ["Read note.txt", "Search for the marker in the workspace"]
    marker = "FIXTURE_MARKER"
    both_started = asyncio.Event()
    started = set()
    primary_requests = []

    def answer(text):
        return [TextDelta(text=text), TurnCompleted(stop_reason=StopReason.END)]

    async def stream(_model, request):
        if request.purpose == "investigation":
            question = request.messages[0].content
            if len(request.messages) == 1:
                assert {tool.name for tool in request.tools} == {
                    "read_file",
                    "search",
                    "list_files",
                }
                started.add(question)
                if len(started) == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), 5)
                events = (
                    _tool("read_file", {"path": "note.txt"})
                    if question == questions[0]
                    else _tool("search", {"query": marker})
                )
            else:
                result = request.messages[-1].tool_result
                assert result.status == "succeeded" and marker in str(result.data)
                events = answer("Found the marker in note.txt.")
        else:
            assert request.purpose == "agent"
            primary_requests.append(request)
            if len(primary_requests) == 1:
                assert "investigate" in {tool.name for tool in request.tools}
                events = _tool(
                    "edit_file", {"path": "note.txt", "operation": "create", "content": marker}
                )
            elif len(primary_requests) == 2:
                events = _tool("investigate", {"questions": questions})
            elif len(primary_requests) == 3:
                findings = request.messages[-1].tool_result.data["investigations"]
                assert [f["report"] for f in findings] == ["Found the marker in note.txt."] * 2
                events = _tool(
                    "edit_file",
                    {"path": "answer.txt", "operation": "create", "content": "confirmed"},
                )
            else:
                events = answer("Done.")
        yield UsageEvent(usage=Usage(input_tokens=32, output_tokens=12, source="provider"))
        for event in events:
            yield event

    monkeypatch.setattr("coding_harness.bootstrap.OpenAICompatibleModel.stream", stream)
    state = tmp_path / "controller"
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, workspace = build_live_run(
            state,
            config,
            prepare_live_model(config),
            env["project"],
            "Check the marker.",
            lambda _: None,
            store,
            env["runner"].report,
        )
        try:
            finished = (await app.execute(run.run_id)).run
            assert finished.status == "COMPLETED", finished.error
            assert (finished.model_turns, finished.tool_calls) == (8, 5)
            assert [a.action.tool_name for a in store.attempts(run.run_id)] == [
                "edit_file",
                "investigate",
                "edit_file",
            ]
            trace = read_trace(state, run.run_id)
            assert trace.accounted == 8 * 44
            parent = next(s for s in trace.steps if s.title == "并行调查")
            helpers = [s for s in trace.steps if s.parent == parent.key]
            assert len(helpers) == 2 and all(s.status == "COMPLETED" for s in helpers)
            for helper, tool in zip(helpers, ["read_file", "search"], strict=True):
                row = next(s for s in trace.steps if s.parent == helper.key and s.title == tool)
                assert (
                    row.status == "SUCCEEDED" and marker in row.detail and "note.txt" in row.detail
                )
            assert not (env["project"] / "note.txt").exists()
            assert not (env["project"] / "answer.txt").exists()
        finally:
            if workspace.ready:
                await workspace.cleanup()
