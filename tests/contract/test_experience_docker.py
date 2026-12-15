"""Opt-in desktop experience lifecycle with real Docker evidence and scripted requests."""

import asyncio
import os
from contextlib import closing
from pathlib import Path

import pytest

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, ContextConfig, SandboxConfig
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.memory.experience_store import ExperienceStore
from coding_harness.memory.experience_worker import learn
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.doctor import docker_report
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


async def test_learn_then_recall_in_new_session_then_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for feature in ("EXPERIENCE", "ENVIRONMENT", "VERIFICATION", "RULES"):
        monkeypatch.setenv("HARNESS_DESKTOP_" + feature, "1")
    config = Config(
        sandbox=SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE")),
        context=ContextConfig(strategy="evidence_summary", max_input_tokens=32000),
    )
    report = await asyncio.to_thread(docker_report, config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)

    state = tmp_path / "state"
    project = tmp_path / "project"
    project.mkdir()
    (project / "test_sum.py").write_bytes(b"def test_sum():\n    assert 1 + 1 == 2\n")
    (project / "pytest.ini").write_bytes(b"[pytest]\naddopts = -p no:cacheprovider\n")
    command = ["python", "-m", "pytest", "-q", "test_sum.py"]
    task = "用 pytest 运行 test_sum.py 测试"
    script = ScriptDefinition(
        turns=[
            _tool("run_command", {"argv": command}),
            [TextDelta(text="Verified."), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    experiences = ExperienceStore(state, content_hash(str(project.resolve())))
    experiences.configure(experiences.settings().version, True, True)
    sessions = set()
    source = ""
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        for step in ("learn", "recall", "approved", "disabled"):
            if step == "approved":
                cfg, rows, (track,) = experiences.catalog()
                assert track.versions[0].status == "pending"
                assert sum(row.feedback.counts()["passed"] for row in rows) == 1
                experiences.decide_skill(cfg.version, track.spec.id, 1, "activate_skill")
                # The historical facts must expire on a changed workspace, but the
                # reviewed command workflow remains applicable across code versions.
                (project / "test_sum.py").write_bytes(b"def test_sum():\n    assert 1 + 2 == 3\n")
            if step == "disabled":
                experiences.configure(experiences.settings().version, False, True)
            app, run, workspace = build_docker_run(
                state, config, script, project, task, lambda _: None, store, report
            )
            assert run.session_id not in sessions
            sessions.add(run.session_id)
            model = app.loop.model
            assert isinstance(model, ScriptedModel)
            model.retain_requests = True
            try:
                async with asyncio.timeout(180):
                    summary = await app.execute(run.run_id)
                assert summary.run.status == "COMPLETED", summary.run.error
                (attempt,) = store.attempts(run.run_id)
                assert attempt.result and attempt.result.exit_code == 0
                assert "1 passed" in attempt.result.stdout_preview
                assert any(e.kind == "environment.detected" for e in store.events(run.run_id))
                assert not any(
                    m.message_id.startswith("experience_view_") for m in model.requests[-1].messages
                )
                saved = learn(state, run.run_id)
                events = [
                    event.payload
                    for event in store.events(run.run_id)
                    if event.kind == "context.experience_selected"
                ]
                received = [
                    msg.content
                    for msg in model.requests[0].messages
                    if msg.message_id.startswith("experience_view_")
                ]
                if step == "learn":
                    source = run.run_id
                    assert saved == 1 and not received
                elif step == "recall":
                    assert [e["reason"] for e in events] == ["SELECTED", "MUTATED"]
                    items = events[0]["items"]
                    assert isinstance(items, list) and len(items) == 1
                    item = items[0]
                    assert isinstance(item, dict) and item["source"] == source
                    text = item["summary"]
                    assert isinstance(text, str) and " ".join(command) in text
                    assert len(received) == 1 and text in received[0]
                    assert (
                        "reflection" in received[0] and "reviewed_project_skill" not in received[0]
                    )
                elif step == "approved":
                    assert saved == 1 and len(received) == 1
                    assert "reviewed_project_skill" in received[0]
                    assert " ".join(command) in received[0]
                    assert events[0]["items"] == [] and events[0]["skill"]
                    (track,) = experiences.catalog()[2]
                    assert track.active and track.active.uses == 1
                    assert track.active.feedback.counts()["passed"] == 1
                else:
                    assert saved == 0 and not events and not received
            finally:
                if workspace.volume_created:
                    await workspace.cleanup()
