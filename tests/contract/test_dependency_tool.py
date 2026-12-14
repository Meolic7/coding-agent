"""Desktop tool boundary, execution ledger and model-facing observations, all offline."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from coding_harness.bootstrap import _tool, build_live_run, prepare_live_model
from coding_harness.config import Config
from coding_harness.contracts.types import (
    ModelRequest,
    ModelRequestRecord,
    PolicyContext,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.models.openai_compatible import system_prompt
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.dependency_approval import DependencyApproval, decide, pending_request
from coding_harness.runtime.dependency_images import ImageCache
from coding_harness.runtime.desktop_trace import read_trace, turn_context
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.run_setup import load_setup, matches_tool_schema
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.executor import Gateway
from coding_harness.tools.schema import normalize
from coding_harness.tools.verification import failed_executions

pytestmark = pytest.mark.contract
TOOL = "request_dependency"
REASON = "用浏览器检查鹈鹕动画的轮子是否正确旋转"
ARGS: dict[str, object] = {"packages": ["playwright", "chromium"], "reason": REASON}
CHECK = ("python", "check_animation.py")
FINAL = [TextDelta(text="Done"), TurnCompleted(stop_reason=StopReason.END)]


@pytest.mark.parametrize(
    ("switch", "profile", "enabled"),
    [("1", "workspace", True), ("0", "workspace", False), ("1", "plan_only", False)],
)
def test_desktop_setup_pins_optional_tool_without_changing_legacy_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store: SQLiteStore,
    switch: str,
    profile: str,
    enabled: bool,
) -> None:
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_ID", "offline")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", "synthetic")
    for name in ("VERIFICATION", "ENVIRONMENT"):
        monkeypatch.setenv("HARNESS_DESKTOP_" + name, "1")
    monkeypatch.setenv("HARNESS_DESKTOP_REQUEST_DEPENDENCY", switch)
    state = tmp_path / "control"
    project = tmp_path / "project"
    project.mkdir()
    config = Config.model_validate(
        {
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 32000,
                "max_output_tokens": 512,
                "output_token_field": "max_tokens",
                "supports_tools": True,
                "system_prompt_version": 8,
            },
            "policy": {"profile": profile},
            "run": {"max_total_tokens": 100000},
            "code_intelligence": True,
        }
    )
    report = DockerReport(
        status="PREFLIGHT_READY_NOT_VERIFIED",
        daemon_reachable=True,
        server_os="linux",
        memory_limit=True,
        pids_limit=True,
        cpu_limit=True,
        seccomp=True,
        image_status="AVAILABLE",
        image_id="sha256:" + "a" * 64,
        blockers=[],
    )
    live = prepare_live_model(config)
    app, run, _ = build_live_run(
        state, config, live, project, "check", lambda _: None, store, report
    )
    tools = app.loop.tools.definitions()
    assert (TOOL in [t.name for t in tools]) == enabled
    prompt = system_prompt(config.model, tools)
    assert (TOOL in prompt) == enabled
    monkeypatch.delenv("HARNESS_DESKTOP_REQUEST_DEPENDENCY")
    saved = load_setup(store, state, run.run_id)
    assert saved.request_dependency == enabled
    assert (TOOL in saved.model_dump()) == enabled
    assert saved.system_prompt_hash == content_hash(
        prompt if enabled else system_prompt(config.model)
    )
    request = ModelRequest(run_id=run.run_id, model_turn_id="turn", messages=[], tools=tools)
    record = ModelRequestRecord(
        run_id=run.run_id,
        model_turn_id="turn",
        reservation=live.planner.prepare(request),
        accounted_tokens=0,
        accounted_cost_usd=None,
    )
    detail = turn_context(
        run.run_id,
        "turn",
        [],
        record,
        config.model,
        desktop_checks=True,
        planning=config.planning_enabled,
        setup_config=saved.config,
        request_dependency=saved.request_dependency,
    )
    assert "已核对请求哈希" in detail and (TOOL in detail) == enabled
    assert matches_tool_schema(
        saved.tool_schema_hash,
        config=config,
        desktop_checks=True,
        request_dependency=enabled,
        investigations=config.parallel_investigation,
        planning=config.planning_enabled,
    )
    assert not matches_tool_schema(
        saved.tool_schema_hash,
        config=config,
        desktop_checks=True,
        request_dependency=not enabled,
        investigations=config.parallel_investigation,
        planning=config.planning_enabled,
    )


def test_only_writable_parent_can_request_and_install_has_its_own_consent() -> None:
    with pytest.raises(LookupError):
        normalize(TOOL, {"packages": ["jq"], "reason": "check"})
    action = normalize(TOOL, {"packages": ["jq"], "reason": "check"}, request_dependency=True)
    policy = WorkspacePolicy(ask_writes=True)
    context = PolicyContext(run_id="run", revision="workspace-v1")
    assert policy.evaluate(action, context).effect == "ALLOW"
    for fields in ({"profile": "readonly"}, {"revision": "plan-only-v1"}):
        assert policy.evaluate(action, context.model_copy(update=fields)).effect == "DENY"
    assert WorkspacePolicy(plan_only=True).evaluate(action, context).effect == "DENY"


def attach_gateway(
    app: Any, runner: Any, store: SQLiteStore, rid: str, *, enabled: bool = True
) -> AsyncMock:
    runner.run_id = rid
    runner.task_image = None
    runner.release_idle_container = AsyncMock()
    images = AsyncMock(spec=ImageCache)
    images.current.return_value = ("base", set())
    app.loop.tools = Gateway(
        runner,
        WorkspacePolicy(),
        store,
        request_dependency=enabled,
        dependency_approval=DependencyApproval(store, runner, images),
        compact_results=CompactResults(Mock(), mode="lean"),
    )
    return images


@pytest.mark.parametrize("enabled", [True, False])
async def test_unavailable_or_malformed_request_never_reaches_builder_or_worker(
    system: Any, store: SQLiteStore, enabled: bool
) -> None:
    args: dict[str, object] = {"packages": ["apt:make"], "reason": REASON} if enabled else ARGS
    app, runner, _, run = system([_tool(TOOL, args), FINAL])
    images = attach_gateway(app, runner, store, run.run_id, enabled=enabled)
    outcome = await app.execute(run.run_id)
    assert outcome.run.status == "COMPLETED"
    result = store.attempts(run.run_id)[0].result
    assert result and result.error
    assert result.error.code == ("INVALID_TOOL_ARGUMENTS" if enabled else "UNKNOWN_TOOL")
    assert not runner.executions and not pending_request(store.events(run.run_id))
    images.install_many.assert_not_awaited()


@pytest.mark.parametrize("choice", ["install", "skip", "build_failure", "cancel", "retry"])
async def test_request_in_active_turn_preserves_project_and_reports_outcome(
    system: Any, store: SQLiteStore, tmp_path: Path, choice: str
) -> None:
    missing = (1, "", "ModuleNotFoundError: No module named 'playwright'")
    runner: Any = InMemoryRunner({"pelican.html": "new animation"}, {CHECK: missing})
    turns = [_tool(TOOL, ARGS)]
    if choice == "retry":
        turns.insert(0, _tool("run_command", {"argv": list(CHECK)}))
    if choice in {"install", "retry"}:
        turns.append(_tool("run_command", {"argv": list(CHECK), "verification": REASON}))
    app, _, model, run = system([*turns, FINAL], runner=runner)
    rid = run.run_id
    images = attach_gateway(app, runner, store, rid)

    async def build(packages: list[str]) -> str:
        assert packages == ["playwright"]
        if choice == "build_failure":
            raise ValueError("synthetic build failure")
        runner.command_results[CHECK] = (0, "rotation verified", "")
        return "with-browser"

    images.install_many.side_effect = build
    task = asyncio.create_task(app.execute(rid))
    try:
        async with asyncio.timeout(8):
            while not (pending := pending_request(store.events(rid))):
                if task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(0.01)
            trace = read_trace(tmp_path / "control", rid)
            assert trace and trace.dependency_request == pending.payload
            assert pending.payload["check"] == REASON
            assert any(s.title == "等待安装依赖审批" for s in trace.steps)
            assert len(runner.executions) == int(choice == "retry")
            images.install_many.assert_not_awaited()
            if choice == "cancel":
                store.request_cancel(rid)
            else:
                decision = "skip" if choice == "skip" else "install"
                decide(store, rid, str(pending.payload["request"]), decision)
            outcome = await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    attempts = store.attempts(rid)
    request = next(a for a in attempts if a.action.tool_name == TOOL)
    assert request.execution_identity is None and request.result
    assert outcome.run.tool_calls == len(attempts)
    assert sum(e.kind == "dependency.requested" for e in store.events(rid)) == 1
    trace = read_trace(tmp_path / "control", rid)
    assert trace and not trace.dependency_request
    assert runner.files["pelican.html"] == "new animation"
    if choice == "cancel":
        assert request.status == "CANCELLED"
        images.install_many.assert_not_awaited()
        return
    assert outcome.run.status == "COMPLETED"
    observation = model.requests[1 + int(choice == "retry")].messages[-1]
    assert observation.tool_result == request.result
    assert request.result.data["message"] in observation.content
    if choice in {"skip", "build_failure"}:
        assert request.status == ("DENIED" if choice == "skip" else "FAILED")
        assert runner.task_image == "base" and not runner.executions
        runner.release_idle_container.assert_not_awaited()
        return
    images.install_many.assert_awaited_once_with(["playwright"])
    runner.release_idle_container.assert_awaited_once()
    assert runner.task_image == "with-browser"
    assert request.status == "SUCCEEDED" and attempts[-1].status == "SUCCEEDED"
    assert len(runner.executions) == 1 + int(choice == "retry")
    assert any(s.title == "依赖已就绪，工作区已保留" for s in trace.steps)
    assert not trace.verification
    if choice == "retry":
        assert failed_executions(attempts[-1].action, attempts[:1]) == 1
        assert failed_executions(attempts[-1].action, attempts[:-1]) == 0
