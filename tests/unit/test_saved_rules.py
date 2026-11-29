import sqlite3
from dataclasses import asdict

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


def test_existing_unmatched_proposal_opens_before_storage_upgrade(tmp_path):
    rules = SavedRules(tmp_path)
    with sqlite3.connect(rules.path) as db:
        db.execute(
            "CREATE TABLE suggestions(id TEXT PRIMARY KEY, session TEXT, origin TEXT, text TEXT)"
        )
        db.execute("INSERT INTO suggestions VALUES('legacy','chat','msg','已有候选')")
    proposal = rules.pending("chat")
    assert proposal == dict(id="legacy", origin="msg", text="已有候选", conflicts=[])
    rules.save(
        "A", "project", proposal["text"], origin="msg", session="chat", suggestion_id="legacy"
    )
    assert rules.pending("chat") is None


@pytest.mark.parametrize("include_global", [False, True])
def test_confirmed_conflicts_merge_only_checked_rules(tmp_path, include_global):
    rules = SavedRules(tmp_path)
    for scope, text in [
        ("global", "旧全局结尾"),
        ("project", "旧项目结尾"),
        ("project", "旧项目签名"),
    ]:
        rules.save("A", scope, text)
    global_rule, main, extra = rules.applicable("A")
    rules.propose("chat", "msg", "新项目结尾", [global_rule, main, extra])
    rules.propose("chat", "msg", "重放的建议")
    pending = SavedRules(tmp_path).pending("chat")
    assert pending["text"] == "新项目结尾"
    assert pending["conflicts"] == [asdict(rule) for rule in (main, extra, global_rule)]
    assert rules.applicable("A") == [global_rule, main, extra]
    selected = [extra, global_rule] if include_global else [extra]
    rules.save(
        "A",
        "project",
        "已确认的新结尾",
        rule_id=main.id,
        version=main.version,
        session="chat",
        origin="msg",
        suggestion_id=pending["id"],
        replace_conflicts=[{"id": r.id, "version": r.version} for r in selected],
    )
    (updated,) = [rule for rule in rules.applicable("A") if rule.scope == "project"]
    assert (updated.id, updated.version, updated.text) == (
        main.id,
        main.version + 1,
        "已确认的新结尾",
    )
    assert rules.applicable("B") == ([] if include_global else [global_rule])
    assert rules.pending("chat") is None
    with sqlite3.connect(rules.path) as db:
        assert db.execute("SELECT count(*) FROM suggestion_conflicts").fetchone()[0] == 0


@pytest.mark.parametrize(
    "failure", ["stale_primary", "stale_extra", "newer_version", "unmatched", "no_consent"]
)
def test_invalid_conflict_rolls_back_entire_confirmation(tmp_path, failure):
    rules = SavedRules(tmp_path)
    for text in ("旧主要格式", "旧日期格式", "旧页脚格式", "保留的语言"):
        rules.save("A", "project", text)
    main, first, last, keep = rules.applicable("A")
    rules.propose("chat", "msg", "新格式", (main, first, last))
    pending = rules.pending("chat")
    if failure in {"stale_primary", "newer_version", "stale_extra"}:
        changed = last if failure == "stale_extra" else main
        rules.save(
            "A", "project", "其他窗口刚保存的版本", rule_id=changed.id, version=changed.version
        )
    before = rules.applicable("A")
    extra = keep if failure == "unmatched" else last
    with pytest.raises(ValueError):
        rules.save(
            "A",
            "project",
            "新格式",
            rule_id=main.id,
            version=main.version + (failure == "newer_version"),
            session="chat",
            origin="msg",
            suggestion_id="" if failure == "no_consent" else pending["id"],
            replace_conflicts=[{"id": x.id, "version": x.version} for x in (first, extra)],
        )
    assert SavedRules(tmp_path).pending("chat") == pending and rules.applicable("A") == before
