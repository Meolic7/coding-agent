"""Exercise the desktop project environment bridge without Docker, network or host installs."""

import importlib
from contextlib import closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

from coding_harness.runtime.environment_plan import EnvironmentPlan

pytestmark = pytest.mark.contract
controls = importlib.import_module("test_desktop_controls")
desktop = controls.desktop
BASE = "sha256:" + "1" * 64
IMAGE = "sha256:" + "2" * 64


@pytest.fixture
def operations(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[tuple[str, str]]:
    module = importlib.import_module("desktop_environment")
    calls: list[tuple[str, str]] = []
    cache: set[str] = set()

    class Cache:
        async def lookup(self, plan: EnvironmentPlan) -> str | None:
            if plan.kind == "base":
                return BASE
            return IMAGE if plan.key in cache else None

        async def size(self, image: str) -> int:
            assert image in (BASE, IMAGE)
            return 4096

        async def build(self, plan: EnvironmentPlan, *, rebuild: bool = False) -> str:
            calls.append(("rebuild" if rebuild else "build", plan.key))
            cache.add(plan.key)
            return IMAGE

        async def clean(self, plan: EnvironmentPlan) -> bool:
            calls.append(("clean", plan.key))
            cache.remove(plan.key)
            return True

    def host_path(state: Path, plan: EnvironmentPlan) -> Path:
        return state / "host" / plan.key[:16]

    def sync(state: Path, plan: EnvironmentPlan) -> Path:
        calls.append(("host_sync", plan.key))
        target = host_path(state, plan)
        target.mkdir(parents=True)
        return target

    report = SimpleNamespace(image_id=BASE, blockers=[])
    monkeypatch.setattr(module, "user_config_path", lambda _: tmp_path / "config")
    monkeypatch.setattr(module, "docker_report", lambda sandbox: report)
    monkeypatch.setattr(module, "EnvironmentCache", lambda *args, **kwargs: Cache())
    monkeypatch.setattr(module, "sync_host", sync)
    monkeypatch.setattr(module, "host_path", host_path)
    monkeypatch.setattr(
        module, "host_command", lambda plan: "pip install" if plan.kind == "pip" else ""
    )
    root = tmp_path / "demo"
    root.mkdir()
    (root / "requirements.txt").write_bytes(b"pytest==9.2.0\n")
    desktop[1].project = str(root.resolve())
    return calls


def request(controller: Any, operation: str, **options: str) -> dict[str, Any]:
    state = controller.state()
    payload = {"project": state["project"], "session": state["sessionId"], "operation": operation}
    result: dict[str, Any] = controller.action("environment", payload | options)
    return result


def test_save_per_project_and_reject_stale_ui(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]], tmp_path: Path
) -> None:
    ui, app = desktop
    first = app.project
    assert request(app, "inspect")["environment"]["mode"] == "auto"
    saved = request(app, "save", mode="base")
    assert saved["ok"], saved
    assert saved["environment"]["kind"] == "base"
    assert not request(app, "save", mode="image", custom_image="latest")["ok"]
    with closing(ui.DesktopController()) as reopened:
        reopened.project = first
        assert request(reopened, "inspect")["environment"]["mode"] == "base"
    other = tmp_path / "second"
    other.mkdir()
    app.choose_directory = lambda _: str(other)
    assert app.action("choose_project")["ok"]
    assert not request(app, "save", project=first, mode="base")["ok"]
    assert not request(app, "save", session="expired", mode="base")["ok"]
    assert request(app, "inspect")["environment"]["mode"] == "auto"
    assert operations == []


def test_dockerfile_preview_and_build_are_bound_to_the_same_bytes(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]]
) -> None:
    _, app = desktop
    recipe = Path(app.project) / "Dockerfile"
    recipe.write_bytes(b"FROM {{BASE_IMAGE}}\nRUN pip install six==1.17.0\n")
    info = request(app, "save", mode="dockerfile")["environment"]
    assert "RUN pip install six==1.17.0" in info["recipe"]
    recipe.write_bytes(b"FROM {{BASE_IMAGE}}\nRUN pip install requests\n")
    assert not request(app, "build", key=info["key"])["ok"]
    assert not operations


def test_build_clean_and_host_sync_require_current_manifest(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]]
) -> None:
    _, app = desktop
    info = request(app, "inspect")["environment"]
    assert info["kind"] == "pip" and not info["cached"]
    assert info["files"] == ["requirements.txt"] and "pytest" in info["packages"]
    key, host_key = info["key"], info["host_key"]
    assert key and host_key and key != host_key
    assert not request(app, "host_sync", key=key)["ok"]
    assert not request(app, "build", key=host_key)["ok"]
    assert operations == []
    built = request(app, "build", key=key)["environment"]
    assert built["cached"] and built["size"] == 4096
    assert not request(app, "clean", key=key)["environment"]["cached"]
    result = request(app, "host_sync", key=host_key)
    assert result["ok"], result
    synced = result["environment"]
    assert synced["host_path"] == info["host_path"] and not synced["host_key"]
    assert not request(app, "host_sync", key=host_key)["ok"]
    (Path(app.project) / "requirements.txt").write_bytes(b"ruff==0.15.0\n")
    assert request(app, "inspect")["environment"]["key"] != key
    for operation in ("build", "clean", "host_sync"):
        stale = host_key if operation == "host_sync" else key
        assert not request(app, operation, key=stale)["ok"]
        assert not request(app, operation)["ok"]
    assert operations == [("build", key), ("clean", key), ("host_sync", host_key)]


def test_host_environment_survives_docker_outage(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, app = desktop
    module = importlib.import_module("desktop_environment")
    online = request(app, "inspect")["environment"]
    offline = SimpleNamespace(image_id=None, blockers=["DOCKER_DAEMON_UNREACHABLE"])
    with monkeypatch.context() as patch:
        patch.setattr(module, "docker_report", lambda sandbox: offline)
        info = request(app, "inspect")["environment"]
        assert info["docker_notice"] and not info["error"]
        assert info["key"] != online["key"]
        assert info["host_key"] == online["host_key"] and info["host_path"] == online["host_path"]
        assert not request(app, "build", key=info["key"])["ok"]
        synced = request(app, "host_sync", key=online["host_key"])["environment"]
        assert synced["message"] and synced["docker_notice"] and not synced["error"]
    restored = request(app, "inspect")["environment"]
    assert not restored["docker_notice"] and not restored["host_key"]
    assert restored["host_path"] == online["host_path"]
    assert operations == [("host_sync", online["host_key"])]


def test_active_run_blocks_environment_changes(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, app = desktop
    key = request(app, "inspect")["environment"]["key"]
    release = Event()

    def pause(*args: Any, **kwargs: Any) -> tuple[None, str, str]:
        assert release.wait(10)
        return None, "停止测试", ""

    monkeypatch.setattr(ui, "run_desktop_task", pause)
    assert app.action("send", {"text": "运行测试"})["ok"]
    try:
        assert app.state()["busy"]
        for operation in ("save", "build", "clean", "host_sync"):
            assert not request(app, operation, mode="base", key=key)["ok"]
    finally:
        release.set()
    controls.wait_state(app, lambda state: not state["busy"])
    assert request(app, "inspect")["environment"]["mode"] == "auto"
    assert not operations


def test_pending_manifest_is_available_to_sandbox_only(
    desktop: tuple[Any, Any], operations: list[tuple[str, str]], tmp_path: Path
) -> None:
    ui, _ = desktop
    original = {"requirements.txt": b"pytest==9.2.0\n"}
    proposed = {"requirements.txt": b"ruff==0.15.0\n"}
    _, run, project, _ = importlib.import_module("test_apply_review").source(
        tmp_path, original=original, proposed=proposed
    )
    with closing(ui.DesktopController()) as app:
        controls.wait_state(app, lambda state: state["exported"])
        assert app.action("load_patch", {"id": run.run_id})["ok"]
        info = request(app, "inspect")["environment"]
        assert "ruff" in info["packages"] and "pytest" not in info["packages"]
        assert not info["host_command"] and not info["host_key"]
        assert not request(app, "host_sync", key=info["key"])["ok"]
        assert request(app, "build", key=info["key"])["ok"]
        assert operations == [("build", info["key"])]
        assert (project / "requirements.txt").read_bytes() == original["requirements.txt"]
