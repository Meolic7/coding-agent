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


def test_desktop_launch_enables_library_only_for_the_child(
    controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    ui = importlib.import_module("coding_agent_desktop")
    monkeypatch.setenv("SystemRoot", controller.project)
    monkeypatch.delenv("HARNESS_DESKTOP_SKILLS", raising=False)

    def capture(shell: Path, request: dict[str, Any], env: dict[str, str], announce: Any) -> None:
        assert env["HARNESS_DESKTOP_SKILLS"] == "1"
        assert request["task"] == "请用$check-ui检查"

    monkeypatch.setattr(ui, "_launch_request", capture)
    ui.launch_task(controller.project, "请用$check-ui检查", 50000, None)
    assert "HARNESS_DESKTOP_SKILLS" not in os.environ


@WINDOWS
@pytest.mark.parametrize("kind", ["file", "folder"])
def test_global_import_without_project_persists_across_projects_and_restart(
    controller: Any, tmp_path: Path, kind: str
) -> None:
    source = make_skill(tmp_path)
    first = Path(controller.project)
    other = tmp_path / "项目 B"
    other.mkdir()
    controller.project = ""
    controller.choose_skill_file = lambda: str(source / "SKILL.md")
    controller.choose_directory = lambda initial_dir: str(source)
    chosen = action(controller, "choose", scope="global", kind=kind)
    assert chosen["ok"], chosen
    preview = chosen["preview"]
    destination = tmp_path / "state" / PATH
    assert preview["scope"] == "global" and not preview["shadowed"]
    assert Path(preview["destination"]) == destination.parent and not destination.exists()
    applied = action(
        controller, "import", token=preview["token"], scope="global", destination=str(other)
    )
    assert applied["ok"] and applied["scope"] == "global", applied
    assert destination.read_bytes() == HEADER
    assert (tmp_path / "state" / POLICY).read_bytes() == EXPLICIT
    assert destination.with_name("notes.md").is_file() == (kind == "folder")
    assert not action(controller, "choose", scope="global", kind=kind)["ok"]
    with closing(type(controller)()) as reopened:
        for project in ("", str(first), str(other)):
            reopened.project = project
            (item,) = action(reopened, "list")["skills"]["items"]
            assert item["scope"] == "global" and not item["implicit"]
            assert item["path"] == ".global-skills/check-ui/SKILL.md"
            assert item["name"] == "check-ui" and "Body is private" not in str(item)
    assert not (first / ".agents").exists() and not (other / ".agents").exists()


@WINDOWS
@pytest.mark.parametrize("first_scope", ["project", "global"])
def test_same_name_overrides_only_in_current_project(
    controller: Any, tmp_path: Path, first_scope: str
) -> None:
    source = make_skill(tmp_path) / "SKILL.md"
    controller.choose_skill_file = lambda: str(source)
    second_scope = "global" if first_scope == "project" else "project"
    for index, scope in enumerate([first_scope, second_scope]):
        source.write_bytes(HEADER.replace(b"Review the UI", scope.encode()))
        chosen = action(controller, "choose", scope=scope, kind="file")
        assert chosen["ok"], chosen
        preview = chosen["preview"]
        assert preview["shadowed"] == bool(index)
        assert action(controller, "import", scope=scope, token=preview["token"])["ok"]
    (local,) = action(controller, "list")["skills"]["items"]
    assert local["scope"] == local["description"] == "project" and local["shadows_global"]
    other = tmp_path / "another"
    other.mkdir()
    controller.project = str(other)
    (shared,) = action(controller, "list")["skills"]["items"]
    assert shared["scope"] == shared["description"] == "global"


@WINDOWS
def test_preview_cannot_change_destination_or_replay_after_scope_error(
    controller: Any, tmp_path: Path
) -> None:
    source = make_skill(tmp_path) / "SKILL.md"
    controller.choose_skill_file = lambda: str(source)
    assert not action(controller, "choose", scope="unexpected", kind="file")["ok"]
    for scope, forged in [("project", "global"), ("global", "project")]:
        token = action(controller, "choose", scope=scope, kind="file")["preview"]["token"]
        assert not action(controller, "import", token=token, scope=forged)["ok"]
        assert not action(controller, "import", token=token, scope=scope)["ok"]
    token = action(controller, "choose", scope="global", kind="file")["preview"]["token"]
    original = Path(controller.project)
    controller.project = ""
    assert not action(controller, "import", scope="global", token=token)["ok"]
    assert not (original / PATH).exists() and not (tmp_path / "state" / PATH).exists()


def test_global_skipped_details_and_alias_collision_do_not_hide_project_skills(
    controller: Any, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    target = state / PATH
    target.parent.mkdir(parents=True)
    target.write_bytes(HEADER)
    broken = target.parent.with_name("invalid")
    broken.mkdir()
    (broken / "SKILL.md").write_bytes(b"bad")
    project = Path(controller.project)
    local = project / PATH.replace("check-ui", "local-review")
    local.parent.mkdir(parents=True)
    local.write_bytes(HEADER.replace(b"check-ui", b"local-review"))
    info = action(controller, "list")["skills"]
    assert [i["scope"] for i in info["items"]] == ["project", "global"]
    assert info["skipped"][0]["scope"] == "global"
    (project / ".global-skills").mkdir()
    info = action(controller, "list")["skills"]
    assert [i["scope"] for i in info["items"]] == ["project"]
    assert ".global-skills" in info["notice"]


def test_unavailable_library_preserves_project_skills(controller: Any, tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / ".agents").write_bytes(b"not a directory")
    local = Path(controller.project) / PATH
    local.parent.mkdir(parents=True)
    local.write_bytes(HEADER)
    info = action(controller, "list")["skills"]
    assert [i["scope"] for i in info["items"]] == ["project"]
    assert info["skipped"][0]["scope"] == "global"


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
