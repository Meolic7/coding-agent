from contextlib import closing
from threading import Event

import pytest
from test_desktop_controls import desktop as desktop_fixture
from test_desktop_controls import wait_state
from test_desktop_preferences import install_chat, send

from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
desktop = desktop_fixture


def sidebar(state):
    return {session["id"]: session["title"] for session in state["sessions"]}


def test_new_chat_title_arrives_after_switch_and_survives_restart(desktop, monkeypatch):
    ui, controller, _ = install_chat(desktop, monkeypatch)
    started, release = Event(), Event()
    first, other = "请检查导入 CSV 后的空白记录。", "把 PDF 的目录移到右边。"
    labels = {first: "修复 CSV 空行导入", other: "调整 PDF 目录布局"}
    requests = []

    def generate(model, opening, recent):
        requests.append(opening)
        if opening == first:
            started.set()
            assert release.wait(6)
        return labels[opening]

    monkeypatch.setattr(controller, "_title_generator", generate)
    try:
        source = send(controller, first)
        sid = source["sessionId"]
        assert started.wait(4) and sidebar(source)[sid] == first
        assert controller.action("open", {"id": sid})["ok"]
        assert controller.action("new")["ok"]
        latest = send(controller, other)
        other_sid = latest["sessionId"]
        assert other_sid != sid
    finally:
        release.set()
    expected = {sid: labels[first], other_sid: labels[other]}
    ready = wait_state(controller, lambda s: sidebar(s) == expected)
    assert ready["sessionId"] == other_sid
    assert ready["messages"][0]["text"] == other
    assert controller.action("open", {"id": sid})["ok"]
    continued = send(controller, "增加一条样例。")
    assert continued["sessionId"] == sid and sidebar(continued) == expected
    assert sorted(requests) == sorted(labels)
    with closing(ui.DesktopController(title_generator=generate)) as reopened:
        assert sidebar(reopened.state()) == expected
        assert reopened.action("open", {"id": other_sid})["ok"]
        assert sidebar(reopened.state()) == expected
    assert sorted(requests) == sorted(labels)


def test_older_history_waits_for_explicit_open(desktop, monkeypatch):
    ui, controller, _ = install_chat(desktop, monkeypatch)
    old, latest = "请把阅读笔记导出成表格。", "整理报表格式。"
    # Simulate two completed runs from an earlier installation with no title cache.
    rid, _, _ = ui.run_desktop_task(controller.project, old, 10000, lambda _: None, "", {})
    other_rid, _, _ = ui.run_desktop_task(controller.project, latest, 10000, lambda _: None, "", {})
    with closing(SQLiteStore.read_only(ui.STATE / "state.sqlite3")) as store:
        sid = store.read_run(rid).session_id
        other_sid = store.read_run(other_rid).session_id
    requests = []

    def generate(model, opening, recent):
        requests.append(opening)
        return "导出阅读笔记"

    with closing(ui.DesktopController(title_generator=generate)) as reopened:
        assert sidebar(reopened.state()) == {sid: old, other_sid: latest}
        assert reopened.action("open", {"id": sid})["ok"]
        ready = wait_state(reopened, lambda s: sidebar(s).get(sid) == "导出阅读笔记")
        assert sidebar(ready)[other_sid] == latest
    assert requests == [old]


def test_deleting_chat_before_title_returns_keeps_it_deleted(desktop, monkeypatch):
    ui, controller, _ = install_chat(desktop, monkeypatch)
    started, release, finished = Event(), Event(), Event()

    def generate(model, opening, recent):
        started.set()
        assert release.wait(6)
        finished.set()
        return "已删除会话的标题"

    monkeypatch.setattr(controller, "_title_generator", generate)
    try:
        sid = send(controller, "解释图表中的图例。")["sessionId"]
        assert started.wait(4)
        assert controller.action("delete", {"id": sid})["ok"]
    finally:
        release.set()
    assert finished.wait(4)
    assert not sidebar(controller.state())
    with closing(ui.DesktopController(title_generator=generate)) as reopened:
        assert not sidebar(reopened.state())


def test_title_failure_keeps_chat_usable_with_original_task(desktop, monkeypatch):
    _, controller, _ = install_chat(desktop, monkeypatch)
    original = "解释为什么要合并重复索引。"

    def generate(model, opening, recent):
        if opening == original:
            raise ConnectionError("synthetic provider failure")
        return "新的任务"

    monkeypatch.setattr(controller, "_title_generator", generate)
    sid = send(controller, original)["sessionId"]
    assert controller.action("new")["ok"]
    new_sid = send(controller, "整理代码。")["sessionId"]
    ready = wait_state(controller, lambda s: sidebar(s).get(new_sid) == "新的任务")
    assert sidebar(ready)[sid] == original
    assert controller.action("open", {"id": sid})["ok"]
    assert controller.state()["messages"][0]["text"] == original
