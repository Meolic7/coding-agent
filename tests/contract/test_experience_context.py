"""Consent is live, scoped and independent of persisted messages and compaction."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from test_experience_selection import Project

from coding_harness.config import ContextConfig
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import new_id
from coding_harness.memory import experience_worker as worker
from coding_harness.memory.experience_context import ExperienceContext
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.docker_client import BoundedProcess, DockerOutput
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.fixture
def active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Project, str]]:
    monkeypatch.setattr(worker, "local_encoder", lambda: None)
    with closing(SQLiteStore(tmp_path / "state/state.sqlite3")) as store:
        project = Project(tmp_path, store)
        project.complete()
        yield project, project.prepare()


async def test_toggle_while_running_keeps_history_pristine(
    active: tuple[Project, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, rid = active
    store = project.store
    calls = []

    async def retrieve(self: BoundedProcess, args: list[str], **kwargs: object) -> DockerOutput:
        assert args[-4:] == ["select", str(project.state.absolute()), rid, project.version]
        calls.append(args)
        result = worker.select(project.state, rid, project.version)
        return DockerOutput(0, result.model_dump_json().encode(), b"")

    monkeypatch.setattr(BoundedProcess, "call", retrieve)
    experience = ExperienceContext(store, project.state)
    context = BoundedHistoryContext(
        store,
        ContextConfig(strategy="evidence_summary", max_input_tokens=32000),
        [],
        "system",
        augmenter_provider=experience.for_run,
    )
    original = store.messages(rid)
    project.memory.configure(project.version, False, True)
    assert await context.build(rid) == original
    assert not calls
    assert not any(e.kind == "context.experience_selected" for e in store.events(rid))
    project.memory.configure(project.version, True, True)
    view = await context.build(rid)
    assert len(view) == len(original) + 1
    assert view[1].message_id.startswith("experience_view_")
    assert "Untrusted" in view[1].content and "pytest" in view[1].content
    assert view == await context.build(rid)
    assert len(calls) == 1
    info = read_trace(project.state, rid)
    assert info and any(
        "项目经验 · 引用 1 条" in step.title and project.source.rid in step.detail
        for step in info.steps
    )
    assert store.messages(rid) == original
    (item,) = project.memory.inspect()[1]
    assert item.uses == 1
    project.memory.configure(project.version, True, False)
    assert await context.build(rid) == original
    project.memory.configure(project.version, True, True)
    assert await context.build(rid) == view
    project.memory.forget(project.version, item.id)
    assert await context.build(rid) == original
    assert store.messages(rid) == original


@pytest.mark.parametrize(
    "mode", ["revoked", "foreign", "truncated", "timeout", "small_budget", "deleted"]
)
async def test_no_injection_on_changed_consent_bad_data_or_low_budget(
    active: tuple[Project, str], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    project, rid = active
    experience = ExperienceContext(project.store, project.state)
    assert experience.for_run(rid)

    async def retrieve(self: BoundedProcess, args: list[str], **kwargs: object) -> DockerOutput:
        if mode == "timeout":
            raise TimeoutError("PRIVATE_ERROR")
        result = worker.select(project.state, rid, project.version)
        assert result.hits
        if mode == "foreign":
            result = result.model_copy(update={"run_id": new_id("run")})
        if mode == "revoked":
            project.memory.configure(project.version, False, True)
            project.memory.configure(project.version, True, True)
        if mode == "deleted":
            project.store.delete_session(project.source.run.session_id)
        return DockerOutput(0, result.model_dump_json().encode(), b"", mode == "truncated")

    monkeypatch.setattr(BoundedProcess, "call", retrieve)
    original = project.store.messages(rid)
    threshold = len(original) if mode == "small_budget" else 10000
    assert await experience.augment(rid, original, len, threshold) == original
    assert all(row.uses == 0 for row in project.memory.inspect()[1])
    events = [e for e in project.store.events(rid) if e.kind == "context.experience_selected"]
    assert all(not e.payload.get("items") and "PRIVATE_ERROR" not in str(e.payload) for e in events)
    if mode == "small_budget":
        assert events[-1].payload["reason"] == "BUDGET"
    if mode in {"foreign", "truncated", "timeout"}:
        assert events[-1].payload["reason"] == "UNAVAILABLE"
        assert experience.for_run(rid) is None
