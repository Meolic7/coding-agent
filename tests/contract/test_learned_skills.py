"""Exercise real desktop collection, approval, retrieval and rollback without a model."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_experience_extract import CMD, OTHER, SECRET, SOURCE, Trace
from test_experience_selection import Project

from coding_harness.config import ContextConfig
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import utc_now
from coding_harness.memory import experience_worker as worker
from coding_harness.memory import learned_skills
from coding_harness.memory.experience_context import ExperienceContext
from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.memory.learned_skills import Track
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


def repeat(p: Project, *, recover: bool = False, code: int = 0) -> Trace:
    trace = Trace(p.state, p.store, p.path, "运行 pytest 回归测试")
    if recover:
        trace.command(CMD, 1)
        trace.edit()
    trace.command(CMD, code)
    trace.finish()
    assert worker.learn(p.state, trace.rid) == 1 + int(recover)
    return trace


def track(p: Project) -> Track:
    (item,) = p.memory.catalog(manage=True)[2]
    return item


def decide(p: Project, op: str = "activate_skill", revision: int = 1) -> None:
    p.memory.decide_skill(p.version, track(p).spec.id, revision, op)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Project]:
    monkeypatch.setattr(worker, "local_encoder", lambda: None)
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        assert not worker.learn(p.state, p.source.rid)
        assert not p.memory.catalog()[2]
        repeat(p)
        yield p


def test_approval_update_rollback_and_rejection(project: Project) -> None:
    p = project
    first = track(p)
    assert len(first.versions) == 1 and not first.view()
    assert not p.select().skill
    stale = p.version
    decide(p)
    with pytest.raises(ValueError):
        p.memory.decide_skill(stale, first.spec.id, 1, "disable_skill")
    selected = p.select()
    assert selected.skill and len(selected.skill.proofs) == 2
    assert SECRET not in selected.skill.markdown
    assert " ".join(CMD) in selected.skill.markdown
    repeat(p)
    assert len(track(p).versions) == 1
    repeat(p, recover=True)
    assert [v.status for v in track(p).versions] == ["active", "pending"]
    assert p.select().skill == selected.skill
    decide(p, revision=2)
    new = p.select().skill
    assert new and new.version == 2 and "ModuleNotFoundError" in new.markdown
    assert [v.status for v in track(p).versions] == ["archived", "active"]
    decide(p)
    assert p.select().skill == selected.skill
    decide(p, "disable_skill")
    assert p.select().skill is None
    assert not (p.path / ".agents").exists()


def test_rejected_version_not_reissued_or_activated(project: Project) -> None:
    p = project
    decide(p, "reject_skill")
    repeat(p)
    assert [v.status for v in track(p).versions] == ["rejected"]
    with pytest.raises(ValueError):
        decide(p)
    assert not p.select().skill


def test_overlapping_runs_that_complete_in_reverse_order(tmp_path: Path) -> None:
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        later = repeat(p)
        p.source.command(CMD)
        p.source.finish()
        # The earlier run should not replace the newer observation.
        assert worker.learn(p.state, p.source.rid) == 0
        assert p.memory.inspect()[1][0].source == later.rid
        assert {proof.source for proof in track(p).versions[0].proofs} == {later.rid, p.source.rid}
        assert worker.learn(p.state, p.source.rid) == 0
        assert len(track(p).versions) == 1


def test_fresh_observation_cannot_extend_expired_skill_proof(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = project
    first, second = track(p).versions[0].proofs
    assert first.entry_id == second.entry_id
    decide(p)
    monkeypatch.setattr(learned_skills, "utc_now", lambda: first.expires)
    assert not p.select().skill
    decide(p, "disable_skill")
    with pytest.raises(ValueError, match="过期"):
        decide(p)
    assert not track(p).prune(utc_now() + timedelta(days=181))


async def test_real_worker_supplies_skill_across_versions_and_rechecks_consent(
    project: Project,
) -> None:
    p = project
    decide(p)
    (p.path / SOURCE).write_text("different revision", encoding="utf-8")
    rid = p.prepare()
    result = worker.select(p.state, rid, p.version)
    assert result.skill and not result.hits
    ctx = ExperienceContext(p.store, p.state)
    messages = p.store.messages(rid)
    assert await ctx.augment(rid, messages, len, len(messages)) == messages
    assert track(p).versions[0].uses == 0
    estimate = BoundedHistoryContext(
        p.store, ContextConfig(strategy="evidence_summary", max_input_tokens=32000), [], "system"
    ).estimate
    view = await ctx.augment(rid, messages, estimate, 32000)
    assert "reviewed_project_skill" in view[1].content
    assert "learned-pytest" in view[1].content
    assert p.store.messages(rid) == messages
    assert await ctx.augment(rid, messages, estimate, 32000) == view
    assert track(p).versions[0].uses == 1
    trace = read_trace(p.state, rid)
    assert trace and any("技能 learned-pytest" in step.title for step in trace.steps)
    decide(p, "disable_skill")
    assert await ctx.augment(rid, messages, len, 2000) == messages
    assert not p.memory.confirm(result.version, [], rid, result.skill)


@pytest.mark.parametrize(("code", "outcome"), [(0, "passed"), (1, "detected"), (5, "invalid")])
def test_per_version_outcome_is_not_awarded_to_replacement(
    project: Project, code: int, outcome: str
) -> None:
    p = project
    decide(p)
    repeat(p, recover=True)
    trial = Trace(p.state, p.store, p.path, "运行 pytest 回归测试")
    selected = worker.select(p.state, trial.rid, p.version)
    assert selected.skill
    assert p.memory.confirm(p.version, [], trial.rid, selected.skill)
    decide(p, revision=2)
    trial.command(CMD, code)
    trial.finish()
    worker.learn(p.state, trial.rid)
    worker.learn(p.state, trial.rid)
    first, second = track(p).versions
    assert first.uses == 1 and first.feedback.counts()[outcome] == 1
    assert not second.uses and not second.feedback.recent


@pytest.mark.parametrize(
    "cause", ["image", "policy", "environment", "trial", "path", "tampered", "deleted", "off"]
)
def test_skill_revocation_and_scope(project: Project, cause: str) -> None:
    p = project
    decide(p)
    assert p.select().skill
    if cause == "image":
        assert not p.select(base=OTHER).skill
        return
    if cause == "policy":
        assert not p.select(policy="changed").skill
        return
    if cause == "path":
        (p.path / "tests/test_value.py").rename(p.path / "test_relocated.py")
    if cause == "tampered":
        p.store.db.execute(
            "UPDATE events SET data=json_set(data,'$.payload.exit_code',2) WHERE run_id=? "
            "AND json_extract(data,'$.kind')='tool.completed'",
            (p.source.rid,),
        )
    if cause == "deleted":
        p.store.delete_session(p.source.run.session_id)
    if cause == "off":
        p.memory.configure(p.version, True, False)
        decide(p, "disable_skill")
        with pytest.raises(ValueError):
            decide(p)
    rid = p.prepare()
    if cause == "environment":
        p.store.event(rid, "environment.changed", {"key": "different"})
    if cause == "trial":
        p.store.event(rid, "run.registered_trial", {})
    assert not worker.select(p.state, rid, p.version).skill


@pytest.mark.parametrize("mode", ["clear", "forget", "purge"])
def test_removing_support_removes_derived_skill(project: Project, mode: str) -> None:
    p = project
    decide(p)
    if mode == "purge":
        p.memory.discard_sources([p.source.rid])
    else:
        p.memory.forget(p.version, track(p).seed.entry_id if mode == "forget" else None)
    assert not p.memory.catalog(manage=True)[2]
    assert not p.select().skill


def test_no_skill_from_failed_commands_or_unrelated_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "local_encoder", lambda: None)
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        repeat(p, code=1)
        assert not p.memory.catalog()[2]
        repeat(p)
        decide(p)
        run = Trace(p.state, p.store, p.path, "给我讲个笑话")
        assert not worker.select(p.state, run.rid, p.version).skill


def test_old_database_opens_read_only_before_next_write(project: Project) -> None:
    p = project
    with closing(sqlite3.connect(p.memory.path)) as db:
        db.execute("DROP TABLE skills")
    old = ExperienceStore(p.state, p.source.project_id)
    cfg, rows, skills = old.catalog()
    assert cfg.active and rows and not skills
    repeat(p)
    repeat(p)
    assert track(p).versions[0].status == "pending"


def test_desktop_skill_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from desktop_experience import experience_action

    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        repeat(p)

        def request(op: str, **kwargs: Any) -> dict[str, Any]:
            return experience_action(p.state, p.memory.project, {"operation": op, **kwargs})

        data = request("inspect")
        (info,) = data["skills"]
        assert info["command"] == " ".join(CMD) and info["cwd"] == "."
        assert len(info["versions"][0]["sources"]) == 2
        assert SECRET not in str(info)
        approved = request("activate_skill", version=data["version"], id=info["id"], revision=1)
        assert approved["skills"][0]["versions"][0]["status"] == "active"
        with pytest.raises(ValueError):
            request("disable_skill", version=data["version"], id=info["id"], revision=1)
