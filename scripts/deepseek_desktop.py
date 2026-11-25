"""Chinese Windows workbench for DeepSeek runs and their local execution history."""

import asyncio
import ctypes
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import tempfile
import tkinter as tk
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from tkinter.scrolledtext import ScrolledText

from platformdirs import user_data_path

from coding_harness.context.history import conversation_turns
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import ChangeSet, WorkspaceSnapshot
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.runtime.desktop_trace import read_trace, session_history
from coding_harness.runtime.retained_export import recover_retained_export
from coding_harness.state.sqlite import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
STATE = user_data_path("coding-harness")
FONT, MONO = "ConsoleBody", "ConsoleCode"


def enable_native_dpi():
    """Choose per-monitor rendering before Tk creates a window or measures a font."""
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        try:
            if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                # A launcher or manifest may have set a different process default.
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except AttributeError:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except (AttributeError, OSError):
                user32.SetProcessDPIAware()


def window_dpi(root):
    if sys.platform == "win32":
        try:
            dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(root.winfo_id()))
            if dpi:
                return dpi
        except AttributeError:
            pass
    return round(root.winfo_fpixels("1i"))


def dark_appearance():
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        except OSError:
            pass
    return False


LABELS = {
    "CREATED": "已创建",
    "RUNNING": "执行中",
    "RESERVED": "请求中",
    "SETTLED": "已结算",
    "SUCCEEDED": "成功",
    "STARTED": "执行中",
    "PENDING": "待执行",
    "PREPARED": "已准备",
    "COMPLETED": "已完成",
    "FAILED": "失败",
    "DENIED": "已拒绝",
    "CANCELLED": "已取消",
    "BUDGET_EXCEEDED": "预算已达上限",
    "WAITING_APPROVAL": "等待审批",
    "RECOVERY_REQUIRED": "需要恢复",
    "NOT_EXECUTED": "未执行",
}
ERRORS = {
    "MODEL_CONNECTION_ERROR": "无法连接模型服务。",
    "MODEL_RESPONSE_INTERRUPTED": "接收模型回复时连接中断。",
    "PROVIDER_STREAM_INTERRUPTED": "模型回复在流结束前中断。",
    "MODEL_TRANSPORT_ERROR": "模型传输层发生异常，具体原因未记录。",
    "MODEL_REQUEST_TIMEOUT": "模型请求超时。",
    "MODEL_SERVICE_ERROR": "模型服务返回错误。",
    "MODEL_RATE_LIMITED": "模型服务暂时限流。",
    "PROVIDER_CONFIGURED_LIMIT_EXCEEDED": "本轮用量超过本地上限，可在「模型设置」查看输入上限。",
    "MODEL_STOP_LENGTH": "单轮输出已达上限，可在「模型设置」提高输出上限或降低思考强度。",
    "PROVIDER_WIRE_LIMIT": "流式响应超过传输上限，可尝试缩短单次回复。",
    "MODEL_TOKEN_BUDGET": "任务剩余 token 不足以发送下一次请求。",
    "MODEL_TURN_BUDGET": "已达到本次任务的模型调用轮数上限。",
    "TOOL_CALL_BUDGET": "已达到本次任务的工具调用次数上限。",
}


def launch_task(project, task, budget, announce, *, model_options=None):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    request = dict(project=project, task=task, max_total_tokens=budget, announce_run=True)
    if model_options:
        request.update(model_options)
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "RemoteSigned",
                "-File",
                ROOT / "deepseek.ps1",
                "-InputJson",
            ],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "PSModulePath": str(powershell.parent / "Modules")},
        ) as proc,
    ):
        proc.stdin.write(json.dumps(request).encode("ascii"))
        proc.stdin.close()
        result = {}
        for line in proc.stdout:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("event") == "run.created":
                announce(obj["run_id"])
            else:
                result = obj
        proc.wait()
        if run := result.get("run"):
            return run["run_id"], ""
        errors.seek(0)
        detail = errors.read().decode("oem", errors="replace").strip()
        blockers = result.get("docker", {}).get("blockers", [])
        if blockers:
            detail = "请检查 Docker Desktop 的 Linux 引擎和执行镜像。\n" + ", ".join(blockers)
        return None, result.get("error_code") or detail or f"进程退出码 {proc.returncode}"


def harness_command(*args, expected=0):
    r = subprocess.run(
        [
            Path(sys.executable).with_name("python.exe"),
            "-I",
            "-X",
            "utf8",
            "-m",
            "coding_harness",
            "--state-dir",
            str(STATE),
            *args,
            "--json",
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise ValueError(f"{args[0]} 未返回结果（退出码 {r.returncode}）") from None
    if r.returncode != expected:
        review = data.get("review", {})
        if review.get("status") == "CONFLICT":
            paths = [e["path"] for e in review["entries"] if e["status"] == "CONFLICT"]
            raise ValueError("原项目的文件已变动，本次未写入。\n" + "\n".join(paths))
        operation = data.get("operation", {})
        reason = data.get("error_code") or operation.get("error_code") or data.get("status")
        detail = (
            f"（已写入 {data['files_written']} 个文件）"
            if isinstance(data.get("files_written"), int)
            else ""
        )
        raise ValueError(f"{args[0]} · {reason or r.returncode}{detail}")
    return data


OPS = {"create": "新增", "update": "修改", "delete": "删除"}
MANUAL, AUTO = "手动审批", "自动审批"
MODELS = {"Flash": "deepseek-flash", "V4 Pro": "deepseek-v4-pro"}
EFFORTS = {"关闭": "off", "低": "low", "高": "high", "最大": "max"}
STRATEGIES = {
    "工具证据摘要": "evidence_summary",
    "模型结构化摘要": "structured_summary",
    "仅保留近期轮次": "recent_only",
    "完整历史（不压缩）": "none",
}


@dataclass
class DesktopPatch:
    rid: str
    project: Path
    status: str
    changes: ChangeSet
    diff: str

    @property
    def available(self):
        return (
            self.status in {"COMPLETED", "FAILED", "BUDGET_EXCEEDED"}
            and self.changes.complete
            and not self.changes.diff_truncated
            and bool(self.changes.changes)
        )

    def summary(self):
        counts = [
            f"{label} {n}"
            for op, label in OPS.items()
            if (n := sum(c.operation == op for c in self.changes.changes))
        ]
        return "，".join(counts) or "没有文件变更"

    def preview(self):
        lines = [f"原项目　{self.project}", self.summary()]
        if not self.changes.complete or self.changes.diff_truncated:
            lines.append("补丁导出不完整，仅供查看。" + " ".join(self.changes.reasons))
        if self.status != "COMPLETED":
            lines.append(
                f"任务状态为「{LABELS.get(self.status, self.status)}」，请核对已完成的部分。"
            )
        lines.extend(f"{OPS[c.operation]}  {c.path}   ({c.size:,} B)" for c in self.changes.changes)
        return "\n".join(lines) + "\n\n" + self.diff


def reexport_patch(rid):
    result = asyncio.run(recover_retained_export(STATE, rid))
    if not result.changeset.complete:
        return "已重新导出，补丁不完整：" + "、".join(result.changeset.reasons)
    return f"已从保留的工作区重新导出并核验，共 {len(result.changeset.changes)} 个变更。"


def verified_patch(rid):
    diff = harness_command("diff", rid)
    if diff["run_id"] != rid or not re.fullmatch(r"run_[0-9a-f]{32}", rid):
        raise ValueError("补丁与运行记录不一致")
    changes = ChangeSet.model_validate(diff["changeset"])
    with EvaluationDirectory(STATE / "runs" / rid / "snapshot") as directory:
        snapshot = WorkspaceSnapshot.model_validate(directory.read_json("manifest.json", 8 << 20))
    with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
        run = store.read_run(rid)
        project_id = store.read_session(run.session_id).project_id
    if snapshot.snapshot_id != changes.snapshot_id or project_id != content_hash(
        snapshot.source_root_ref
    ):
        raise ValueError("补丁与原项目记录不一致")
    return DesktopPatch(rid, Path(snapshot.source_root_ref), run.status, changes, diff["patch"])


def apply_to_project(patch):
    if not patch.available:
        raise ValueError("当前补丁无法应用")
    args = (patch.rid, "--project", str(patch.project))
    review = harness_command("review-apply", *args)["review"]
    if review["changeset_hash"] != patch.changes.changeset_hash:
        raise ValueError("补丁已变化，请重新查看")
    if all(e["status"] == "ALREADY_RESULT_AT_REVIEW" for e in review["entries"]):
        return "原项目已与补丁一致，本次写入 0 个文件。"
    op = harness_command("prepare-apply", *args, expected=3)["operation"]
    plan = op["plan"]
    if (
        plan["source_run_id"] != patch.rid
        or Path(plan["project_root_ref"]) != patch.project
        or plan["changeset_hash"] != patch.changes.changeset_hash
        or plan["snapshot_id"] != patch.changes.snapshot_id
    ):
        raise ValueError("写入计划与已查看的补丁不一致")
    oid = op["operation_id"]
    try:
        harness_command("approve", patch.rid, op["approval_id"])
        result = harness_command("apply", oid)
        if result["status"] != "APPLIED":
            raise ValueError(result["status"])
    except (ValueError, OSError) as exc:
        raise ValueError(f"{exc}\n操作编号　{oid}") from None
    return f"已写入原项目，共 {result['files_written']} 个文件。"


def run_desktop_task(project, task, budget, announce, mode, model_options=None):
    parent = (model_options or {}).get("continue_from")
    if parent:
        patch = verified_patch(parent)
        if not patch.changes.complete or patch.changes.diff_truncated:
            raise ValueError("上一轮补丁导出不完整，无法继续。")
        project = str(patch.project)
    created = []

    def on_created(rid):
        created.append(rid)
        announce(rid)

    rid, error = launch_task(project, task, budget, on_created, model_options=model_options)
    notice = ""
    if mode == AUTO and rid:
        try:
            if created != [rid]:
                raise ValueError("无法核对新任务的运行编号")
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                status = store.read_run(rid).status
            if status != "COMPLETED":
                notice = "任务未成功完成。可在「变更补丁」中审阅完整导出并手动应用。"
            else:
                patch = verified_patch(rid)
                if patch.project != Path(project).resolve() or patch.status != "COMPLETED":
                    raise ValueError("新任务与原项目记录不一致")
                if not patch.changes.changes and patch.changes.complete:
                    notice = "没有文件变更。"
                else:
                    notice = apply_to_project(patch)
        except Exception as exc:
            notice = f"自动写回未完成。{exc}"
    return rid, error, notice


def read_box(parent, font=FONT):
    style = ttk.Style(parent)
    box = ScrolledText(
        parent,
        width=1,
        height=1,
        wrap="word",
        font=font,
        padx=12,
        pady=10,
        bg=style.lookup("TFrame", "background"),
        fg=style.lookup("TLabel", "foreground"),
        relief="flat",
        borderwidth=0,
        state="disabled",
    )
    return box


def show(box, value):
    box.configure(state="normal")
    box.delete("1.0", "end")
    box.insert("1.0", value)
    box.configure(state="disabled")


def heading(frame, text):
    return ttk.Label(frame, text=text, style="Heading.TLabel")


def validate_limits(input_cap, output_cap, total, window, reserve):
    try:
        limits = tuple(int(value) for value in (input_cap, output_cap, total))
    except (ValueError, TypeError):
        raise ValueError("额度必须填写整数。") from None
    inputs, outputs, budget = limits
    if inputs < 128 or not 1 <= outputs <= 384000 or inputs + outputs + reserve > window:
        raise ValueError(
            "输入至少 128，输出为 1 至 384,000。"
            f"输入、输出与工具预留 {reserve:,} 之和不能超过 {window:,}。"
        )
    if not 1 <= budget <= 10**12:
        raise ValueError("任务总预算必须在 1 至 1 万亿之间。")
    return limits


def validate_call_limits(turns, calls):
    try:
        turns, calls = int(str(turns)), int(str(calls))
    except ValueError:
        raise ValueError("模型轮数和工具调用次数必须填写整数。") from None
    if not 1 <= turns <= 1000 or not 1 <= calls <= 10000:
        raise ValueError("模型轮数可填 1–1,000，工具调用次数可填 1–10,000。")
    return turns, calls


class Desktop:
    def __init__(self, root):
        self.root = root
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.notices = queue.Queue()
        self.job = self.reader = self.patch_job = self.apply_job = None
        self.reexporting = False
        self.patch = None
        self.writeback_notices = {}
        self.rid = self.trace = self.detail_value = self.patch_rid = None
        self.sessions = {}
        self.sid = self.head = None
        self.open_latest = True
        self.drafts = {}
        self.refresh_history = True
        self.final_read = False
        root.title("Coding Agent · 轨迹控制台")
        self.dpi = window_dpi(root)
        self.dark = dark_appearance()
        self.ink, self.paper, self.rail, self.muted, self.line, self.active = (
            ("#edf0ed", "#151617", "#191b1c", "#b2b8b4", "#383d3b", "#303433")
            if self.dark
            else ("#181a19", "#ffffff", "#f7f7f6", "#545955", "#d9dbd9", "#ebedeb")
        )
        self.success = "#9cdbaf" if self.dark else "#216144"
        self.error = "#ffb59f" if self.dark else "#90361e"
        self.fonts = {
            name: tkfont.Font(root=root, name=name, family=family, weight=weight)
            for name, family, weight in (
                (FONT, "Microsoft YaHei UI", "normal"),
                (MONO, "Consolas", "normal"),
                ("ConsoleHeading", "Microsoft YaHei UI", "bold"),
                ("ConsoleSpeaker", "Microsoft YaHei UI", "bold"),
                ("ConsoleBrand", "Segoe UI", "bold"),
            )
        }
        self.scale_fonts()
        self.style()
        root.configure(bg=self.line)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(self.px(1360), sw - 32)}x{min(self.px(820), sh - 80)}")
        root.minsize(min(self.px(500), sw - 32), min(self.px(470), sh - 80))

        banner = ttk.Frame(root, padding=(14, 6))
        banner.pack(fill="x", pady=(0, 1))
        ttk.Label(banner, text="›_  Coding Agent", font="ConsoleBrand").pack(side="left")
        with (ROOT / "model.deepseek.toml").open("rb") as stream:
            self.config = tomllib.load(stream)
        profile = self.config["model"]
        effort = (
            profile.get("reasoning_effort", "high")
            if profile.get("deepseek_thinking") == "enabled"
            else "off"
        )
        self.model_name = "Flash"
        self.effort_name = next(name for name, value in EFFORTS.items() if value == effort)
        self.window_limit = profile["context_window_tokens"]
        self.tool_reserve = self.config.get("context", {}).get("reserve_tool_result_tokens", 1024)
        self.input_limit = profile["max_input_tokens"]
        self.output_limit = profile["max_output_tokens"]
        total = self.config["run"]["max_total_tokens"]
        self.model_turn_limit = self.config["run"]["max_model_turns"]
        self.tool_call_limit = self.config["run"]["max_tool_calls"]
        self.limits_path = STATE / "desktop-token-limits.json"
        try:
            saved = json.loads(self.limits_path.read_text(encoding="utf-8"))
            self.input_limit, self.output_limit, total = validate_limits(
                saved["input"],
                saved["output"],
                saved["total"],
                self.window_limit,
                self.tool_reserve,
            )
            self.model_turn_limit, self.tool_call_limit = validate_call_limits(
                saved.get("max_model_turns", self.model_turn_limit),
                saved.get("max_tool_calls", self.tool_call_limit),
            )
        except (OSError, KeyError, ValueError, TypeError):
            pass
        self.saved_limits = (
            self.input_limit,
            self.output_limit,
            total,
            self.model_turn_limit,
            self.tool_call_limit,
        )
        strategy = self.config.get("context", {}).get("strategy", "evidence_summary")
        self.strategy_name = next(name for name, value in STRATEGIES.items() if value == strategy)
        self.status = tk.StringVar(value="就绪")
        ttk.Label(banner, textvariable=self.status, style="Muted.TLabel").pack(side="right")
        self.path = tk.StringVar()
        self.browse = ttk.Button(banner, text="选择项目…", command=self.choose_folder)
        self.browse.pack(side="left", padx=(16, 6))
        self.path_box = ttk.Entry(banner, textvariable=self.path, state="readonly", width=1)
        self.path_box.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.navigation = ttk.Frame(root)
        self.section = tk.StringVar(value="工作区")
        for name in ("会话", "工作区", "执行轨迹"):
            ttk.Radiobutton(
                self.navigation,
                text=name,
                value=name,
                variable=self.section,
                command=self.arrange,
                style="Toolbutton",
            ).pack(side="left", padx=3)
        self.body = body = tk.Frame(root, bg=self.line)
        body.pack(fill="both", expand=True)
        body.rowconfigure(0, weight=1)
        self.sidebar = left = ttk.Frame(body, padding=12, style="Rail.TFrame")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        self.workspace = right = ttk.Frame(body, padding=12)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(4, weight=1)
        self.inspector = inspector = ttk.Frame(body, padding=12)
        inspector.columnconfigure(0, weight=1)
        inspector.rowconfigure(2, weight=1)
        sidebar = ttk.Frame(left, style="Rail.TFrame")
        sidebar.grid(row=0, sticky="ew", pady=(0, 8))
        heading(sidebar, "会话记录").pack(side="left")
        self.new_button = ttk.Button(sidebar, text="＋ 新对话", command=self.new_chat)
        self.new_button.pack(side="right")
        listing = ttk.Frame(left)
        listing.grid(row=1, sticky="nsew")
        self.history = ttk.Treeview(
            listing, show="tree", selectmode="browse", style="Rail.Treeview"
        )
        self.history.column("#0", width=160, minwidth=60)
        scroll = ttk.Scrollbar(listing, command=self.history.yview)
        self.history.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.history.pack(fill="both", expand=True)
        self.history.bind("<<TreeviewSelect>>", self.select_history)
        self.delete_button = ttk.Button(left, text="删除会话…", command=self.delete_chat)
        self.delete_button.grid(row=2, sticky="w", pady=(8, 12))
        ttk.Label(left, text="任务预算（tokens）").grid(row=3, sticky="w")
        self.budget = ttk.Combobox(left, values=("262144", "1000000", "2000000"))
        self.budget.set(str(total))
        self.budget.grid(row=4, sticky="ew")
        ttk.Label(left, text="原项目写回").grid(row=5, sticky="w", pady=(8, 0))
        self.mode = ttk.Combobox(left, values=(MANUAL, AUTO), state="readonly")
        self.mode.set(MANUAL)
        self.mode.grid(row=6, sticky="ew")
        self.mode_help = tk.StringVar()
        self.mode.bind("<<ComboboxSelected>>", self.describe_mode)
        self.describe_mode()
        ttk.Label(left, textvariable=self.mode_help, wraplength=220, style="Muted.TLabel").grid(
            row=7, sticky="w", pady=(4, 0)
        )
        self.model_button = ttk.Button(left, command=self.model_settings)
        self.update_model_label()
        self.model_button.grid(row=8, sticky="ew", pady=(8, 0))
        top = ttk.Frame(right)
        top.grid(row=0, sticky="ew")
        self.chat_title = tk.StringVar(value="新对话")
        ttk.Label(top, textvariable=self.chat_title, style="Heading.TLabel", width=1).pack(
            side="left", fill="x", expand=True
        )
        self.turn_picker = ttk.Combobox(top, state="readonly", width=15)
        self.turn_picker.pack(side="right")
        self.turn_picker.bind("<<ComboboxSelected>>", self.inspect_turn)
        self.hint = tk.StringVar()
        composer = ttk.Frame(right)
        composer.grid(row=5, sticky="ew", pady=(8, 0))
        composer.columnconfigure(0, weight=1)
        self.task = ScrolledText(
            composer,
            height=3,
            width=25,
            font=FONT,
            wrap="word",
            bg=self.paper,
            fg=self.ink,
            insertbackground=self.ink,
            undo=True,
            padx=8,
            pady=6,
            relief="solid",
            borderwidth=1,
        )
        self.task.grid(row=0, column=0, sticky="ew")
        self.task.bind("<Return>", self.send_shortcut)
        self.task.bind("<Control-Return>", self.send_shortcut)
        self.task.bind("<Shift-Return>", self.insert_newline)
        self.submit = ttk.Button(composer, text="发送", style="Go.TButton", command=self.start)
        self.submit.grid(row=0, column=1, padx=(8, 0))
        ttk.Label(composer, text="Shift+Enter 换行", style="Muted.TLabel").grid(row=1, column=1)
        ttk.Label(composer, textvariable=self.hint, wraplength=480, style="Muted.TLabel").grid(
            row=1, sticky="w"
        )
        self.meter_text = tk.StringVar(value="选择项目后即可发送第一条消息")
        heading(inspector, "执行轨迹").grid(row=0, sticky="w")
        self.usage = ttk.Label(inspector, textvariable=self.meter_text, style="Muted.TLabel")
        self.usage.grid(row=1, sticky="ew", pady=6)
        inspector.bind("<Configure>", self.fit_usage)
        self.meter = ttk.Progressbar(inspector, maximum=100)
        self.meter.grid(row=3, sticky="ew", pady=(6, 0))
        self.tabs = ttk.Notebook(right)
        self.tabs.grid(row=4, sticky="nsew", pady=(8, 0))
        self.chat_box = self.text_tab("对话")
        self.chat_box.tag_configure("speaker", font="ConsoleSpeaker", spacing1=8)
        self.review_link = ttk.Button(
            self.chat_box.frame.master,
            text="查看补丁 →",
            command=lambda: self.tabs.select(self.patch_tab),
        )
        pane = ttk.Panedwindow(inspector, orient="vertical")
        pane.grid(row=2, sticky="nsew")
        outline = ttk.Frame(pane)
        self.tree = ttk.Treeview(
            outline, columns=("status",), selectmode="browse", show="tree headings"
        )
        self.tree.heading("#0", text="模型轮次 / 工具")
        self.tree.heading("status", text="状态")
        self.tree.column("#0", width=148, minwidth=75)
        self.tree.column("status", width=self.px(82), minwidth=48, anchor="center", stretch=False)
        bar = ttk.Scrollbar(outline, command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        pane.add(outline, weight=1)
        detail = ttk.Frame(pane)
        self.detail = read_box(detail)
        self.detail.pack(fill="both", expand=True)
        pane.add(detail, weight=1)
        self.tree.tag_configure("tool", foreground=self.ink)
        self.tree.tag_configure("error", foreground=self.error)
        self.tree.bind("<<TreeviewSelect>>", self.select_step)
        self.patch_tab = patch_tab = ttk.Frame(self.tabs)
        self.tabs.add(patch_tab, text="变更补丁")
        actions = ttk.Frame(patch_tab, padding=(4, 7))
        actions.pack(fill="x")
        self.apply_button = ttk.Button(
            actions,
            text="应用到原项目",
            style="Go.TButton",
            command=self.confirm_apply,
            state="disabled",
        )
        self.apply_button.pack(side="right")
        self.reexport_button = ttk.Button(
            actions, text="重新导出补丁", command=self.reexport, state="disabled"
        )
        self.reexport_button.pack(side="right", padx=4)
        self.apply_status = tk.StringVar()
        ttk.Label(
            actions, textvariable=self.apply_status, style="Muted.TLabel", wraplength=300
        ).pack(side="left", fill="x", expand=True)
        self.patch_box = read_box(patch_tab, MONO)
        self.patch_box.tag_configure("added", foreground=self.success)
        self.patch_box.tag_configure("removed", foreground=self.error)
        self.patch_box.pack(fill="both", expand=True)
        self.result_box = self.text_tab("执行结果")
        self.tabs.select(0)
        self.chat_key = None
        self.tabs.bind("<<NotebookTabChanged>>", self.want_patch)
        self.compact = None
        self.arrange()
        root.bind("<Configure>", self.resize)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.timer = root.after(60, self.tick)

    def px(self, logical):
        return round(logical * self.dpi / 96)

    def scale_fonts(self):
        self.root.tk.call("tk", "scaling", self.dpi / 72)
        for name, points in (
            (FONT, 11),
            (MONO, 11),
            ("ConsoleSpeaker", 11),
            ("ConsoleHeading", 14),
            ("ConsoleBrand", 14),
        ):
            self.fonts[name].configure(size=-round(points * self.dpi / 72))
        ttk.Style(self.root).configure(
            "Treeview", rowheight=self.fonts[FONT].metrics("linespace") + self.px(8)
        )

    def resize(self, event):
        if event.widget is not self.root:
            return
        dpi = window_dpi(self.root)
        changed = dpi != self.dpi
        if changed:
            self.dpi = dpi
            self.scale_fonts()
            self.tree.column("status", width=self.px(82))
            self.root.minsize(
                min(self.px(500), self.root.winfo_screenwidth() - 32),
                min(self.px(470), self.root.winfo_screenheight() - 80),
            )
        compact = event.width < self.px(1010)
        if changed or compact != self.compact:
            self.arrange(compact=compact)

    def arrange(self, *, compact=None):
        if compact is not None:
            self.compact = compact
        panels = (self.sidebar, self.workspace, self.inspector)
        for column, panel in enumerate(panels):
            panel.grid_remove()
            self.body.columnconfigure(column, minsize=0, weight=0)
        if self.compact:
            self.navigation.pack(before=self.body, fill="x")
            self.body.columnconfigure(0, weight=1)
            panel = dict(zip(("会话", "工作区", "执行轨迹"), panels, strict=True))[
                self.section.get()
            ]
            panel.grid(row=0, column=0, sticky="nsew")
        else:
            self.navigation.pack_forget()
            for column, (panel, width, weight) in enumerate(
                zip(panels, (198, 420, 300), (0, 3, 1), strict=True)
            ):
                self.body.columnconfigure(column, minsize=self.px(width), weight=weight)
                panel.grid(row=0, column=column, sticky="nsew", padx=(0, int(column < 2)))

    def fit_usage(self, event):
        self.usage.configure(wraplength=max(self.px(150), event.width - 30))

    def go_to(self, section):
        self.section.set(section)
        if self.compact:
            self.arrange()

    def style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure(
            ".",
            font=FONT,
            foreground=self.ink,
            background=self.paper,
            fieldbackground=self.paper,
            bordercolor=self.line,
            lightcolor=self.paper,
            darkcolor=self.line,
            arrowcolor=self.ink,
        )
        s.configure("Rail.TFrame", background=self.rail)
        s.configure("Rail.Treeview", background=self.rail, fieldbackground=self.rail)
        s.map("Toolbutton", background=[("selected", self.active), ("active", self.rail)])
        s.configure("Heading.TLabel", font="ConsoleHeading")
        s.configure("Muted.TLabel", foreground=self.muted)
        s.configure("TButton", padding=(8, 4), background=self.rail, borderwidth=1)
        s.map(
            "TButton", background=[("active", self.active)], foreground=[("disabled", self.muted)]
        )
        s.configure("Go.TButton", background=self.ink, foreground=self.paper)
        s.map(
            "Go.TButton",
            background=[("disabled", self.active), ("active", self.muted)],
            foreground=[("disabled", self.muted), ("!disabled", self.paper)],
        )
        s.configure("TNotebook", borderwidth=0)
        s.configure("TNotebook.Tab", padding=(10, 5), background=self.rail)
        s.map(
            "TNotebook.Tab",
            background=[("selected", self.active)],
            foreground=[("selected", self.ink)],
        )
        s.configure(
            "Treeview",
            rowheight=self.fonts[FONT].metrics("linespace") + self.px(8),
            borderwidth=0,
            fieldbackground=self.paper,
        )
        s.configure("Treeview.Heading", font=FONT, background=self.rail)
        s.map(
            "Treeview", background=[("selected", self.active)], foreground=[("selected", self.ink)]
        )
        s.map(
            "TCombobox",
            fieldbackground=[("readonly", self.rail)],
            foreground=[("readonly", self.ink)],
        )
        s.map("TEntry", fieldbackground=[("readonly", self.rail)])
        s.configure(
            "Horizontal.TProgressbar",
            background=self.ink,
            troughcolor=self.active,
            thickness=self.px(4),
        )
        self.root.option_add("*TCombobox*Listbox.font", FONT)
        self.root.option_add("*TCombobox*Listbox.background", self.paper)
        self.root.option_add("*TCombobox*Listbox.foreground", self.ink)

    def text_tab(self, title, font=FONT):
        frame = ttk.Frame(self.tabs)
        self.tabs.add(frame, text=title)
        box = read_box(frame, font)
        box.pack(fill="both", expand=True, pady=6)
        return box

    def update_model_label(self):
        self.model_button.configure(text=f"模型设置 · {self.model_name} · {self.effort_name}")

    def save_limits(self, limits):
        if limits != self.saved_limits:
            self.limits_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.limits_path.parent, delete=False
            ) as file:
                temp = Path(file.name)
            try:
                temp.write_text(
                    json.dumps(
                        dict(
                            zip(
                                ("input", "output", "total", "max_model_turns", "max_tool_calls"),
                                limits,
                                strict=True,
                            )
                        )
                    ),
                    encoding="utf-8",
                )
                temp.replace(self.limits_path)
            finally:
                temp.unlink(missing_ok=True)
            self.saved_limits = limits
        self.input_limit, self.output_limit, total, self.model_turn_limit, self.tool_call_limit = (
            limits
        )
        self.budget.set(str(total))

    def model_settings(self):
        window = tk.Toplevel(self.root)
        window.title("DeepSeek 模型设置")
        window.transient(self.root)
        frame = ttk.Frame(window, padding=18)
        frame.pack(fill="both", expand=True)
        fields = (
            ("模型", tuple(MODELS), self.model_name),
            ("思考强度", tuple(EFFORTS), self.effort_name),
            ("上下文策略", tuple(STRATEGIES), self.strategy_name),
            (
                "单轮输入上限（tokens，本地）",
                sorted({32768, 65536, 250000, 500000, self.input_limit}),
                self.input_limit,
            ),
            (
                "单轮输出上限（含思考 tokens）",
                sorted({8192, 16384, 96000, 192000, 384000, self.output_limit}),
                self.output_limit,
            ),
            ("任务总预算（tokens）", (262144, 1000000, 2000000), self.budget.get()),
            ("每次提交最多模型轮数", (12, 30, 60, 100), self.model_turn_limit),
            ("每次提交最多工具调用次数", (16, 60, 120, 200), self.tool_call_limit),
        )
        controls = []
        for row, (label, values, current) in enumerate(fields):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12))
            combo = ttk.Combobox(
                frame, values=values, state="readonly" if len(controls) < 3 else "normal", width=30
            )
            combo.set(str(current))
            combo.grid(row=row, column=1, sticky="ew", pady=5)
            controls.append(combo)

        def save():
            model, effort, strategy, input_cap, output_cap, total, turns, calls = (
                combo.get() for combo in controls
            )
            try:
                self.save_limits(
                    validate_limits(
                        input_cap, output_cap, total, self.window_limit, self.tool_reserve
                    )
                    + validate_call_limits(turns, calls)
                )
            except (ValueError, OSError) as exc:
                messagebox.showinfo("模型设置", str(exc), parent=window)
                return
            self.model_name, self.effort_name = model, effort
            self.strategy_name = strategy
            self.update_model_label()
            window.destroy()

        ttk.Button(frame, text="确定", style="Go.TButton", command=save).grid(
            row=len(fields), column=1, sticky="e", pady=(8, 0)
        )
        window.bind("<Escape>", lambda _: window.destroy())
        window.grab_set()

    def choose_folder(self):
        folder = filedialog.askdirectory(
            parent=self.root,
            title="选择项目目录",
            initialdir=self.path.get() or str(ROOT.parent),
            mustexist=True,
        )
        if folder:
            self.path.set(os.path.normpath(folder))
            self.task.focus_set()

    def load_history(self, opened=None):
        try:
            self.sessions = session_history(STATE)
        except (OSError, ValueError, sqlite3.Error):
            self.hint.set("暂时无法读取本地会话。")
            return
        for sid in self.history.get_children():
            if sid not in self.sessions:
                self.history.delete(sid)
        for index, (sid, turns) in enumerate(self.sessions.items()):
            title = turns[-1][1] or "新对话"
            if self.history.exists(sid):
                self.history.item(sid, text=title)
                self.history.move(sid, "", index)
            else:
                self.history.insert("", index, iid=sid, text=title)
        target = self.sid
        if opened:
            target = next(
                (sid for sid, turns in self.sessions.items() if turns[0][0] == opened), None
            )
        elif self.open_latest:
            target = next(iter(self.sessions), None)
        self.open_latest = False
        if target in self.sessions:
            self.open_chat(target)
        elif not self.job:
            self.new_chat()

    def select_history(self, _event=None):
        selection = self.history.selection()
        if selection and selection[0] != self.sid and not self.job and not self.apply_job:
            self.open_chat(selection[0])

    def open_chat(self, sid):
        turns = self.sessions[sid]
        if sid != self.sid and not self.job:
            self.drafts[self.sid] = self.task.get("1.0", "end-1c")
            self.task.delete("1.0", "end")
            self.task.insert("1.0", self.drafts.get(sid, ""))
        changed = sid != self.sid or self.head != turns[0][0]
        self.sid, self.head = sid, turns[0][0]
        self.history.selection_set(sid)
        self.history.see(sid)
        self.chat_title.set(turns[-1][1])
        self.turn_picker.configure(
            values=[f"第 {len(turns) - i} 次提交　{task}" for i, (_, task) in enumerate(turns)]
        )
        if changed or not self.rid:
            self.turn_picker.current(0)
            self.activate(self.head)
            self.tabs.select(0)
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                row = store.db.execute(
                    "SELECT json_extract(data,'$.payload.source_root_ref') FROM events "
                    "WHERE run_id=? AND json_extract(data,'$.kind')='workspace.prepare_intent' "
                    "LIMIT 1",
                    (turns[-1][0],),
                ).fetchone()
            if row or not self.job:
                self.path.set(row[0] if row and row[0] else "")
            self.hint.set("")
        self.browse.state(["disabled"])
        self.delete_button.state(["disabled" if self.job or self.apply_job else "!disabled"])
        self.go_to("工作区")
        self.task.focus_set()

    def inspect_turn(self, _event=None):
        if self.job or self.apply_job or not self.sid:
            return
        index = self.turn_picker.current()
        if index >= 0:
            self.activate(self.sessions[self.sid][index][0])
            self.go_to("执行轨迹")

    def new_chat(self):
        if self.job or self.apply_job:
            return
        if self.sid:
            self.drafts[self.sid] = self.task.get("1.0", "end-1c")
        self.sid = self.head = None
        self.open_latest = False
        self.history.selection_remove(*self.history.selection())
        self.turn_picker.configure(values=())
        self.turn_picker.set("")
        self.task.delete("1.0", "end")
        self.task.insert("1.0", self.drafts.get(None, ""))
        self.chat_title.set("新对话")
        self.activate(None)
        self.tabs.select(0)
        self.meter_text.set("选择项目后即可发送第一条消息")
        self.status.set("就绪")
        self.hint.set("")
        self.browse.state(["!disabled"])
        self.delete_button.state(["disabled"])
        self.go_to("工作区")
        self.task.focus_set()

    def delete_chat(self):
        sid = self.sid
        if not sid or self.job or self.apply_job:
            return
        prompt = (
            f"从历史列表删除「{self.chat_title.get()}」及其全部提交？\n\n"
            "本地运行记录与补丁会保留，已写回的项目文件不受影响。"
        )
        if not messagebox.askyesno("删除会话", prompt, parent=self.root, default=messagebox.NO):
            return
        try:
            with closing(SQLiteStore(STATE / "state.sqlite3")) as store:
                store.delete_session(sid)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            self.hint.set(f"删除失败：{exc}")
            return
        self.new_chat()
        self.drafts.pop(sid, None)
        self.open_latest = True
        self.load_history()

    def insert_newline(self, _event):
        if not self.job and not self.apply_job:
            self.task.insert("insert", "\n")
        return "break"

    def send_shortcut(self, _event):
        self.start()
        return "break"

    def activate(self, rid):
        self.rid = rid
        self.patch = None
        self.apply_button.state(["disabled"])
        self.reexport_button.state(["disabled"])
        self.apply_status.set(self.writeback_notices.get(rid, "").partition("\n")[0])
        self.trace = self.patch_rid = self.detail_value = None
        self.review_link.pack_forget()
        self.review_link.configure(text="查看补丁 →")
        self.tree.delete(*self.tree.get_children())
        show(self.detail, "选择一轮模型请求查看上下文，选择工具查看参数与结果。")
        show(self.result_box, "")
        show(self.patch_box, "")
        show(self.chat_box, "")
        self.chat_key = None
        self.meter.configure(value=0)
        self.meter_text.set("正在读取运行记录…" if rid else "准备中")
        self.status.set("读取中" if rid else "准备中")

    def describe_mode(self, _event=None):
        self.mode_help.set(
            "新任务成功后自动写回所选目录。"
            if self.mode.get() == AUTO
            else "先查看补丁，确认后写回。"
        )

    def lock_controls(self, busy):
        for control in (
            self.browse,
            self.submit,
            self.new_button,
            self.delete_button,
            self.turn_picker,
            self.budget,
            self.history,
            self.mode,
            self.model_button,
        ):
            control.state(["disabled" if busy else "!disabled"])
        if self.sid:
            self.browse.state(["disabled"])
        else:
            self.delete_button.state(["disabled"])
        self.task.configure(state="disabled" if busy else "normal")
        self.update_apply_button()

    def update_apply_button(self):
        ready = self.patch and self.patch.rid == self.rid and self.patch.available
        self.apply_button.state(
            ["!disabled" if ready and not self.job and not self.apply_job else "disabled"]
        )

        recoverable = self.trace and self.trace.can_reexport and not self.job and not self.apply_job
        self.reexport_button.state(["!disabled" if recoverable else "disabled"])

    def reexport(self):
        if self.job or self.apply_job or not self.trace or not self.trace.can_reexport:
            return
        self.apply_status.set("正在核对保留卷并重新导出…")
        self.reexporting = True
        self.apply_job = self.pool.submit(reexport_patch, self.rid)
        self.lock_controls(True)

    def confirm_apply(self):
        patch = self.patch
        if self.job or self.apply_job or not patch or patch.rid != self.rid or not patch.available:
            return
        prompt = f"将以下变更写入原项目？\n\n{patch.project}\n\n{patch.summary()}"
        if patch.status != "COMPLETED":
            status = LABELS.get(patch.status, patch.status)
            prompt += f"\n\n任务状态为「{status}」，本次只应用已导出的变更。"
        if not messagebox.askyesno("确认应用补丁", prompt, parent=self.root, default=messagebox.NO):
            return
        self.apply_status.set("正在核对原文件并应用补丁…")
        self.apply_job = self.pool.submit(apply_to_project, patch)
        self.lock_controls(True)

    def start(self):
        if self.job or self.apply_job:
            return
        parent = self.head
        project = self.path.get()
        task = self.task.get("1.0", "end-1c").strip()
        if (not parent and (not project or not Path(project).is_dir())) or not task:
            self.hint.set("请选择项目目录并输入任务。")
            return
        try:
            limits = validate_limits(
                self.input_limit,
                self.output_limit,
                self.budget.get(),
                self.window_limit,
                self.tool_reserve,
            )
            self.save_limits(limits + (self.model_turn_limit, self.tool_call_limit))
            budget = limits[2]
        except (ValueError, OSError) as exc:
            self.hint.set(str(exc))
            return
        self.open_latest = False
        self.hint.set("正在检查 Docker 并创建运行…")
        self.tabs.select(0)
        self.sent_text = task
        self.task.delete("1.0", "end")
        self.drafts.pop(self.sid, None)
        prior = self.chat_box.get("1.0", "end-1c").rstrip()
        show(self.chat_box, (prior + "\n\n" if prior else "") + f"你\n{task}\n\n助手 · 正在准备…")
        self.chat_box.see("end")
        self.job = self.pool.submit(
            run_desktop_task,
            project,
            task,
            budget,
            self.notices.put,
            self.mode.get(),
            {
                "continue_from": parent,
                "context_strategy": STRATEGIES[self.strategy_name],
                "model": MODELS[self.model_name],
                "effort": EFFORTS[self.effort_name],
                "input_limit": self.input_limit,
                "output_limit": self.output_limit,
                "max_model_turns": self.model_turn_limit,
                "max_tool_calls": self.tool_call_limit,
            },
        )
        self.lock_controls(True)

    def select_step(self, _event=None):
        if not self.trace or not self.tree.selection():
            return
        key = self.tree.selection()[0]
        detail = next((s.detail for s in self.trace.steps if s.key == key), "")
        if detail != self.detail_value:
            self.detail_value = detail
            show(self.detail, detail)

    def display(self, trace):
        self.trace = trace
        run = trace.run
        key = (run.run_id, run.status, run.final_output)
        if key != self.chat_key:
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                turns = conversation_turns(store, store.read_run(self.head) if self.head else run)
            self.chat_box.configure(state="normal")
            self.chat_box.delete("1.0", "end")
            for turn in turns:
                self.chat_box.insert("end", "你\n", "speaker")
                self.chat_box.insert("end", turn.task_text + "\n\n")
                self.chat_box.insert(
                    "end", f"Coding Agent · {LABELS.get(turn.status, turn.status)}\n", "speaker"
                )
                answer = turn.final_output or (turn.error.message if turn.error else "…")
                self.chat_box.insert("end", answer + "\n\n")
            self.chat_box.configure(state="disabled")
            self.chat_box.see("end")
            self.chat_key = key
        self.status.set(LABELS.get(run.status, run.status))
        cap = run.budget.max_total_tokens
        self.meter_text.set(
            f"{self.status.get()}    ·    模型 {run.model_turns}/{run.budget.max_model_turns} 轮"
            f"    ·    工具 {run.tool_calls}/{run.budget.max_tool_calls} 次"
            + (f"    ·    预算占用 {trace.accounted:,} / {cap:,}" if cap else "")
        )
        self.meter.configure(value=min(100, trace.accounted * 100 / cap) if cap else 0)
        for s in trace.steps:
            tag = (
                "error"
                if s.status in {"FAILED", "BUDGET_EXCEEDED"}
                else ("tool" if s.parent else "")
            )
            opts = dict(text=s.title, values=(LABELS.get(s.status, s.status),), tags=(tag,))
            if self.tree.exists(s.key):
                self.tree.item(s.key, **opts)
            else:
                self.tree.insert(s.parent, "end", iid=s.key, open=True, **opts)
        if trace.steps and not self.tree.selection():
            key = trace.steps[-1].key
            self.tree.selection_set(key)
            self.tree.see(key)
        self.select_step()
        self.render_result()
        if trace.exported:
            self.review_link.pack(anchor="w", padx=6, pady=4)
        else:
            self.review_link.pack_forget()
            show(self.patch_box, "尚无已导出的变更。")
        self.update_apply_button()
        self.want_patch()

    def render_result(self, patch_error=""):
        trace = self.trace
        run = trace.run
        error = run.error
        reason = ERRORS.get(error.code, error.message) if error else ""
        report = run.final_output or reason or self.status.get()
        if error:
            if self.patch:
                progress = self.patch.summary()
                if not self.patch.changes.complete:
                    progress += "（部分导出）"
            else:
                progress = patch_error or (
                    "正在核对已导出的文件…" if trace.exported else "尚无导出记录"
                )
            report = f"任务未完成。{reason}\n\n文件变更　{progress}"
            feedback = next(
                (
                    step
                    for step in reversed(trace.steps)
                    if step.title in {"异常恢复反馈", "JSON 参数校验反馈"}
                ),
                None,
            )
            if feedback:
                report += f"\n最近一次恢复反馈　{feedback.detail.splitlines()[0]}"
            if self.patch and self.patch.changes.changes:
                report += "\n可在「变更补丁」查看已导出的文件。"
        show(
            self.result_box,
            f"{report}\n\n{trace.budget}\n\n{run.run_id}" + (f"\n{error.code}" if error else ""),
        )

    def want_patch(self, _event=None):
        if (
            self.trace
            and self.trace.exported
            and (self.tabs.select() == str(self.patch_tab) or self.trace.run.error)
            and self.patch_rid != self.rid
            and self.patch_job is None
        ):
            self.patch_rid = self.rid
            show(self.patch_box, "正在核对并读取补丁…")
            self.patch_job = (self.rid, self.pool.submit(verified_patch, self.rid))

    def tick(self):
        try:
            self.poll()
        finally:
            self.timer = self.root.after(400, self.tick)

    def poll(self):
        if self.refresh_history:
            self.refresh_history = False
            self.load_history()
        while not self.notices.empty():
            self.load_history(opened=self.notices.get_nowait())
            self.hint.set("正在执行，可点击右侧各轮查看详情。")
        if self.job and self.job.done():
            try:
                rid, error, notice = self.job.result()
                if rid:
                    self.task.configure(state="normal")
                    self.task.delete("1.0", "end")
            except Exception as exc:
                rid, error, notice = None, str(exc), ""
            self.job = None
            self.lock_controls(False)
            self.hint.set(error or "")
            if rid:
                if self.rid != rid:
                    self.activate(rid)
                self.load_history(opened=rid)
                self.final_read = True
                if notice:
                    self.writeback_notices[rid] = notice
                    self.hint.set(notice.splitlines()[0])
                    self.apply_status.set(notice.splitlines()[0])
                    self.render_patch()
                    self.want_patch()
            else:
                self.task.insert("1.0", self.sent_text)
                self.chat_key = None
                if self.trace:
                    self.display(self.trace)
                else:
                    show(self.chat_box, "")
                self.status.set("启动失败")
                show(self.result_box, error)
                self.task.focus_set()
        if self.apply_job and self.apply_job.done():
            try:
                notice = self.apply_job.result()
            except Exception as exc:
                notice = f"重新导出失败。{exc}" if self.reexporting else f"写回未完成。{exc}"
            if self.reexporting:
                self.final_read = True
                self.patch_rid = None
                self.reexporting = False
            self.apply_job = None
            self.lock_controls(False)
            self.writeback_notices[self.rid] = notice
            self.apply_status.set(notice.splitlines()[0])
            self.render_patch()
        if self.reader and self.reader[1].done():
            rid, future = self.reader
            self.reader = None
            if rid == self.rid:
                try:
                    trace = future.result()
                    if trace:
                        self.display(trace)
                except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
                    self.status.set("读取失败")
                    self.hint.set(f"无法读取该运行记录：{exc}")
        if self.patch_job and self.patch_job[1].done():
            rid, future = self.patch_job
            self.patch_job = None
            if rid == self.rid:
                try:
                    self.patch = future.result()
                    self.render_patch()
                    self.render_result()
                    self.update_apply_button()
                except Exception as exc:
                    show(self.patch_box, f"读取补丁失败：{exc}")
                    if self.trace:
                        self.render_result(f"补丁读取失败：{exc}")
            else:
                self.want_patch()
        if (
            self.rid
            and not self.reader
            and (
                self.job
                or self.final_read
                or not self.trace
                or self.trace.run.status in {"CREATED", "RUNNING"}
            )
        ):
            seq = self.trace.seq if self.trace else -1
            self.final_read = False
            self.reader = (self.rid, self.pool.submit(read_trace, STATE, self.rid, seq))

    def render_patch(self):
        if self.patch:
            notice = self.writeback_notices.get(self.rid, "")
            preview = (notice + "\n\n" if notice else "") + self.patch.preview()
            show(self.patch_box, preview)
            self.review_link.configure(text=f"{self.patch.summary()}　·　查看补丁 →")
            if self.patch.diff:
                first = preview[: -len(self.patch.diff)].count("\n") + 1
                for prefix, lines in groupby(
                    self.patch.diff.splitlines(), key=lambda line: line[:1]
                ):
                    end = first + sum(1 for _ in lines)
                    if prefix in {"+", "-"}:
                        tag = "added" if prefix == "+" else "removed"
                        self.patch_box.tag_add(tag, f"{first}.0", f"{end}.0")
                    first = end

    def close(self):
        if self.job or self.apply_job:
            messagebox.showinfo("任务运行中", "任务结束后即可关闭窗口。", parent=self.root)
            return
        self.root.after_cancel(self.timer)
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


if __name__ == "__main__":
    enable_native_dpi()
    window = tk.Tk()
    Desktop(window)
    window.mainloop()
