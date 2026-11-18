"""Real Docker memory transport acceptance, using a scripted model and a tiny public test."""

import asyncio
import os

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, ContextConfig, MemoryConfig, SandboxConfig
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.memory.service import ProjectMemories
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("kind", ["command", "structure", "failure", "constraint"])
async def test_real_imported_baseline_references_a_previous_observation(tmp_path, kind):
    sandbox = SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE"))
    report = await asyncio.to_thread(docker_report, sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    project, state = tmp_path / "project", tmp_path / "control"
    await asyncio.to_thread(project.mkdir)
    expected = "0" if kind == "failure" else "1"
    await asyncio.to_thread(
        (project / "test_smoke.py").write_text, f"def test_smoke():\n    assert 1 == {expected}\n"
    )
    store = SQLiteStore(state / "state.sqlite3")
    workspaces = []
    finish = [
        TextDelta(text="Scripted finish; not independently graded."),
        TurnCompleted(stop_reason=StopReason.END),
    ]
    try:
        if kind == "structure":
            observation = _tool("list_files", {})
        elif kind == "constraint":
            observation = _tool("read_file", {"path": "test_smoke.py"})
        else:
            observation = _tool("run_command", {"argv": ["python", "-m", "pytest", "-q"]})
        source_script = ScriptDefinition(turns=[observation, finish])
        application, old, workspace = build_docker_run(
            state,
            Config(sandbox=sandbox),
            source_script,
            project,
            "Observe public test workspace",
            lambda _: None,
            store,
            report,
        )
        workspaces.append(workspace)
        assert (await application.execute(old.run_id)).run.status == RunStatus.COMPLETED
        observed = store.attempts(old.run_id)[0]
        memories = ProjectMemories(store, state, project)
        record, mode = {
            "command": (memories.record, "observed_test_commands"),
            "structure": (memories.record_structure, "observed_project_structure"),
            "failure": (memories.record_failure, "observed_command_failures"),
            "constraint": (
                lambda run_id, attempt_id: memories.record_constraint(
                    run_id, attempt_id, "test_smoke.py"
                ),
                "confirmed_constraints",
            ),
        }[kind]
        memory = record(old.run_id, observed.attempt_id)
        config = Config(
            sandbox=sandbox,
            context=ContextConfig(strategy="none", max_input_tokens=30000),
            memory=MemoryConfig(mode=mode, max_input_tokens=4096),
        )
        script = ScriptDefinition(turns=[_tool("read_file", {"path": "test_smoke.py"}), finish])
        application, run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            "Reference previous observation without running it",
            lambda _: None,
            store,
            report,
        )
        workspaces.append(workspace)
        model = ScriptedModel(script.turns)
        application.loop.model = model
        assert (await application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        assert any(memory.memory_id in m.content for m in model.requests[0].messages)
        assert all("UNTRUSTED HISTORICAL" not in m.content for m in store.messages(run.run_id))
        assert [a.action.tool_name for a in store.attempts(run.run_id)] == ["read_file"]
        assert store.model_requests(old.run_id) == store.model_requests(run.run_id) == []
    finally:
        try:
            for workspace in workspaces:
                if workspace.ready:
                    await workspace.cleanup()
        finally:
            store.close()
