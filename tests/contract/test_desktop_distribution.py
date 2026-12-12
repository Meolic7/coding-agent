"""Build the desktop from the shipped profile and assets in a fresh Windows checkout."""

import importlib
import sys
from pathlib import Path

import pytest

from coding_harness.config import load_config


@pytest.mark.contract
@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher")
def test_desktop_distribution(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    for name in ("启动 Coding Agent.cmd", "deepseek.ps1", "harness.cmd", "scripts/windows_env.cmd"):
        assert (root / name).is_file(), name
    scripts = root / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    desktop = importlib.import_module("coding_agent_desktop")
    assert importlib.import_module("deepseek_desktop") is desktop
    assert "coding_agent_desktop.py" in (root / "启动 Coding Agent.cmd").read_text(encoding="utf-8")
    from PIL import Image

    with Image.open(scripts / "desktop_web" / "agent.ico") as icon:
        sizes = icon.ico.sizes()
        assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= sizes
        for size in sizes:
            frame = icon.ico.getimage(size)
            # WinForms can misread PNG frames as raw bitmap data at normal window sizes.
            if size[0] < 256:
                assert frame.format != "PNG", size
            # Antialiasing can add intermediate grays at the edges of the two-color mark.
            pixels = frame.convert("RGB")
            red, green, blue = pixels.split()
            assert red.tobytes() == green.tobytes() == blue.tobytes(), size
            assert red.getextrema() == (0, 255), size
    monkeypatch.setattr(desktop, "STATE", tmp_path)
    profile = load_config(root / "model.deepseek.toml", tmp_path / "unused.toml")
    app = desktop.DesktopController()
    try:
        state = app.state()
        assert not state["sessions"] and not state["busy"]
        assert state["settings"]["total"] == profile.run.max_total_tokens
        assert app.study_notebook(None, None)
        assert importlib.import_module("desktop_webview").APP_URL.endswith("/index.html")
    finally:
        app.close()
