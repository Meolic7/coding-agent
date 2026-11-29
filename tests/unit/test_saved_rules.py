import sqlite3

import pytest

from coding_harness.memory.saved_rules import SavedRules
from coding_harness.runtime.project_rules import load_saved_rules

pytestmark = pytest.mark.unit


def test_saved_rule_edits_are_scoped_atomic_and_survive_restart(tmp_path):
    rules = SavedRules(tmp_path)
    assert rules.applicable(None) == [] and not rules.path.exists()
    rules.save("A", "project", "原要求", origin="message-A")
    rules.save("A", "project", "原要求")
    (old,) = rules.applicable("A")
    assert not rules.applicable("B")
    with pytest.raises(ValueError):
        rules.save("B", "global", "越界修改", rule_id=old.id, version=old.version)
    rules.save("A", "global", "新要求", rule_id=old.id, version=old.version, origin="correction")
    rules.save("A", "global", "新要求", rule_id=old.id, version=old.version, origin="correction")
    (updated,) = SavedRules(tmp_path).applicable("B")
    assert (updated.id, updated.text, updated.scope, updated.version, updated.origin) == (
        old.id,
        "新要求",
        "global",
        2,
        "correction",
    )
    with pytest.raises(ValueError):
        rules.forget("A", old.id, old.version)
    with pytest.raises(ValueError):
        rules.save("A", "project", "旧窗口中的值", rule_id=old.id, version=old.version)
    rules.save("A", "project", "本项目使用", rule_id=old.id, version=updated.version)
    assert not rules.applicable("B") and not rules.applicable(None)
    rules.forget("A", old.id, updated.version + 1)
    assert not SavedRules(tmp_path).applicable("A")


def test_invalid_rule_does_not_replace_existing_rules_and_read_failure_is_visible(tmp_path):
    rules = SavedRules(tmp_path)
    rules.save(None, "global", "用中文总结。")
    (only,) = rules.applicable(None)
    with pytest.raises(ValueError):
        rules.save(None, "project", "没有项目")
    with pytest.raises(ValueError):
        rules.save(None, "global", " ", rule_id=only.id, version=only.version)
    assert rules.applicable(None) == [only]
    with sqlite3.connect(rules.path) as db:
        db.execute("ALTER TABLE rules RENAME TO unavailable")
    selected, notice = load_saved_rules(tmp_path, "A")
    assert not selected and "读取失败" in notice


def test_suggestions_survive_restart_and_stay_with_their_source(tmp_path):
    rules = SavedRules(tmp_path)
    assert rules.pending("A") is None and not rules.path.exists()
    rules.propose("A", "msg1", "先写测试。")
    rules.propose("A", "msg1", "重复提炼。")
    rules.propose("A", "msg2", "然后总结。")
    assert rules.applicable("project1") == [] and rules.pending("B") is None
    rules = SavedRules(tmp_path)
    first = rules.pending("A")
    assert first["text"] == "先写测试。" and first["origin"] == "msg1"
    with pytest.raises(ValueError):
        rules.dismiss("B", first["id"])
    for sid, origin in [("B", "msg1"), ("A", "msg2")]:
        with pytest.raises(ValueError):
            rules.save(
                "project1",
                "project",
                "越界确认",
                session=sid,
                origin=origin,
                suggestion_id=first["id"],
            )
    assert rules.pending("A") == first and rules.applicable("project1") == []
    rules.dismiss("A", first["id"])
    next_rule = rules.pending("A")
    assert next_rule["text"] == "然后总结。"
    confirm = dict(suggestion_id=next_rule["id"], session="A", origin="msg2")
    rules.save("project1", "project", "最后用中文总结。", **confirm)
    with pytest.raises(ValueError):
        rules.save("project1", "global", "迟到的重复确认", **confirm)
    assert rules.pending("A") is None and rules.applicable("project2") == []
    assert [r.text for r in rules.applicable("project1")] == ["最后用中文总结。"]


def test_failed_replacement_keeps_suggestion_available(tmp_path):
    rules = SavedRules(tmp_path)
    rules.save("A", "project", "旧偏好", origin="first")
    (old,) = rules.applicable("A")
    rules.propose("session", "latest", "新偏好")
    candidate = rules.pending("session")
    confirm = dict(
        rule_id=old.id, origin="latest", suggestion_id=candidate["id"], session="session"
    )
    with pytest.raises(ValueError):
        rules.save("A", "global", "新偏好", version=old.version + 1, **confirm)
    assert rules.pending("session") == candidate and rules.applicable("A") == [old]
    rules.save("A", "global", "新偏好", version=old.version, **confirm)
    assert rules.pending("session") is None
    assert [(r.id, r.text, r.version) for r in rules.applicable("B")] == [(old.id, "新偏好", 2)]
