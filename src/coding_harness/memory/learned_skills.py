"""Mine versioned project workflows from independent, verified command observations."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, Field, model_validator

from coding_harness.contracts.memory import Digest
from coding_harness.contracts.types import Contract, content_hash, utc_now
from coding_harness.memory.experience_rank import expires_at
from coding_harness.memory.feedback import Feedback
from coding_harness.memory.skill_template import Workflow

if TYPE_CHECKING:
    from coding_harness.memory.experience_store import Entry

MAX_REVISIONS = 5
MAX_PROOFS = 3


def workflow(entry: Entry) -> Workflow | None:
    check = entry.check
    if check is None:
        return None
    try:
        return Workflow(
            kind=check.kind,
            argv=check.argv,
            cwd=check.cwd,
            image_id=entry.image_id,
            environment=entry.environment,
            policy_revision=entry.policy_revision,
        )
    except ValueError:
        # An observation can be useful even if it cannot be promoted to a skill.
        return None


class Proof(Contract):
    source: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    entry_id: Digest
    evidence_hash: Digest
    expires: AwareDatetime
    recovery: bool
    marker: str

    @classmethod
    def from_entry(cls, row: Entry) -> Proof:
        if not row.check or row.check.code or row.kind not in {"test", "build", "recovery"}:
            raise ValueError("技能需要有证据的成功复验。")
        return cls(
            source=row.source,
            entry_id=row.id,
            evidence_hash=row.evidence_hash,
            expires=expires_at(row.candidate()),
            recovery=row.kind == "recovery",
            marker=row.check.marker,
        )


class Revision(Contract):
    version: int = Field(ge=1)
    status: Literal["pending", "active", "archived", "rejected"] = "pending"
    proofs: tuple[Proof, ...] = Field(min_length=2, max_length=MAX_PROOFS)
    digest: Digest
    uses: int = Field(default=0, ge=0)
    feedback: Feedback = Feedback()

    def shown(self, run_id: str) -> Revision:
        if run_id in self.feedback.recent:
            return self
        return self.model_copy(
            update={"uses": self.uses + 1, "feedback": self.feedback.shown(run_id)}
        )


class SkillView(Contract):
    """One exact approved version carried between the worker and the context builder."""

    workflow: Workflow
    version: int
    proofs: tuple[Proof, ...] = Field(min_length=2, max_length=MAX_PROOFS)
    digest: Digest

    @property
    def markdown(self) -> str:
        return render(self.workflow, self.proofs)


def render(spec: Workflow, proofs: tuple[Proof, ...]) -> str:
    return spec.render(
        recovery=any(p.recovery for p in proofs),
        markers=tuple(p.marker for p in proofs if p.marker),
    )


class Track(Contract):
    project: Digest
    spec: Workflow
    seed: Proof
    versions: tuple[Revision, ...] = Field(default=(), max_length=MAX_REVISIONS)

    @model_validator(mode="after")
    def validate_history(self) -> Track:
        numbers = [v.version for v in self.versions]
        if sorted(set(numbers)) != numbers or sum(v.status == "active" for v in self.versions) > 1:
            raise ValueError("技能版本记录冲突。")
        for v in self.versions:
            if len({p.source for p in v.proofs}) != len(v.proofs):
                raise ValueError("技能缺少独立的来源运行。")
        return self

    @property
    def proofs(self) -> set[Proof]:
        return {self.seed, *(p for v in self.versions for p in v.proofs)}

    @property
    def active(self) -> Revision | None:
        return next((v for v in self.versions if v.status == "active"), None)

    def view(self) -> SkillView | None:
        v = self.active
        if not v or any(p.expires <= utc_now() for p in v.proofs):
            return None
        if v.digest != content_hash(render(self.spec, v.proofs)):
            return None
        return SkillView(workflow=self.spec, version=v.version, proofs=v.proofs, digest=v.digest)

    def prune(self, now: datetime) -> Track | None:
        # A repeated entry can have the same ID but a later timestamp. Its new
        # lifetime must never silently renew the original approved sources.
        valid = [p for p in self.proofs if p.expires > now]
        if not valid:
            return None
        versions = tuple(v for v in self.versions if all(p.expires > now for p in v.proofs))
        seed = self.seed if self.seed in valid else max(valid, key=lambda p: (p.expires, p.source))
        return self.model_copy(update={"seed": seed, "versions": versions})

    def observe(self, row: Entry) -> Track:
        """A repeat is evidence, not a new version. Only changed advice needs review."""
        check = row.check
        if not check:
            return self
        history = [
            v.model_copy(update={"feedback": v.feedback.settle(row.source, check)})
            for v in self.versions
        ]
        if not check.code and row.source not in {p.source for p in self.proofs}:
            prior = history[-1].proofs if history else (self.seed,)
            proof = Proof.from_entry(row)
            # Keep distinct diagnostic signals, with a fixed ceiling on the number
            # of sources that need revalidation in the isolated worker.
            choices = sorted(prior, key=lambda p: (bool(p.marker), p.recovery), reverse=True)
            if len(choices) < MAX_PROOFS or (proof.recovery and proof.marker):
                proofs = (*choices[: MAX_PROOFS - 1], proof)
                digest = content_hash(render(self.spec, proofs))
                if not any(v.digest == digest for v in history):
                    number = history[-1].version + 1 if history else 1
                    history = [
                        v.model_copy(update={"status": "rejected"}) if v.status == "pending" else v
                        for v in history
                    ]
                    history.append(Revision(version=number, proofs=proofs, digest=digest))
                    if len(history) > MAX_REVISIONS:
                        history.remove(next(v for v in history if v.status != "active"))
        return self.model_copy(update={"versions": tuple(history)})

    def decide(self, number: int, operation: str) -> Track:
        transitions = {
            "activate_skill": ({"pending", "archived"}, "active"),
            "reject_skill": ({"pending"}, "rejected"),
            "disable_skill": ({"active"}, "archived"),
        }
        if operation not in transitions:
            raise ValueError("无效的技能操作。")
        allowed, status = transitions[operation]
        selected = next((v for v in self.versions if v.version == number), None)
        if not selected or selected.status not in allowed:
            raise ValueError("技能版本已变化，请刷新。")
        if status == "active" and any(p.expires <= utc_now() for p in selected.proofs):
            raise ValueError("技能来源已过期，请重新验证。")
        if status == "active" and selected.digest != content_hash(
            render(self.spec, selected.proofs)
        ):
            raise ValueError("技能内容已变化，需重新提炼。")
        versions = []
        for v in self.versions:
            if v.version == number:
                v = v.model_copy(update={"status": status})
            elif status == "active" and v.status == "active":
                v = v.model_copy(update={"status": "archived"})
            versions.append(v)
        return self.model_copy(update={"versions": tuple(versions)})

    def response(self) -> dict[str, object]:
        return {
            "id": self.spec.id,
            "name": self.spec.name,
            "command": " ".join(self.spec.argv),
            "cwd": self.spec.cwd,
            "versions": [
                dict(
                    version=v.version,
                    status=v.status,
                    markdown=render(self.spec, v.proofs),
                    sources=[p.source for p in v.proofs],
                    uses=v.uses,
                    **v.feedback.counts(),
                )
                for v in reversed(self.versions)
            ],
        }


def load_tracks(db: sqlite3.Connection, project: str) -> dict[str, Track]:
    # Read-only access to pre-evolution databases must not attempt a migration.
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skills'"
    ).fetchone():
        return {}
    tracks: dict[str, Track] = {}
    for key, raw in db.execute(
        "SELECT id,data FROM skills WHERE project=? ORDER BY id LIMIT 65", (project,)
    ):
        track = Track.model_validate_json(raw)
        if track.project != project or key != track.spec.id or len(tracks) >= 64:
            raise ValueError("项目技能记录无效。")
        tracks[key] = track
    return tracks


def save_track(db: sqlite3.Connection, track: Track) -> None:
    db.execute(
        "INSERT OR REPLACE INTO skills VALUES(?,?,?)",
        (track.project, track.spec.id, track.model_dump_json()),
    )
