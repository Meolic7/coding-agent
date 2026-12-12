"""Exercise the desktop web bridge with local run data and verified NTFS writeback."""

import importlib
import sys
import time
from pathlib import Path

import pytest
from test_apply_review import source

pytestmark = [pytest.mark.windows, pytest.mark.skipif(sys.platform != "win32", reason="Windows UI")]


def test_desktop_console(tmp_path, monkeypatch):

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    ui = importlib.import_module("deepseek_desktop")
    state, run, project, _ = source(tmp_path, original={}, proposed={"nested/file.txt": b"done\n"})
    monkeypatch.setattr(ui, "STATE", state)
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    (tmp_path / "model.deepseek.toml").write_text(
        "[run]\nmax_model_turns=60\nmax_tool_calls=120\nmax_total_tokens=1000000\n"
        '[context]\nstrategy="evidence_summary"\nmax_input_tokens=100000\n'
        "[model]\ncontext_window_tokens=1000000\nmax_input_tokens=100000\nmax_output_tokens=32768\n"
        'provider="openai_compatible"\noutput_token_field="max_tokens"\nsupports_tools=true\n'
    )
    app = ui.DesktopController()

    def wait_for(predicate):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            snapshot = app.state()
            if predicate(snapshot):
                return snapshot
            time.sleep(0.02)
        pytest.fail("Desktop bridge timed out")

    try:
        snapshot = wait_for(lambda s: s["exported"])
        rid, sid = run.run_id, run.session_id
        assert snapshot["runId"] == rid and snapshot["sessionId"] == sid
        assert run.task_text == snapshot["messages"][0]["text"]
        assert "detail" not in snapshot["steps"][0]
        assert app.state(snapshot["revision"])["unchanged"]
        assert run.task_text in app.action("detail", {"id": rid, "key": "task"})["text"]
        assert app.action("load_patch", {"id": rid})["diff"]
        patch = app.state()["patch"]
        assert app.state()["project"] == str(project)
        assert patch["available"] and patch["files"][0]["path"] == "nested/file.txt"
        target = project / "nested/file.txt"
        assert not app.action("apply", {"id": rid, "hash": "stale"})["ok"] and not target.exists()
        assert app.action("new")["ok"]
        assert (
            app.state()["messages"] == []
            and not app.action("apply", {"id": rid, "hash": patch["hash"]})["ok"]
        )
        assert app.action("open", {"id": sid})["ok"]
        wait_for(lambda s: s["exported"])
        assert app.action("load_patch", {"id": rid})["ok"]
        assert app.action("apply", {"id": rid, "hash": patch["hash"]})["ok"]
        wait_for(lambda s: not s["busy"])
        assert target.read_bytes() == b"done\n"

        settings = app.state()["settings"] | {
            "max_model_turns": 70,
            "connect_timeout_seconds": 27,
            "read_timeout_seconds": 78,
        }
        result = app.action("settings", settings)
        assert result["ok"], result.get("error")
        assert app.state()["settings"]["max_model_turns"] == 70
        reopened = ui.DesktopController()
        try:
            assert reopened.settings["connect_timeout_seconds"] == 27
            assert reopened.settings["read_timeout_seconds"] == 78
        finally:
            reopened.close()
        requests = []

        def offline_dispatch(project, task, budget, announce, mode, options):
            requests.append((task, mode, options))
            return None, "离线启动测试", ""

        monkeypatch.setattr(ui, "run_desktop_task", offline_dispatch)
        assert app.action("send", {"text": "继续修改上一轮补丁"})["ok"]
        assert wait_for(lambda s: not s["busy"])["notice"] == "离线启动测试"
        assert requests[0][1] == ui.MANUAL and requests[0][2]["continue_from"] == rid
        assert requests[0][2]["max_model_turns"] == 70
        assert requests[0][2]["connect_timeout_seconds"] == 27
        assert requests[0][2]["read_timeout_seconds"] == 78
        assert not app.action("delete", {"id": "wrong-session"})["ok"]
        assert app.action("delete", {"id": sid})["ok"]
        assert app.state()["sessions"] == []
        app.choose_directory = lambda _: str(project)
        assert app.action("choose_project")["ok"] and app.state()["project"] == str(project)
    finally:
        app.close()
