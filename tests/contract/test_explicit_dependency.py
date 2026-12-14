"""User-approved sandbox presets, without contacting Docker or package registries."""

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import JsonValue

from coding_harness.contracts.dependencies import EXPLICIT_PACKAGES
from coding_harness.contracts.errors import CancellationRequested
from coding_harness.contracts.types import Decision, RunStatus, ToolAttempt, ToolResult
from coding_harness.core.active_clock import active_timeout
from coding_harness.runtime.dependency_approval import DependencyApproval, decide, pending_request
from coding_harness.runtime.dependency_images import RECIPES, ImageCache, normalize_packages
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.project_environment import ProjectEnvironment
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract
BASE = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
REASON = "在浏览器中检查网页动画。"


@pytest.fixture
def runtime(system: Any, store: SQLiteStore) -> tuple[DependencyApproval, Any, Any]:
    _, runner, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner.client = AsyncMock()
    runner.run_id = run.run_id
    runner.task_image = None
    runner.release_idle_container = AsyncMock()
    images = AsyncMock(spec=ImageCache)
    images.current.return_value = (BASE, {"jq"})
    images.install_many.return_value = CHILD
    approval = DependencyApproval(store, runner, images)
    approval.explicit_enabled = True
    return approval, runner, images


async def pending(
    approval: DependencyApproval, packages: list[str]
) -> tuple[asyncio.Task[dict[str, JsonValue]], str]:
    task = asyncio.create_task(approval.request_packages(packages, REASON))
    async with asyncio.timeout(5):
        while not (event := pending_request(approval.store.events(approval.runner.run_id))):
            if task.done():
                pytest.fail(str(task.result()))
            await asyncio.sleep(0.01)
    assert event.payload["kind"] == "explicit"
    assert event.payload["check"] == REASON
    return task, str(event.payload["request"])


def failed_check(rid: str) -> ToolAttempt:
    action = normalize("run_command", {"argv": ["python", "check.py"], "verification": REASON})
    return ToolAttempt(
        attempt_id="failed-check",
        run_id=rid,
        tool_call_id="call",
        action=action,
        decision=Decision(
            effect="ALLOW",
            reason_code="test",
            policy_revision="test",
            action_hash=action.arguments_hash,
        ),
        status="FAILED",
        result=ToolResult(
            tool_call_id="call",
            status="failed",
            exit_code=1,
            stderr_preview="ModuleNotFoundError: No module named 'playwright'",
        ),
    )


def test_hints_respect_the_tool_switch_and_legacy_non_preset_checks(
    runtime: tuple[DependencyApproval, Any, Any],
) -> None:
    api, runner, _ = runtime
    prior = failed_check(runner.run_id)
    assert prior.result
    hint = str(api.feedback(prior.action, prior.result).data["verification_guidance"])
    assert "request_dependency" in hint and "未验证项" in hint
    action = normalize("run_command", {"argv": ["make", "test"]})
    failed = prior.result.model_copy(update={"exit_code": 127, "stderr_preview": "make: not found"})
    assert "request_dependency" not in str(api.feedback(action, failed).data)
    api.explicit_enabled = False
    legacy = str(api.feedback(prior.action, prior.result).data["verification_guidance"])
    assert "request_dependency" not in legacy and "verification" in legacy


async def test_one_consent_per_batch_replay_and_recheck(
    runtime: tuple[DependencyApproval, Any, Any], store: SQLiteStore, tmp_path: Path
) -> None:
    api, runner, images = runtime
    rid = runner.run_id
    prior = failed_check(rid)
    store.event(rid, "tool.failed", {"attempt_id": prior.attempt_id})
    async with active_timeout(4) as clock:
        task, request = await pending(api, ["jq", "node", "npm", "playwright", "chromium"])
        trace = read_trace(tmp_path / "control", rid)
        assert trace and trace.dependency_request
        card = trace.dependency_request
        assert card["packages"] == ["node", "playwright"] and card["request"] == request
        assert "Chromium" in str(card["name"])
        images.install_many.assert_not_awaited()
        with pytest.raises(ValueError):
            decide(store, rid, "wrong", "install")
        decide(store, rid, request, "install")
        result = await task
        assert clock.excluded > 0
    assert result["status"] == "ready" and result["installed"] == ["node", "playwright"]
    images.install_many.assert_awaited_once_with(["node", "playwright"])
    assert runner.task_image == CHILD and runner.release_idle_container.await_count == 1
    again = await api.request_packages(["playwright", "jq"], REASON)
    assert again["status"] == "ready" and not again.get("installed")
    assert not pending_request(store.events(rid))
    assert sum(e.kind == "dependency.requested" for e in store.events(rid)) == 1
    assert await api.before_retry(prior.action, [prior]) is None
    assert api.rechecking == request
    api.finished(ToolResult(tool_call_id="retry", status="succeeded", exit_code=0))
    assert store.events(rid)[-1].kind == "dependency.rechecked"
    store.event(rid, "tool.failed", {"attempt_id": prior.attempt_id})
    assert "镜像已包含" in str(await api.before_retry(prior.action, [prior]))
    runner.task_image = None
    restored = DependencyApproval(store, runner, images)
    await restored.initialize()
    assert restored.installed == {"node", "playwright", "jq"} and runner.task_image == CHILD


@pytest.mark.parametrize("choice", ["skip", "failure"])
async def test_skip_and_failure_never_retry_or_leak_docker_logs(
    runtime: tuple[DependencyApproval, Any, Any], store: SQLiteStore, choice: str
) -> None:
    api, runner, images = runtime
    rid = runner.run_id
    images.install_many.side_effect = ValueError("private-index-token")
    task, request = await pending(api, ["pytest", "playwright"])
    decide(store, rid, request, "skip" if choice == "skip" else "install")
    result = await task
    status = "skipped" if choice == "skip" else "failed"
    assert result["status"] == status
    assert "private-index-token" not in str(result) + str(store.events(rid))
    assert runner.task_image == BASE and api.installed == {"jq"}
    runner.release_idle_container.assert_not_awaited()
    async with asyncio.timeout(2):
        repeated = await api.request_packages(["playwright"], "retry")
        assert repeated["status"] == status
        prior = failed_check(rid)
        assert await api.before_retry(prior.action, [prior])
    assert sum(e.kind == "dependency.requested" for e in store.events(rid)) == 1
    assert images.install_many.await_count == int(choice == "failure")


@pytest.mark.parametrize("stage", ["wait", "build"])
async def test_cancel_preserves_working_image(
    runtime: tuple[DependencyApproval, Any, Any], store: SQLiteStore, stage: str
) -> None:
    api, runner, images = runtime
    started, stopped = asyncio.Event(), asyncio.Event()

    async def build(_: list[str]) -> str:
        started.set()
        try:
            await asyncio.sleep(30)
            return CHILD
        finally:
            stopped.set()

    images.install_many.side_effect = build
    async with asyncio.timeout(4):
        task, request = await pending(api, ["playwright"])
        if stage == "build":
            decide(store, runner.run_id, request, "install")
            await started.wait()
        store.request_cancel(runner.run_id)
        with pytest.raises(CancellationRequested):
            await task
    assert stopped.is_set() == (stage == "build")
    assert not pending_request(store.events(runner.run_id)) or stage == "wait"
    runner.release_idle_container.assert_not_awaited()
    assert runner.task_image == BASE


async def test_no_untrusted_recipes_or_unreadable_reasons(
    runtime: tuple[DependencyApproval, Any, Any],
) -> None:
    api, runner, images = runtime
    assert set(normalize_packages([p for p in EXPLICIT_PACKAGES if p != "playwright"])) == set(
        RECIPES
    ) - {"playwright"}
    for name in [
        "apt:make",
        "pytest==1",
        "./node",
        "requests; ls",
        "--index-url",
        "https://example.org",
    ]:
        result = await api.request_packages(["node", name], REASON)
        assert result["status"] == "unsupported"
    for reason in [" ", "a\nb", "c" * 301]:
        assert (await api.request_packages(["node"], reason))["status"] == "unsupported"
    assert not pending_request(api.store.events(runner.run_id))
    images.current.assert_not_awaited()
    images.install_many.assert_not_awaited()


async def test_first_tool_uses_scoped_project_environment_and_single_build(
    runtime: tuple[DependencyApproval, Any, Any], store: SQLiteStore, tmp_path: Path
) -> None:
    api, runner, images = runtime
    parent = "sha256:" + "c" * 64
    env = ProjectEnvironment(store, runner, tmp_path, "d" * 64, BASE)
    env.dirty = False
    env.files = {"requirements.txt": b"requests\n"}
    cache = AsyncMock()
    cache.lookup.return_value = parent
    env.cache = cache
    api.environment = env
    builds: list[str] = []

    async def docker(args: list[str], **options: Any) -> DockerOutput:
        if args[:2] == ["image", "inspect"]:
            if not builds:
                return DockerOutput(1, b"", b"No such image")
            labels = json.dumps(parent + ",node,playwright")
            return DockerOutput(0, (json.dumps(CHILD) + " " + labels).encode(), b"")
        if args[0] == "build":
            builds.append(options["input_bytes"].decode())
        return DockerOutput(0, b"", b"")

    runner.client.call.side_effect = docker
    task, request = await pending(api, ["playwright", "chromium", "node", "npm", "npx"])
    decide(store, runner.run_id, request, "install")
    assert (await task)["status"] == "ready"
    images.install_many.assert_not_awaited()
    assert api.images.base == parent and runner.task_image == CHILD
    assert api.images.tag != ImageCache(tmp_path, parent, runner.client, scope="other").tag
    (recipe,) = builds
    assert recipe.count("playwright install --with-deps chromium") == 1
    assert recipe.count("nodejs npm") == 1 and "recommends chromium" not in recipe
    assert REASON not in recipe
    await api.before_retry(normalize("run_command", {"argv": ["python", "check.py"]}), [])
    assert runner.task_image == CHILD and len(builds) == 1
    assert (await api.request_packages(["playwright"], REASON))["status"] == "ready"
    assert await api.images.install_many(["node", "playwright"]) == CHILD and len(builds) == 1
    with pytest.raises(ValueError):
        await api.images.install_many(["apt:make"])
