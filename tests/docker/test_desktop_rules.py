"""Inspect what independent conversations on the real Windows/Docker path send to a model."""

import asyncio
import importlib
from contextlib import closing
from pathlib import Path

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, ContextConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


async def new_chat(case, state, project, task="说明本轮要求", *, inspect_files=False):
    config = Config(
        sandbox=case["runner"].config,
        context=ContextConfig(strategy="evidence_summary", max_input_tokens=30000),
    )
    turns = [[TextDelta(text="收到"), TurnCompleted(stop_reason=StopReason.END)]]
    if inspect_files:
        turns.insert(0, _tool("list_files", {}))
    script = ScriptDefinition(turns=turns)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            task,
            lambda _: None,
            store,
            case["runner"].report,
        )
        model = ScriptedModel(script.turns)
        app.loop.model = model
        try:
            finished = (await app.execute(run.run_id)).run
            assert finished.status == "COMPLETED", finished.error
            assert len(model.requests) == len(turns)
            assert [a.action.tool_name for a in store.attempts(run.run_id)] == (
                ["list_files"] if inspect_files else []
            )
            request = model.requests[0]
            assert all(r.messages[0].content == request.messages[0].content for r in model.requests)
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


async def test_remember_from_desktop_is_scoped_and_corrections_replace_history(
    docker_environment, tmp_path, monkeypatch
):
    state, first = tmp_path / "preferences-state", docker_environment["project"]
    other = tmp_path / "second-project"
    other.mkdir()
    old, new, shared = "交付前运行快速检查。", "交付前运行完整检查。", "用中文写总结。"
    monkeypatch.syspath_prepend(str(SCRIPTS))
    ui = importlib.import_module("deepseek_desktop")
    monkeypatch.setattr(ui, "STATE", state)
    monkeypatch.setenv("HARNESS_DESKTOP_RULES", "1")
    source_sid, _, _ = await new_chat(docker_environment, state, first, old)

    def remember(sid, text, scope, replacement=None):
        with closing(ui.DesktopController()) as desktop:
            assert desktop.action("open", {"id": sid})["ok"]
            binding = dict(session=sid, project=desktop.project)
            before = desktop.action("list_rules", binding)["rules"]
            payload = dict(text=text, scope=scope, origin=desktop.messages[0]["origin"])
            if replacement:
                (target,) = [r for r in before if r["text"] == replacement]
                payload.update(ruleId=target["id"], version=target["version"])
            assert desktop.action("save_rule", binding | payload)["ok"]

    remember(source_sid, old, "project")
    remember(source_sid, shared, "global")
    correction_sid, first_text, old_trace = await new_chat(docker_environment, state, first, new)
    assert correction_sid != source_sid and old in first_text and shared in first_text
    assert any(s.detail.startswith(old) and "版本　1" in s.detail for s in old_trace.steps)
    other_sid, other_text, other_trace = await new_chat(docker_environment, state, other)
    assert other_sid != source_sid and shared in other_text and old not in other_text
    assert all("仅当前项目" not in s.title for s in other_trace.steps)
    remember(correction_sid, new, "project", replacement=old)
    latest_sid, latest_text, latest_trace = await new_chat(
        docker_environment, state, first, inspect_files=True
    )
    assert latest_sid != correction_sid and new in latest_text and old not in latest_text
    assert shared in latest_text
    selected = [s for s in latest_trace.steps if s.title.startswith("本轮规则")]
    rounds = [s.key for s in latest_trace.steps if s.title.endswith("轮模型请求")]
    assert len(rounds) == 2
    assert all(len([s for s in selected if s.parent == tid]) == 2 for tid in rounds)
    assert any(s.detail.startswith(new) and "版本　2" in s.detail for s in selected)
    original = read_trace(state, old_trace.run.run_id)
    assert any(s.detail.startswith(old) and "版本　1" in s.detail for s in original.steps)
    monkeypatch.delenv("HARNESS_DESKTOP_RULES")
    _, cli_text, _ = await new_chat(docker_environment, state, first)
    assert shared not in cli_text and new not in cli_text
