"""Exercise global skill scope with real NTFS import, isolated Linux tasks and exports."""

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
from coding_harness.runtime.frozen_export import read_frozen_export
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows global skill import"),
]
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
NAME = "audit-totals"
PROJECT = f".agents/skills/{NAME}"
GLOBAL = f".global-skills/{NAME}"
BODY = "Review the total according to references/notes.md."
NOTE = "Preserve the difference between missing totals and zero."
LOCAL_BODY = "Use the rules of the current project."
LOCAL_NOTE = "Round at the end of each invoice."
PROBE = """
import errno, os, sys
from pathlib import Path

mode = sys.argv[1]
assert Path.cwd() == Path('/workspace')
assert not Path('.global-skills').exists()
assert Path('.agents/skills/audit-totals').exists() == (mode == 'project')
folder = Path('/coding-agent/.global-skills/audit-totals')
if mode == 'global':
    note = folder / 'references/notes.md'
    assert note.read_text() == sys.argv[2]
    assert os.statvfs(note).f_flag & os.ST_RDONLY
    try:
        with note.open('a'):
            pass
    except OSError as exc:
        assert exc.errno in {errno.EROFS, errno.EACCES}
    else:
        raise AssertionError('the library attachment was writable')
else:
    assert not folder.exists()
print('scope checked')
"""


def _write_skill(folder: Path, *, local: bool) -> None:
    (folder / "agents").mkdir(parents=True)
    (folder / "agents/openai.yaml").write_bytes(b"policy:\n  allow_implicit_invocation: false\n")
    description = "Project invoice rules" if local else "Global total rules"
    (folder / "SKILL.md").write_text(
        f"---\nname: {NAME}\ndescription: {description}\n---\n{LOCAL_BODY if local else BODY}\n",
        encoding="utf-8",
    )
    (folder / "references").mkdir()
    (folder / "references/notes.md").write_text(LOCAL_NOTE if local else NOTE, encoding="utf-8")


def _import_and_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, local: bool
) -> tuple[Path, Path]:
    state, source = tmp_path / "state", tmp_path / "bundle"
    first, second = tmp_path / "项目 A", tmp_path / "项目 B"
    first.mkdir()
    second.mkdir()
    (second / "README.md").write_bytes(b"example\n")
    _write_skill(source, local=False)
    if local:
        _write_skill(second / PROJECT, local=True)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    ui = importlib.import_module("coding_agent_desktop")
    monkeypatch.setattr(ui, "STATE", state)
    with closing(ui.DesktopController()) as app:
        app.choose_directory = lambda initial_dir: str(first)
        assert app.action("choose_project")["ok"]
        scope = dict(project=app.project, session=None, scope="global")
        app.choose_directory = lambda initial_dir: str(source)
        selected = app.action("skills", dict(scope, operation="choose", kind="folder"))
        assert selected["ok"] and selected["preview"]["scope"] == "global", selected
        result = app.action(
            "skills", dict(scope, operation="import", token=selected["preview"]["token"])
        )
        assert result["ok"] and result["imported"] == NAME, result
        assert not list(first.iterdir())
        assert (state / PROJECT / "references/notes.md").read_text(encoding="utf-8") == NOTE
        app.choose_directory = lambda initial_dir: str(second)
        assert app.action("choose_project")["ok"] and Path(app.project) == second
        listed = app.action("skills", dict(project=app.project, session=None, operation="list"))
        assert listed["ok"], listed
        (choice,) = listed["skills"]["items"]
        assert choice["name"] == NAME and choice["scope"] == ("project" if local else "global")
    return state, second


@pytest.mark.parametrize("mode", ["global", "project", "cli"])
async def test_global_library_is_scoped_outside_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    config = Config(
        sandbox=SandboxConfig(image=os.environ.get("HARNESS_TEST_IMAGE")),
        context=ContextConfig(strategy="evidence_summary", max_input_tokens=32000),
    )
    report = await asyncio.to_thread(docker_report, config.sandbox)
    if report.status != "PREFLIGHT_READY_NOT_VERIFIED":
        pytest.fail("BLOCKED_ENVIRONMENT: " + ", ".join(report.blockers), pytrace=False)
    state, project = _import_and_switch(tmp_path, monkeypatch, local=mode == "project")
    if mode == "cli":
        monkeypatch.delenv("HARNESS_DESKTOP_SKILLS", raising=False)
    else:
        monkeypatch.setenv("HARNESS_DESKTOP_SKILLS", "1")

    prefix = PROJECT if mode == "project" else GLOBAL
    path = f"{prefix}/SKILL.md"
    turns = []
    if mode != "cli":
        turns.extend(
            [
                _tool("read_file", {"path": path}),
                _tool("read_file", {"path": f"{prefix}/references/notes.md"}),
            ]
        )
    argv = ["python", "-I", "-c", PROBE, mode]
    if mode == "global":
        turns.append(
            _tool(
                "edit_file",
                {
                    "path": f"{GLOBAL}/write.txt",
                    "operation": "create",
                    "content": "should not persist",
                },
            )
        )
        argv.append(NOTE)
    turns.append(_tool("run_command", {"argv": argv}))
    turns.append([TextDelta(text="Checked."), TurnCompleted(stop_reason=StopReason.END)])
    script = ScriptDefinition(turns=turns)
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, workspace = build_docker_run(
            state,
            config,
            script,
            project,
            f"请用${NAME}，核对账单总额",
            lambda _: None,
            store,
            report,
        )
        model = app.loop.model
        assert isinstance(model, ScriptedModel)
        model.retain_requests = True
        try:
            async with asyncio.timeout(180):
                summary = await app.execute(run.run_id)
            assert summary.run.status == "COMPLETED", summary.run.error
            if mode == "global":
                denied = summary.attempts[-2].result
                assert denied and denied.status == "failed" and denied.error
                assert denied.error.code == "GLOBAL_SKILL_READ_ONLY"
            probe = summary.attempts[-1].result
            assert probe and probe.exit_code == 0 and "scope checked" in probe.stdout_preview, probe
            first = model.requests[0].messages[0].content
            assert all(text not in first for text in (BODY, LOCAL_BODY, NOTE, LOCAL_NOTE))
            events = store.events(run.run_id)
            catalogs = [e.payload for e in events if e.kind == "skills.discovered"]
            reads = [e.payload for e in events if e.kind == "skill.loaded"]
            if mode == "cli":
                assert not catalogs and not reads and GLOBAL not in first
            else:
                assert path in first
                (catalog,) = catalogs
                assert catalog["explicit"] == [NAME]
                assert catalog.get("global_names", []) == ([NAME] if mode == "global" else [])
                if mode == "project":
                    assert GLOBAL not in first and "Global total rules" not in first
                (loaded,) = reads
                assert loaded["source"] == "explicit" and loaded["path"] == path
                assert loaded.get("scope", "project") == mode
                skill = model.requests[1].messages[-1].tool_result
                note = model.requests[2].messages[-1].tool_result
                expected = NOTE if mode == "global" else LOCAL_NOTE
                assert skill and (BODY if mode == "global" else LOCAL_BODY) in str(
                    skill.data["content"]
                )
                assert expected not in model.requests[1].model_dump_json()
                assert note and expected in str(note.data["content"])
                trace = read_trace(state, run.run_id)
                assert trace and any(
                    NAME in step.title and "点名" in step.status for step in trace.steps
                )

            _, changes, exported = read_frozen_export(state / "runs" / run.run_id)
            assert not changes.changes
            assert {item.path for item in exported} == {
                file.relative_to(project).as_posix()
                for file in project.rglob("*")
                if file.is_file()
            }
            assert not (project / ".global-skills").exists()
            assert (project / ".agents").exists() == (mode == "project")
            assert (state / PROJECT / "references/notes.md").read_text(encoding="utf-8") == NOTE
        finally:
            if workspace.volume_created:
                await workspace.cleanup()
