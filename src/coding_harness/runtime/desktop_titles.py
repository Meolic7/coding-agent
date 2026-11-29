"""Local display titles shared by open desktop windows."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

_LEASE_SECONDS = 180
_RETRY_SECONDS = 60
_SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
    session_id TEXT PRIMARY KEY, title TEXT, owner TEXT, retry_at REAL NOT NULL
)
"""


class DesktopTitles:
    def __init__(self, state: Path) -> None:
        self.path = state / "desktop-session-titles.sqlite3"

    def _open(self, mode: str) -> sqlite3.Connection:
        uri = self.path.resolve().as_uri() + "?mode=" + mode
        return sqlite3.connect(uri, uri=True)

    @staticmethod
    def _has_table(db: sqlite3.Connection) -> bool:
        # A reader can open the file before the first writer commits its schema.
        return (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='titles'"
            ).fetchone()
            is not None
        )

    def all(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with closing(self._open("ro")) as db:
            if not self._has_table(db):
                return {}
            return dict(db.execute("SELECT session_id,title FROM titles WHERE title IS NOT NULL"))

    def get(self, sid: str) -> str | None:
        if not self.path.is_file():
            return None
        with closing(self._open("ro")) as db:
            if not self._has_table(db):
                return None
            row = db.execute(
                "SELECT title FROM titles WHERE session_id=? AND title IS NOT NULL", (sid,)
            ).fetchone()
            return str(row[0]) if row else None

    def claim(self, sid: str) -> str | None:
        """Reserve one provider request. An abandoned request becomes eligible again."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = uuid4().hex
        with closing(self._open("rwc")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            now = time.time()
            row = db.execute(
                "INSERT INTO titles(session_id,title,owner,retry_at) VALUES(?,NULL,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET owner=excluded.owner, "
                "retry_at=excluded.retry_at WHERE titles.title IS NULL AND titles.retry_at<=?",
                (sid, token, now + _LEASE_SECONDS, now),
            )
            return token if row.rowcount else None

    def finish(self, sid: str, token: str, title: str | None) -> bool:
        if not self.path.is_file():
            return False
        normalized = " ".join(title.split()) if title else None
        with closing(self._open("rw")) as db, db:
            if self._has_table(db):
                now = time.time()
                changed = db.execute(
                    "UPDATE titles SET title=?,owner=NULL,retry_at=? "
                    "WHERE session_id=? AND owner=? AND retry_at>?",
                    (
                        normalized or None,
                        0 if normalized else now + _RETRY_SECONDS,
                        sid,
                        token,
                        now,
                    ),
                )
                return bool(changed.rowcount)
        return False

    def discard(self, sid: str) -> None:
        if not self.path.is_file():
            return
        with closing(self._open("rw")) as db, db:
            if self._has_table(db):
                db.execute("DELETE FROM titles WHERE session_id=?", (sid,))
