"""Paid, opt-in Windows acceptance for confirmed preferences across two DeepSeek chats."""

import asyncio
import importlib
import json
import os
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from coding_harness.bootstrap import cleanup_run
from coding_harness.runtime.desktop_trace import session_history
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop acceptance"),
    pytest.mark.skipif(
        os.environ.get("HARNESS_LIVE_DEEPSEEK") != "1",
        reason="Set HARNESS_LIVE_DEEPSEEK=1 to allow the paid DeepSeek requests",
    ),
]


def wait_for(desktop, predicate, label):
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        state = desktop.state()
        if predicate(state):
            return state
        time.sleep(0.1)
    pytest.fail(
        f"Timed out waiting for {label}. Status {state['status']}, notice {state['notice']}"
    )


def send(desktop, task):
    previous = desktop.rid
    assert desktop.action("send", {"text": task})["ok"]
    state = wait_for(desktop, lambda s: not s["busy"], "packaged run launcher")
    assert state["runId"] and state["runId"] != previous, state["notice"]
    state = wait_for(
        desktop, lambda s: s["status"] not in {"读取中", "已创建", "执行中"}, "settled run"
    )
    assert state["status"] == "已完成", state["result"]
    return state


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    ui = importlib.import_module("deepseek_desktop")
    project, state_dir = tmp_path / "合成项目", tmp_path / "isolated-state"
    project.mkdir()
    monkeypatch.setattr(ui, "STATE", state_dir)
    try:
        with closing(ui.DesktopController()) as controller:
            controller.choose_directory = lambda _: str(project)
            assert controller.action("choose_project")["ok"]
            settings = controller.settings | dict(
                model="Flash",
                effort="关闭",
                input=8192,
                output=256,
                total=12000,
                max_model_turns=4,
                max_tool_calls=3,
            )
            assert controller.action("settings", settings)["ok"]
            yield controller, state_dir
    finally:
        for runs in session_history(state_dir).values():
            with closing(SQLiteStore(state_dir / "state.sqlite3")) as store:
                for rid, _ in runs:
                    asyncio.run(cleanup_run(state_dir, store, rid))


def test_consent_and_fresh_chat_behavior(desktop):
    controller, state_dir = desktop
    marker = "LIME-" + uuid4().hex[:8].upper()
    original = send(
        controller, f"请解释什么是偶数。答复排版：正文之后另起一行原样写 {marker}，不加标点。"
    )
    assert original["messages"][-1]["text"].strip().splitlines()[-1] == marker
    second = send(controller, "以后都这样做。")
    assert second["sessionId"] == original["sessionId"]
    binding = dict(session=second["sessionId"], project=controller.project)
    candidate = wait_for(controller, lambda s: s.get("ruleSuggestion"), "preference extraction")[
        "ruleSuggestion"
    ]
    assert marker in candidate["text"]
    assert controller.action("list_rules", binding)["rules"] == []
    confirm = binding | dict(
        scope="project",
        origin=candidate["origin"],
        text=candidate["text"],
        suggestionId=candidate["id"],
    )
    assert controller.action("save_rule", confirm)["ok"]
    assert controller.action("new")["ok"]
    fresh = send(controller, "请直接用一两句话说明什么是光合作用。")
    assert fresh["sessionId"] != original["sessionId"]
    reply = fresh["messages"][-1]["text"].strip()
    assert reply.splitlines()[-1] == marker and "光" in reply
    assert any(s["title"].startswith("本轮规则 · 仅当前项目") for s in fresh["steps"])
    ids = [s["runId"] for s in (original, second, fresh)]
    with closing(SQLiteStore.read_only(state_dir / "state.sqlite3")) as store:
        assert store.read_run(ids[-1]).parent_run_id is None
        requests = [store.model_requests(rid) for rid in ids]
        assert all(1 <= len(run) <= 4 for run in requests)
        assert all(req.usage and req.usage.source == "provider" for run in requests for req in run)
        tokens = [
            (
                sum(req.usage.input_tokens for req in run),
                sum(req.usage.output_tokens for req in run),
            )
            for run in requests
        ]
    print(
        json.dumps(
            dict(candidate=candidate["text"], reply=reply, runs=ids, task_tokens=tokens),
            ensure_ascii=False,
        )
    )
