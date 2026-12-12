from datetime import timedelta
from pathlib import Path

import pytest

from coding_harness.contracts.types import content_hash, new_id, utc_now
from coding_harness.memory.experience_store import CAPACITY, Entry, ExperienceStore

pytestmark = pytest.mark.unit
PROJECT = content_hash("project")


def entry(text: str = "pytest", project: str = PROJECT) -> Entry:
    return Entry(
        project=project,
        source=new_id("run"),
        attempt_ids=(new_id("attempt"),),
        kind="test",
        summary=text,
        terms=("pytest",),
        created=utc_now(),
        evidence_hash=content_hash(text),
        manifest_hash=content_hash("snapshot"),
        image_id="sha256:" + content_hash("worker"),
        policy_revision="v1",
        environment="base",
    )


def test_inert_defaults_and_live_global_project_switches(tmp_path: Path) -> None:
    global_store = ExperienceStore(tmp_path, None)
    one = ExperienceStore(tmp_path, PROJECT)
    two = ExperienceStore(tmp_path, content_hash("other"))
    assert one.inspect()[1] == [] and not one.settings().active
    assert not one.record(one.settings().version, [entry()])
    assert not one.path.exists()
    old = one.settings().version
    global_store.configure(global_store.settings().version, True, True)
    assert one.settings().active and two.settings().active
    with pytest.raises(ValueError):
        one.configure(old, False, False)
    one.configure(one.settings().version, True, False)
    assert not one.settings().active and two.settings().active
    global_store.configure(global_store.settings().version, False, True)
    assert not two.settings().active
    global_store.configure(global_store.settings().version, True, True)
    assert not ExperienceStore(tmp_path, PROJECT).settings().active


def test_record_idempotency_usage_revoke_and_forget(tmp_path: Path) -> None:
    db = ExperienceStore(tmp_path, PROJECT)
    db.configure(db.settings().version, True, True)
    first, second = entry(), entry()
    assert db.record(db.settings().version, [first, first]) == 1
    assert db.record(db.settings().version, [first]) == 0
    assert db.record(db.settings().version, [second]) == 1
    cfg, items = db.inspect()
    assert len(items) == 1 and items[0].source == second.source and items[0].occurrences == 2
    run_id = new_id("run")
    assert db.confirm(cfg.version, items, run_id)
    assert db.confirm(cfg.version, items, run_id)
    assert db.inspect()[1][0].uses == 1
    assert not db.confirm(cfg.version, [first], run_id)
    db.configure(cfg.version, False, True)
    assert not db.confirm(cfg.version, items, run_id)
    assert db.record(cfg.version, [entry("new")]) == 0
    assert not db.inspect()[1] and db.inspect(manage=True)[1][0].uses == 1
    with pytest.raises(ValueError):
        db.forget(cfg.version, second.id)
    db.configure(db.settings().version, True, True)
    assert not db.record(cfg.version, [entry("late write")])
    with pytest.raises(ValueError):
        db.forget(db.settings().version, "does-not-exist")
    db.forget(db.settings().version, second.id)
    assert not db.inspect()[1]


def test_project_isolation_rollback_and_clear(tmp_path: Path) -> None:
    one = ExperienceStore(tmp_path, PROJECT)
    other = content_hash("other")
    two = ExperienceStore(tmp_path, other)
    one.configure(one.settings().version, True, True)
    one.record(one.settings().version, [entry()])
    with pytest.raises(ValueError):
        one.record(one.settings().version, [entry("test"), entry("other", other)])
    assert len(one.inspect()[1]) == 1 and not two.inspect()[1]
    assert two.record(two.settings().version, [entry("other", other)]) == 1
    stamp = one.settings().version
    one.forget(stamp, None)
    assert not one.inspect()[1] and len(two.inspect()[1]) == 1
    assert not one.record(stamp, [entry("late")])


def test_bound_and_age_out(tmp_path: Path) -> None:
    db = ExperienceStore(tmp_path, PROJECT)
    db.configure(db.settings().version, True, True)
    db.record(db.settings().version, [entry(str(i)) for i in range(CAPACITY + 10)])
    cfg, items = db.inspect()
    assert len(items) == CAPACITY
    db.record(cfg.version, [], utc_now() + timedelta(days=200))
    assert db.inspect()[1] == []
