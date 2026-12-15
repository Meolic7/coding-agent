"""Isolated, offline collection and evidence revalidation for desktop experience."""

from __future__ import annotations

import json
import re
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field

from coding_harness.contracts.memory import Digest
from coding_harness.contracts.types import Contract, Event, Run, RunStatus, utc_now
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.memory.experience_encoder import local_encoder
from coding_harness.memory.experience_extract import extract
from coding_harness.memory.experience_rank import Candidate, expired, rank, rank_with_method
from coding_harness.memory.experience_store import Entry, ExperienceStore
from coding_harness.memory.learned_skills import Proof, SkillView, Track, workflow
from coding_harness.runtime.frozen_export import conversation_files
from coding_harness.runtime.run_setup import validate_snapshot
from coding_harness.state.sqlite import SQLiteStore


class Hit(Contract):
    entry: Entry
    score: float = Field(ge=0, le=1)
    relevance: float = Field(ge=0, le=1)
    importance: float = Field(ge=0, le=1)


class Selection(Contract):
    run_id: str = Field(pattern=r"^run_[0-9a-f]{32}$")
    project: Digest
    version: Digest
    reason: Literal[
        "SELECTED", "NO_MATCH", "STALE", "UNAVAILABLE", "DISABLED", "EMPTY", "MUTATED", "BUDGET"
    ]
    method: Literal["none", "local", "hybrid"] = "none"
    scanned: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    hits: tuple[Hit, ...] = Field(default=(), max_length=3)
    skill: SkillView | None = None

    @property
    def available(self) -> bool:
        return bool(self.hits or self.skill)


def eligible(store: SQLiteStore, run: Run) -> bool:
    return (
        run.purpose == "agent"
        and run.execution_mode == "docker"
        and not run.cancel_requested
        and store.read_session(run.session_id).deleted_at is None
    )


def mutated(store: SQLiteStore, run_id: str) -> bool:
    # Unknown tools (including dynamic MCP) do not imply a read-only workspace.
    read_only = {
        "list_files",
        "read_file",
        "search",
        "workspace_diff",
        "repo_map",
        "diagnostics",
        "investigate",
    }
    return any(
        attempt.action.tool_name not in read_only
        and attempt.status not in {"DENIED", "NOT_EXECUTED"}
        for attempt in store.attempts(run_id)
    )


def _environment(events: list[Event]) -> str | None:
    key = "base"
    for event in events:
        if event.kind in {
            "environment.failed",
            "environment.skipped",
            "dependency.failed",
            "dependency.ready",
            "dependency.selected",
            "dependency.cache_error",
            "run.registered_trial",
            "run.cancel_requested",
        }:
            return None
        if event.kind in {"environment.detected", "environment.changed", "environment.selected"}:
            value = event.payload.get("key")
            if not isinstance(value, str) or not value or value in {"invalid", "incomplete"}:
                return None
            if event.kind == "environment.selected" and (
                event.payload.get("packages") or event.payload.get("notice")
            ):
                return None
            key = value
    return key


def _entries(store: SQLiteStore, state: Path, project: str, source: str) -> list[Entry]:
    observations = extract(store, state, project, source)
    if not observations:
        return []
    origin = store.read_run(source)
    environment = _environment(store.events(source))
    if not environment or not eligible(store, origin):
        return []
    return [
        Entry(
            project=project,
            source=source,
            created=origin.created_at,
            environment=environment,
            **asdict(observation),
        )
        for observation in observations
    ]


def learn(state: Path, run_id: str, version: str | None = None) -> int:
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        run = store.read_run(run_id)
        project = store.read_session(run.session_id).project_id
        ledger = ExperienceStore(state, project)
        cfg = ledger.settings()
        if not cfg.active or (version is not None and cfg.version != version):
            return 0
        items = _entries(store, state, project, run_id)
        return ledger.record(cfg.version, items)


def _baseline(
    state: Path, run: Run, project: str, events: list[Event]
) -> tuple[str, str, set[str]] | None:
    prepared = [e.payload for e in events if e.kind == "workspace.prepared"]
    if len(prepared) != 1 or any(
        e.kind in {"workspace.exported", "workspace.cleaned"} for e in events
    ):
        return None
    meta = prepared[0]
    image = meta.get("image_id")
    if not isinstance(image, str):
        return None
    snapshot = validate_snapshot(
        state / "runs" / run.run_id / "snapshot",
        project,
        meta.get("snapshot_id"),
        meta.get("manifest_hash"),
    )
    if any(e.reason != "DEFAULT_EXCLUSION" for e in snapshot.exclusions):
        return None
    files = snapshot.files
    if run.parent_run_id:
        files, _ = conversation_files(snapshot, state / "runs" / run.parent_run_id)
    paths = {entry.path for entry in files}
    paths.update({str(p) for path in paths for p in PurePosixPath(path).parents})
    return image, manifest_hash([entry.model_dump() for entry in files]), paths


def _choose_skill(
    run: Run, tracks: list[Track], rows: list[Entry], image: str, environment: str, paths: set[str]
) -> SkillView | None:
    now = utc_now()
    eligible_rows = {r.id: r for r in rows if not expired(r.candidate(), now)}
    views: dict[str, SkillView] = {}
    candidates = []
    for track in tracks:
        spec, revision = track.spec, track.active
        if (
            not revision
            or spec.image_id != image
            or spec.environment != environment
            or spec.policy_revision != run.policy_revision
            or (spec.cwd != "." and spec.cwd not in paths)
        ):
            continue
        if "pytest" in spec.argv:
            args = spec.argv[1 if spec.argv[0] == "pytest" else 3 :]
            if any(
                not arg.startswith("-") and str(PurePosixPath(spec.cwd) / arg) not in paths
                for arg in args
            ):
                continue
        view = track.view()
        if not view or any(
            p.source == run.run_id or p.entry_id not in eligible_rows for p in view.proofs
        ):
            continue
        views[spec.id] = view
        markers = tuple(p.marker for p in view.proofs if p.marker)
        candidates.append(
            Candidate(
                spec.id,
                spec.kind,
                spec.name,
                (spec.name, spec.cwd, *spec.argv, *markers),
                max(eligible_rows[p.entry_id].created for p in view.proofs),
                occurrences=len(view.proofs),
                feedback=revision.feedback.adjustment,
            )
        )
    matches = rank(run.task_text, candidates, now, limit=1)
    return views[matches[0].id] if matches else None


def select(state: Path, run_id: str, version: str) -> Selection:
    with closing(SQLiteStore.read_only(state / "state.sqlite3")) as store:
        run = store.read_run(run_id)
        project = store.read_session(run.session_id).project_id
        result = Selection(run_id=run_id, project=project, version=version, reason="DISABLED")
        cfg, rows, tracks = ExperienceStore(state, project).catalog()
        if (
            not cfg.active
            or version != cfg.version
            or run.run_id != run_id
            or run.status != RunStatus.RUNNING
            or not eligible(store, run)
        ):
            return result
        if not rows:
            return result.model_copy(update={"reason": "EMPTY"})
        if mutated(store, run_id):
            return result.model_copy(update={"reason": "MUTATED"})
        events = store.events(run_id)
        environment = _environment(events)
        if not environment:
            return result
        baseline = _baseline(state, run, project, events)
        if not baseline:
            return result.model_copy(update={"reason": "UNAVAILABLE"})
        image, manifest, paths = baseline
        skill = _choose_skill(run, tracks, rows, image, environment, paths)
        now = utc_now()
        valid = {
            row.id: row
            for row in rows
            if row.source != run_id
            and row.environment == environment
            and row.policy_revision == run.policy_revision
            and (row.image_id, row.manifest_hash) == (image, manifest)
            and not expired(row.candidate(), now)
        }
        skipped = len(rows) - len(valid)
        encoder = local_encoder() if valid else None
        top, embedded = rank_with_method(
            run.task_text, [row.candidate() for row in valid.values()], now, embed=encoder, limit=6
        )
        sources: dict[str, list[Entry]] = {}
        if skill:
            spec = skill.workflow
            for proof in skill.proofs:
                sources[proof.source] = _entries(store, state, project, proof.source)
                if not any(
                    item.id == proof.entry_id
                    and workflow(item) == spec
                    and not expired(item.candidate(), now)
                    and Proof.from_entry(item) == proof
                    for item in sources[proof.source]
                ):
                    skill = None
                    break
        hits: list[Hit] = []
        for match in top:
            row = valid[match.id]
            if row.source not in sources:
                sources[row.source] = _entries(store, state, project, row.source)
            if not any(row.matches(item) for item in sources[row.source]):
                skipped += 1
                continue
            hits.append(
                Hit(
                    entry=row,
                    score=match.score,
                    relevance=match.relevance,
                    importance=match.importance,
                )
            )
            if len(hits) == 3:
                break
        return Selection(
            run_id=run_id,
            project=project,
            version=version,
            scanned=len(rows),
            skipped=skipped,
            method="hybrid" if embedded else "local" if valid or skill else "none",
            reason="SELECTED" if hits or skill else "STALE" if not valid or top else "NO_MATCH",
            hits=tuple(hits),
            skill=skill,
        )


def main() -> int:
    try:
        mode, folder, run_id, version = sys.argv[1:]
        if not re.fullmatch(r"run_[0-9a-f]{32}", run_id) or not re.fullmatch(
            r"[0-9a-f]{64}", version
        ):
            return 2
        if mode == "learn":
            output = json.dumps({"recorded": learn(Path(folder), run_id, version)})
        elif mode == "select":
            output = select(Path(folder), run_id, version).model_dump_json()
        else:
            return 2
        sys.stdout.buffer.write(output.encode("utf-8"))
        return 0
    except Exception:
        # Never surface tool contents, host paths or arbitrary exception text to the model.
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
