"""Chinese Windows workbench for model runs and their local execution history."""

import asyncio
import base64
import ctypes
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import RLock

from filelock import FileLock
from platformdirs import user_data_path

from coding_harness.context.history import conversation_turns
from coding_harness.contracts.types import content_hash, new_id
from coding_harness.contracts.workspace import ChangeSet, WorkspaceSnapshot
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.memory.saved_rules import MAX_RULE_CHARS, SavedRules
from coding_harness.memory.service import project_identity
from coding_harness.runtime.dependency_approval import decide
from coding_harness.runtime.desktop_models import CustomModel, SavedConnection
from coding_harness.runtime.desktop_titles import DesktopTitles
from coding_harness.runtime.desktop_trace import read_trace, session_history, verification_notes
from coding_harness.runtime.retained_export import recover_retained_export
from coding_harness.state.sqlite import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
STATE = user_data_path("coding-harness")


def enable_native_dpi():
    """Choose per-monitor rendering before the desktop host creates its window."""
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


LABELS = {
    "CREATED": "已创建",
    "RUNNING": "执行中",
    "RESERVED": "请求中",
    "SETTLED": "已结算",
    "SUCCEEDED": "成功",
    "STARTED": "执行中",
    "INCOMPLETE": "未完成",
    "INTERRUPTED": "已中断",
    "UNCERTAIN": "状态待确认",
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
    "MODEL_COST_BUDGET": "已达本次任务的金额上限。",
    "MODEL_PRICE_REQUIRED": "金额预算需要配置模型价格。",
    "MODEL_PRICE_NOT_CURRENT": "请核对价格配置的有效日期。",
    "MODEL_TOKEN_BUDGET": "任务剩余 token 不足以发送下一次请求。",
    "MODEL_TURN_BUDGET": "已达到本次任务的模型调用轮数上限。",
    "TOOL_CALL_BUDGET": "已达到本次任务的工具调用次数上限。",
    "CANCEL_CONFIRMED": "执行器已确认停止。",
    "CANCEL_UNCONFIRMED": "执行器尚未确认停止，请查看执行轨迹。",
}


def launch_task(project, task, budget, announce, *, model_options=None):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    request = dict(
        project=project, task=task, max_total_tokens=budget, announce_run=True, state_dir=str(STATE)
    )
    request.update(model_options or {})
    connection = request.pop("connection", None)
    env = {
        **os.environ,
        "HARNESS_DESKTOP_VERIFICATION": "1",
        "HARNESS_DESKTOP_ENVIRONMENT": "1",
        "HARNESS_DESKTOP_STREAM": "1",
        "HARNESS_DESKTOP_RULES": "1",
        "HARNESS_DESKTOP_SKILLS": "1",
        "HARNESS_DESKTOP_EXPERIENCE": "1",
        "PSModulePath": str(powershell.parent / "Modules"),
    }
    from desktop_harness import DesktopHarness

    harness = DesktopHarness.model_validate(request.pop("harness", {}))
    env["HARNESS_DESKTOP_REQUEST_DEPENDENCY"] = "1" if harness.request_dependency else "0"
    model_id = connection.model_id if connection else request.get("model", MODELS["Flash"])
    vision = request.pop("visual_connection", None)
    profile, endpoints = harness.prepare_launch(
        ROOT / "model.deepseek.toml", connection, model_id, vision
    )
    for key in ("HARNESS_VISION_API_KEY", "HARNESS_VISION_BASE_URL", "HARNESS_VISION_ID"):
        env.pop(key, None)
    if vision and profile.visual and profile.visual.reviewer:
        env.update(
            {
                k.replace("HARNESS_MODEL_", "HARNESS_VISION_"): v
                for k, v in vision.environment().items()
            }
        )
    env.update(endpoints)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "model.json"
        path.write_text(profile.model_dump_json(), encoding="utf-8")
        request["compatible_config" if connection else "desktop_config"] = str(path)
        if connection:
            env.pop("DEEPSEEK_API_KEY", None)
            env.pop("HARNESS_MODEL_API_KEY", None)
            env.update(connection.environment())
        return _launch_request(powershell, request, env, announce)


def _launch_request(powershell, request, env, announce):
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
            env=env,
        ) as proc,
    ):
        assert proc.stdin is not None and proc.stdout is not None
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
            elif obj.get("event") == "model.progress":
                announce(obj)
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

    def warning(self):
        lines = []
        if not self.changes.complete or self.changes.diff_truncated:
            lines.append("补丁导出不完整，仅供查看。" + " ".join(self.changes.reasons))
        if self.status != "COMPLETED":
            lines.append(
                f"任务状态为「{LABELS.get(self.status, self.status)}」，请核对已完成的部分。"
            )
        return "\n".join(lines)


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
    from coding_harness.runtime.environment_plan import MANIFESTS

    notice = f"已写入原项目，共 {result['files_written']} 个文件。"
    if any(entry.path in MANIFESTS for entry in patch.changes.changes):
        notice += " 依赖文件已写回，未自动安装到本机。"
    return notice


def run_desktop_task(project, task, budget, announce, mode, model_options=None):
    parent = (model_options or {}).get("continue_from")
    if parent:
        patch = verified_patch(parent)
        if not patch.changes.complete or patch.changes.diff_truncated:
            raise ValueError("上一轮补丁导出不完整，无法继续。")
        project = str(patch.project)
    created = []

    def on_event(event):
        if isinstance(event, str):
            created.append(event)
        announce(event)

    rid, error = launch_task(project, task, budget, on_event, model_options=model_options)
    notice = ""
    if rid and created == [rid]:
        with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
            run = store.read_run(rid)
            if run.status == "CANCELLED":
                prepared = any(e.kind == "workspace.prepared" for e in store.events(rid))
                notice = "执行器已确认停止。"
                if prepared and run.cleanup_status == "WORKSPACE_RETAINED":
                    try:
                        notice += reexport_patch(rid)
                    except Exception as exc:
                        notice += f"已保留任务卷，可在变更补丁中重新导出。{exc}"
                return rid, error, notice
    readonly = (model_options or {}).get("harness", {}).get("plan_mode") == "readonly"
    if mode == AUTO and rid and not readonly:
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
    if rid and created == [rid]:
        from desktop_experience import collect_experience

        warning = collect_experience(STATE, rid)
        if warning:
            if error:
                error += "\n" + warning
            else:
                notice = "\n".join(filter(None, [notice, warning]))
    return rid, error, notice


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


class DesktopController:
    """Keep the local session and verified patch authoritative across WebView requests."""

    def __init__(self, *, title_generator=None):
        from desktop_sandbox import SandboxManager
        from desktop_trash import DesktopTrash

        self.sandboxes = SandboxManager(STATE)
        self.trash = DesktopTrash(STATE)
        self._purging = False
        self._lock = RLock()
        self._pool = ThreadPoolExecutor(max_workers=2)
        self._preference_pool = ThreadPoolExecutor(max_workers=1)
        self._preference_jobs = {}
        self._title_generator = title_generator
        self._title_pool = ThreadPoolExecutor(max_workers=1)
        self._title_jobs = {}
        self._title_cache = DesktopTitles(STATE)
        try:
            self._titles = self._title_cache.all()
        except (OSError, sqlite3.Error):
            self._titles = {}
        self.rule_suggestion = None
        self._suggestion_notice = ""
        self._created_id = None
        self._control_id = self._active_run = None
        self._stopping = False
        self._job = self._reader = None
        self._environment_busy = False
        self._kind = self._pending = ""
        self._live = None
        self.choose_directory: Callable[..., str | None] | None = None
        self.choose_skill_file: Callable[..., str | None] | None = None
        self._skill_import = None
        self.revision = 0
        self.project = self.notice = ""
        self.sid = self.rid = self.trace = self.patch = None
        self.messages = []
        self.sessions = {}
        self.choices = dict(
            model=list(MODELS), effort=list(EFFORTS), strategy=list(STRATEGIES), mode=[MANUAL, AUTO]
        )
        with (ROOT / "model.deepseek.toml").open("rb") as stream:
            config = tomllib.load(stream)
        model, run, context = config["model"], config["run"], config.get("context", {})
        self.window_limit = model["context_window_tokens"]
        self.request_timeout = model.get("request_timeout_seconds", 60)
        self.reserve = context.get("reserve_tool_result_tokens", 1024)
        effort = (
            model.get("reasoning_effort", "high")
            if model.get("deepseek_thinking") == "enabled"
            else "off"
        )
        self.settings = dict(
            model="Flash",
            effort=next(k for k, v in EFFORTS.items() if v == effort),
            strategy=next(
                k for k, v in STRATEGIES.items() if v == context.get("strategy", "evidence_summary")
            ),
            mode=MANUAL,
            input=model["max_input_tokens"],
            output=model["max_output_tokens"],
            total=run["max_total_tokens"],
            max_model_turns=run["max_model_turns"],
            max_tool_calls=run["max_tool_calls"],
            connect_timeout_seconds=model.get("connect_timeout_seconds", 30),
            read_timeout_seconds=model.get("read_timeout_seconds", 90),
        )
        from desktop_harness import DesktopHarness, DesktopModel

        self.harness = DesktopHarness()
        self.limits_path = STATE / "desktop-token-limits.json"
        self.layout_path = STATE / "desktop-layout.json"
        self.layout = self._read_layout()
        self.profiles = {}
        self.connections = []
        self.builtin_limits = {key: self.settings[key] for key in ("input", "output")}
        try:
            saved = json.loads(self.limits_path.read_text(encoding="utf-8"))
            self.connections = [SavedConnection(**row) for row in saved.get("connections", [])]
            profiles = {p["name"]: DesktopModel(**p) for p in saved.get("profiles", [])}
            selection = saved.get("model", "Flash")
            if selection not in (*MODELS, *profiles):
                raise ValueError("找不到保存的模型配置")
            selected = profiles.get(selection)
            self.settings.update(
                self._limits(self.settings | saved, selected.window if selected else None)
            )
            self.harness = DesktopHarness.model_validate(saved.get("harness", {}))
            self.settings["model"] = selection
            self.profiles = profiles
            self.choices["model"] = [*MODELS, *profiles]
            self.builtin_limits = saved.get("builtin_limits") or {
                key: self.settings[key] for key in ("input", "output")
            }
        except (OSError, KeyError, TypeError, ValueError):
            pass
        try:
            self.sessions = session_history(STATE)
            if self.sessions:
                self._open(next(iter(self.sessions)))
        except (KeyError, ValueError, sqlite3.Error, OSError) as exc:
            self.notice = f"读取会话失败：{exc}"

    @property
    def busy(self):
        with self._lock:
            return (
                self._purging
                or self._environment_busy
                or (self._job is not None and not self._job.done())
            )

    def _limits(self, data, window=None):
        inputs, outputs, total = validate_limits(
            data["input"], data["output"], data["total"], window or self.window_limit, self.reserve
        )
        turns, calls = validate_call_limits(data["max_model_turns"], data["max_tool_calls"])
        timeouts = {}
        for key in ("connect_timeout_seconds", "read_timeout_seconds"):
            value = data.get(key, self.settings[key])
            if type(value) is not int or not 1 <= value <= 300:
                raise ValueError("连接和流式读取超时须为 1 至 300 秒的整数。")
            timeouts[key] = value
        return dict(
            input=inputs,
            output=outputs,
            total=total,
            max_model_turns=turns,
            max_tool_calls=calls,
            **timeouts,
        )

    def _read_model_settings(self):
        try:
            return json.loads(self.limits_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def _read_layout(self):
        try:
            data = json.loads(self.layout_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {
            key: isinstance(data, dict) and data.get(key) is True
            for key in ("compactSidebar", "hideTrace")
        }

    @staticmethod
    def _write_preferences(path, data):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temp = Path(stream.name)
        try:
            temp.write_text(json.dumps(data), encoding="utf-8")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _connection_choices(
        profiles: Mapping[str, CustomModel], connections: Sequence[SavedConnection]
    ) -> dict[str, SavedConnection]:
        choices = {c.id: c for c in (p.connection() for p in profiles.values())}
        choices.update((c.id, c) for c in connections)
        return choices

    @staticmethod
    def _connection_source(data, choices):
        if not (reference := data.get("connection_id")):
            return None
        source = choices.get(reference)
        if source is None or source.base_url != data["base_url"].strip().rstrip("/"):
            raise ValueError("所选连接已更新，或与当前地址不一致。请重新选择连接。")
        return source

    def _save_connection(self, data):
        self.limits_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self.limits_path.with_suffix(".lock"), timeout=3):
            saved = self._read_model_settings()
            from desktop_harness import DesktopModel

            profiles = {p["name"]: DesktopModel(**p) for p in saved.get("profiles", [])}
            connections = [SavedConnection(**row) for row in saved.get("connections", [])]
            choices = self._connection_choices(profiles, connections)
            source = self._connection_source(data, choices)
            name = data.get("name", "").strip() or (source.name if source else "")
            if not name:
                names = {c.name for c in choices.values()}
                name = next(
                    f"连接 {i}" for i in range(1, len(names) + 2) if f"连接 {i}" not in names
                )
            if len(name) > 80 or not name.isprintable():
                raise ValueError("连接名称最多 80 字。")
            connection = SavedConnection.edited(name, data, source)
            connections = [
                c
                for c in connections
                if c.id != connection.id and (c.name, c.base_url) != (name, connection.base_url)
            ]
            connections.append(connection)
            saved["connections"] = [asdict(c) for c in connections]
            self._write_preferences(self.limits_path, saved)
        self.connections = connections
        self.revision += 1
        return dict(ok=True, connection=connection.public())

    def _settings(self, data):
        from desktop_harness import DesktopHarness, DesktopModel

        harness = DesktopHarness.model_validate(data.get("harness", self.harness.model_dump()))
        labels = {key: data[key] for key in self.choices}
        profiles = self.profiles.copy()
        selected = labels["model"]
        if any(value not in self.choices[key] for key, value in labels.items() if key != "model"):
            raise ValueError("请选择列表中的设置值。")
        custom = data.get("custom")
        if custom:
            selected = custom["name"].strip()
            if selected in (*MODELS, "__new__") or (
                labels["model"] == "__new__" and selected in profiles
            ):
                raise ValueError("这个配置名称已经使用。")
            if labels["model"] not in ("__new__", selected):
                raise ValueError("模型配置名称与选择不一致。")
            if type(custom["window"]) is not int or not 128 <= custom["window"] <= 2000000:
                raise ValueError("请按服务商规格填写上下文窗口，最大为 2,000,000。")
            limits = self._limits(data, custom["window"])
            labels["model"] = selected
        else:
            if selected not in self.choices["model"]:
                raise ValueError("请选择模型或添加自定义配置。")
            limits = self._limits(data, profiles[selected].window if selected in profiles else None)
            if selected in profiles:
                profiles[selected] = replace(
                    profiles[selected], input=limits["input"], output=limits["output"]
                )
        is_custom = bool(custom) or selected in profiles
        builtin = self.builtin_limits if is_custom else {k: limits[k] for k in ("input", "output")}
        self.limits_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self.limits_path.with_suffix(".lock"), timeout=3):
            saved = self._read_model_settings()
            connections = [SavedConnection(**row) for row in saved.get("connections", [])]
            on_disk = {p["name"]: DesktopModel(**p) for p in saved.get("profiles", [])}
            if is_custom:
                builtin = saved.get("builtin_limits", builtin)
                if on_disk.get(selected) != self.profiles.get(selected):
                    raise ValueError("另一个窗口已修改同名配置。请重新启动桌面端，载入最新设置。")
                if custom:
                    choices = self._connection_choices(on_disk, connections)
                    source = self._connection_source(custom, choices)
                    if "connection_id" not in custom and selected in profiles:
                        source = profiles[selected].connection()
                    candidate = DesktopModel.edited(
                        custom, source, limits["input"], limits["output"]
                    )
                    previous = on_disk.get(selected)
                    profiles[selected] = replace(
                        candidate,
                        protocol=custom.get(
                            "protocol", previous.protocol if previous else "openai_compatible"
                        ),
                    )
                    if previous and previous.base_url != profiles[selected].base_url:
                        old = previous.connection()
                        if all(c.id != old.id for c in connections):
                            connections.append(old)
                            saved["connections"] = [asdict(c) for c in connections]
                on_disk[selected] = profiles[selected]
            profiles = on_disk
            disk_harness = DesktopHarness.model_validate(saved.get("harness", {}))
            if disk_harness != self.harness:
                if harness != self.harness and harness != disk_harness:
                    raise ValueError("另一个窗口已修改 Harness 设置。请重新打开桌面端后再编辑。")
                harness = disk_harness
            connection = profiles.get(selected)
            harness.profile(
                ROOT / "model.deepseek.toml",
                connection,
                connection.model_id if connection else MODELS[selected],
                harness.visual_model(self._connection_choices(profiles, connections)),
            )
            saved.update(
                limits,
                model=selected,
                profiles=[asdict(p) for p in profiles.values()],
                builtin_limits=builtin,
                harness=harness.model_dump(mode="json"),
            )
            self._write_preferences(self.limits_path, saved)
        self.connections = connections
        self.harness = harness
        self.settings = labels | limits
        self.profiles = profiles
        self.builtin_limits = builtin
        self.choices["model"] = [*MODELS, *profiles]

    def _selected_model(self):
        label = self.settings["model"]
        return self.profiles[label] if label in self.profiles else MODELS[label]

    def _chat_messages(self, store: SQLiteStore, head: str) -> list[dict[str, object]]:
        messages: list[dict[str, object]] = []
        for turn in conversation_turns(store, store.read_run(head)):
            status = LABELS.get(turn.status, turn.status)
            messages.append(
                dict(role="user", text=turn.task_text, status="", origin=turn.run_id + "/user")
            )
            events = store.events(turn.run_id)
            delivered = {
                e.payload["message_id"] for e in events if e.kind == "user.instruction_delivered"
            }
            for e in events:
                if e.kind == "user.instruction_queued":
                    sent = e.payload["message_id"] in delivered
                    pending = turn.status in {"CREATED", "RUNNING", "WAITING_APPROVAL"}
                    status_note = (
                        "已加入上下文" if sent else "等待送达" if pending else "本次运行未送达"
                    )
                    messages.append(
                        dict(
                            role="user",
                            text=e.payload["text"],
                            status="补充指令 · " + status_note,
                            origin=e.payload["message_id"],
                        )
                    )
            messages.append(
                dict(
                    role="assistant",
                    status=status,
                    origin=turn.run_id + "/assistant" if turn.final_output else None,
                    text=(turn.final_output or (turn.error.message if turn.error else "…"))
                    + verification_notes(store.attempts(turn.run_id)),
                )
            )
        return messages

    def _open(self, sid: str, rid: str | None = None) -> None:
        turns = self.sessions[sid]
        rid = rid or turns[0][0]
        if rid not in {item[0] for item in turns}:
            raise ValueError("此提交不属于当前会话。")
        with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
            if store.read_session(sid).deleted_at:
                raise ValueError("此会话已移入回收站。")
            messages = self._chat_messages(store, turns[0][0])
            row = store.db.execute(
                "SELECT json_extract(data,'$.payload.source_root_ref') FROM events "
                "WHERE run_id=? AND json_extract(data,'$.kind')='workspace.prepare_intent' LIMIT 1",
                (turns[-1][0],),
            ).fetchone()
        self.project = row[0] if row and row[0] else (self.project if self._pending else "")
        if self.sid != sid:
            self._suggestion_notice = ""
        self.sid, self.rid, self.messages = sid, rid, messages
        self.trace = self.patch = None
        self.notice = ""
        self._load_suggestion()
        self.revision += 1

    def _new(self) -> None:
        self.sid = self.rid = self.trace = self.patch = None
        self.messages = []
        self.notice = ""
        self.rule_suggestion = None
        self._suggestion_notice = ""

    def _schedule_title(self, sid):
        if not self._title_generator or sid in self._titles or sid in self._title_jobs:
            return
        turns = self.sessions[sid]
        # The transcript and the trace can be large. Only use the opener and the latest
        # two exchanges, read from run fields so tool results stay out of the title request.
        recent_ids = [rid for rid, _ in reversed(turns[:2])]
        self._title_jobs[sid] = self._title_pool.submit(
            self._generate_title, sid, self._selected_model(), turns[-1][0], recent_ids
        )

    def _generate_title(self, sid, model, first_id, recent_ids):
        token = self._title_cache.claim(sid)
        if not token:
            return self._title_cache.get(sid)
        title = None
        try:
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                try:
                    session = store.read_session(sid)
                except KeyError:
                    # Another window may have purged the session before this job started.
                    self._title_cache.discard(sid)
                    return None
                if session.deleted_at:
                    self._title_cache.discard(sid)
                    return None
                endpoint = (
                    model.base_url if isinstance(model, CustomModel) else "https://api.deepseek.com"
                )
                for rid in {first_id, *recent_ids}:
                    requests = store.model_requests(rid)
                    if requests and requests[0].reservation.profile.endpoint_hash != content_hash(
                        endpoint
                    ):
                        return None
                    if not requests and isinstance(model, CustomModel):
                        return None
                first = store.read_run(first_id).task_text
                recent = []
                for rid in recent_ids:
                    run = store.read_run(rid)
                    if rid != first_id:
                        recent.append(dict(role="user", text=run.task_text))
                    if run.final_output:
                        recent.append(dict(role="assistant", text=run.final_output))
            title = self._title_generator(model, first, recent)
        finally:
            saved = self._title_cache.finish(sid, token, title)
        return title if saved else self._title_cache.get(sid)

    def _load_suggestion(self) -> None:
        self.rule_suggestion = None
        try:
            if self.sid:
                self.rule_suggestion = SavedRules(STATE).pending(self.sid)
        except (sqlite3.Error, OSError):
            self._suggestion_notice = "暂时无法读取待确认的偏好。"

    def _extract_preference(self, sid, origin, text, history, live_text=""):
        from preference_extraction import extract_preference

        index = next((i for i, msg in enumerate(history) if msg.get("origin") == origin), None)
        if index is None:
            return
        recent = [
            dict(role=m["role"], text=m["text"])
            for m in history[max(0, index - 8) : index]
            if m.get("origin")
        ]
        if live_text:
            recent.append(dict(role="assistant", text=live_text))
        model = self._selected_model()
        rules = SavedRules(STATE)
        self._suggestion_notice = ""

        def extract():
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                project_id = store.read_session(sid).project_id
            existing = rules.applicable(project_id)
            candidate = extract_preference(model, recent, text, existing)
            if candidate:
                matches = [r for r in existing if r.id in candidate.conflict_ids]
                # The model request may have outlived the conversation.
                with closing(SQLiteStore(STATE / "state.sqlite3")) as store, store.transaction():
                    if store.read_session(sid).deleted_at:
                        return False
                    rules.propose(sid, origin, candidate.text, matches)
            return bool(candidate)

        self._preference_jobs[self._preference_pool.submit(extract)] = sid

    def _follow(self, rid):
        self.sessions = session_history(STATE)
        sid = next((sid for sid, turns in self.sessions.items() if turns[0][0] == rid), None)
        if sid:
            self._open(sid, rid)
            if self._kind == "send" and self._pending:
                from preference_extraction import may_request_preference

                if may_request_preference(self._pending):
                    self._extract_preference(sid, rid + "/user", self._pending, self.messages)
            self._pending = ""

    def _on_event(self, event):
        # Keep the preview bounded even when the WebView is minimized and stops polling.
        with self._lock:
            if isinstance(event, str):
                self._created_id = self._active_run = event
                if self._stopping:
                    try:
                        self._request_stop()
                    except (KeyError, OSError, ValueError, sqlite3.Error) as exc:
                        self._stopping = False
                        self.notice = f"停止请求未保存，请重试。{exc}"
                self.revision += 1
            elif self._kind == "send" and event["run_id"] == (self._created_id or self.rid):
                if not self._live or self._live["turn"] != event["turn"]:
                    self._live = dict(turn=event["turn"], text="", clipped=False)
                self._live.update(phase=event["phase"], tool="")
                if event["phase"] == "text":
                    text = self._live["text"] + event["value"]
                    self._live["clipped"] |= len(text) > 32000
                    self._live["text"] = text[-32000:]
                elif event["phase"] == "tool":
                    self._live["tool"] = event["value"]
                self.revision += 1

    def _poll(self):
        if self._created_id:
            self._follow(self._created_id)
            self._created_id = None
        if self._job and self._job.done():
            future, self._job = self._job, None
            try:
                if self._kind == "send":
                    rid, error, notice = future.result()
                    if rid:
                        self._follow(rid)
                        if self.sid and self.rid == rid:
                            self._schedule_title(self.sid)
                    self.notice = error or notice
                else:
                    self.notice = future.result()
                    if self._kind == "reexport":
                        self.patch = self.trace = None
            except Exception as exc:
                self.notice = f"操作未完成：{exc}"
            if self._pending and self._kind == "send":
                self.messages.extend(
                    [
                        dict(role="user", text=self._pending, status=""),
                        dict(
                            role="assistant", text=self.notice or "未创建运行。", status="启动失败"
                        ),
                    ]
                )
            self._pending = self._kind = ""
            self._live = None
            self._control_id = self._active_run = None
            self._stopping = False
            self.revision += 1
        for sid, job in list(self._title_jobs.items()):
            if job.done():
                del self._title_jobs[sid]
                try:
                    title = job.result()
                except Exception:
                    continue  # The first task remains the usable title on any failure.
                if title and sid in self.sessions:
                    self._titles[sid] = title
                    self.revision += 1
        for job, sid in list(self._preference_jobs.items()):
            if job.done():
                del self._preference_jobs[job]
                if self.sid == sid:
                    self._load_suggestion()
                    try:
                        if not job.result():
                            self._suggestion_notice = (
                                "未能确定具体偏好。可以补充说明或点消息旁的「记住这条」。"
                            )
                    except Exception:
                        self._suggestion_notice = (
                            "本次偏好提炼失败。可以点消息旁的「记住这条」手动保存。"
                        )
                    self.revision += 1
        if self._reader and self._reader[1].done():
            rid, future = self._reader
            self._reader = None
            if self.rid == rid:
                try:
                    trace = future.result()
                    if trace:
                        self.trace = trace
                        with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                            self.messages = self._chat_messages(
                                store, self.sessions[self.sid][0][0]
                            )
                        self.revision += 1
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    error = f"读取执行轨迹失败：{exc}"
                    if self.notice != error:
                        self.notice = error
                        self.revision += 1
        if (
            self.rid
            and not self._reader
            and (not self.trace or self.trace.run.status in {"CREATED", "RUNNING"})
        ):
            seq = self.trace.seq if self.trace else -1
            self._reader = self.rid, self._pool.submit(read_trace, STATE, self.rid, seq)

    def state(self, revision=-1):
        with self._lock:
            self._poll()
            if revision == self.revision:
                return dict(revision=revision, unchanged=True)
            turns = self.sessions.get(self.sid, [])
            trace, patch = self.trace, self.patch
            run = trace.run if trace else None
            status = (
                LABELS.get(run.status, run.status) if run else ("读取中" if self.rid else "就绪")
            )
            if trace and trace.dependency_request:
                status = "等待依赖审批"
            if self._stopping and (not self._active_run or not run or run.status != "CANCELLED"):
                status = "正在停止"
            result = ""
            if run and trace:
                result = run.final_output or status
                if run.error:
                    reason = ERRORS.get(run.error.code, run.error.message)
                    result = f"任务未完成。{reason}\n{run.error.code}"
                    feedback = next(
                        (
                            s
                            for s in reversed(trace.steps)
                            if s.title in {"异常恢复反馈", "JSON 参数校验反馈"}
                        ),
                        None,
                    )
                    if feedback:
                        result += "\n" + feedback.detail
                result += trace.verification
                result += f"\n\n{trace.budget}\n\n{self.rid}"
            messages = self.messages
            if self._pending:
                messages = messages + [
                    dict(role="user", text=self._pending, status=""),
                    dict(role="assistant", text="正在创建运行…", status="准备中"),
                ]
            preference_notice = self._suggestion_notice
            if self.sid in self._preference_jobs.values():
                preference_notice = "正在从本次对话提炼偏好，完成后可选择保存范围。"
            return dict(
                revision=self.revision,
                sessionId=self.sid,
                runId=self.rid,
                title=self._titles.get(self.sid) or (turns[-1][1] if turns else "") or "新对话",
                project=self.project,
                sessions=[
                    dict(
                        id=sid,
                        title=self._titles.get(sid) or items[-1][1] or "新对话",
                        preview=items[-1][1],
                    )
                    for sid, items in self.sessions.items()
                ],
                turns=[dict(id=rid, title=title) for rid, title in turns],
                messages=messages,
                live=self._live.copy()
                if self._live and messages and messages[-1]["status"] in {"已创建", "执行中"}
                else None,
                steps=[
                    dict(
                        key=s.key,
                        parent=s.parent,
                        title=s.title,
                        status=LABELS.get(s.status, s.status),
                    )
                    for s in trace.steps
                ]
                if trace
                else [],
                usage=dict(
                    turns=run.model_turns if run else 0,
                    calls=run.tool_calls if run else 0,
                    accounted=trace.accounted if trace else 0,
                    breakdown=asdict(trace.tokens) if trace and trace.tokens else None,
                    limit=run.budget.max_total_tokens if run else self.settings["total"],
                    maxTurns=run.budget.max_model_turns
                    if run
                    else self.settings["max_model_turns"],
                    maxCalls=run.budget.max_tool_calls if run else self.settings["max_tool_calls"],
                    strategy=STRATEGIES[self.settings["strategy"]],
                ),
                dependency=trace.dependency_request if trace else None,
                exported=bool(trace and trace.exported),
                canReexport=bool(trace and trace.can_reexport),
                patch=None
                if not patch
                else dict(
                    summary=patch.summary(),
                    files=[
                        dict(path=c.path, operation=c.operation, size=c.size)
                        for c in patch.changes.changes
                    ],
                    available=patch.available,
                    hash=patch.changes.changeset_hash,
                    project=str(patch.project),
                    status=patch.status,
                    warning=patch.warning(),
                ),
                busy=self._job is not None or self._environment_busy or self._purging,
                environmentNotice="依赖文件已写回，检查项目环境"
                if "依赖文件已写回" in self.notice
                else "",
                control=dict(
                    id=self._control_id,
                    stopping=self._stopping,
                    canSteer=bool(
                        self._active_run
                        and not self._stopping
                        and (
                            not run
                            or run.status in {"CREATED", "RUNNING"}
                            and run.phase != "finalizing"
                        )
                    ),
                )
                if self._control_id
                else None,
                notice="\n".join(filter(None, [self.notice, preference_notice])),
                ruleSuggestion=self.rule_suggestion,
                progressHint=trace.progress_hint if trace else "",
                visuals=trace.visuals if trace else [],
                result=result,
                acceptance=trace.acceptance.model_dump(mode="json")
                if trace and trace.acceptance
                else None,
                status=status,
                choices=self.choices,
                layout=self.layout.copy(),
                settings=self.settings,
                harness=self.harness.model_dump(mode="json"),
                modelProfiles=[p.public() for p in self.profiles.values()],
                savedConnections=[
                    c.public()
                    for c in self._connection_choices(self.profiles, self.connections).values()
                ],
                builtinLimits=self.builtin_limits,
                requestTimeoutSeconds=self.request_timeout,
            )

    def action(self, name, payload=None):
        data = payload or {}
        try:
            if not isinstance(data, dict):
                raise ValueError("参数格式不正确。")
            if name == "skills":
                return self._skills(data)
            if name == "environment":
                return self._environment(data)
            if name in {"sandbox_scan", "sandbox_clean", "sandbox_auto"}:
                return self._sandbox(name, data)
            if name in {"trash_list", "trash_restore", "trash_purge"}:
                return self._trash(name, data)
            if name in {"run_report", "run_trace_json"}:
                with self._lock:
                    self._require_run(data)
                    rid = self.rid
                if name == "run_trace_json":
                    from coding_harness.runtime.trace_export import read_otlp_trace

                    return dict(ok=True, trace=read_otlp_trace(STATE, rid))
                from desktop_harness import run_report

                return dict(ok=True, report=run_report(STATE, rid))
            if name == "load_patch":
                return self._load_patch(data.get("id"))
            with self._lock:
                self._poll()
                if name == "experience":
                    from desktop_experience import experience_action

                    if data.get("project") != self.project or data.get("session") != self.sid:
                        raise ValueError("项目或会话已切换，请刷新后确认。")
                    project_id = project_identity(Path(self.project)) if self.project else None
                    if self.sid:
                        with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                            if store.read_session(self.sid).project_id != project_id:
                                raise ValueError("会话与原项目不匹配。")
                    info = experience_action(STATE, project_id, data)
                    return dict(ok=True, experience=info)
                if name == "set_panel":
                    key, value = data.get("key"), data.get("value")
                    if key not in self.layout or type(value) is not bool:
                        raise ValueError("无效的面板设置。")
                    self.layout_path.parent.mkdir(parents=True, exist_ok=True)
                    with FileLock(self.layout_path.with_suffix(".lock"), timeout=3):
                        updated = self._read_layout() | {key: value}
                        self._write_preferences(self.layout_path, updated)
                    self.layout = updated
                    self.revision += 1
                    return dict(ok=True)
                if name == "dismiss_rule_suggestion":
                    if not self.sid or data.get("session") != self.sid:
                        raise ValueError("当前会话已切换，请重新选择。")
                    try:
                        SavedRules(STATE).dismiss(self.sid, data.get("id"))
                    finally:
                        self._load_suggestion()
                        self.revision += 1
                    return dict(ok=True)
                if name in {"list_rules", "save_rule", "forget_rule"}:
                    return self._rules_action(name, data)
                if name == "refresh_result":
                    self._require_run(data)
                    if self.trace and self.trace.acceptance and not self._reader:
                        self._reader = self.rid, self._pool.submit(read_trace, STATE, self.rid, -1)
                    return dict(ok=True)
                if name == "visual_frame":
                    from coding_harness.runtime.visual_tools import read_image

                    self._require_run(data)
                    ref = data.get("ref")
                    if (
                        not self.rid
                        or not self.trace
                        or not isinstance(ref, str)
                        or not any(f["ref"] == ref for f in self.trace.visuals)
                    ):
                        raise ValueError("当前任务没有这张图片。")
                    mime, raw = read_image(STATE, self.rid, ref)
                    return dict(
                        ok=True,
                        image=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
                    )
                if name == "detail":
                    self._require_run(data)
                    step = (
                        next((s for s in self.trace.steps if s.key == data.get("key")), None)
                        if self.trace
                        else None
                    )
                    if not step:
                        raise ValueError("此轨迹步骤已失效。")
                    return dict(ok=True, text=step.detail)
                if name == "dependency":
                    self._require_run(data)
                    with closing(SQLiteStore(STATE / "state.sqlite3")) as store:
                        decide(store, self.rid, data.get("request"), data.get("choice"))
                    self.revision += 1
                    return dict(ok=True)
                if name == "stop":
                    self._require_control(data)
                    self._request_stop()
                    self.revision += 1
                    return dict(ok=True)
                if name == "steer":
                    from preference_extraction import may_request_preference

                    self._require_control(data)
                    if not self._active_run or self._stopping:
                        raise ValueError("当前运行无法接收补充指令。")
                    with closing(SQLiteStore(STATE / "state.sqlite3")) as store:
                        queued = store.queue_instruction(
                            self._active_run, data.get("text"), data.get("nonce", "")
                        )
                        if queued and may_request_preference(data["text"]):
                            origin = f"instruction_{self._active_run}_{data['nonce']}"
                            self._extract_preference(
                                store.read_run(self._active_run).session_id,
                                origin,
                                data["text"],
                                self._chat_messages(store, self._active_run),
                                self._live["text"] if self._live else "",
                            )
                    self.revision += 1
                    return dict(ok=True)
                if self._job or self._environment_busy or self._purging:
                    raise ValueError("请等待当前操作完成。")
                if name == "save_connection":
                    return self._save_connection(data)
                self._change(name, data)
                self.revision += 1
                return dict(ok=True)
        except Exception as exc:
            return dict(ok=False, error=str(exc))

    def _trash(self, name: str, data: dict[str, object]) -> dict[str, object]:
        if name == "trash_list":
            return dict(ok=True, trash=self.trash.view())
        sid, stamp = data.get("id"), data.get("deletedAt")
        if not isinstance(sid, str) or not isinstance(stamp, str):
            raise ValueError("请刷新回收站后重试。")
        with self._lock:
            if self._job or self._environment_busy or self._purging:
                raise ValueError("请等待当前操作完成。")
            if name == "trash_restore":
                self.trash.restore(sid, stamp)
                self.sessions = session_history(STATE)
                self._open(sid)
                self.notice = "已恢复会话。"
                return dict(ok=True, trash=self.trash.view())
            self._purging = True
            self.revision += 1
        try:
            self.trash.purge(sid, stamp)
            with self._lock:
                self._titles.pop(sid, None)
                self.sessions = session_history(STATE)
                if self.sid == sid:
                    self._new()
            return dict(ok=True, trash=self.trash.view("已彻底删除会话及其专属资源。"))
        finally:
            with self._lock:
                self._purging = False
                self.revision += 1

    def _skill_scope(self, data):
        self._poll()
        if data.get("project") != self.project or data.get("session") != self.sid:
            raise ValueError("项目或会话已切换，请重新打开技能面板。")
        if data.get("operation") != "list" and (self._job or self._environment_busy):
            raise ValueError("请等待当前操作完成后再导入技能。")
        scope = data.get("scope", "project")
        if scope not in ("project", "global"):
            raise ValueError("请选择仅当前项目或所有项目。")
        if not self.project:
            if data.get("operation") != "list" and scope != "global":
                raise ValueError("请先选择项目，或将导入范围设为所有项目。")
            return None, self.sid, None, scope
        project = Path(self.project)
        if project.resolve(strict=True) != project or not project.is_dir():
            raise ValueError("项目目录已变化，请重新选择。")
        if project.is_relative_to(STATE.resolve()):
            raise ValueError("不能在应用数据目录中导入项目技能。")
        parent = None
        if self.sid:
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                session = store.read_session(self.sid)
                if session.deleted_at or session.project_id != project_identity(project):
                    raise ValueError("会话与原项目不匹配。")
            head = STATE / "runs" / self.sessions[self.sid][0][0]
            if (head / "changes/changes.json").exists():
                parent = head
        return project, self.sid, parent, scope

    def _skills(self, data):
        from desktop_skill_import import prepare_import
        from desktop_skills import SkillCatalog

        op = data.get("operation")
        if op not in {"list", "choose", "import"}:
            raise ValueError("未知技能操作。")
        with self._lock:
            if op != "list":
                pending, self._skill_import = self._skill_import, None
            binding = self._skill_scope(data)
            project, _, parent, scope = binding
            if op == "choose":
                kind = data.get("kind")
                if kind not in {"file", "folder"}:
                    raise ValueError("请选择导入方式。")
                picker = self.choose_skill_file if kind == "file" else self.choose_directory
            elif op == "import":
                if not pending:
                    raise ValueError("预览已失效，请重新选择技能并确认。")
                expected, token, plan, prior_visibility = pending
                if expected != binding or token != data.get("token"):
                    raise ValueError("预览已失效，请重新选择技能并确认。")

        # Only the native picker supplies host paths. Never accept a path from WebView JSON.
        if op == "choose":
            if picker is None:
                raise ValueError("当前窗口无法选择技能。")
            path = picker() if kind == "file" else picker(str(project or ""))
            if not path:
                return dict(ok=True, cancelled=True)
            if scope == "global":
                STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            plan = prepare_import(STATE if scope == "global" else project, Path(path), kind)
        skills = SkillCatalog.read(STATE, project, parent)
        with self._lock:
            if self._skill_scope(data) != binding:
                raise ValueError("会话已变化，请刷新后重试。")
            if op == "list":
                return dict(ok=True, skills=skills.response())
            shadowed = skills.check_import(scope, plan.name)
            visibility = shadowed, skills.project.alias_conflict
            if op == "choose":
                token = new_id("skill")
                self._skill_import = binding, token, plan, visibility
                preview = dict(
                    token=token,
                    scope=scope,
                    shadowed=shadowed,
                    alias_conflict=skills.project.alias_conflict,
                    name=plan.name,
                    description=plan.description,
                    implicit=plan.implicit,
                    count=plan.count,
                    bytes=plan.size,
                    source=str(plan.source),
                    destination=str(plan.destination),
                )
                return dict(ok=True, skills=skills.response(), preview=preview)
            if visibility != prior_visibility:
                raise ValueError("当前项目的技能可用性已变化，请重新选择并确认。")
            plan.install()
            self.revision += 1
        return dict(
            ok=True,
            skills=SkillCatalog.read(STATE, project, parent).response(),
            imported=plan.name,
            scope=scope,
        )

    def _sandbox(self, name, data):
        if name != "sandbox_clean":
            return self.sandboxes.request(name, data)
        with self._lock:
            self._poll()
            if self._job or self._environment_busy or self._purging:
                raise ValueError("请等待当前任务或环境操作完成后再清理。")
            self._environment_busy = True
            self.revision += 1
        try:
            return self.sandboxes.request(name, data)
        finally:
            with self._lock:
                self._environment_busy = False
                self.revision += 1

    def _environment(self, data):
        from desktop_environment import environment_action

        with self._lock:
            self._poll()
            if self._job or self._environment_busy or self._purging:
                raise ValueError("请等待当前操作完成。")
            if (
                not self.project
                or data.get("session") != self.sid
                or data.get("project") != self.project
            ):
                raise ValueError("当前项目或会话已切换，请重新打开项目环境。")
            project = Path(self.project)
            parent = None
            if self.sid:
                with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                    if store.read_session(self.sid).project_id != project_identity(project):
                        raise ValueError("会话与原项目不匹配。")
                head = STATE / "runs" / self.sessions[self.sid][0][0]
                if (head / "changes/changes.json").exists():
                    parent = head
            self._environment_busy = True
            self.revision += 1
        try:
            environment = environment_action(STATE, project, parent, data)
            if data.get("operation") == "host_sync":
                with self._lock:
                    self.notice = environment["message"]
            return dict(ok=True, environment=environment)
        finally:
            with self._lock:
                self._environment_busy = False
                self.revision += 1

    def _rules_action(self, name, data):
        if data.get("session") != self.sid or data.get("project") != self.project:
            raise ValueError("当前项目或会话已切换，请重新打开规则。")
        if self.sid:
            with closing(SQLiteStore.read_only(STATE / "state.sqlite3")) as store:
                project_id = store.read_session(self.sid).project_id
        else:
            project_id = project_identity(Path(self.project)) if self.project else None
        rules = SavedRules(STATE)
        if name == "list_rules":
            return dict(
                ok=True,
                rules=[asdict(r) for r in rules.applicable(project_id)],
                canProject=bool(project_id),
                maxChars=MAX_RULE_CHARS,
            )
        key, version = data.get("ruleId", ""), data.get("version", 0)
        if name == "forget_rule":
            rules.forget(project_id, key, version)
            self.notice = "已忘记这条规则。"
        else:
            origin = data.get("origin", "")
            suggestion_id = data.get("suggestionId", "")
            if (
                not suggestion_id
                and origin
                and not any(m.get("origin") == origin for m in self.messages)
            ):
                raise ValueError("来源消息已切换，请重新选择。")
            try:
                rules.save(
                    project_id,
                    data.get("scope"),
                    data.get("text"),
                    rule_id=key,
                    version=version,
                    origin=origin,
                    suggestion_id=suggestion_id,
                    session=self.sid or "",
                    replace_conflicts=data.get("replaceConflicts", []),
                )
            finally:
                if suggestion_id:
                    self._load_suggestion()
                    self.revision += 1
            self._suggestion_notice = ""
            self.notice = "规则已保存，下次发送任务时生效。"
        self.revision += 1
        return dict(ok=True)

    def _require_run(self, data: Mapping[str, object]) -> None:
        if not self.rid or data.get("id") != self.rid:
            raise ValueError("当前查看的提交已改变。")

    def _require_control(self, data):
        if not self._control_id or data.get("control") != self._control_id:
            raise ValueError("此次运行已结束或已切换。")

    def _request_stop(self):
        if self._active_run:
            with closing(SQLiteStore(STATE / "state.sqlite3")) as store:
                run = store.request_cancel(self._active_run)
            if not run.cancel_requested:
                raise ValueError("此次运行已经结束。")
        self._stopping = True
        self.notice = "已请求停止，正在等待执行器确认。"

    def _load_patch(self, rid):
        patch: DesktopPatch | None
        with self._lock:
            self._require_run({"id": rid})
            if not self.trace or not self.trace.exported:
                raise ValueError("尚无已导出的补丁。")
            patch = self.patch
        if patch is None:
            patch = verified_patch(rid)
        assert patch is not None
        result = dict(ok=True, diff=patch.diff, hash=patch.changes.changeset_hash)
        with self._lock:
            self._require_run({"id": rid})
            if self.patch is not patch:
                self.patch = patch
                if not self.project:
                    self.project = str(patch.project)
                self.revision += 1
            return result

    def _change(self, name, data):
        if name in {"new", "open", "turn", "delete", "choose_project", "send", "apply", "reexport"}:
            self._skill_import = None
        if name == "new":
            self._new()
        elif name == "open":
            self._open(data["id"])
            self._schedule_title(self.sid)
        elif name == "turn":
            if not self.sid:
                raise ValueError("请先打开会话。")
            self._open(self.sid, data["id"])
        elif name == "delete":
            if not self.sid or data.get("id") != self.sid:
                raise ValueError("当前会话已改变。")
            with closing(SQLiteStore(STATE / "state.sqlite3")) as store:
                store.delete_session(self.sid)
            if job := self._title_jobs.pop(self.sid, None):
                job.cancel()
            # Keep titles and pending patches available until the end of the grace period.
            self._new()
            self.sessions = session_history(STATE)
            if self.sessions:
                self._open(next(iter(self.sessions)))
        elif name == "choose_project":
            if self.sid:
                raise ValueError("请在新对话中选择项目。")
            if not self.choose_directory:
                raise ValueError("当前窗口无法选择项目目录。")
            folder = self.choose_directory(self.project or str(ROOT.parent))
            if folder:
                self.project = str(Path(folder).resolve(strict=True))
        elif name == "settings":
            self._settings(data)
        elif name == "send":
            task = data["text"].strip()
            if not task or (not self.sid and (not self.project or not Path(self.project).is_dir())):
                raise ValueError("请选择项目目录并输入任务。")
            s = self.settings
            options = dict(
                continue_from=self.sessions[self.sid][0][0] if self.sid else None,
                context_strategy=STRATEGIES[s["strategy"]],
                harness=self.harness.model_dump(mode="json"),
                input_limit=s["input"],
                output_limit=s["output"],
                max_model_turns=s["max_model_turns"],
                max_tool_calls=s["max_tool_calls"],
                connect_timeout_seconds=s["connect_timeout_seconds"],
                read_timeout_seconds=s["read_timeout_seconds"],
            )
            selected = self._selected_model()
            if vision := self.harness.visual_model(
                self._connection_choices(self.profiles, self.connections)
            ):
                options["visual_connection"] = vision
            if isinstance(selected, CustomModel):
                options["connection"] = selected
            else:
                options.update(model=selected, effort=EFFORTS[s["effort"]])
            self.notice = "正在检查 Docker 并创建运行…"
            self._pending = task
            self._kind = "send"
            self._control_id = new_id("job")
            self._job = self._pool.submit(
                run_desktop_task,
                self.project,
                task,
                s["total"],
                self._on_event,
                s["mode"],
                options,
            )
        elif name == "apply":
            self._require_run(data)
            patch = self.patch
            if not patch or not patch.available or patch.changes.changeset_hash != data.get("hash"):
                raise ValueError("请重新查看补丁并确认。")
            self._kind = "apply"
            self.notice = "正在核对并写回原项目…"
            self._job = self._pool.submit(apply_to_project, patch)
        elif name == "reexport":
            self._require_run(data)
            if not self.trace or not self.trace.can_reexport:
                raise ValueError("当前运行无法重新导出。")
            self._kind = "reexport"
            self.notice = "正在重新导出…"
            self._job = self._pool.submit(reexport_patch, self.rid)
        else:
            raise ValueError("未知桌面操作。")

    def close(self):
        self.sandboxes.closing.set()
        self.trash.close()
        self._pool.shutdown(wait=True, cancel_futures=True)
        self._preference_pool.shutdown(wait=True)
        self._title_pool.shutdown(wait=True, cancel_futures=True)

    def study_notebook(self, choose, save):
        from study_desktop import StudyDesktop

        return StudyDesktop(
            STATE / "study" / "notebooks.sqlite3",
            self._selected_model,
            choose,
            save,
        )


def main():
    # pythonw -I omits the script directory from sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from desktop_webview import run_webview
    from session_titles import generate_session_title

    enable_native_dpi()
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("CodingAgent.Desktop")
    try:
        controller = DesktopController(title_generator=generate_session_title)
        controller.trash.worker.start()
        if controller.sandboxes.auto:
            controller._pool.submit(controller.sandboxes.startup)
        run_webview(controller, ROOT / "scripts" / "desktop_web")
    except Exception as exc:
        detail = str(exc)
        if isinstance(exc, ModuleNotFoundError) and exc.name == "webview":
            detail = f"请在项目目录运行 uv sync --locked 安装桌面依赖。\n{ROOT}"
        ctypes.windll.user32.MessageBoxW(None, detail, "Coding Agent · 桌面启动失败", 0x10)
        raise


if __name__ == "__main__":
    main()
