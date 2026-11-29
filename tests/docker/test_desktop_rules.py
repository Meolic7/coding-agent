"""Inspect what independent conversations on the real Windows/Docker path send to a model."""

import asyncio
from contextlib import closing

import pytest

from coding_harness.bootstrap import build_docker_run
from coding_harness.config import Config, ContextConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def new_chat(case, state, project):
    config = Config(
        sandbox=case["runner"].config,
        context=ContextConfig(strategy="evidence_summary", max_input_tokens=30000),
    )
    script = ScriptDefinition(
        turns=[[TextDelta(text="收到"), TurnCompleted(stop_reason=StopReason.END)]]
    )
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            "说明本轮要求",
            lambda _: None,
            store,
            case["runner"].report,
        )
        model = ScriptedModel(script.turns)
        app.loop.model = model
        try:
            finished = (await app.execute(run.run_id)).run
            assert finished.status == "COMPLETED", finished.error
            assert len(model.requests) == 1 and not store.attempts(run.run_id)
            request = model.requests[0]
            return (
                run.session_id,
                request.messages[0].content,
                await asyncio.to_thread(read_trace, state, run.run_id),
            )
        finally:
            if workspace.ready:
                await workspace.cleanup()


async def test_new_chats_read_only_their_current_root_agents_file(docker_environment, tmp_path):
    state, first = tmp_path / "rules-state", docker_environment["project"]
    other = tmp_path / "另一个项目"
    other.mkdir()
    (first / "AGENTS.md").write_text("用中文说明改动。", encoding="utf-8-sig")
    (other / "AGENTS.md").write_text("Use English for summaries.", encoding="utf-16")
    sid, text, trace = await new_chat(docker_environment, state, first)
    assert "用中文说明改动。" in text and "Use English" not in text
    (entry,) = [s for s in trace.steps if s.title == "本轮规则 · AGENTS.md"]
    assert entry.parent.startswith("turn_") and entry.detail == "用中文说明改动。"
    other_sid, other_text, _ = await new_chat(docker_environment, state, other)
    assert sid != other_sid and "Use English" in other_text and "用中文" not in other_text
    (first / "AGENTS.md").write_text("提交前运行格式检查。", encoding="utf-8")
    new_sid, new_text, _ = await new_chat(docker_environment, state, first)
    assert new_sid != sid and "提交前运行格式检查。" in new_text and "用中文" not in new_text
