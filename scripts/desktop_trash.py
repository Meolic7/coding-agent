"""Recycle desktop conversations. Keep the SQL journal until all external cleanup succeeds."""

import asyncio
import shutil
import sqlite3
import stat
import threading
from contextlib import ExitStack, closing
from pathlib import Path

from desktop_trash_docker import cleanup_session_docker
from filelock import Timeout

from coding_harness.applying.execute import operation_lock
from coding_harness.applying.rollback_execute import rollback_lock
from coding_harness.contracts.types import utc_now
from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.memory.saved_rules import SavedRules
from coding_harness.runtime.desktop_titles import DesktopTitles
from coding_harness.runtime.workspaces import _control_io_path
from coding_harness.state import trash
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore


def _plain(path: Path, *, directory: bool = True) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not kind(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and info.st_nlink != 1)
    ):
        raise ValueError("本地会话存储路径异常，已停止清理。")
    return True


def _folders(state: Path, owned: trash.Resources) -> list[Path]:
    # Only two generated locations per validated run ID. Never follow project paths,
    # artifact links, names from a patch, or a path received from the webview.
    result = []
    for parent in (state, state / "runs"):
        if not _plain(parent):
            continue
        for rid in owned.runs:
            folder = parent / rid
            if _plain(folder):
                if folder.resolve(strict=True) != parent.resolve(strict=True) / rid:
                    raise ValueError("运行目录不在本地会话存储中。")
                result.append(folder)
    return result


class DesktopTrash:
    def __init__(self, state: Path):
        self.state = state
        self.database = state / "state.sqlite3"
        self.closing = threading.Event()
        self.worker = threading.Thread(target=self._loop, name="session-trash", daemon=True)

    def _entries(self) -> list[trash.TrashEntry]:
        if not _plain(self.state) or not _plain(self.database, directory=False):
            return []
        with closing(SQLiteStore(self.database)) as store:
            return trash.entries(store)

    def view(self, notice: str = "") -> dict[str, object]:
        rows = self._entries()
        try:
            titles = DesktopTitles(self.state).all()
        except (sqlite3.Error, OSError):
            titles = {}
        now = utc_now()
        items = [
            dict(
                id=r.session_id,
                title=titles.get(r.session_id, r.title),
                deletedAt=r.deleted_at.isoformat(),
                expiresAt=r.expires_at.isoformat(),
                runs=r.runs,
                purging=r.purging,
                expired=r.expires_at <= now,
            )
            for r in rows
        ]
        if not notice and any(r.purging or r.expires_at <= now for r in rows):
            notice = "有会话尚未清理完成，可重试以查看原因。"
        return dict(items=items, notice=notice)

    def restore(self, sid: str, stamp: str) -> None:
        if not _plain(self.state) or not _plain(self.database, directory=False):
            raise ValueError("找不到该会话。")
        with closing(SQLiteStore(self.database)) as store:
            trash.restore(store, sid, stamp)

    def purge(self, sid: str, stamp: str, *, automatic: bool = False) -> None:
        try:
            self._purge(sid, stamp, automatic)
        except Timeout:
            raise ValueError("会话资源仍在使用中，请稍后重试。") from None
        except (OSError, sqlite3.Error) as exc:
            raise ValueError("清理未完成，请检查本地文件占用和权限后重试。") from exc

    def _purge(self, sid: str, stamp: str, automatic: bool) -> None:
        state = self.state
        if not _plain(state) or not _plain(self.database, directory=False):
            raise ValueError("找不到该会话。")
        with closing(SQLiteStore(self.database)) as store, ExitStack() as locks:
            with store.snapshot():
                owned = trash.resources(store, sid, stamp)
            for name in (
                "desktop-session-titles.sqlite3",
                "desktop-rules.sqlite3",
                "desktop-experience.sqlite3",
            ):
                _plain(state / name, directory=False)
            _plain(state / "locks")
            _plain(state / "locks/apply")
            _plain(state / "locks/rollback")
            for rid in owned.runs:
                _plain(state / "locks" / f"{rid}.lock", directory=False)
                locks.enter_context(run_lock(state / "locks", rid))
            for oid in owned.applies:
                locks.enter_context(operation_lock(state, oid))
            for oid in owned.rollbacks:
                locks.enter_context(rollback_lock(state, oid))
            _folders(state, owned)
            trash.begin_purge(store, sid, stamp, owned, automatic=automatic)
            # Do not hold a SQL write transaction during Docker calls or file I/O.
            asyncio.run(cleanup_session_docker(store, list(owned.runs)))
            DesktopTitles(state).discard(sid)
            SavedRules(state).discard_suggestions(sid)
            if (state / "desktop-experience.sqlite3").is_file():
                ExperienceStore(state, owned.project_id).discard_sources(owned.runs)
            for folder in _folders(state, owned):
                shutil.rmtree(_control_io_path(folder))
            trash.finish_purge(store, sid, stamp, owned)

    def sweep(self) -> None:
        for row in self._entries():
            if self.closing.is_set():
                break
            if row.purging or row.expires_at <= utc_now():
                try:
                    self.purge(row.session_id, row.deleted_at.isoformat(), automatic=True)
                except Exception:
                    # Keep each affected item visible and retryable. One blocked
                    # session must not prevent the rest from expiring.
                    continue

    def _loop(self) -> None:
        while not self.closing.is_set():
            try:
                self.sweep()
            except (OSError, sqlite3.Error, ValueError):
                pass  # The desktop can still open when storage is temporarily unavailable.
            if self.closing.wait(15 * 60):
                break

    def close(self) -> None:
        self.closing.set()
        if self.worker.is_alive():
            self.worker.join()
