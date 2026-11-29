"""User-edited desktop preferences, separate from observed tool evidence and run history."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from coding_harness.contracts.types import new_id

_GLOBAL = "*"
MAX_RULE_CHARS = 2048
_SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, text TEXT NOT NULL, version INTEGER NOT NULL,
    origin TEXT NOT NULL, UNIQUE(namespace, text)
)
"""


@dataclass(frozen=True)
class SavedRule:
    id: str
    scope: str
    text: str
    version: int
    origin: str


class SavedRules:
    def __init__(self, state: Path) -> None:
        self.path = state / "desktop-rules.sqlite3"

    def applicable(self, project_id: str | None) -> list[SavedRule]:
        if not self.path.is_file():
            return []
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute(
                "SELECT id, namespace, text, version, origin FROM rules WHERE namespace IN (?, ?) "
                "ORDER BY namespace<>?, rowid",
                (_GLOBAL, project_id, _GLOBAL),
            )
            return [
                SavedRule(key, "global" if ns == _GLOBAL else "project", text, version, origin)
                for key, ns, text, version, origin in rows
            ]

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            yield db

    def save(
        self,
        project_id: str | None,
        scope: str,
        text: str,
        *,
        rule_id: str = "",
        version: int = 0,
        origin: str = "",
    ) -> None:
        if scope not in {"global", "project"} or scope == "project" and not project_id:
            raise ValueError("请先选择项目或使用「所有项目」。")
        if (
            not isinstance(text, str)
            or not 1 <= len(text.strip()) <= MAX_RULE_CHARS
            or "\0" in text
        ):
            raise ValueError(f"每条规则可保存 1 至 {MAX_RULE_CHARS} 个字符，请选取需要记住的部分。")
        namespace = _GLOBAL if scope == "global" else project_id
        text = text.strip()
        with self._write() as db:
            if rule_id:
                original = db.execute(
                    "SELECT version, origin, namespace, text FROM rules "
                    "WHERE id=? AND namespace IN (?, ?)",
                    (rule_id, _GLOBAL, project_id),
                ).fetchone()
                if not original:
                    raise ValueError("规则已被更新或移除，请重新打开后再修改。")
                origin = origin or original[1]
                if original[1:] == (origin, namespace, text) and version in (
                    original[0],
                    original[0] - 1,
                ):
                    return
                if original[0] != version:
                    raise ValueError("规则已被更新或移除，请重新打开后再修改。")
            duplicate = db.execute(
                "SELECT id FROM rules WHERE namespace=? AND text=?", (namespace, text)
            ).fetchone()
            if duplicate and not rule_id:
                return
            if duplicate and duplicate[0] != rule_id:
                raise ValueError("这个范围已经有一条内容相同的规则。")
            count, size = db.execute(
                "SELECT count(*), coalesce(sum(length(text)),0) FROM rules "
                "WHERE namespace=? AND id<>?",
                (namespace, rule_id),
            ).fetchone()
            if count >= 32 or size + len(text) > 8192:
                raise ValueError("每个范围可保存 32 条、合计 8192 个字符。请更新或精简已有规则。")
            if rule_id:
                db.execute(
                    "UPDATE rules SET namespace=?,text=?,version=version+1,origin=? WHERE id=?",
                    (namespace, text, origin, rule_id),
                )
            else:
                db.execute(
                    "INSERT INTO rules VALUES(?,?,?,1,?)", (new_id("rule"), namespace, text, origin)
                )

    def forget(self, project_id: str | None, rule_id: str, version: int) -> None:
        with self._write() as db:
            changed = db.execute(
                "DELETE FROM rules WHERE id=? AND version=? AND namespace IN (?,?)",
                (rule_id, version, _GLOBAL, project_id),
            ).rowcount
            if not changed:
                raise ValueError("规则已被更新或移除，请重新打开后再操作。")
