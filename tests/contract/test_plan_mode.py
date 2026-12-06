import json

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app as cli
from coding_harness.config import Config, PolicyConfig
from coding_harness.contracts.types import (
    Budget,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.tools.plan import latest_plan

pytestmark = pytest.mark.contract


async def test_plan_mode_allows_research_denies_writes_and_persists_plan(system, tmp_path):
    steps = [{"title": "Review callers", "status": "completed"}]
    calls = [
        ("list_files", {}),
        ("update_plan", {"steps": steps}),
        ("edit_file", {"path": "x", "operation": "create", "content": "x"}),
        ("run_command", {"argv": ["echo", "x"]}),
    ]
    turns = [
        [
            *(
                ToolCallDelta(index=i, tool_name=name, arguments_json=json.dumps(args))
                for i, (name, args) in enumerate(calls)
            ),
            TurnCompleted(stop_reason=StopReason.TOOLS),
        ],
        [TextDelta(text="Plan ready"), TurnCompleted(stop_reason=StopReason.END)],
    ]
    app, runner, _, _ = system(turns)
    app.loop.tools.planning = True
    config = Config(policy=PolicyConfig(profile="plan_only"))
    run = app.initialize_run(
        app.store,
        "Plan",
        Budget(),
        content_hash("config"),
        content_hash("project"),
        "simulated",
        policy_revision=config.policy_revision,
    )
    result = await app.execute(run.run_id)
    assert result.run.status == "COMPLETED"
    assert [a.result.status for a in result.attempts] == [
        "succeeded",
        "succeeded",
        "denied",
        "denied",
    ]
    assert [a.result.error.code for a in result.attempts[-2:]] == ["PLAN_MODE_READONLY"] * 2
    assert [r.action.tool_name for r in runner.executions] == ["list_files"]
    assert latest_plan(app.store.events(run.run_id)).model_dump()["steps"] == steps
    reply = CliRunner().invoke(
        cli, ["--state-dir", str(tmp_path / "control"), "plan", run.run_id, "--json"]
    )
    assert reply.exit_code == 0 and json.loads(reply.stdout)["steps"] == steps
