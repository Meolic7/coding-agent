"""Optional desktop observations. Independent of manual rules and the execution ledger."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field

from coding_harness.contracts.memory import Digest
from coding_harness.contracts.types import Contract, content_hash, utc_now
from coding_harness.memory.experience_extract import CheckEvidence
from coding_harness.memory.experience_rank import Candidate, expired, importance
from coding_harness.memory.feedback import Feedback
from coding_harness.memory.learned_skills import (
    Proof,
    SkillView,
    Track,
    load_tracks,
    save_track,
    workflow,
)
from coding_harness.memory.skill_template import reflection

CAPACITY = 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS controls (
    scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL, revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    project TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(project,id)
);
CREATE TABLE IF NOT EXISTS skills (
    project TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(project,id)
);
"""
_STALE = "项目经验已变化，请重新打开面板后确认。"


@dataclass(frozen=True)
class Settings:
    enabled: bool
    project_enabled: bool
    version: str
    has_project: bool

    @property
    def active(self) -> bool:
        return self.enabled and self.project_enabled and self.has_project


class Entry(Contract):
    project: Digest
    kind: Literal["test", "build", "failure", "recovery", "change", "structure"]
    summary: str = Field(min_length=1, max_length=512)
    terms: tuple[str, ...] = Field(max_length=128)
    source: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    attempt_ids: tuple[str, ...] = Field(min_length=1, max_length=64)
    manifest_hash: Digest
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    policy_revision: str
    environment: str
    evidence_hash: Digest
    created: AwareDatetime
    occurrences: int = Field(default=1, ge=1)
    uses: int = Field(default=0, ge=0)
    last_use: str = ""
    check: CheckEvidence | None = None
    feedback: Feedback = Feedback()

    @property
    def lesson(self) -> str:
        return reflection(self.kind, self.check.marker if self.check else "")

    @property
    def id(self) -> str:
        return content_hash(
            json.dumps(
                [
                    self.project,
                    self.kind,
                    self.summary,
                    self.terms,
                    self.manifest_hash,
                    self.image_id,
                    self.policy_revision,
                    self.environment,
                ]
            )
        )

    def candidate(self) -> Candidate:
        return Candidate(
            self.id,
            self.kind,
            self.summary,
            self.terms,
            self.created,
            self.uses,
            self.occurrences,
            self.feedback.adjustment,
        )

    def matches(self, other: Entry) -> bool:
        exclude = {"occurrences", "uses", "last_use", "feedback"}
        # Entries from before structured feedback have no command metadata.
        if self.check is None:
            exclude.add("check")
        return self.model_dump(exclude=exclude) == other.model_dump(exclude=exclude)

    def rechecked(self, item: Entry) -> Feedback:
        if (
            self.check
            and item.check
            and self.check.argv == item.check.argv
            and self.check.cwd == item.check.cwd
            and self.image_id == item.image_id
            and self.environment == item.environment
            and self.policy_revision == item.policy_revision
        ):
            return self.feedback.settle(item.source, item.check)
        return self.feedback


class ExperienceStore:
    """A per-control-directory ledger. A stale confirmation can never re-enable a switch."""

    def __init__(self, state: Path, project: str | None):
        if project is not None and not re.fullmatch("[0-9a-f]{64}", project):
            raise ValueError("无效的项目标识。")
        self.project = project
        self.path = state / "desktop-experience.sqlite3"

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self.path.is_symlink():
            raise ValueError("项目经验库路径异常。")
        if write:
            self.path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
        uri = self.path.absolute().as_uri() + ("?mode=rwc" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=1, isolation_level=None)) as db:
            if write:
                db.executescript(_SCHEMA)
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("BEGIN")
            with db:
                yield db

    def _settings(self, db: sqlite3.Connection | None) -> Settings:
        controls = (
            {}
            if db is None
            else {
                key: (bool(value), rev)
                for key, value, rev in db.execute(
                    "SELECT scope,enabled,revision FROM controls WHERE scope IN ('*',?)",
                    (self.project,),
                )
            }
        )
        enabled, global_rev = controls.get("*", (False, 0))
        project_enabled, rev = controls.get(self.project, (True, 0))
        version = content_hash(f"{self.project}:{global_rev}:{rev}")
        return Settings(enabled, project_enabled, version, self.project is not None)

    def settings(self) -> Settings:
        if not self.path.exists():
            return self._settings(None)
        with self._db() as db:
            return self._settings(db)

    @staticmethod
    def _bump(db: sqlite3.Connection, scope: str, enabled: bool) -> None:
        db.execute(
            "INSERT INTO controls VALUES(?,?,1) ON CONFLICT(scope) DO UPDATE SET "
            "revision=revision+1, enabled=excluded.enabled",
            (scope, int(enabled)),
        )

    def configure(self, version: str, enabled: bool, project_enabled: bool) -> None:
        if type(enabled) is not bool or type(project_enabled) is not bool:
            raise ValueError("请明确选择是否启用项目经验。")
        with self._db(write=True) as db:
            settings = self._settings(db)
            if settings.version != version:
                raise ValueError(_STALE)
            if settings.enabled != enabled:
                self._bump(db, "*", enabled)
            if self.project and settings.project_enabled != project_enabled:
                self._bump(db, self.project, project_enabled)

    def forget(self, version: str, entry_id: str | None) -> None:
        if not self.project:
            raise ValueError("请先选择项目。")
        with self._db(write=True) as db:
            settings = self._settings(db)
            if settings.version != version:
                raise ValueError(_STALE)
            if entry_id is None:
                db.execute("DELETE FROM entries WHERE project=?", (self.project,))
                db.execute("DELETE FROM skills WHERE project=?", (self.project,))
            elif (
                db.execute(
                    "DELETE FROM entries WHERE project=? AND id=?", (self.project, entry_id)
                ).rowcount
                != 1
            ):
                raise ValueError(_STALE)
            else:
                self._remove_tracks(db, {entry_id}, set())
            self._bump(db, self.project, settings.project_enabled)

    def _remove_tracks(self, db: sqlite3.Connection, ids: set[str], runs: set[str]) -> bool:
        if not self.project:
            return False
        changed = False
        for key, track in load_tracks(db, self.project).items():
            if any(p.entry_id in ids or p.source in runs for p in track.proofs):
                db.execute("DELETE FROM skills WHERE project=? AND id=?", (self.project, key))
                changed = True
            elif any(runs.intersection(v.feedback.recent) for v in track.versions):
                versions = tuple(
                    v.model_copy(update={"feedback": v.feedback.discard(runs)})
                    for v in track.versions
                )
                save_track(db, track.model_copy(update={"versions": versions}))
                changed = True
        return changed

    def discard_sources(self, run_ids: Sequence[str]) -> None:
        """Remove only observations whose supporting evidence is being purged."""
        if not self.project or not self.path.is_file():
            return
        with self._db(write=True) as db:
            removed = set(run_ids)
            affected = {row.id for row in self._rows(db) if row.source in removed}
            result = db.execute(
                "DELETE FROM entries WHERE project=? AND json_extract(data,'$.source') "
                "IN (SELECT value FROM json_each(?))",
                (self.project, json.dumps(run_ids)),
            )
            changed = self._remove_tracks(db, affected, removed) or bool(result.rowcount)
            for entry in self._rows(db):
                if removed.intersection(entry.feedback.recent):
                    entry = entry.model_copy(update={"feedback": entry.feedback.discard(removed)})
                    db.execute(
                        "UPDATE entries SET data=? WHERE project=? AND id=?",
                        (entry.model_dump_json(), self.project, entry.id),
                    )
                    changed = True
            if changed:
                self._bump(db, self.project, self._settings(db).project_enabled)

    def _rows(self, db: sqlite3.Connection) -> list[Entry]:
        rows = db.execute(
            "SELECT id,data FROM entries WHERE project=? ORDER BY id LIMIT ?",
            (self.project, CAPACITY + 1),
        )
        items = []
        for key, raw in rows:
            entry = Entry.model_validate_json(raw)
            if entry.project != self.project or key != entry.id:
                raise ValueError("项目经验校验失败。")
            items.append(entry)
        if len(items) > CAPACITY:
            raise ValueError("项目经验条目超过容量。")
        return items

    def inspect(self, *, manage: bool = False) -> tuple[Settings, list[Entry]]:
        settings, entries, _ = self.catalog(manage=manage)
        return settings, entries

    def catalog(self, *, manage: bool = False) -> tuple[Settings, list[Entry], list[Track]]:
        if not self.path.exists():
            return self._settings(None), [], []
        with self._db() as db:
            settings = self._settings(db)
            if self.project and (manage or settings.active):
                tracks = load_tracks(db, self.project)
                return settings, self._rows(db), [t for t in tracks.values() if t.versions]
            return settings, [], []

    def decide_skill(self, version: str, key: str, revision: int, action: str) -> None:
        if not self.project or type(revision) is not int or not isinstance(key, str):
            raise ValueError("请选择当前项目的技能版本。")
        with self._db(write=True) as db:
            cfg = self._settings(db)
            track = load_tracks(db, self.project).get(key)
            if (
                not track
                or cfg.version != version
                or (action == "activate_skill" and not cfg.active)
            ):
                raise ValueError(_STALE)
            save_track(db, track.decide(revision, action))
            self._bump(db, self.project, cfg.project_enabled)

    def _learn_skills(
        self, db: sqlite3.Connection, observations: Sequence[Entry], now: datetime
    ) -> bool:
        if not self.project or not observations:
            return False
        tracks = load_tracks(db, self.project)
        changed = False
        for row in observations:
            if not row.check or not (spec := workflow(row)):
                continue
            previous = tracks.get(spec.id)
            track = previous.prune(now) if previous else None
            if track:
                updated = track.observe(row)
            elif row.check.code == 0:
                updated = Track(project=self.project, spec=spec, seed=Proof.from_entry(row))
            else:
                continue
            if previous != updated:
                save_track(db, updated)
                tracks[spec.id] = updated
                changed = True
        return changed

    def record(
        self, version: str, observations: Sequence[Entry], now: datetime | None = None
    ) -> int:
        """Atomic recheck after extraction. Published runs are idempotent."""
        if not self.project or not self.path.exists():
            return 0
        now = now or utc_now()
        with self._db(write=True) as db:
            settings = self._settings(db)
            if not settings.active or settings.version != version:
                return 0
            before = {row.id: row for row in self._rows(db)}
            after = {k: v for k, v in before.items() if not expired(v.candidate(), now)}
            changed = set()
            for item in observations:
                if item.project != self.project:
                    raise ValueError("项目经验与当前项目不匹配。")
                if expired(item.candidate(), now):
                    continue
                if item.check:
                    for key, row in after.items():
                        updated = row.rechecked(item)
                        if updated != row.feedback:
                            after[key] = row.model_copy(update={"feedback": updated})
                prior = after.get(item.id)
                if prior:
                    if prior.source == item.source or prior.created > item.created:
                        continue
                    item = item.model_copy(
                        update={
                            "occurrences": prior.occurrences + 1,
                            "uses": prior.uses,
                            "last_use": prior.last_use,
                            "feedback": prior.feedback,
                        }
                    )
                after[item.id] = item
                changed.add(item.id)
            if len(after) > CAPACITY:
                top = sorted(
                    after.values(),
                    key=lambda v: (importance(v.candidate(), now), v.created, v.id),
                    reverse=True,
                )
                after = {v.id: v for v in top[:CAPACITY]}
            dropped = before.keys() - after.keys()
            if dropped:
                self._remove_tracks(db, dropped, set())
            for key in dropped:
                db.execute("DELETE FROM entries WHERE project=? AND id=?", (self.project, key))
            for key in after:
                if before.get(key) == after[key]:
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO entries VALUES(?,?,?)",
                    (self.project, key, after[key].model_dump_json()),
                )
            # Runs may finish out of order. Keep the newest row for retrieval,
            # but credit each independent verified run to its workflow.
            observed = [
                v for v in observations if v.id in after and not expired(v.candidate(), now)
            ]
            learned = self._learn_skills(db, observed, now)
            if learned or before != after:
                self._bump(db, self.project, True)
            return len(changed & after.keys())

    def confirm(
        self, version: str, entries: Sequence[Entry], run_id: str, skill: SkillView | None = None
    ) -> bool:
        """Check scope, freshness and revocation immediately before materializing a view."""
        if not self.project or not self.path.exists() or not (entries or skill):
            return False
        with self._db(write=True) as db:
            settings = self._settings(db)
            if not settings.active or settings.version != version:
                return False
            rows = {v.id: v for v in self._rows(db)}
            now = utc_now()
            if any(
                item.id not in rows
                or not rows[item.id].matches(item)
                or expired(rows[item.id].candidate(), now)
                for item in entries
            ):
                return False
            if skill:
                track = load_tracks(db, self.project).get(skill.workflow.id)
                if (
                    not track
                    or track.view() != skill
                    or any(
                        p.entry_id not in rows or expired(rows[p.entry_id].candidate(), now)
                        for p in skill.proofs
                    )
                ):
                    return False
                versions = tuple(
                    v.shown(run_id) if v.version == skill.version else v for v in track.versions
                )
                save_track(db, track.model_copy(update={"versions": versions}))
            for item in entries:
                prior = rows[item.id]
                if prior.last_use != run_id and run_id not in prior.feedback.recent:
                    updated = prior.model_copy(
                        update={
                            "last_use": run_id,
                            "uses": prior.uses + 1,
                            "feedback": prior.feedback.shown(run_id),
                        }
                    )
                    db.execute(
                        "UPDATE entries SET data=? WHERE project=? AND id=?",
                        (updated.model_dump_json(), self.project, item.id),
                    )
            return True
