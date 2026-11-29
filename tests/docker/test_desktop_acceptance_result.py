import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from test_crash_recovery import cleanup_owned

from coding_harness.bootstrap import build_docker_run
from coding_harness.config import Config
from coding_harness.models.scripts import ScriptDefinition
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
    finally:
        await cleanup_owned(state, config, report)
