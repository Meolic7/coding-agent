import asyncio
import importlib
import time
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest

from coding_harness.bootstrap import build_demo
from coding_harness.config import Config
from coding_harness.contracts.types import (
    Budget,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    ui = importlib.import_module("deepseek_desktop")
    monkeypatch.setattr(ui, "STATE", tmp_path / "state")
    controller = ui.DesktopController()
    controller.project = str(tmp_path)
    yield ui, controller
    controller.close()


def wait_state(controller, predicate):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        state = controller.state()
        if predicate(state):
            return state
        time.sleep(0.02)
    pytest.fail(f"Desktop did not reach expected state: {state['notice']}")


@pytest.mark.parametrize("during_model", [False, True])
def test_stop_before_announcement_or_during_model(desktop, monkeypatch, during_model):
    ui, controller = desktop
    announce_allowed, model_started = Event(), Event()

    class Waiting:
        async def stream(self, request):
            model_started.set()
            await asyncio.sleep(5)
            yield TurnCompleted(stop_reason=StopReason.END)

    def launch(project, task, budget, announce, *, model_options):
        assert announce_allowed.wait(5)
        with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as store:
            app, _ = build_demo(ui.STATE, Config(), "success", lambda _: None, store)
            app.loop.model = Waiting()
            run = app.create_demo(task, Budget(), content_hash("test"))
            announce(run.run_id)
            asyncio.run(app.execute(run.run_id))
            return run.run_id, ""

    monkeypatch.setattr(ui, "launch_task", launch)
    assert controller.action("send", {"text": "运行"})["ok"]
    ticket = controller.state()["control"]["id"]
    try:
        if during_model:
            announce_allowed.set()
            assert model_started.wait(5)
        assert controller.action("set_panel", {"key": "hideTrace", "value": True})["ok"]
        assert controller.state()["control"]["id"] == ticket
        assert not controller.action("stop", {"control": "stale"})["ok"]
        assert controller.action("stop", {"control": ticket})["ok"]
    finally:
        announce_allowed.set()
    state = wait_state(controller, lambda s: not s["busy"] and s["status"] == "已取消")
    assert not state["control"] and model_started.is_set() == during_model
    assert state["usage"]["turns"] == int(during_model)
    assert state["acceptance"]["simulated"] and state["acceptance"]["unverified"]
    assert {"用户请求停止", "执行器停止确认"} <= {s["title"] for s in state["steps"]}
    assert not controller.action("stop", {"control": ticket})["ok"]


def test_steer_while_model_is_finishing(desktop, monkeypatch):
    ui, controller = desktop
    started, release = Event(), Event()
    requests = []

    class TwoAnswers:
        async def stream(self, request):
            requests.append(request)
            if len(requests) == 1:
                started.set()
                assert await asyncio.to_thread(release.wait, 5)
            yield TextDelta(text="first" if len(requests) == 1 else "updated")
            yield TurnCompleted(stop_reason=StopReason.END)

    def launch(project, task, budget, announce, *, model_options):
        with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as store:
            app, _ = build_demo(ui.STATE, Config(), "success", lambda _: None, store)
            app.loop.model = TwoAnswers()
            run = app.create_demo(task, Budget(), content_hash("test"))
            announce(run.run_id)
            asyncio.run(app.execute(run.run_id))
            return run.run_id, ""

    monkeypatch.setattr(ui, "launch_task", launch)
    assert controller.action("send", {"text": "阅读代码"})["ok"]
    try:
        assert started.wait(5)
        state = wait_state(controller, lambda s: s["control"]["canSteer"])
        base = {"control": state["control"]["id"], "nonce": "a" * 32, "text": "请用中文"}
        assert controller.action("steer", base)["ok"]
        assert controller.action("steer", base)["ok"]
        assert controller.action("steer", base | {"nonce": "b" * 32, "text": "附文件名"})["ok"]
        assert not controller.action("steer", base | {"text": "另一条"})["ok"]
        wait_state(
            controller, lambda s: any(m["status"].endswith("等待送达") for m in s["messages"])
        )
    finally:
        release.set()
    state = wait_state(controller, lambda s: s["status"] == "已完成" and not s["busy"])
    assert [m.content for m in requests[1].messages[-2:]] == ["请用中文", "附文件名"]
    assert [m["text"] for m in state["messages"]] == ["阅读代码", "请用中文", "附文件名", "updated"]
    assert [s["status"] for s in state["steps"] if s["title"] == "补充指令"] == [
        "已排队",
        "已排队",
        "已加入上下文",
        "已加入上下文",
    ]
