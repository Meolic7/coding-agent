import json
import sqlite3

import pytest

from coding_harness.contracts.types import Run, Session, content_hash, new_id, utc_now
from coding_harness.state.sqlite import _APPROVAL_SCHEMA, _MODEL_SCHEMA, _SCHEMA, SQLiteStore

pytestmark = pytest.mark.unit


def version_one(path):
    session = Session(session_id=new_id("session"), project_id="legacy-project")
    run = Run(
        run_id=new_id("run"),
        session_id=session.session_id,
        task_text="legacy",
        execution_mode="simulated",
        model_config_hash=content_hash("legacy"),
        budget={},
    )
    legacy_data = run.model_dump(mode="json")
    legacy_data.pop("cancel_requested")
    legacy_data.pop("cleanup_status")
    with sqlite3.connect(path) as db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO schema_migrations VALUES(1, ?)", (utc_now().isoformat(),))
        db.execute(
            "INSERT INTO sessions VALUES(?,?)", (session.session_id, session.model_dump_json())
        )
        db.execute(
            "INSERT INTO runs VALUES(?,?,?)",
            (
                run.run_id,
                run.session_id,
                json.dumps(legacy_data),
            ),
        )
    return run


def test_version_one_upgrade_preserves_existing_json_and_history(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    legacy = version_one(path)
    store = SQLiteStore(path)
    try:
        assert store.read_run(legacy.run_id) == legacy
        raw = store.db.execute("SELECT data FROM runs WHERE run_id=?", (legacy.run_id,)).fetchone()[
            0
        ]
        assert "cancel_requested" not in json.loads(raw)
        assert store.approvals(legacy.run_id) == []
        assert store.db.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(1,), (2,), (3,), (4,), (5,)]
    finally:
        store.close()
    reopened = SQLiteStore(path)
    try:
        assert reopened.read_run(legacy.run_id) == legacy
    finally:
        reopened.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_migration_leaves_no_partial_approval_schema(tmp_path, monkeypatch, legacy):
    path = tmp_path / "state.sqlite3"
    run = version_one(path) if legacy else None
    original = SQLiteStore._apply_migration

    def fail_after_create(self, version):
        original(self, version)
        if version == 2:
            raise sqlite3.OperationalError("injected migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "_apply_migration", fail_after_create)
        with pytest.raises(sqlite3.OperationalError):
            SQLiteStore(path)
    with sqlite3.connect(path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "approvals" not in tables
        if legacy:
            assert db.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]
        else:
            assert tables == set()
    recovered = SQLiteStore(path)
    try:
        if run:
            assert recovered.read_run(run.run_id) == run
    finally:
        recovered.close()


def test_missing_migration_history_is_rejected_without_creating_approval_table(tmp_path):
    path = tmp_path / "unsupported.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT)")
        db.execute("INSERT INTO schema_migrations VALUES(2, 'invalid-chain')")
    with pytest.raises(ValueError, match="schema"):
        SQLiteStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("schema_migrations",)
        ]


def test_version_two_upgrade_is_atomic_and_preserves_legacy_run(tmp_path, monkeypatch):
    path = tmp_path / "version-two.sqlite3"
    run = version_one(path)
    with sqlite3.connect(path) as db:
        db.executescript(_APPROVAL_SCHEMA)
        db.execute("INSERT INTO schema_migrations VALUES(2, ?)", (utc_now().isoformat(),))
    original = SQLiteStore._apply_migration

    def fail_after_create(self, version):
        original(self, version)
        if version == 3:
            raise sqlite3.OperationalError("injected model ledger migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "_apply_migration", fail_after_create)
        with pytest.raises(sqlite3.OperationalError):
            SQLiteStore(path)
    with sqlite3.connect(path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name='model_requests'"
        ).fetchall()
        assert db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall() == [
            (1,),
            (2,),
        ]
    store = SQLiteStore(path)
    try:
        assert store.read_run(run.run_id) == run
        assert store.model_requests(run.run_id) == []
    finally:
        store.close()


def test_version_three_memory_migration_rolls_back_and_preserves_source_json(tmp_path, monkeypatch):
    path = tmp_path / "version-three.sqlite3"
    run = version_one(path)
    with sqlite3.connect(path) as db:
        db.executescript(_APPROVAL_SCHEMA + _MODEL_SCHEMA)
        db.executemany("INSERT INTO schema_migrations VALUES(?, ?)", [(2, "legacy"), (3, "legacy")])
        before = db.execute("SELECT data FROM runs").fetchone()[0]
    original = SQLiteStore._apply_migration

    def fail_after_create(self, version):
        original(self, version)
        if version == 4:
            raise sqlite3.OperationalError("injected memory migration failure")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "_apply_migration", fail_after_create)
        with pytest.raises(sqlite3.OperationalError):
            SQLiteStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version FROM schema_migrations").fetchall() == [(1,), (2,), (3,)]
        assert db.execute("SELECT name FROM sqlite_master WHERE name='memories'").fetchall() == []
        assert db.execute("SELECT data FROM runs").fetchone()[0] == before
    store = SQLiteStore(path)
    try:
        assert store.read_run(run.run_id) == run
        assert store.memories(content_hash("legacy-project")) == []
        assert store.db.execute("SELECT data FROM runs").fetchone()[0] == before
    finally:
        store.close()
