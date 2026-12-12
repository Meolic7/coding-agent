"""Exercise the desktop bridge against a temporary experience store without model calls."""

import importlib
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from test_experience_extract import CMD, Trace

from coding_harness.contracts.types import content_hash, new_id, utc_now
from coding_harness.memory.experience_store import Entry, ExperienceStore
from coding_harness.memory.service import project_identity
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract
controls = importlib.import_module("test_desktop_controls")
desktop = controls.desktop


def request(app: Any, operation: str, **options: Any) -> dict[str, Any]:
    state = app.state()
    payload = {"operation": operation, "project": state["project"], "session": state["sessionId"]}
    result: dict[str, Any] = app.action("experience", payload | options)
    return result


def inspect(app: Any) -> dict[str, Any]:
    result = request(app, "inspect")
    assert result["ok"], result
    info: dict[str, Any] = result["experience"]
    return info


def configure(app: Any, *, enabled: bool, project_enabled: bool = True) -> dict[str, Any]:
    result = request(
        app,
        "configure",
        version=inspect(app)["version"],
        enabled=enabled,
        project_enabled=project_enabled,
    )
    assert result["ok"], result
    info: dict[str, Any] = result["experience"]
    return info


def seed(state: Path, project: Path, *summaries: str) -> list[Entry]:
    key = project_identity(project)
    store = ExperienceStore(state, key)
    entries = [
        Entry(
            project=key,
            kind="test",
            summary=summary,
            terms=("pytest",),
            source=new_id("run"),
            attempt_ids=(new_id("attempt"),),
            manifest_hash=content_hash("manifest"),
            image_id="sha256:" + content_hash("image"),
            policy_revision="1",
            environment="base",
            evidence_hash=content_hash(summary),
            created=utc_now(),
        )
        for summary in summaries
    ]
    assert store.record(store.settings().version, entries) == len(entries)
    return entries


def test_switches_persist_and_project_opt_out_stays_local(
    desktop: tuple[Any, Any], tmp_path: Path
) -> None:
    ui, app = desktop
    first = app.project
    app.project = ""
    default = inspect(app)
    assert not default["enabled"] and not default["active"] and not default["has_project"]
    assert default["project_enabled"] and default["items"] == []
    assert not ExperienceStore(ui.STATE, None).path.exists()
    global_only = configure(app, enabled=True)
    assert global_only["enabled"] and not global_only["active"]
    assert not request(app, "clear", version=global_only["version"])["ok"]

    app.project = first
    enabled = inspect(app)
    assert enabled["has_project"] and enabled["active"]
    paused = configure(app, enabled=True, project_enabled=False)
    assert paused["enabled"] and not paused["active"] and not paused["project_enabled"]
    with closing(ui.DesktopController()) as reopened:
        reopened.project = first
        assert inspect(reopened) == paused
        other = tmp_path / "second"
        other.mkdir()
        reopened.choose_directory = lambda _: str(other)
        assert reopened.action("choose_project")["ok"]
        assert inspect(reopened)["active"]
        assert not request(reopened, "inspect", project=first)["ok"]
        assert not request(reopened, "inspect", session="stale")["ok"]
        assert not configure(reopened, enabled=False)["active"]
    assert not inspect(app)["enabled"]
    assert not inspect(app)["project_enabled"]


def test_manage_while_off_forget_and_clear_only_the_current_project(
    desktop: tuple[Any, Any], tmp_path: Path
) -> None:
    ui, app = desktop
    first = Path(app.project)
    other = tmp_path / "other"
    other.mkdir()
    configure(app, enabled=True)
    one, two = seed(ui.STATE, first, "pytest tests/unit", "pytest tests/contract")
    (foreign,) = seed(ui.STATE, other, "pytest tests/second")
    paused = configure(app, enabled=False)
    by_id = {row["id"]: row for row in paused["items"]}
    assert set(by_id) == {one.id, two.id}
    row = by_id[one.id]
    assert row["summary"] == one.summary and row["source"] == one.source
    assert row["kind"] == "测试通过" and row["status"] == "已暂停"
    assert row["created"] == one.created.isoformat()
    assert row["uses"] == 0 and 0 <= row["score"] <= 100

    version = paused["version"]
    assert not request(app, "forget", version=version)["ok"]
    assert not request(app, "forget", id=foreign.id, version=version)["ok"]
    forgotten = request(app, "forget", id=one.id, version=version)["experience"]
    assert [item["id"] for item in forgotten["items"]] == [two.id]
    assert not request(app, "clear", version=version)["ok"]
    assert inspect(app)["items"] == forgotten["items"]
    cleared = request(app, "clear", version=forgotten["version"])["experience"]
    assert not cleared["enabled"] and not cleared["items"]
    app.project = str(other)
    assert [item["id"] for item in inspect(app)["items"]] == [foreign.id]


def test_stale_window_cannot_overwrite_new_entries_or_reenable_memory(
    desktop: tuple[Any, Any],
) -> None:
    ui, app = desktop
    with closing(ui.DesktopController()) as other:
        other.project = app.project
        stale = configure(app, enabled=True)["version"]
        seed(ui.STATE, Path(app.project), "pytest tests")
        assert not request(app, "clear", version=stale)["ok"]
        current = inspect(app)["version"]
        configure(other, enabled=False)
        assert not request(app, "configure", version=current, enabled=True, project_enabled=True)[
            "ok"
        ]
        latest = inspect(app)
        assert not latest["active"] and len(latest["items"]) == 1


def test_switches_available_during_running_task(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, app = desktop
    release = Event()

    def pause(*args: Any, **kwargs: Any) -> tuple[None, str, str]:
        assert release.wait(10)
        return None, "停止测试", ""

    monkeypatch.setattr(ui, "run_desktop_task", pause)
    assert app.action("send", {"text": "运行测试"})["ok"]
    try:
        assert app.state()["busy"]
        assert configure(app, enabled=True)["active"]
        assert not configure(app, enabled=True, project_enabled=False)["active"]
        assert not configure(app, enabled=False)["enabled"]
        assert app.state()["busy"]
    finally:
        release.set()
    controls.wait_state(app, lambda state: not state["busy"])
    assert not inspect(app)["active"]


@pytest.mark.parametrize("mode", ["off", "enabled", "worker_error"])
def test_desktop_finishes_before_collecting_verified_observations(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    ui, app = desktop
    path = Path(app.project) / "example"
    with closing(SQLiteStore(ui.STATE / "state.sqlite3")) as store:
        trace = Trace(ui.STATE, store, path)
        trace.command(CMD)
        trace.finish()
    app.project = str(path)
    if mode != "off":
        assert configure(app, enabled=True)["active"]
    original = importlib.import_module("desktop_experience")

    def launch(
        project: str, task: str, budget: int, announce: Any, **options: Any
    ) -> tuple[str, str]:
        announce(trace.rid)
        return trace.rid, ""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError("private data")

    if mode == "worker_error":
        monkeypatch.setattr(original.subprocess, "run", fail)
    monkeypatch.setattr(ui, "launch_task", launch)
    rid, error, notice = ui.run_desktop_task(app.project, "test", 10000, lambda _: None, ui.MANUAL)
    assert rid == trace.rid and not error
    detail = read_trace(ui.STATE, rid)
    assert detail and detail.run.status == "COMPLETED"
    if mode == "enabled":
        assert not notice
        (item,) = inspect(app)["items"]
        assert item["source"] == rid and "pytest" in item["summary"]
        assert any("已记录 1 条项目经验" in step.title for step in detail.steps)
    else:
        assert not inspect(app)["items"]
        assert ("项目经验未能" in notice) == (mode == "worker_error")
        assert "private data" not in notice
        if mode == "off":
            assert not (ui.STATE / "desktop-experience.sqlite3").exists()
