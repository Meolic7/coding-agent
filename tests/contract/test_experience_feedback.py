"""Learn from executed, audited commands, separately from their exposure."""

from contextlib import closing
from pathlib import Path

import pytest
from test_experience_extract import CMD, SECRET, Trace
from test_experience_selection import Project

from coding_harness.contracts.types import new_id, utc_now
from coding_harness.memory import experience_worker as worker
from coding_harness.memory.experience_rank import importance
from coding_harness.memory.experience_store import Entry
from coding_harness.memory.feedback import Feedback
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    ("code", "outcome"), [(0, "passed"), (1, "detected"), (2, None), (4, "invalid"), (5, "invalid")]
)
def test_verified_recheck_updates_utility_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, outcome: str | None
) -> None:
    monkeypatch.setattr(worker, "local_encoder", lambda: None)
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        run = Trace(p.state, store, p.path, "用 pytest 运行 tests 回归测试")
        (hit,) = worker.select(p.state, run.rid, p.version).hits
        assert p.memory.confirm(p.version, [hit.entry], run.rid)
        assert p.memory.confirm(p.version, [hit.entry], run.rid)
        (initial,) = p.memory.inspect()[1]
        assert initial.uses == 1 and not any(initial.feedback.counts().values())
        run.edit()
        run.command(CMD, code)
        run.finish()
        assert worker.learn(p.state, run.rid) == 2
        assert worker.learn(p.state, run.rid) == 0
        rows = {row.id: row for row in p.memory.inspect()[1]}
        original = rows[hit.entry.id]
        assert original.uses == 1
        counts = original.feedback.counts()
        assert sum(counts.values()) == int(bool(outcome))
        now = utc_now()
        delta = importance(original.candidate(), now) - importance(initial.candidate(), now)
        if outcome:
            assert counts[outcome] == 1
            assert delta < 0 if outcome == "invalid" else delta > 0
        else:
            assert delta == 0
        if code:
            failure = next(r for r in rows.values() if r.kind == "failure")
            assert "模块路径" in failure.lesson and SECRET not in failure.model_dump_json()
        p.memory.discard_sources([run.rid])
        (remaining,) = p.memory.inspect()[1]
        assert remaining.id == original.id and not remaining.feedback.recent


@pytest.mark.parametrize("case", ["different", "unseen", "simulated", "edited_after", "trial"])
def test_no_credit_without_corresponding_final_evidence(tmp_path: Path, case: str) -> None:
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        run = Trace(p.state, store, p.path)
        cfg, entries = p.memory.inspect()
        if case != "unseen":
            assert p.memory.confirm(cfg.version, entries, run.rid)
        run.command(["pytest"] if case == "different" else CMD, simulated=case == "simulated")
        if case == "edited_after":
            run.edit()
        run.finish()
        if case == "trial":
            store.event(run.rid, "run.registered_trial", {})
        worker.learn(p.state, run.rid)
        assert all(not any(row.feedback.counts().values()) for row in p.memory.inspect()[1])


def test_legacy_entry_is_still_recallable_and_feedback_is_bounded(tmp_path: Path) -> None:
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        p = Project(tmp_path, store)
        p.complete()
        (row,) = p.memory.inspect()[1]
        old = Entry.model_validate_json(row.model_dump_json(exclude={"check", "feedback"}))
        assert old.matches(row)
        assert not row.matches(old)
        feedback = Feedback()
        for _ in range(40):
            feedback = feedback.shown(new_id("run"))
        assert len(feedback.recent) == 32
