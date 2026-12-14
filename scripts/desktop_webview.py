"""Run the bundled console HTML inside Windows' Edge WebView2 runtime."""

import ctypes
import json
import re
from pathlib import Path
from typing import Any

APP_HOST = "coding-agent.invalid"
APP_URL = f"https://{APP_HOST}/index.html"


def _is_console(url):
    return str(url).partition("#")[0] == APP_URL


class _ConsoleBridge:
    """Public methods are exposed to the bundled console by pywebview."""

    def __init__(self, controller):
        self._controller = controller
        self._window: Any = None  # Assigned by pywebview after the bridge is constructed.
        self._secured = False
        self._study = None

    def _require_console(self):
        if not self._secured or not _is_console(self._window.get_current_url()):
            raise PermissionError("只允许本地控制台访问桌面操作。")

    def state(self, revision=-1):
        self._require_console()
        return self._controller.state(revision)

    def study(self, name, payload=None):
        self._require_console()
        try:
            if self._study is None:
                self._study = self._controller.study_notebook(
                    self._choose_source, self._save_lesson
                )
            return {"ok": True, "data": self._study.action(name, payload or {})}
        except Exception as exc:
            return {"ok": False, "error": str(exc) or "笔记本操作失败。"}

    def _choose_source(self):
        import webview

        files = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=("学习资料 (*.pdf;*.docx;*.pptx;*.md;*.txt;*.csv)",)
        )
        return files[0] if files else None

    def _save_lesson(self):
        import webview

        files = self._window.create_file_dialog(
            webview.FileDialog.SAVE, save_filename="学习笔记.md", file_types=("Markdown (*.md)",)
        )
        return files[0] if files else None

    def action(self, name, payload=None):
        self._require_console()
        if name == "save_run_trace":
            import webview

            evidence = self._controller.action("run_trace_json", payload)
            if not evidence["ok"]:
                return evidence
            try:
                files = self._window.create_file_dialog(
                    webview.FileDialog.SAVE,
                    save_filename=f"{payload['id']}.otlp.json",
                    file_types=("OTLP JSON (*.json)",),
                )
                if not files:
                    return {"ok": True, "saved": False}
                path = Path(files[0])
                if path.suffix.lower() != ".json":
                    raise ValueError("请选择 .json 文件。")
                path.write_text(
                    json.dumps(evidence["trace"], ensure_ascii=False, indent=2), encoding="utf-8"
                )
                return {"ok": True, "saved": True}
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        return self._controller.action(name, {} if payload is None else payload)

    def titlebar(self, background, foreground, border):
        self._require_console()
        hwnd = ctypes.c_void_p(self._window.native.Handle.ToInt64())
        # DWM expects COLORREF (little-endian RGB), or COLOR_DEFAULT for high contrast.
        # Earlier Windows versions ignore unsupported frame attributes.
        for attribute, color in ((35, background), (36, foreground), (34, border)):
            if color is None:
                value = 0xFFFFFFFF
            elif isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                value = int.from_bytes(bytes.fromhex(color[1:]), "little")
            else:
                raise ValueError("Expected an RGB title bar color")
            native_color = ctypes.c_uint32(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(native_color), ctypes.sizeof(native_color)
            )


def run_webview(controller, page_dir):
    import webview

    page_dir = Path(page_dir).resolve(strict=True)
    for asset in (
        "agent.ico",
        "agent.svg",
        "index.html",
        "console.css",
        "desktop.css",
        "desktop.js",
        "sandbox.js",
        "sandbox.css",
        "rules.js",
        "study_popover.js",
        "study_reader.js",
        "study.js",
        "study.css",
    ):
        if not (page_dir / asset).is_file():
            raise FileNotFoundError(f"桌面界面缺少文件：{asset}")
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    bridge = _ConsoleBridge(controller)
    window = webview.create_window(
        "Coding Agent",
        # Begin with no URL. WebView2 must install the virtual origin before the first
        # navigation, otherwise its default handler may send a real DNS request.
        html="<!doctype html><title>Coding Agent</title>",
        js_api=bridge,
        width=1340,
        height=820,
        min_size=(490, 440),
        text_select=True,
    )
    bridge._window = window

    def choose_directory(initial_dir=""):
        selection = window.create_file_dialog(
            webview.FileDialog.FOLDER, directory=str(initial_dir or "")
        )
        return selection[0] if selection else None

    def choose_skill_file():
        selection = window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=("技能说明 (*.md)",)
        )
        return selection[0] if selection else None

    controller.choose_skill_file = choose_skill_file
    controller.choose_directory = choose_directory
    booting = True

    def block_navigation(_, args):
        args.Cancel = not _is_console(args.Uri) and not (booting and args.Uri == "about:blank")

    def block_frame(_, args):
        args.Cancel = True

    def before_show():
        from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind

        browser = window.native.webview
        browser.NavigationStarting += block_navigation

        def initialize(sender, args):
            if not args.IsSuccess:
                ctypes.windll.user32.MessageBoxW(
                    None,
                    "Edge WebView2 无法启动，请修复 WebView2 Runtime 后重试。",
                    "Coding Agent",
                    0x10,
                )
                window.destroy()
                return
            core = sender.CoreWebView2
            core.FrameNavigationStarting += block_frame
            core.SetVirtualHostNameToFolderMapping(
                APP_HOST, str(page_dir), CoreWebView2HostResourceAccessKind.Deny
            )
            bridge._secured = True

        browser.CoreWebView2InitializationCompleted += initialize

    def load_console():
        nonlocal booting
        if booting and bridge._secured:
            booting = False
            window.load_url(APP_URL)

    def closing():
        if controller.busy or (bridge._study and bridge._study.busy):
            ctypes.windll.user32.MessageBoxW(
                None, "任务正在运行，结束后即可关闭窗口。", "Coding Agent", 0x40
            )
            return False
        return True

    window.events.initialized += lambda renderer: renderer == "edgechromium"
    window.events.before_show += before_show
    window.events.loaded += load_console
    window.events.closing += closing
    try:
        webview.start(gui="edgechromium", private_mode=True, icon=str(page_dir / "agent.ico"))
        if webview.renderer != "edgechromium":
            raise RuntimeError(
                "请安装或修复 Microsoft Edge WebView2 Runtime，再打开 Coding Agent。"
            )
    finally:
        controller.close()
