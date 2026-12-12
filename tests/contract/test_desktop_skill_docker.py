"""Opt-in desktop import, explicit discovery and on-demand reads in an offline task."""

import asyncio
import importlib
import os
import sys
from contextlib import closing
from pathlib import Path

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, ContextConfig, SandboxConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop import"),
]
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


async def test_folder_import_and_explicit_skill_in_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(
        sandbox=SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE")),
        context=ContextConfig(strategy="evidence_summary", max_input_tokens=32000),
    )
    report = await asyncio.to_thread(docker_report, config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)

    state, project = tmp_path / "state", tmp_path / "project"
    project.mkdir()
    monkeypatch.syspath_prepend(str(SCRIPTS))
    ui = importlib.import_module("coding_agent_desktop")
    monkeypatch.setattr(ui, "STATE", state)
    body = "Inspect the changed lines using references/notes.md."
    note = "Check that a missing value stays distinct from zero."
    with closing(ui.DesktopController()) as controller:
        controller.project = str(project)
        scope = {"project": controller.project, "session": None}
        for name in ("mini-review", "unrequested-review"):
            source = tmp_path / name
            (source / "agents").mkdir(parents=True)
            (source / "agents/openai.yaml").write_text(
                "policy:\n  allow_implicit_invocation: false\n", encoding="utf-8"
            )
            (source / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: 核对差异 {name}\n---\n{body}\n", encoding="utf-8"
            )
            (source / "references").mkdir()
            (source / "references/notes.md").write_text(note, encoding="utf-8")
            controller.choose_directory = lambda initial_dir="", folder=source: str(folder)
            chosen = controller.action("skills", dict(scope, operation="choose", kind="folder"))
            assert chosen["ok"], chosen
            assert not (project / ".agents/skills" / name).exists()
            result = controller.action(
                "skills", dict(scope, operation="import", token=chosen["preview"]["token"])
            )
            assert result["ok"] and result["imported"] == name, result

    path = ".agents/skills/mini-review/SKILL.md"
    reference = ".agents/skills/mini-review/references/notes.md"
    script = ScriptDefinition(
        turns=[
            _tool("read_file", {"path": path}),
            _tool("read_file", {"path": reference}),
            [TextDelta(text="Checked."), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, workspace = build_docker_run(
            state, config, script, project, "请用$mini-review，检查", lambda _: None, store, report
        )
        model = app.loop.model
        assert isinstance(model, ScriptedModel)
        model.retain_requests = True
        try:
            async with asyncio.timeout(180):
                summary = await app.execute(run.run_id)
            assert summary.run.status == "COMPLETED", summary.run.error
            first, second, third = model.requests
            task = first.messages[0].content
            assert path in task and "核对差异 mini-review" in task
            assert all(
                value not in first.model_dump_json() for value in ("unrequested-review", body, note)
            )
            skill = second.messages[-1].tool_result
            assert skill and skill.status == "succeeded" and body in str(skill.data["content"])
            assert note not in second.model_dump_json()
            notes = third.messages[-1].tool_result
            assert notes and notes.status == "succeeded" and note in str(notes.data["content"])
            events = store.events(run.run_id)
            (catalog,) = [e.payload for e in events if e.kind == "skills.discovered"]
            assert catalog["explicit"] == ["mini-review"]
            skills = catalog["skills"]
            assert isinstance(skills, list)
            assert {s["name"] for s in skills if isinstance(s, dict) and not s["implicit"]} == {
                "mini-review",
                "unrequested-review",
            }
            (loaded,) = [e.payload for e in events if e.kind == "skill.loaded"]
            assert loaded["path"] == path and loaded["source"] == "explicit"
            trace = read_trace(state, run.run_id)
            assert trace and any(
                step.title == "读取技能 · mini-review" and step.status == "点名调用"
                for step in trace.steps
            )
        finally:
            if workspace.volume_created:
                await workspace.cleanup()
