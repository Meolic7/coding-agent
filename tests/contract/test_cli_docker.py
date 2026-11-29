import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, content_hash
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime import host_paths
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.windows_files import WindowsReparsePoint

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.name != "nt" and os.open not in os.supports_dir_fd,
        reason="Scripted Docker entry requires a secure snapshot adapter",
    ),
]


def scenario(tmp_path):
    project = tmp_path / "项目"
    project.mkdir()
    original, fixed = "return_value = 1\n", "return_value = 2\n"
    (project / "code.py").write_bytes(original.encode())
    (project / "untrusted_hook.py").write_text(
        "raise RuntimeError('never import')\n", encoding="utf-8"
    )
    script = ScriptDefinition(
        turns=[
            _tool("read_file", {"path": "code.py"}),
            _tool(
                "edit_file",
                {
                    "path": "code.py",
                    "operation": "update",
                    "expected_hash": content_hash(original),
                    "content": fixed,
                },
            ),
            _tool("run_command", {"argv": ["python", "-c", "print('test')"]}),
            [TextDelta(text="Candidate ready."), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    path = tmp_path / "script.json"
    path.write_text(script.model_dump_json(), encoding="utf-8")
    return project, path, original


def ready(monkeypatch):
    transport = VolumeDocker("unbound")
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor", lambda _: {"docker": report().model_dump()}
    )
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
    return transport


def test_cli_run_uses_docker_bootstrap_and_freezes_diff_without_touching_source(
    tmp_path, monkeypatch
):
    project, script, original = scenario(tmp_path)
    transport = ready(monkeypatch)
    state = tmp_path / "state"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "run",
            "--project",
            str(project),
            "--task",
            "repair",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["run"]["status"] == "COMPLETED" and output["run"]["execution_mode"] == "docker"
    assert output["verification"] == "NOT_GRADED"
    assert (project / "code.py").read_text(encoding="utf-8") == original
    assert transport.volume["code.py"] == b"return_value = 2\n"
    changes = json.loads(Path(output["artifacts"]["changes"]).read_text(encoding="utf-8"))
    assert [item["path"] for item in changes["changes"]] == ["code.py"]
    assert (state / output["run"]["run_id"] / "run-script.json").is_file()
    assert result.stderr == ""


def test_desktop_run_announcement_budget_and_trace(tmp_path, monkeypatch):
    project, script, _ = scenario(tmp_path)
    ready(monkeypatch)
    state = tmp_path / "desktop"
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "run",
            "--project",
            str(project),
            "--task",
            "repair",
            "--script",
            str(script),
            "--json",
            "--announce-run",
            "--max-total-tokens",
            "131072",
        ],
    )
    assert result.exit_code == 0, result.output
    notice, summary = map(json.loads, result.stdout.splitlines())
    rid = summary["run"]["run_id"]
    assert notice == {"event": "run.created", "run_id": rid}
    trace = read_trace(state, rid)
    assert trace.exported and trace.run.budget.max_total_tokens == 131072
    tools = [step for step in trace.steps if step.parent]
    assert [tool.title for tool in tools] == ["read_file", "edit_file", "run_command"]
    assert all("调用参数" in tool.detail and "工具结果" in tool.detail for tool in tools)
    assert read_trace(state, rid, trace.seq) is None


@pytest.mark.parametrize("invalid", ["missing", "overlap", "unknown_field"])
def test_cli_rejects_script_and_state_errors_before_creating_control_state(
    tmp_path,
    monkeypatch,
    invalid,
):
    project, script, _ = scenario(tmp_path)
    transport = ready(monkeypatch)
    state = project / "state" if invalid == "overlap" else tmp_path / "state"
    args = [
        "--state-dir",
        str(state),
        "run",
        "--project",
        str(project),
        "--task",
        "repair",
        "--json",
    ]
    if invalid != "missing":
        args += ["--script", str(script)]
    if invalid == "unknown_field":
        script.write_text('{"turns":[],"backend":"host"}', encoding="utf-8")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    assert not state.exists() and not transport.calls


@pytest.mark.parametrize(
    "boundary", ["valid", "preflight", "control_link", "project_link", "overlap"]
)
def test_windows_host_paths_and_docker_gate_before_state_allocation(
    tmp_path, monkeypatch, boundary
):
    project, script, original = scenario(tmp_path)
    state = tmp_path / "状态 control"
    transport = ready(monkeypatch)
    checked = []

    class HostPaths:
        def control_path(self, path):
            assert path == state and not path.exists()
            checked.append(path)
            if boundary == "control_link":
                raise WindowsReparsePoint
            return project / "state" if boundary == "overlap" else path

        @contextmanager
        def project(self, path):
            assert path == project and not state.exists()
            checked.append(path)
            if boundary == "project_link":
                raise WindowsReparsePoint
            yield path, 2

    monkeypatch.setattr(host_paths, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(host_paths, "WindowsFiles", HostPaths)
    if boundary == "preflight":
        blocked = report().model_copy(update={"cpu_limit": False})
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor", lambda _: {"docker": blocked.model_dump()}
        )
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "run",
            "--project",
            str(project),
            "--task",
            "repair",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert (project / "code.py").read_bytes() == original.encode()
    output = json.loads(result.stdout)
    if boundary == "valid":
        assert result.exit_code == 0 and output["run"]["status"] == "COMPLETED"
        assert checked == [state, project] and (state / "state.sqlite3").is_file()
    else:
        expected = {
            "preflight": (4, "STRICT_DOCKER_PREFLIGHT_REQUIRED", []),
            "control_link": (2, "CONTROL_ROOT_REPARSE", [state]),
            "project_link": (2, "PROJECT_ROOT_REPARSE", [state, project]),
            "overlap": (2, "CONTROL_DIRECTORY_OVERLAPS_PROJECT", [state, project]),
        }[boundary]
        assert (result.exit_code, output["error_code"], checked) == expected
        assert not state.exists() and not transport.calls


def test_tool_budget_retains_frozen_candidate_and_matching_unexecuted_results(
    tmp_path, monkeypatch
):
    project, script, original = scenario(tmp_path)
    ready(monkeypatch)
    monkeypatch.setattr(
        "coding_harness.cli.main.Options.config",
        lambda _: Config.model_validate({"run": {"max_tool_calls": 2}}),
    )
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "run",
            "--project",
            str(project),
            "--task",
            "repair",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert result.exit_code == 5, result.output
    output = json.loads(result.stdout)
    assert output["run"]["status"] == "BUDGET_EXCEEDED"
    assert output["attempts"][-1]["status"] == "NOT_EXECUTED"
    changes = json.loads(Path(output["artifacts"]["changes"]).read_text(encoding="utf-8"))
    assert changes["complete"] and changes["changes"][0]["path"] == "code.py"
    assert (project / "code.py").read_text(encoding="utf-8") == original


def test_post_command_quota_failure_preserves_result_and_blocks_full_export(tmp_path, monkeypatch):
    project, script, _ = scenario(tmp_path)
    transport = ready(monkeypatch)

    def fill_workspace():
        transport.measurement_override = {"bytes": 209715201, "entries": 2}

    transport.after_command = fill_workspace
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "run",
            "--project",
            str(project),
            "--task",
            "repair",
            "--script",
            str(script),
            "--json",
        ],
    )
    assert result.exit_code == 5, result.output
    output = json.loads(result.stdout)
    assert output["run"]["error"]["code"] == "WORKSPACE_MONITOR_FAILED"
    assert output["attempts"][-1]["result"]["exit_code"] == 0
    changes = json.loads(Path(output["artifacts"]["changes"]).read_text(encoding="utf-8"))
    assert changes["complete"] is False and changes["changes"] == []
    assert not any(args[0] == "cp" and args[-1] == "-" for args in transport.calls)


def test_documented_f01_script_matches_fixture_bytes_and_runs_through_cli(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    project = tmp_path / "fixture"
    shutil.copytree(root / "evals" / "fixtures" / "f01" / "agent_visible", project)
    original = (project / "calculator.py").read_bytes()
    transport = ready(monkeypatch)
    result = CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(tmp_path / "state"),
            "run",
            "--project",
            str(project),
            "--task",
            "Fix calculator.add and run the public tests",
            "--script",
            str(root / "examples" / "f01-script.json"),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert [attempt["status"] for attempt in summary["attempts"]] == [
        "SUCCEEDED",
        "SUCCEEDED",
        "SUCCEEDED",
    ]
    assert transport.volume["calculator.py"] == original.replace(b"return a - b", b"return a + b")
    assert (project / "calculator.py").read_bytes() == original
    assert any(
        args[0] == "exec" and args[-4:] == ["python", "-m", "pytest", "-q"]
        for args in transport.calls
    )
