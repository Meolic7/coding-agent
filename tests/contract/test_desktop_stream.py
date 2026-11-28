"""Gate the model mid-response and observe the real CLI and desktop state before completion."""

import importlib
import json
import sys
import time
from pathlib import Path
from threading import Event

import pytest
from test_cli_docker import ready, scenario
from typer.testing import CliRunner

from coding_harness.cli.main import app


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop")
def test_desktop_stream_before_run_finishes(tmp_path, monkeypatch):
    project, script, _ = scenario(tmp_path)
    definition = json.loads(script.read_text(encoding="utf-8"))
    definition["turns"][-1] = [
        {"kind": "reasoning_delta", "text": "private reasoning"},
        {"kind": "text_delta", "text": "已读取。"},
        {"kind": "text_delta", "text": "修改完成。"},
        {"kind": "turn_completed", "stop_reason": "end"},
    ]
    script.write_text(json.dumps(definition), encoding="utf-8")
    ready(monkeypatch)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    ui = importlib.import_module("deepseek_desktop")
    monkeypatch.setattr(ui, "STATE", tmp_path / "state")
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    (tmp_path / "model.deepseek.toml").write_text(
        "[run]\nmax_model_turns=60\nmax_tool_calls=120\nmax_total_tokens=1000000\n"
        "[model]\ncontext_window_tokens=1000000\nmax_input_tokens=100000\nmax_output_tokens=32768\n"
    )
    monkeypatch.setattr("coding_harness.cli.main.user_config_path", lambda _: tmp_path / "config")
    monkeypatch.setenv("HARNESS_DESKTOP_STREAM", "1")
    desktop = ui.DesktopController()
    desktop.project = str(project)
    at_first_text, resume = Event(), Event()
    events = []

    def launch(project, task, budget, announce, *, model_options):
        def echo(line):
            obj = json.loads(line)
            if obj.get("event") == "run.created":
                announce(obj["run_id"])
            elif obj.get("event") == "model.progress":
                events.append(obj)
                announce(obj)
                if obj["phase"] == "text" and not at_first_text.is_set():
                    at_first_text.set()
                    assert resume.wait(15)
            else:
                summary.update(obj)

        summary = {}
        monkeypatch.setattr("coding_harness.cli.main.typer.echo", echo)
        result = CliRunner().invoke(
            app,
            [
                "--state-dir",
                str(ui.STATE),
                "run",
                "--project",
                project,
                "--task",
                task,
                "--script",
                str(script),
                "--json",
                "--announce-run",
            ],
        )
        assert result.exit_code == 0, result.exception
        return summary["run"]["run_id"], ""

    monkeypatch.setattr(ui, "launch_task", launch)
    try:
        assert desktop.action("send", {"text": "修改示例"})["ok"]
        assert at_first_text.wait(15), desktop.state()["notice"]
        snapshot = desktop.state()
        assert snapshot["busy"] and snapshot["live"]["text"] == "已读取。"
        assert any(e["phase"] == "tool" and e["value"] == "edit_file" for e in events)
        assert any(e["phase"] == "thinking" for e in events)
        assert "private reasoning" not in repr(events)
        resume.set()
        deadline = time.monotonic() + 15
        while (snapshot := desktop.state())["busy"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not snapshot["busy"] and snapshot["live"] is None
        assert snapshot["messages"][-1]["text"] == "已读取。修改完成。"
    finally:
        resume.set()
        desktop.close()
