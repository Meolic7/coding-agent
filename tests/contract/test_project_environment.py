"""Desktop environment consent must survive errors without losing the workspace."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from coding_harness.contracts.errors import CancellationRequested
from coding_harness.contracts.types import RunStatus, ToolResult
from coding_harness.runtime import project_environment
from coding_harness.runtime.dependency_approval import DependencyApproval, decide, pending_request
from coding_harness.runtime.dependency_images import ImageCache
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.project_environment import ProjectEnvironment
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract
BASE = "sha256:" + "1" * 64
IMAGE = "sha256:" + "2" * 64
PROJECT = "3" * 64


def _runtime(
    system: Any, store: SQLiteStore, tmp_path: Path
) -> tuple[ProjectEnvironment, DependencyApproval, Any]:
    _, runner, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    runner.client = AsyncMock()
    runner.client.call.return_value = DockerOutput(1, b"", b"No such image")
    runner.run_id = run.run_id
    runner.task_image = None
    runner.release_idle_container = AsyncMock()
    env = ProjectEnvironment(store, runner, tmp_path, PROJECT, BASE)
    env.dirty = False
    env.files = {"requirements.txt": b"pytest==9.2.0\n"}
    env.cache = AsyncMock()
    env.cache.lookup.return_value = None
    env.cache.build.return_value = IMAGE
    approval = DependencyApproval(store, runner, ImageCache(tmp_path, BASE, runner.client))
    approval.environment = env
    return env, approval, runner


@pytest.mark.parametrize("choice", ["skip", "install", "cancel", "failed"])
async def test_approval_and_continuation(
    system: Any, store: SQLiteStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    env, approval, runner = _runtime(system, store, tmp_path)
    cache: Any = env.cache
    command = normalize("run_command", {"argv": ["python", "-V"]})
    await approval.initialize()
    cache.lookup.assert_not_called()
    task = asyncio.create_task(approval.before_retry(command, []))
    async with asyncio.timeout(5):
        while not (request := pending_request(store.events(env.run_id))):
            if task.done():
                pytest.fail(str(task.result()))
            await asyncio.sleep(0.02)
        assert request.payload["kind"] == "environment"
        assert request.payload["packages"] == ["pytest"]
        assert request.payload["files"] == ["requirements.txt"]
        cache.build.assert_not_called()
        if choice == "cancel":
            store.request_cancel(env.run_id)
            with pytest.raises(CancellationRequested):
                await task
            cache.build.assert_not_called()
            return
        if choice == "failed":
            cache.build.side_effect = ValueError("模拟构建失败")
        decide(
            store,
            env.run_id,
            str(request.payload["request"]),
            "skip" if choice == "skip" else "install",
        )
        assert await task is None
    assert cache.build.await_count == int(choice != "skip")
    assert runner.task_image == (IMAGE if choice == "install" else BASE)
    assert runner.release_idle_container.await_count == int(choice == "install")
    feedback = approval.feedback(command, ToolResult(tool_call_id="call", status="succeeded"))
    assert "project_environment" in feedback.data
    if choice == "failed":
        assert "模拟构建失败" in str(feedback.data)
    assert not pending_request(store.events(env.run_id))
    trace = read_trace(tmp_path / "control", env.run_id)
    assert trace is not None
    assert any(step.title == "等待项目环境审批" for step in trace.steps)
    live = AsyncMock(return_value=env.files)
    monkeypatch.setattr(project_environment, "live_inputs", live)
    await approval.before_retry(command, [])
    assert sum(e.kind == "dependency.requested" for e in store.events(env.run_id)) == 1
    assert approval.images.base == runner.task_image
    assert (
        approval.images.tag
        != ImageCache(tmp_path, runner.task_image, runner.client, scope="other").tag
    )


async def test_cached_image_and_manifest_replacement(
    system: Any, store: SQLiteStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, approval, runner = _runtime(system, store, tmp_path)
    cache: Any = env.cache
    cache.lookup.return_value = IMAGE
    assert await env.prepare()
    assert runner.task_image == IMAGE
    assert await env.prepare() is None
    assert cache.lookup.await_count == 1
    env.changed(
        normalize(
            "edit_file", {"path": "requirements.txt", "operation": "create", "content": "new"}
        )
    )
    live = AsyncMock(
        return_value={"requirements.txt": b"--extra-index-url https://invalid.example/secret"}
    )
    monkeypatch.setattr(project_environment, "live_inputs", live)
    assert await env.prepare()
    assert runner.task_image == BASE
    assert "secret" not in str(store.events(env.run_id))
    cache.build.assert_not_called()
    env.changed(normalize("run_command", {"argv": ["touch", "some_file"]}))
    live.return_value = {}
    cache.lookup.return_value = BASE
    assert await env.prepare()
    assert env.problem == ""
    assert not pending_request(store.events(env.run_id))


async def test_never_build_unlocked_when_snapshot_omits_lock(
    system: Any, store: SQLiteStore, tmp_path: Path
) -> None:
    from coding_harness.contracts.workspace import WorkspaceLimits
    from coding_harness.runtime.workspaces import create_snapshot

    env, _, runner = _runtime(system, store, tmp_path)
    root = tmp_path / "workspace"
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_bytes(b"{}")
    (project / "package-lock.json").write_bytes(b" " * (WorkspaceLimits().max_file_bytes + 1))
    create_snapshot(project, root / "snapshot")
    env.capture(root / "import.tar")
    assert "锁文件" in env.notice
    selected = await env.prepare()
    assert selected and selected[0].base == BASE
    assert not pending_request(store.events(env.run_id))
    assert not runner.client.mock_calls
