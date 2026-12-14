"""Retention boundaries and deletion safeguards, with no external resources involved."""

import sqlite3
from datetime import timedelta

import pytest

from coding_harness.contracts.types import Budget, Run, RunStatus, Session, new_id, utc_now
from coding_harness.state import trash
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.unit


def create(store: SQLiteStore) -> Run:
    session = Session(session_id=new_id("session"), project_id="a" * 64)
    run = Run(
        run_id=new_id("run"),
        session_id=session.session_id,
        task_text="hello",
        budget=Budget(),
        model_config_hash="b" * 64,
        execution_mode="simulated",
        status=RunStatus.COMPLETED,
    )
    store.create_session(session)
    store.create_run(run)
    return run


def test_grace_for_legacy_deletion_is_granted_once(
    store: SQLiteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = create(store)
    session = store.read_session(run.session_id)
    now = utc_now()
    old = now - timedelta(days=30)
    with store.transaction():
        store.save_session(session.model_copy(update={"deleted_at": old}))
    monkeypatch.setattr(trash, "utc_now", lambda: now)
    (entry,) = trash.entries(store)
    assert entry.deleted_at == old and entry.expires_at == now + timedelta(days=7)
    monkeypatch.setattr(trash, "utc_now", lambda: now + timedelta(days=6))
    assert trash.entries(store) == [entry]
    trash.restore(store, session.session_id, old.isoformat())
    assert store.read_session(session.session_id) == session


def test_expiry_is_exact_and_no_early_automatic_purge(
    store: SQLiteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = create(store).session_id
    store.delete_session(sid)
    (row,) = trash.entries(store)
    stamp = row.deleted_at.isoformat()
    expected = trash.resources(store, sid, stamp)
    monkeypatch.setattr(trash, "utc_now", lambda: row.expires_at - timedelta(microseconds=1))
    with pytest.raises(ValueError):
        trash.begin_purge(store, sid, stamp, expected, automatic=True)
    monkeypatch.setattr(trash, "utc_now", lambda: row.expires_at)
    with pytest.raises(ValueError, match="保留期"):
        trash.restore(store, sid, stamp)
    trash.begin_purge(store, sid, stamp, expected, automatic=True)
    with pytest.raises(ValueError):
        store.delete_session(sid)
    assert trash.entries(store)[0].purging


@pytest.mark.parametrize("link", ["parent", "approval", "memory", "version", "evaluation"])
def test_external_references_block_purge_before_side_effects(store: SQLiteStore, link: str) -> None:
    run = create(store)
    other = create(store)
    sid = run.session_id
    store.delete_session(sid)
    (row,) = trash.entries(store)
    stamp = row.deleted_at.isoformat()
    owned = trash.resources(store, sid, stamp)
    if link == "parent":
        store.db.execute(
            "UPDATE runs SET data=json_set(data,'$.parent_run_id',?) WHERE run_id=?",
            (run.run_id, other.run_id),
        )
    elif link == "approval":
        store.db.execute(
            "INSERT INTO apply_operations VALUES(?,?,?,?,?)",
            (new_id("apply"), run.run_id, "p", "h", '{"status":"APPLYING"}'),
        )
    elif link == "memory":
        store.db.execute(
            "INSERT INTO tool_attempts VALUES(NULL,'attempt',?,'tc','{}')", (run.run_id,)
        )
        store.db.execute("INSERT INTO memories VALUES('m','p',?,'attempt','{}')", (run.run_id,))
    elif link == "version":
        store.event(run.run_id, "version_cleanup.prepared", {"cleanup_id": "v1"})
    else:
        store.db.execute("INSERT INTO evaluation_plans VALUES('plan','{}')")
        store.db.execute(
            "INSERT INTO evaluation_bindings VALUES('plan','trial','agent',?,?,'{}')",
            (run.run_id, sid),
        )
    with pytest.raises(ValueError):
        trash.begin_purge(store, sid, stamp, owned, automatic=False)
    assert not store.read_session(sid).purge_started_at
    assert store.read_run(run.run_id) == run


def test_delete_sql_rolls_back_on_failure(store: SQLiteStore) -> None:
    run = create(store)
    sid = run.session_id
    store.delete_session(sid)
    (row,) = trash.entries(store)
    stamp = row.deleted_at.isoformat()
    owned = trash.resources(store, sid, stamp)
    trash.begin_purge(store, sid, stamp, owned, automatic=False)
    store.db.execute(
        "CREATE TRIGGER refuse BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT, 'blocked'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        trash.finish_purge(store, sid, stamp, owned)
    assert store.read_session(sid).purge_started_at
    assert store.events(run.run_id)
    store.db.execute("DROP TRIGGER refuse")
    trash.finish_purge(store, sid, stamp, owned)
    assert not trash.entries(store)
