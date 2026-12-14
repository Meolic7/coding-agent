"""Exercise real desktop actions, files, state and locks with an offline model."""

import importlib
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.memory.saved_rules import SavedRules
from coding_harness.runtime.desktop_titles import DesktopTitles
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
desktop = importlib.import_module("test_desktop_controls").desktop
chat = importlib.import_module("test_desktop_preferences")


def recycle(controller: Any, sid: str) -> dict[str, Any]:
    assert controller.action("delete", {"id": sid})["ok"]
    assert sid not in controller.sessions
    result = controller.action("trash_list")
    assert result["ok"], result
    (row,) = [r for r in result["trash"]["items"] if r["id"] == sid]
    return dict(row)


def test_restore_after_restart_continue_and_stale_confirmation(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, controller, _ = chat.install_chat(desktop, monkeypatch)
    sid = chat.send(controller, "first request")["sessionId"]
    titles = DesktopTitles(ui.STATE)
    token = titles.claim(sid)
    assert token and titles.finish(sid, token, "历史对话")
    row = recycle(controller, sid)
    assert row["title"] == "历史对话" and row["runs"] == 1
    assert datetime.fromisoformat(row["expiresAt"]) - datetime.fromisoformat(
        row["deletedAt"]
    ) == timedelta(days=7)
    with closing(ui.DesktopController()) as other:
        assert not other.sessions
        assert other.action("trash_restore", row)["ok"]
        assert other.sid == sid and other.messages[0]["text"] == "first request"
        assert not other.action("trash_purge", row)["ok"]
        assert chat.send(other, "follow up")["sessionId"] == sid
        next_row = recycle(other, sid)
        assert next_row["runs"] == 2
        for name in ("trash_restore", "trash_purge"):
            assert not controller.action(name, row)["ok"]
        assert other.action("trash_restore", next_row)["ok"]
        assert other.messages[2]["text"] == "follow up"


def test_purge_only_owned_resources_and_keep_confirmed_rules(
    desktop: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ui, c, _ = chat.install_chat(desktop, monkeypatch)
    original = tmp_path / "user.txt"
    original.write_text("host")
    sid = chat.send(c, "first")["sessionId"]
    chat.send(c, "second")
    ids = [rid for rid, _ in c.sessions[sid]]
    assert c.action("new")["ok"]
    other = chat.send(c, "other chat")["sessionId"]
    keep = c.rid
    for rid in [*ids, keep]:
        for d in [ui.STATE / rid / "artifacts", ui.STATE / "runs" / rid / "changes"]:
            d.mkdir(parents=True)
            (d / "test.txt").write_text("pending")
    rules = SavedRules(ui.STATE)
    rules.save(None, "global", "全局规则")
    rules.save(ui.project_identity(tmp_path), "project", "项目规则")
    rules.propose(sid, "origin1", "会话草稿", rules.applicable(None))
    rules.propose(other, "origin2", "其他草稿")
    ledger = ExperienceStore(ui.STATE, ui.project_identity(tmp_path))
    ledger.configure(ledger.settings().version, True, True)
    experience = importlib.import_module("test_desktop_experience")
    with monkeypatch.context() as m:
        sources = iter([ids[0], keep])
        original_id = experience.new_id
        m.setattr(
            experience,
            "new_id",
            lambda prefix: next(sources) if prefix == "run" else original_id(prefix),
        )
        experience.seed(ui.STATE, tmp_path, "first test", "second test")
    ledger.configure(ledger.settings().version, True, False)
    assert c.action("open", {"id": sid})["ok"]
    row = recycle(c, sid)
    assert rules.pending(sid)
    assert c.sid == other
    result = c.action("trash_purge", row | {"path": str(tmp_path), "runs": [keep]})
    assert result["ok"] and not result["trash"]["items"], result
    assert not rules.pending(sid) and rules.pending(other)
    settings, observations = ledger.inspect(manage=True)
    assert not settings.project_enabled and [o.source for o in observations] == [keep]
    assert len(rules.applicable(ui.project_identity(tmp_path))) == 2
    assert c.sid == other and c.rid == keep and original.read_text() == "host"
    with closing(SQLiteStore.read_only(ui.STATE / "state.sqlite3")) as store:
        assert store.read_run(keep).task_text == "other chat"
        assert store.messages(keep)
        assert not store.db.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(KeyError):
            store.read_session(sid)
        for rid in ids:
            assert not (ui.STATE / rid).exists() and not (ui.STATE / "runs" / rid).exists()
            assert not store.events(rid) and not store.messages(rid)
            with pytest.raises(KeyError):
                store.read_run(rid)
    assert (ui.STATE / keep / "artifacts/test.txt").read_text() == "pending"
    assert (ui.STATE / "runs" / keep / "changes/test.txt").read_text() == "pending"


def test_busy_or_blocked_run_cannot_purge(desktop: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    ui, c, _ = chat.install_chat(desktop, monkeypatch)
    sid = chat.send(c, "request")["sessionId"]
    rid = c.rid
    row = recycle(c, sid)
    with run_lock(ui.STATE / "locks", rid):
        assert not c.action("trash_purge", row)["ok"]
    with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as store:
        store.event(rid, "run.checkpoint_origin", {})
    assert not c.action("trash_purge", row)["ok"]
    assert c.action("trash_restore", row)["ok"]


def test_partial_purge_is_retryable_after_restart(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, c, _ = chat.install_chat(desktop, monkeypatch)
    sid = chat.send(c, "interrupted cleanup")["sessionId"]
    rid = c.rid
    data = ui.STATE / "runs" / rid
    data.mkdir(parents=True)
    row = recycle(c, sid)
    module = importlib.import_module("desktop_trash")
    with monkeypatch.context() as m:
        m.setattr(
            module,
            "cleanup_session_docker",
            AsyncMock(side_effect=ValueError("Docker unavailable")),
        )
        assert "Docker" in c.action("trash_purge", row)["error"]
    assert data.exists()
    with closing(ui.DesktopController()) as other:
        assert not other.action("trash_restore", row)["ok"]
        assert other.action("trash_list")["trash"]["items"][0]["purging"]
        with monkeypatch.context() as m:

            def fail(*args: object) -> None:
                raise sqlite3.OperationalError("locked")

            m.setattr(module.trash, "finish_purge", fail)
            assert not other.action("trash_purge", row)["ok"]
        assert not data.exists()
        assert not other.action("trash_restore", row)["ok"]
        assert other.action("trash_purge", row)["ok"]
        assert not other.action("trash_list")["trash"]["items"]


def test_expiration_sweep_skips_newer_and_blocked_sessions(
    desktop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, c, _ = chat.install_chat(desktop, monkeypatch)
    rows = []
    for task in ("old", "blocked", "newer"):
        sid = chat.send(c, task)["sessionId"]
        rows.append(recycle(c, sid))
    with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as s:
        (rid,) = s.db.execute(
            "SELECT run_id FROM runs WHERE session_id=?", (rows[1]["id"],)
        ).fetchone()
        s.event(rid, "run.registered_trial", {})
    now = datetime.fromisoformat(rows[1]["expiresAt"])
    for module in ("desktop_trash", "coding_harness.state.trash"):
        monkeypatch.setattr(module + ".utc_now", lambda: now)
    assert not c.action("trash_restore", rows[0])["ok"]
    c.trash.sweep()
    left = c.action("trash_list")["trash"]["items"]
    assert {i["id"] for i in left} == {r["id"] for r in rows[1:]}
    assert c.action("trash_restore", rows[2])["ok"]


def test_untrusted_run_directory_is_never_followed(
    desktop: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ui, c, _ = chat.install_chat(desktop, monkeypatch)
    sid = chat.send(c, "link")["sessionId"]
    path = ui.STATE / c.rid
    row = recycle(c, sid)
    original = tmp_path / "host.txt"
    original.write_text("safe")
    try:
        path.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        path.write_text("unexpected file")
    assert not c.action("trash_purge", row)["ok"]
    assert original.read_text() == "safe"
    assert c.action("trash_restore", row)["ok"]
