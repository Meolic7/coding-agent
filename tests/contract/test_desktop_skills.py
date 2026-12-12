"""Desktop skills are local, session-scoped and never written by a listing or preview."""

import importlib
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.contract
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Windows skill installation")
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PATH = ".agents/skills/check-ui/SKILL.md"
POLICY = ".agents/skills/check-ui/agents/openai.yaml"
HEADER = b"---\nname: check-ui\ndescription: Review the UI\n---\nBody is private."
EXPLICIT = b"policy:\n  allow_implicit_invocation: false\n"


@pytest.fixture
def controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    ui = importlib.import_module("coding_agent_desktop")
    monkeypatch.setattr(ui, "STATE", tmp_path / "state")
    target = tmp_path / "项目 A"
    target.mkdir()
    with closing(ui.DesktopController()) as app:
        app.project = str(target.resolve())
        yield app


def action(app: Any, operation: str, **extra: Any) -> dict[str, Any]:
    params = dict(project=app.project, session=app.sid, operation=operation)
    result: dict[str, Any] = app.action("skills", params | extra)
    return result


def make_skill(root: Path) -> Path:
    folder = root / "local-skill"
    (folder / "agents").mkdir(parents=True)
    (folder / "agents/openai.yaml").write_bytes(EXPLICIT)
    (folder / "SKILL.md").write_bytes(HEADER)
    (folder / "notes.md").write_bytes(b"optional")
    return folder


def test_list_existing_metadata_without_revealing_body_or_reading_another_scope(
    controller: Any,
) -> None:
    project = Path(controller.project)
    item = project / PATH
    item.parent.mkdir(parents=True)
    item.write_bytes(HEADER)
    broken = item.parent.with_name("broken") / "SKILL.md"
    broken.parent.mkdir()
    broken.write_bytes(HEADER)
    info = action(controller, "list")["skills"]
    assert [s["name"] for s in info["items"]] == ["check-ui"]
    assert info["items"][0]["implicit"] and info["items"][0]["path"] == PATH
    assert info["skipped"][0]["name"] == "broken"
    assert "Body is private" not in str(info)
    assert not action(controller, "list", project="elsewhere")["ok"]
    assert not action(controller, "list", session="unknown")["ok"]
    controller.project = ""
    assert action(controller, "list")["skills"]["items"] == []
    assert not action(controller, "choose", kind="file")["ok"]


@WINDOWS
@pytest.mark.parametrize("kind", ["file", "folder"])
def test_picker_and_one_time_preview_only_write_after_confirmation(
    controller: Any, tmp_path: Path, kind: str
) -> None:
    source = make_skill(tmp_path)
    controller.choose_skill_file = lambda: str(source / "SKILL.md")
    controller.choose_directory = lambda initial_dir: str(source)
    project = Path(controller.project)
    assert not action(controller, "import", source=str(source), token="forged")["ok"]
    result = action(controller, "choose", kind=kind, source=str(tmp_path), destination="ignored")
    assert result["ok"], result
    view = result["preview"]
    assert view["name"] == "check-ui" and not view["implicit"]
    assert view["count"] == (2 if kind == "file" else 3)
    assert Path(view["destination"]) == (project / PATH).parent
    assert not (project / ".agents").exists()
    applied = action(controller, "import", token=view["token"])
    assert applied["ok"] and applied["imported"] == "check-ui", applied
    assert (project / PATH).read_bytes() == HEADER
    assert (project / POLICY).read_bytes() == EXPLICIT
    assert (project / PATH).with_name("notes.md").exists() == (kind == "folder")
    assert not action(controller, "import", token=view["token"])["ok"]
    assert not action(controller, "choose", kind=kind)["ok"]
    assert not action(controller, "list")["skills"]["items"][0]["implicit"]


@WINDOWS
def test_cancel_switch_edit_and_busy_prevent_writes(controller: Any, tmp_path: Path) -> None:
    source = make_skill(tmp_path) / "SKILL.md"
    controller.choose_skill_file = lambda: str(source)

    def prepare() -> str:
        result = action(controller, "choose", kind="file")
        return str(result["preview"]["token"])

    initial = Path(controller.project)
    token = prepare()
    controller.choose_skill_file = lambda: None
    assert action(controller, "choose", kind="file")["cancelled"]
    assert not action(controller, "import", token=token)["ok"]
    controller.choose_skill_file = lambda: str(source)
    token = prepare()
    other = tmp_path / "other"
    other.mkdir()
    controller.project = str(other)
    assert not action(controller, "import", token=token)["ok"]
    controller.project = str(initial)
    token = prepare()
    source.write_bytes(HEADER + b"changed")
    assert not action(controller, "import", token=token)["ok"]
    controller._environment_busy = True
    assert not action(controller, "choose", kind="file")["ok"]
    assert action(controller, "list")["ok"]
    assert not (initial / ".agents").exists() and not (other / ".agents").exists()


def test_session_skill_preview_inherits_unapplied_changes_and_detects_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    ui = importlib.import_module("coding_agent_desktop")
    audit = importlib.import_module("test_apply_review")
    old = PATH.replace("check-ui", "gone")
    state, run, project, _ = audit.source(
        tmp_path,
        original={old: HEADER.replace(b"check-ui", b"gone")},
        proposed={PATH: HEADER, POLICY: EXPLICIT},
    )
    monkeypatch.setattr(ui, "STATE", state)
    # Match the directory binding used by the real desktop before opening the session.
    with closing(ui.SQLiteStore(state / "state.sqlite3")) as store:
        store.event(run.run_id, "workspace.prepare_intent", {"source_root_ref": str(project)})
    with closing(ui.DesktopController()) as app:
        assert app.sid == run.session_id
        assert app.project == str(project)
        result = action(app, "list")
        assert result["ok"], result
        info = result["skills"]
        assert info["notice"] and len(info["items"]) == 1
        assert info["items"][0]["name"] == "check-ui" and not info["items"][0]["implicit"]
        assert not (project / PATH).exists()
        if sys.platform == "win32":
            folder = make_skill(tmp_path)
            app.choose_directory = lambda initial_dir: str(folder)
            rejected = action(app, "choose", kind="folder")
            assert not rejected["ok"] and "补丁" in rejected["error"]
        (project / PATH).parent.mkdir(parents=True)
        (project / PATH).write_bytes(HEADER + b"local changes")
        result = action(app, "list")["skills"]
        assert not result["items"] and "冲突" in result["skipped"][0]["reason"]
