"""Exercise the real WebView controller with in-memory Docker fixtures only."""

import importlib
import json
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.contract
RID = "run_" + "1" * 32
NAME = "harness-" + RID
ATTEMPT = "attempt_" + "2" * 32
CID = "3" * 64
OTHER = "run_" + "4" * 32
ENGINE = ("local", "linux fixture")
Row = dict[str, Any]


def volume(rid: str) -> Row:
    labels = {
        "com.coding-harness.run": rid,
        "com.coding-harness.managed": "true",
        "com.coding-harness.workspace-layout": "project",
        "com.coding-harness.volume-attempt": ATTEMPT,
    }
    return dict(
        Name="harness-" + rid,
        Labels=labels,
        Driver="local",
        Scope="local",
        Options=None,
        CreatedAt="2026-11-21",
    )


@pytest.fixture
def ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    module = importlib.import_module("coding_agent_desktop")
    monkeypatch.setattr(module, "STATE", tmp_path)
    app = module.DesktopController()
    try:
        yield app
    finally:
        app.close()


@pytest.fixture
def api(ui: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    service = importlib.import_module("desktop_sandbox")
    reports = tmp_path / "evals" / "swebench"
    reports.mkdir(parents=True)
    (reports / "lite-example.json").write_text(
        json.dumps(
            {
                "cases": [
                    dict(run_id=RID, patch_sha256="a" * 64, result="resolved", stop="COMPLETED"),
                    dict(run_id=OTHER, patch_sha256="b" * 64, result="incomplete"),
                    dict(
                        run_id=OTHER,
                        patch_sha256="b" * 64,
                        result="unresolved",
                        stop="MODEL_TOKEN_BUDGET",
                    ),
                ]
            }
        )
    )
    monkeypatch.setattr(service, "REPORTS", reports)
    return service


@pytest.fixture
def client(api: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Any:
    docker = AsyncMock()
    docker.endpoint = "local"
    volumes = {v["Name"]: v for v in (volume(RID), volume(OTHER))}
    images = [dict(Repository="coding-harness-project", Tag="worker", Size="25MB", Containers="0")]
    inventory = api.Inventory(ENGINE, volumes, set(volumes), {}, [], images, {NAME: 100})
    docker.inventory.return_value = inventory
    docker.remove_evaluation_volume.return_value = True
    docker.remove_container.return_value = True
    monkeypatch.setattr(api, "LocalDocker", lambda: docker)
    return docker


def preview(ui: Any) -> Row:
    result = ui.action("sandbox_scan", {})
    assert result["ok"] and result["sandbox"]["token"], result
    return dict(result["sandbox"])


def test_only_scored_frozen_runs_are_manual_targets(ui: Any, client: Any) -> None:
    view = preview(ui)
    assert not view["auto"]
    assert [(i["kind"], i["eligible"]) for i in view["items"]] == [
        ("volume", True),
        ("image", False),
        ("volume", False),
    ]
    plan = dict(token=view["token"], keys=[NAME])
    assert ui.action("sandbox_clean", plan)["removed"] == 1
    assert not ui.action("sandbox_clean", plan)["ok"]
    client.remove_evaluation_volume.assert_awaited_once_with(volume(RID))
    client.remove_container.assert_not_awaited()


@pytest.mark.parametrize(
    "fault", ["foreign", "duplicate", "expired", "changed", "mounted", "engine", "refresh", "busy"]
)
def test_never_expand_preview_or_clean_changed_resources(ui: Any, client: Any, fault: str) -> None:
    view = preview(ui)
    request = dict(token=view["token"], keys=[NAME])
    current = deepcopy(client.inventory.return_value)
    client.inventory.return_value = current
    if fault == "foreign":
        request["keys"].append("harness-" + OTHER)
    elif fault == "duplicate":
        request["keys"].append(NAME)
    elif fault == "expired":
        ui.sandboxes.plan.created -= 602
    elif fault == "changed":
        current.volumes[NAME]["CreatedAt"] = "later"
    elif fault == "mounted":
        current.detached.clear()
    elif fault == "engine":
        current.engine = ("other", "other")
    elif fault == "refresh":
        preview(ui)
    elif fault == "busy":
        ui._environment_busy = True
    response = ui.action("sandbox_clean", request)
    assert not response["ok"] or response["skipped"] == 1
    client.remove_evaluation_volume.assert_not_awaited()
    client.remove_container.assert_not_awaited()


def test_container_selection_never_removes_attached_volume(ui: Any, client: Any) -> None:
    inv = client.inventory.return_value
    inv.detached.remove(NAME)
    labels = volume(RID)["Labels"] | {
        "com.coding-harness.attempt": ATTEMPT,
        "com.coding-harness.worker-protocol": "1",
    }
    inv.containers[CID] = dict(
        Id=CID,
        Name="/harness-" + ATTEMPT,
        Config=dict(Labels=labels),
        HostConfig=dict(NetworkMode="none", RestartPolicy={"Name": "no"}),
        State=dict(Status="created", Running=False, Restarting=False, Paused=False),
        Mounts=[dict(Type="volume", Name=NAME, Destination="/workspace")],
    )
    view = preview(ui)
    assert [item["key"] for item in view["items"] if item["eligible"]] == [CID]
    assert ui.action("sandbox_clean", dict(token=view["token"], keys=[CID]))["removed"] == 1
    client.remove_container.assert_awaited_once()
    client.remove_evaluation_volume.assert_not_awaited()


def test_startup_is_opt_in_and_never_removes_evaluations(
    ui: Any, api: ModuleType, client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("desktop_retention")
    monkeypatch.setattr(
        api,
        "retention",
        lambda state, rids: {OTHER: policy.Retention(True, True, "已写回", ATTEMPT)},
    )
    retire = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "retire_volume", retire)
    ui.sandboxes.startup()
    client.inventory.assert_not_awaited()
    assert not ui.action("sandbox_auto", {"enabled": 1})["ok"]
    assert ui.action("sandbox_auto", {"enabled": True})["auto"]
    reopened = api.SandboxManager(tmp_path)
    assert reopened.auto
    reopened.startup()
    retire.assert_awaited_once_with(tmp_path, OTHER, "local")
    client.remove_evaluation_volume.assert_not_awaited()
    client.inventory.side_effect = api.Unavailable("Docker 离线")
    snapshot = ui.action("sandbox_scan")["sandbox"]
    assert snapshot["auto"] and not snapshot["token"] and snapshot["items"] == []
    assert not ui.action("sandbox_auto", {"enabled": False})["auto"]
    assert not reopened.auto


def test_pending_desktop_record_overrides_report(
    ui: Any, api: ModuleType, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("desktop_retention")
    monkeypatch.setattr(
        api,
        "retention",
        lambda state, rids: {RID: policy.Retention(False, False, "待恢复", ATTEMPT)},
    )
    assert not any(i["eligible"] for i in preview(ui)["items"])


def test_disabling_startup_does_not_continue_to_the_next_volume(
    ui: Any, api: ModuleType, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = importlib.import_module("desktop_retention")
    monkeypatch.setattr(
        api,
        "retention",
        lambda state, rids: {rid: policy.Retention(True, True, "已写回", ATTEMPT) for rid in rids},
    )

    async def disable(*args: Any) -> bool:
        assert not ui.action("sandbox_auto", {"enabled": False})["auto"]
        return True

    retire = AsyncMock(side_effect=disable)
    monkeypatch.setattr(api, "retire_volume", retire)
    ui.action("sandbox_auto", {"enabled": True})
    ui.sandboxes.startup()
    retire.assert_awaited_once()
    assert "已停止" in ui.sandboxes.last


def test_local_scores_need_completed_checks_and_patch_hash(
    ui: Any, api: ModuleType, client: Any
) -> None:
    folder = api.REPORTS.parent / "symbol_search"
    folder.mkdir()
    score = dict(run_id=OTHER, passed=True, checks={"api": True})
    result = folder / "results.json"
    result.write_text(json.dumps({"trials": [score]}))
    assert OTHER not in api.published_runs()
    result.write_text(json.dumps({"trials": [score | {"patch_sha256": "b" * 64}]}))
    item = next(i for i in preview(ui)["items"] if i["key"] == "harness-" + OTHER)
    assert item["eligible"] and item["group"] == api.LOCAL_EVAL
