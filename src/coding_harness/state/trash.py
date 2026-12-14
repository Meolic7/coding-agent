"""Session-level recycling and permanent deletion in the desktop control ledger."""

import re
from dataclasses import dataclass
from datetime import datetime

from coding_harness.contracts.types import Run, RunStatus, Session, utc_now
from coding_harness.state.sqlite import TRASH_RETENTION, SQLiteStore

_STALE = "回收站记录已变化，请刷新后重试。"
_RUNS = "(SELECT run_id FROM runs WHERE session_id=?)"
_FINISHED = {
    RunStatus.COMPLETED,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.BUDGET_EXCEEDED,
    RunStatus.RECOVERY_REQUIRED,
}


@dataclass(frozen=True)
class TrashEntry:
    session_id: str
    title: str
    deleted_at: datetime
    expires_at: datetime
    runs: int
    purging: bool


@dataclass(frozen=True)
class Resources:
    project_id: str
    runs: tuple[str, ...]
    applies: tuple[str, ...]
    rollbacks: tuple[str, ...]


def entries(store: SQLiteStore) -> list[TrashEntry]:
    # Earlier releases hid sessions indefinitely. Start their grace period on upgrade.
    legacy = (
        "SELECT session_id FROM sessions WHERE json_extract(data,'$.deleted_at') IS NOT NULL "
        "AND json_extract(data,'$.purge_after') IS NULL"
    )
    if store.db.execute(legacy).fetchone():
        with store.transaction():
            deadline = utc_now() + TRASH_RETENTION
            for (sid,) in store.db.execute(legacy).fetchall():
                session = store.read_session(sid)
                if session.session_id != sid:
                    raise ValueError(_STALE)
                store.save_session(session.model_copy(update={"purge_after": deadline}))
    rows = store.db.execute(
        "SELECT s.session_id,s.data,count(*),substr(json_extract(r.data,'$.task_text'),1,80),"
        "min(r.rowid) FROM sessions s JOIN runs r ON r.session_id=s.session_id "
        "WHERE json_extract(s.data,'$.deleted_at') IS NOT NULL "
        "GROUP BY s.session_id ORDER BY json_extract(s.data,'$.deleted_at') DESC"
    )
    results = []
    for sid, raw, count, task, _ in rows:
        session = Session.model_validate_json(raw)
        if session.session_id != sid or not session.deleted_at or not session.purge_after:
            raise ValueError(_STALE)
        results.append(
            TrashEntry(
                sid,
                " ".join(task.split()) or "未命名会话",
                session.deleted_at,
                session.purge_after,
                count,
                session.purge_started_at is not None,
            )
        )
    return results


def _deleted(store: SQLiteStore, sid: str, stamp: str) -> Session:
    try:
        session = store.read_session(sid)
    except KeyError:
        raise ValueError(_STALE) from None
    if (
        session.session_id != sid
        or not session.deleted_at
        or not session.purge_after
        or session.deleted_at.isoformat() != stamp
    ):
        raise ValueError(_STALE)
    return session


def restore(store: SQLiteStore, sid: str, stamp: str) -> None:
    with store.transaction():
        session = _deleted(store, sid, stamp)
        if session.purge_started_at:
            raise ValueError("彻底删除已开始，无法恢复。请重试清理。")
        if not session.purge_after or utc_now() >= session.purge_after:
            raise ValueError("会话已超过 7 天保留期，无法恢复。")
        store.save_session(session.model_copy(update={"deleted_at": None, "purge_after": None}))


def _operations(store: SQLiteStore, sid: str, *, rollback: bool) -> tuple[str, ...]:
    if rollback:
        table, key = "rollback_operations", "rollback_id"
        settled = {"ROLLED_BACK", "ROLLBACK_CONFLICT", "ROLLBACK_CANCELLED"}
    else:
        table, key = "apply_operations", "operation_id"
        settled = {"APPLIED", "CONFLICT", "CANCELLED"}
    rows = store.db.execute(
        f"SELECT {key},json_extract(data,'$.status'),json_extract(data,'$.files_written') "
        f"FROM {table} WHERE source_run_id IN {_RUNS} ORDER BY {key}",
        (sid,),
    )
    ids = []
    for oid, status, writes in rows:
        if status not in settled or (status.endswith("CANCELLED") and writes != 0):
            raise ValueError("会话仍有待处理的写回或回滚操作，请先完成或取消该操作。")
        ids.append(oid)
    return tuple(ids)


def resources(store: SQLiteStore, sid: str, stamp: str) -> Resources:
    """Enumerate from the authoritative database, never from a browser-supplied path."""
    session = _deleted(store, sid, stamp)
    ids = []
    for rid, raw in store.db.execute(
        "SELECT run_id,data FROM runs WHERE session_id=? ORDER BY run_id", (sid,)
    ):
        run = Run.model_validate_json(raw)
        if (
            not re.fullmatch("run_[a-f0-9]{32}", rid)
            or run.run_id != rid
            or run.session_id != sid
            or run.status not in _FINISHED
            or run.purpose != "agent"
        ):
            raise ValueError("会话仍有任务运行或无法核实任务归属。")
        ids.append(rid)
    if not ids:
        raise ValueError(_STALE)
    db = store.db
    if (
        db.execute(
            f"SELECT 1 FROM evaluation_bindings WHERE session_id=? OR run_id IN {_RUNS} LIMIT 1",
            (sid, sid),
        ).fetchone()
        or db.execute(
            f"SELECT 1 FROM events WHERE run_id IN {_RUNS} AND json_extract(data,'$.kind') IN "
            "('run.registered_trial','run.checkpoint_origin','recovery.checkpoint_restarted') "
            "LIMIT 1",
            (sid,),
        ).fetchone()
        or db.execute(
            f"SELECT 1 FROM runs WHERE session_id<>? AND json_extract(data,'$.parent_run_id') IN "
            f"{_RUNS} LIMIT 1",
            (sid, sid),
        ).fetchone()
    ):
        raise ValueError("评测或其他会话仍引用这些运行，已保留。")
    if db.execute(
        f"SELECT 1 FROM memories WHERE source_run_id IN {_RUNS} OR source_attempt_id IN "
        f"(SELECT attempt_id FROM tool_attempts WHERE run_id IN {_RUNS}) LIMIT 1",
        (sid, sid),
    ).fetchone():
        raise ValueError("项目记忆仍在引用此会话的原始证据，请先处理关联记忆。")
    if db.execute(
        "SELECT json_extract(data,'$.payload.cleanup_id') FROM events "
        f"WHERE run_id IN {_RUNS} AND json_extract(data,'$.kind')='version_cleanup.prepared' "
        "EXCEPT SELECT json_extract(data,'$.payload.cleanup_id') FROM events "
        f"WHERE run_id IN {_RUNS} AND json_extract(data,'$.kind')='version_cleanup.finished'",
        (sid, sid),
    ).fetchone():
        raise ValueError("有尚未完成的项目版本清理，请先处理。")
    return Resources(
        session.project_id,
        tuple(ids),
        _operations(store, sid, rollback=False),
        _operations(store, sid, rollback=True),
    )


def begin_purge(
    store: SQLiteStore, sid: str, stamp: str, expected: Resources, *, automatic: bool
) -> None:
    """Commit intent before the first external effect, including on a manual retry."""
    with store.transaction():
        if resources(store, sid, stamp) != expected:
            raise ValueError(_STALE)
        session = _deleted(store, sid, stamp)
        now = utc_now()
        if not session.purge_started_at:
            if automatic and (not session.purge_after or session.purge_after > now):
                raise ValueError(_STALE)
            store.save_session(session.model_copy(update={"purge_started_at": now}))


def finish_purge(store: SQLiteStore, sid: str, stamp: str, expected: Resources) -> None:
    with store.transaction():
        if (
            not _deleted(store, sid, stamp).purge_started_at
            or resources(store, sid, stamp) != expected
        ):
            raise ValueError(_STALE)
        db = store.db
        for table, key, events in (
            ("rollback_operations", "rollback_id", "rollback_events"),
            ("apply_operations", "operation_id", "apply_events"),
        ):
            db.execute(
                f"DELETE FROM {events} WHERE {key} IN "
                f"(SELECT {key} FROM {table} WHERE source_run_id IN {_RUNS})",
                (sid,),
            )
            db.execute(f"DELETE FROM {table} WHERE source_run_id IN {_RUNS}", (sid,))
        for table in (
            "model_requests",
            "approvals",
            "usages",
            "events",
            "tool_attempts",
            "messages",
        ):
            db.execute(f"DELETE FROM {table} WHERE run_id IN {_RUNS}", (sid,))
        db.execute("DELETE FROM runs WHERE session_id=?", (sid,))
        db.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
