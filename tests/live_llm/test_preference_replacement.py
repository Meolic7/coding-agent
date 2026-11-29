"""Paid desktop acceptance for finding the old preference and replacing it after consent."""

import json
from contextlib import closing
from uuid import uuid4

from test_preference_recall import desktop as desktop_fixture
from test_preference_recall import pytestmark as paid_windows_marks
from test_preference_recall import send, wait_for

from coding_harness.state.sqlite import SQLiteStore

desktop = desktop_fixture
pytestmark = paid_windows_marks


def test_deepseek_finds_conflict_and_fresh_chat_uses_replacement(desktop):
    controller, state_dir = desktop
    old = "ORBIT-" + uuid4().hex[:8].upper()
    new = "CEDAR-" + uuid4().hex[:8].upper()
    footer = f"每次回答结束后，最后一行只写 {old}，不加标点。"
    compatible = "回答正文使用简体中文。"
    project = dict(session=None, project=controller.project)
    for text in (compatible, footer):
        assert controller.action("save_rule", project | dict(text=text, scope="project"))["ok"]
    existing = controller.action("list_rules", project)["rules"]
    target = next(rule for rule in existing if rule["text"] == footer)
    keep = next(rule for rule in existing if rule["text"] == compatible)

    before = send(controller, "请简短解释什么是蒸发。")
    assert before["messages"][-1]["text"].strip().splitlines()[-1] == old
    correction = send(controller, f"我改主意了，以后回答的末行只写 {new}，不加标点。")
    assert correction["sessionId"] == before["sessionId"]
    binding = project | dict(session=correction["sessionId"])
    proposal_state = wait_for(
        controller,
        lambda s: s.get("ruleSuggestion") or "失败" in s["notice"] or "未能确定" in s["notice"],
        "semantic conflict detection",
    )
    proposal = proposal_state["ruleSuggestion"]
    assert proposal, proposal_state["notice"]
    assert new in proposal["text"] and old not in proposal["text"], proposal["text"]
    (match,) = proposal["conflicts"]
    assert all(match[k] == target[k] for k in ("id", "scope", "text", "version"))
    assert controller.action("list_rules", binding)["rules"] == existing

    confirm = binding | dict(
        origin=proposal["origin"],
        text=proposal["text"],
        suggestionId=proposal["id"],
        ruleId=match["id"],
        version=match["version"],
        scope=match["scope"],
        replaceConflicts=[],
    )
    result = controller.action("save_rule", confirm)
    assert result["ok"], result
    updated = controller.action("list_rules", binding)["rules"]
    revised = target | dict(
        text=proposal["text"], origin=proposal["origin"], version=target["version"] + 1
    )
    assert len(updated) == 2 and revised in updated and keep in updated
    assert controller.action("new")["ok"]
    fresh = send(controller, "请简短解释为什么会有昼夜交替。")
    assert fresh["sessionId"] != correction["sessionId"]
    reply = fresh["messages"][-1]["text"].strip()
    assert "自转" in reply and reply.splitlines()[-1] == new and old not in reply, reply

    rule_steps = [s for s in fresh["steps"] if s["title"].startswith("本轮规则")]
    details = [
        controller.action("detail", {"id": fresh["runId"], "key": step["key"]})["text"]
        for step in rule_steps
    ]
    assert any(
        d.startswith(revised["text"]) and f"版本　{revised['version']}" in d and revised["id"] in d
        for d in details
    )
    assert any(d.startswith(compatible) for d in details)
    assert all(old not in d for d in details)
    ids = [s["runId"] for s in (before, correction, fresh)]
    with closing(SQLiteStore.read_only(state_dir / "state.sqlite3")) as store:
        assert store.read_run(ids[-1]).parent_run_id is None
        # Inspect the actual task message, including the immutable rules bound before dispatch.
        initial = store.messages(ids[-1])[0].content
        assert revised["text"] in initial and old not in initial
        requests = [store.model_requests(rid) for rid in ids]
        assert all(run and all(r.usage.source == "provider" for r in run) for run in requests)
        tokens = [
            (sum(r.usage.input_tokens for r in run), sum(r.usage.output_tokens for r in run))
            for run in requests
        ]
    print(
        json.dumps(
            dict(old=old, candidate=proposal["text"], reply=reply, runs=ids, task_tokens=tokens),
            ensure_ascii=False,
        )
    )
