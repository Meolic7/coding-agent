import importlib
import json
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from test_desktop_controls import desktop as desktop_fixture
from test_desktop_controls import wait_state

from coding_harness.contracts.types import Budget, RunStatus, content_hash
from coding_harness.core.application import Application
from coding_harness.memory.saved_rules import SavedRules
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
desktop = desktop_fixture

ANSWER = "先写结论，再列出依据。"


def install_chat(desktop, monkeypatch, before_finish=None):
    ui, controller = desktop

    def simulate(project, task, budget, announce, mode, options):
        with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as store:
            parent = options.get("continue_from")
            run = Application.initialize_run(
                store,
                task,
                Budget(),
                content_hash("simulated"),
                ui.project_identity(Path(project)),
                "simulated",
                parent=store.read_run(parent) if parent else None,
            )
            rid = run.run_id
            store.event(rid, "workspace.prepare_intent", {"source_root_ref": project})
            store.transition(rid, RunStatus.RUNNING)
            announce(rid)
            if before_finish:
                before_finish(store, rid, announce)
            store.transition(rid, RunStatus.COMPLETED, final_output=ANSWER)
        return rid, "", ""

    monkeypatch.setattr(ui, "run_desktop_task", simulate)
    provider = importlib.import_module("preference_extraction").study_services
    return ui, controller, provider


@pytest.fixture
def chat(desktop, monkeypatch):
    return install_chat(desktop, monkeypatch)


def send(controller, text):
    assert controller.action("send", {"text": text})["ok"]
    return wait_state(controller, lambda s: not s["busy"] and s["messages"][-1]["text"] == ANSWER)


def binding(state):
    return {"session": state["sessionId"], "project": state["project"]}


def rules(controller):
    result = controller.action("list_rules", binding(controller.state()))
    assert result["ok"], result
    return [r["text"] for r in result["rules"]]


def test_correction_matches_only_source_project_and_global_rules(chat, monkeypatch, tmp_path):
    ui, controller, provider = chat
    first_dir, other_dir = tmp_path / "project-a", tmp_path / "project-b"
    first_dir.mkdir()
    other_dir.mkdir()
    first_id, other_id = (ui.project_identity(p) for p in (first_dir, other_dir))
    local = "本项目的报告必须用英文撰写。"
    shared = "报告默认用西班牙语撰写。"
    keep = "每份报告附上变更统计。"
    private = "另一个项目的报告用法语撰写。"
    replacement = "本项目的报告用中文撰写。"
    db = SavedRules(ui.STATE)
    db.save(first_id, "project", local)
    db.save(first_id, "project", keep)
    db.save(None, "global", shared)
    db.save(other_id, "project", private)

    compared = []

    def complete(model, messages, *, limit):
        payload = json.loads(messages[-1]["content"])
        candidates = payload["existing_rules"]
        compared.append([(r["scope"], r["text"]) for r in candidates])
        return json.dumps(
            {
                "rule": replacement,
                "conflicts": [r["ref"] for r in candidates if r["text"] in {local, shared}],
            }
        )

    monkeypatch.setattr(provider, "complete", complete)
    controller.choose_directory = lambda _: str(first_dir)
    assert controller.action("choose_project")["ok"]
    source = send(controller, "我改口了，本项目的报告用中文。")
    suggestion = wait_state(controller, lambda s: s["ruleSuggestion"])["ruleSuggestion"]
    assert len(compared) == 1 and set(compared[0]) == {
        ("project", local),
        ("project", keep),
        ("global", shared),
    }
    matches = {r["text"]: r for r in suggestion["conflicts"]}
    assert set(matches) == {local, shared} and suggestion["text"] == replacement
    assert set(rules(controller)) == {local, keep, shared}

    assert controller.action("new")["ok"]
    controller.choose_directory = lambda _: str(other_dir)
    assert controller.action("choose_project")["ok"]
    other = send(controller, "查看当前任务。")
    assert other["ruleSuggestion"] is None and set(rules(controller)) == {shared, private}

    with closing(ui.DesktopController()) as reopened:
        assert reopened.action("open", {"id": source["sessionId"]})["ok"]
        assert reopened.state()["ruleSuggestion"] == suggestion
        selected = matches[local]
        result = reopened.action(
            "save_rule",
            binding(source)
            | {
                "suggestionId": suggestion["id"],
                "origin": suggestion["origin"],
                "ruleId": selected["id"],
                "version": selected["version"],
                "text": replacement,
                "scope": "project",
                "replaceConflicts": [],
            },
        )
        assert result["ok"], result
        assert reopened.state()["ruleSuggestion"] is None
        assert set(rules(reopened)) == {replacement, keep, shared}
        assert reopened.action("open", {"id": other["sessionId"]})["ok"]
        assert set(rules(reopened)) == {shared, private}
    assert len(compared) == 1


@pytest.mark.parametrize("choice", ["project", "global", "dismiss"])
def test_delayed_preference_waits_in_source_chat_for_confirmation(
    chat, monkeypatch, tmp_path, choice
):
    ui, controller, provider = chat
    started, release = Event(), Event()
    requests = []

    def complete(model, messages, *, limit):
        requests.append(json.loads(messages[-1]["content"]))
        started.set()
        assert release.wait(8)
        return json.dumps({"rule": ANSWER})

    monkeypatch.setattr(provider, "complete", complete)
    question = "这份报告按什么顺序写？"
    send(controller, question)
    assert not requests
    try:
        source = send(controller, "以后都这样做")
        sid = source["sessionId"]
        assert started.wait(3)
        assert source["ruleSuggestion"] is None and not rules(controller)
        assert controller.action("new")["ok"]
        other_project = tmp_path / "another-project"
        other_project.mkdir()
        controller.choose_directory = lambda _: str(other_project)
        assert controller.action("choose_project")["ok"]
        other = send(controller, "计算一加一")
        assert other["sessionId"] != sid and other["project"] != source["project"]
    finally:
        release.set()

    store = SavedRules(ui.STATE)
    wait_state(controller, lambda _: store.pending(sid) is not None)
    assert controller.state()["ruleSuggestion"] is None and not rules(controller)
    proposal = store.pending(sid)
    assert not controller.action("dismiss_rule_suggestion", {"session": sid, "id": proposal["id"]})[
        "ok"
    ]
    assert requests == [
        {
            "history": [{"role": "user", "text": question}, {"role": "assistant", "text": ANSWER}],
            "latest_user": "以后都这样做",
        }
    ]

    with closing(ui.DesktopController()) as reopened:
        assert reopened.action("open", {"id": sid})["ok"]
        source = reopened.state()
        assert source["ruleSuggestion"] == proposal
        assert proposal["origin"] == source["messages"][-2]["origin"]
        assert not rules(reopened)
        edited = "回答报告相关问题时，先写结论，再逐项列出依据。"
        if choice == "dismiss":
            result = reopened.action(
                "dismiss_rule_suggestion", {"session": sid, "id": proposal["id"]}
            )
        else:
            result = reopened.action(
                "save_rule",
                binding(source)
                | {
                    "origin": proposal["origin"],
                    "suggestionId": proposal["id"],
                    "scope": choice,
                    "text": edited,
                },
            )
        assert result["ok"], result
        assert reopened.state()["ruleSuggestion"] is None
        assert rules(reopened) == ([] if choice == "dismiss" else [edited])
        assert reopened.action("open", {"id": other["sessionId"]})["ok"]
        assert rules(reopened) == ([edited] if choice == "global" else [])
        assert reopened.action("open", {"id": sid})["ok"]
        assert reopened.state()["ruleSuggestion"] is None
    assert len(requests) == 1


@pytest.mark.parametrize("fail,notice", [(True, "偏好提炼失败"), (False, "未能确定具体偏好")])
def test_unsuccessful_extraction_keeps_chat_usable(chat, monkeypatch, fail, notice):
    _, controller, provider = chat
    requests = []

    def complete(model, messages, *, limit):
        requests.append(messages)
        if fail:
            raise ConnectionError
        return '{"rule":null}'

    monkeypatch.setattr(provider, "complete", complete)
    source = send(controller, "以后都这样做")
    state = wait_state(controller, lambda s: notice in s["notice"])
    assert state["ruleSuggestion"] is None and not rules(controller)
    next_turn = send(controller, "计算二加三")
    assert next_turn["sessionId"] == source["sessionId"]
    assert next_turn["messages"][-2]["text"] == "计算二加三"
    assert len(requests) == 1


def test_retried_steer_can_confirm_preference_before_delivery(desktop, monkeypatch):
    release = Event()
    receipts = []
    requests = []
    task = "拟一个报告大纲"
    steer = "以后都这样做"

    def before_finish(store, rid, announce):
        announce({"run_id": rid, "turn": "turn-1", "phase": "text", "value": ANSWER})
        assert release.wait(8)
        receipts.extend(msg.content for msg in store.pending_instructions(rid))
        assert store.take_instructions(rid)

    _, controller, provider = install_chat(desktop, monkeypatch, before_finish)

    def complete(model, messages, *, limit):
        requests.append(json.loads(messages[-1]["content"]))
        return json.dumps({"rule": ANSWER})

    monkeypatch.setattr(provider, "complete", complete)
    assert controller.action("send", {"text": task})["ok"]
    try:
        live = wait_state(controller, lambda s: s["live"] and s["live"]["text"] == ANSWER)
        data = {"control": live["control"]["id"], "nonce": "a" * 32, "text": steer}
        assert controller.action("steer", data)["ok"]
        assert controller.action("steer", data)["ok"]
        state = wait_state(controller, lambda s: s["ruleSuggestion"])
        assert state["busy"] and not rules(controller)
        proposal = state["ruleSuggestion"]
        result = controller.action(
            "save_rule",
            binding(state)
            | {
                "origin": proposal["origin"],
                "suggestionId": proposal["id"],
                "scope": "project",
                "text": proposal["text"],
            },
        )
        assert result["ok"], result
        assert rules(controller) == [ANSWER]
        assert controller.action("steer", data)["ok"]
    finally:
        release.set()
    done = wait_state(controller, lambda s: not s["busy"] and s["messages"][-1]["text"] == ANSWER)
    assert done["ruleSuggestion"] is None
    assert receipts == [steer]
    assert [
        (m["text"], m["status"]) for m in done["messages"] if m.get("origin") == proposal["origin"]
    ] == [(steer, "补充指令 · 已加入上下文")]
    assert requests == [
        {
            "history": [{"role": "user", "text": task}, {"role": "assistant", "text": ANSWER}],
            "latest_user": steer,
        }
    ]
