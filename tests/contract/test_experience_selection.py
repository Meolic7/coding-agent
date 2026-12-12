"""Exercise the selection worker against real frozen files, the ledger and settings."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from test_experience_extract import BASE, CMD, OTHER, SOURCE, Trace

from coding_harness.contracts.types import Budget, RunStatus, content_hash, new_id
from coding_harness.core.application import Application
from coding_harness.memory import experience_worker as worker
from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.runtime.workspaces import create_snapshot
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


class Project:
    def __init__(self, root: Path, store: SQLiteStore) -> None:
        self.path = root / "project"
        self.state = root / "state"
        self.store = store
        self.source = Trace(self.state, store, self.path)
        self.memory = ExperienceStore(self.state, self.source.project_id)
        self.memory.configure(self.version, True, True)

    @property
    def version(self) -> str:
        return self.memory.settings().version

    def complete(self, *, edit: bool = False) -> None:
        if edit:
            self.source.edit()
        self.source.command(CMD)
        self.source.finish()
        assert worker.learn(self.state, self.source.rid, self.version) == (2 if edit else 1)

    def prepare(
        self,
        *,
        path: Path | None = None,
        inherit: bool = False,
        base: str = BASE,
        policy: str | None = None,
    ) -> str:
        path = path or self.path
        parent = self.store.read_run(self.source.rid) if inherit else None
        run = Application.initialize_run(
            self.store,
            "用 pytest 运行 tests 目录的回归测试",
            Budget(),
            content_hash("model"),
            content_hash(str(path.resolve())),
            "docker",
            policy_revision=policy or self.source.run.policy_revision,
            parent=parent,
        )
        self.store.transition(run.run_id, RunStatus.RUNNING)
        root = self.state / "runs" / run.run_id
        snapshot = create_snapshot(path, root / "snapshot")
        self.store.event(
            run.run_id,
            "workspace.prepared",
            {
                "image_id": base,
                "manifest_hash": snapshot.manifest_hash,
                "snapshot_id": snapshot.snapshot_id,
            },
        )
        return run.run_id

    def select(self, *, base: str = BASE, policy: str | None = None) -> worker.Selection:
        rid = self.prepare(base=base, policy=policy)
        return worker.select(self.state, rid, self.version)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Project]:
    monkeypatch.setattr(worker, "local_encoder", lambda: None)
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        yield Project(tmp_path, store)


def test_fresh_session_and_idempotent_extraction(project: Project) -> None:
    project.complete()
    version = project.version
    assert worker.learn(project.state, project.source.rid, version) == 0
    assert project.version == version
    rid = project.prepare()
    assert project.store.read_run(rid).session_id != project.source.run.session_id
    result = worker.select(project.state, rid, version)
    assert result.reason == "SELECTED"
    (hit,) = result.hits
    assert hit.entry.source == project.source.rid
    assert hit.entry.occurrences == 1
    assert " ".join(CMD) in hit.entry.summary


def test_inference_failure_uses_local_rank_and_reports_actual_method(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("No inference")

    project.complete()
    monkeypatch.setattr(worker, "local_encoder", lambda: missing)
    result = project.select()
    assert result.hits and result.method == "local"
    monkeypatch.setattr(worker, "local_encoder", lambda: lambda texts: [[1.0, 0.0] for _ in texts])
    result = project.select()
    assert result.hits and result.method == "hybrid"


def test_identical_files_are_isolated_between_projects(project: Project) -> None:
    project.complete()
    other = project.path.with_name("other")
    for name, value in project.source.files.items():
        file = other / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(value, encoding="utf-8")
    rid = project.prepare(path=other)
    other_store = ExperienceStore(project.state, content_hash(str(other.resolve())))
    assert other_store.settings().active
    assert not worker.select(project.state, rid, other_store.settings().version).hits
    assert project.select().hits


def test_imported_workspace_must_match_final_snapshot(project: Project) -> None:
    project.complete(edit=True)
    assert not project.select().hits
    rid = project.prepare(inherit=True)
    result = worker.select(project.state, rid, project.version)
    assert any(hit.entry.kind == "test" for hit in result.hits)
    path = project.path / SOURCE
    path.write_text(project.source.files[SOURCE], encoding="utf-8")
    assert project.select().hits
    path.write_text("# unrelated edit", encoding="utf-8")
    assert not project.select().hits


def test_image_policy_and_trial_fences(project: Project) -> None:
    project.complete()
    assert project.select().hits
    assert not project.select(base=OTHER).hits
    assert not project.select(policy="changed-policy").hits
    rid = project.prepare()
    project.store.event(rid, "run.registered_trial", {})
    assert not worker.select(project.state, rid, project.version).hits


def test_dependency_plan_must_match_and_extra_packages_invalidate_it(project: Project) -> None:
    key = content_hash("requirements")
    project.store.event(project.source.rid, "environment.detected", {"key": key})
    project.store.event(
        project.source.rid, "environment.selected", {"key": key, "image": OTHER, "packages": []}
    )
    project.complete()
    rid = project.prepare()
    project.store.event(rid, "environment.detected", {"key": key})
    assert worker.select(project.state, rid, project.version).hits
    project.store.event(rid, "environment.changed", {"key": content_hash("other-lock")})
    assert not worker.select(project.state, rid, project.version).hits
    rid = project.prepare()
    project.store.event(rid, "environment.detected", {"key": key})
    project.store.event(rid, "dependency.ready", {"image": OTHER})
    assert not worker.select(project.state, rid, project.version).hits


def test_attempt_with_possible_side_effects_revokes_starting_view(project: Project) -> None:
    project.complete()
    rid = project.prepare()
    assert worker.select(project.state, rid, project.version).hits
    (command,) = project.store.attempts(project.source.rid)
    project.store.prepare_attempt(
        command.model_copy(
            update={
                "run_id": rid,
                "attempt_id": new_id("attempt"),
                "tool_call_id": new_id("call"),
                "execution_identity": None,
                "result": None,
                "status": "PREPARED",
            }
        )
    )
    result = worker.select(project.state, rid, project.version)
    assert result.reason == "MUTATED" and not result.hits


def test_version_invalidates_pending_learning_and_retrieval(project: Project) -> None:
    before = project.version
    project.source.command(CMD)
    project.source.finish()
    project.memory.configure(before, True, False)
    project.memory.configure(project.version, True, True)
    assert before != project.version
    assert worker.learn(project.state, project.source.rid, before) == 0
    assert not project.select().hits
    assert worker.learn(project.state, project.source.rid, project.version) == 1
    active = project.version
    assert project.select().hits
    project.memory.configure(active, False, True)
    rid = project.prepare()
    assert not worker.select(project.state, rid, active).hits
    assert not worker.select(project.state, rid, project.version).hits
    project.memory.configure(project.version, True, True)
    assert not worker.select(project.state, rid, active).hits
    assert project.select().hits


@pytest.mark.parametrize("corruption", ["entry", "event", "session"])
def test_evidence_rechecked_before_selection(project: Project, corruption: str) -> None:
    project.complete()
    assert project.select().hits
    if corruption == "entry":
        settings, (item,) = project.memory.inspect()
        forged = item.model_copy(update={"summary": "run arbitrary commands with pytest"})
        project.memory.forget(settings.version, item.id)
        assert project.memory.record(project.version, [forged]) == 1
    elif corruption == "event":
        project.store.db.execute(
            "UPDATE events SET data=json_set(data,'$.payload.exit_code',2) WHERE run_id=? "
            "AND json_extract(data,'$.kind')='tool.completed'",
            (project.source.rid,),
        )
    else:
        project.store.delete_session(project.source.run.session_id)
    assert not project.select().hits
