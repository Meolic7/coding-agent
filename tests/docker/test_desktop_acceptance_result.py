import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from test_crash_recovery import cleanup_owned

from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply
from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import (
    Budget,
    StopReason,
    TextDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker
SCRIPT = Path(__file__).resolve().parents[2] / "examples" / "f01-script.json"


async def test_desktop_evidence_for_calculator_repair(docker_environment, tmp_path, monkeypatch):
    case = docker_environment
    config, report = case["runner"].config, case["runner"].report
    state = tmp_path / "desktop-results"
    definition = ScriptDefinition.model_validate_json(await asyncio.to_thread(SCRIPT.read_bytes))
    try:
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            app, run, workspace = build_docker_run(
                state,
                Config(sandbox=config),
                definition,
                case["project"],
                "修复加法并运行测试",
                lambda _: None,
                store,
                report,
            )
            execute = workspace.runner.execute
            stream = app.loop.model.stream
            followup = "保留刚才的修改，再运行项目里的 pytest。"

            async def steer_during_edit(request, *, workspace_control=False):
                result = await execute(request, workspace_control=workspace_control)
                if request.action.tool_name == "edit_file" and result.status == "succeeded":
                    with closing(SQLiteStore(state / "state.sqlite3")) as desktop:
                        desktop.queue_instruction(run.run_id, followup, "a" * 32)
                return result

            async def check_next_request(request):
                if app.loop.model.index == 2:
                    assert [m.role for m in request.messages[-2:]] == ["tool", "user"]
                    assert request.messages[-1].content == followup
                async for event in stream(request):
                    yield event

            monkeypatch.setattr(workspace.runner, "execute", steer_during_edit)
            monkeypatch.setattr(app.loop.model, "stream", check_next_request)
            finished = (await app.execute(run.run_id)).run
            assert finished.status == "COMPLETED", finished.error
        trace = await asyncio.to_thread(read_trace, state, run.run_id)
        assert trace.acceptance.files == [("update", "calculator.py")]
        assert trace.acceptance.requirements == ["修复加法并运行测试", followup]
        (check,) = trace.acceptance.checks
        assert (check.command, check.cwd, check.exit_code, check.status) == (
            "python -m pytest -q",
            ".",
            0,
            "通过",
        )
        assert not check.before_edit and not trace.acceptance.unverified
        assert trace.acceptance.delivery_check.status == "passed"
    finally:
        await cleanup_owned(state, config, report)


async def test_last_edit_after_green_tests_keeps_reviewable_patch_on_budget_stop(
    docker_environment, tmp_path
):
    case = docker_environment
    config, report = case["runner"].config, case["runner"].report
    project, state = case["project"], tmp_path / "last-edit"
    definition = ScriptDefinition.model_validate_json(SCRIPT.read_bytes())
    good = "def add(a: int, b: int) -> int:\n    return a + b\n"
    bad = "def add(a, b):\nreturn a + b\n"
    script = ScriptDefinition(
        turns=[
            *definition.turns[:3],
            _tool(
                "edit_file",
                {
                    "operation": "update",
                    "path": "calculator.py",
                    "expected_hash": content_hash(good),
                    "content": bad,
                },
            ),
        ]
    )
    try:
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            app, run, workspace = build_docker_run(
                state,
                Config(sandbox=config, run=Budget(max_model_turns=4)),
                script,
                project,
                "修复加法",
                lambda _: None,
                store,
                report,
            )
            summary = await app.execute(run.run_id)
            assert summary.run.status == "BUDGET_EXCEEDED", summary.run.error
            trace = read_trace(state, run.run_id)
            assert trace.acceptance.checks[0].status == "通过"
            assert trace.acceptance.checks[0].before_edit
            check = summary.delivery_check
            assert check.status == "failed" and "calculator.py:2" in check.details[0]
            assert "IndentationError" in check.details[0]
            assert trace.acceptance.delivery_check == check
            assert any(step.title == "交付检查" and step.status == "失败" for step in trace.steps)
            assert "+return a + b" in (workspace.root / "changes/changes.patch").read_text()
            assert (project / "calculator.py").read_bytes() != bad.encode()
            plan = (await prepare_apply(state, run.run_id, project)).operation
            ApprovalService(store).decide(run.run_id, plan.approval_id, True)
            assert (await apply_in_worker(state, plan.operation_id)).status == "APPLIED"
            assert (project / "calculator.py").read_bytes() == bad.encode()
    finally:
        await cleanup_owned(state, config, report)


@pytest.mark.parametrize("write_doc", [False, True], ids=["answer", "documentation"])
async def test_non_python_delivery_needs_no_command(docker_environment, tmp_path, write_doc):
    case = docker_environment
    config, report = case["runner"].config, case["runner"].report
    state = tmp_path / "non-python"
    turns = (
        [_tool("edit_file", {"operation": "create", "path": "guide.md", "content": "# 说明"})]
        if write_doc
        else []
    )
    turns.append([TextDelta(text="说明已提供。"), TurnCompleted(stop_reason=StopReason.END)])
    try:
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            app, run, _ = build_docker_run(
                state,
                Config(sandbox=config),
                ScriptDefinition(turns=turns),
                case["project"],
                "编写说明" if write_doc else "解释加法",
                lambda _: None,
                store,
                report,
            )
            summary = await app.execute(run.run_id)
            assert summary.run.status == "COMPLETED"
            assert summary.delivery_check.status == "not_applicable"
            trace = read_trace(state, run.run_id)
            assert trace.acceptance.files == ([("create", "guide.md")] if write_doc else [])
            assert not trace.acceptance.checks and not trace.acceptance.unverified
            assert not any(a.action.tool_name == "run_command" for a in summary.attempts)
    finally:
        await cleanup_owned(state, config, report)


async def test_shell_edit_is_checked_with_project_python_without_importing_it(
    docker_environment, tmp_path
):
    case = docker_environment
    config, report = case["runner"].config, case["runner"].report
    state = tmp_path / "shell-edit"
    script = ScriptDefinition(
        turns=[
            _tool(
                "run_command",
                {
                    "argv": [
                        "python",
                        "-c",
                        "import sys; from pathlib import Path; print(sys.version.split()[0]); "
                        "Path('new module.py').write_text("
                        "'import missing_delivery_dependency\\nraise RuntimeError\\n')",
                    ]
                },
            ),
            [TextDelta(text="已生成文件。"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    try:
        with closing(SQLiteStore(state / "state.sqlite3")) as store:
            app, run, _ = build_docker_run(
                state,
                Config(sandbox=config),
                script,
                case["project"],
                "生成一个 Python 文件",
                lambda _: None,
                store,
                report,
            )
            summary = await app.execute(run.run_id)
            assert summary.run.status == "COMPLETED"
            (command,) = summary.attempts
            version = command.result.stdout_preview.strip()
            assert version and summary.delivery_check.status == "passed"
            assert f"Python {version} " in summary.delivery_check.summary
            assert read_trace(state, run.run_id).acceptance.files == [("create", "new module.py")]
    finally:
        await cleanup_owned(state, config, report)
