"""Exercise the native desktop's view routing and DPI changes with isolated run data."""

import importlib
import sys
import time
from pathlib import Path

import pytest
from test_apply_review import source

pytestmark = [pytest.mark.windows, pytest.mark.skipif(sys.platform != "win32", reason="Windows UI")]


def test_desktop_console(tmp_path, monkeypatch):
    tk = pytest.importorskip("tkinter")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    ui = importlib.import_module("deepseek_desktop")
    state, run, project, _ = source(tmp_path, original={}, proposed={"nested/file.txt": b"done\n"})
    monkeypatch.setattr(ui, "STATE", state)
    monkeypatch.setattr(ui, "ROOT", tmp_path)
    (tmp_path / "model.deepseek.toml").write_text(
        "[run]\nmax_model_turns=60\nmax_tool_calls=120\nmax_total_tokens=1000000\n"
        "[model]\ncontext_window_tokens=1000000\nmax_input_tokens=100000\nmax_output_tokens=32768\n"
    )
    ui.enable_native_dpi()
    root = tk.Tk()
    root.geometry("+3000+1500")
    app = ui.Desktop(root)
    errors = []
    root.report_callback_exception = lambda _, exc, tb: errors.append(exc)

    def wait_for(predicate):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            root.update()
            if errors:
                raise errors[0]
            if predicate():
                return
            time.sleep(0.02)
        pytest.fail(f"Desktop timed out: {app.hint.get()} {app.apply_status.get()}")

    try:
        wait_for(lambda: app.trace is not None)
        assert app.rid == run.run_id and run.task_text in app.chat_box.get("1.0", "end")
        app.tree.selection_set("task")
        app.select_step()
        assert run.task_text in app.detail.get("1.0", "end")
        app.review_link.invoke()
        wait_for(lambda: app.patch is not None)
        assert app.patch_box.tag_ranges("added")
        assert app.apply_button.instate(["!disabled"])
        target = project / "nested/file.txt"
        monkeypatch.setattr(ui.messagebox, "askyesno", lambda *args, **kwargs: False)
        app.apply_button.invoke()
        assert app.apply_job is None and not target.exists()
        monkeypatch.setattr(ui.messagebox, "askyesno", lambda *args, **kwargs: True)
        app.apply_button.invoke()
        wait_for(lambda: app.apply_job is None)
        assert target.read_bytes() == b"done\n"

        for dpi in (96, 120, 144, 192):
            monkeypatch.setattr(ui, "window_dpi", lambda _, dpi=dpi: dpi)
            root.geometry(f"{1080 * dpi // 96}x{640 * dpi // 96}")
            root.update()
            assert app.dpi == dpi and not app.compact and app.tree.winfo_ismapped()
            assert app.fonts[ui.FONT].cget("size") == -round(11 * dpi / 72)
            root.geometry(f"{650 * dpi // 96}x{600 * dpi // 96}")
            root.update()
            app.go_to("执行轨迹")
            root.update()
            assert app.compact and app.tree.winfo_ismapped() and not app.task.winfo_ismapped()
            app.go_to("工作区")
            root.update()
            assert app.task.winfo_ismapped() and app.tabs.select() == str(app.patch_tab)
    finally:
        root.after_cancel(app.timer)
        app.pool.shutdown(wait=True, cancel_futures=True)
        root.destroy()
