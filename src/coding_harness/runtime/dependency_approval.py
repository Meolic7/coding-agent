"""Approve explicit sandbox tools and dependencies for previously failed project checks."""

import asyncio
import re

from pydantic import JsonValue

from coding_harness.contracts.dependencies import EXPLICIT_PACKAGES, RequestDependency
from coding_harness.contracts.errors import CancellationRequested
from coding_harness.contracts.types import Event, ProposedAction, ToolAttempt, ToolResult, new_id
from coding_harness.core.active_clock import approval_time
from coding_harness.runtime.dependency_images import (
    ALIASES,
    RECIPES,
    ImageCache,
    normalize_packages,
    recipe_for,
)
from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.project_environment import ProjectEnvironment, wait_for_decision
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.verification import missing_dependency

HINT = (
    "If a real project check is blocked by this dependency, repeat that command with the same "
    "argv and cwd and a verification field describing the user-visible behavior being checked. "
    "The desktop can ask the user to install it. Do not request packages for optional probes."
)
_CHECK_GUIDANCE = (
    "Use the actual runtime or browser for behavior checks. "
    "In your final answer, put concrete requested behaviors that still need verification under "
    "the heading '未验证项' or 'Unverified items'. Distinguish observations from proposed checks."
)
DESKTOP_HINT = (
    "Use run_command.verification to describe a concrete project check. Attempt the actual "
    "check even if a discovery probe suggests its dependency is missing. A blocked check can "
    "request user-approved installation. " + _CHECK_GUIDANCE
)
EXPLICIT_HINT = (
    "For a missing supported tool, call request_dependency with the packages and reason. "
    "Task commands run offline. After approval, run the actual project check using "
    "run_command.verification. Respect a skipped request. " + _CHECK_GUIDANCE
)


def package_for(action: ProposedAction, result: ToolResult) -> str | None:
    if action.tool_name != "run_command" or result.status != "failed":
        return None
    missing = missing_dependency(action, result)
    if missing:
        lines = result.stderr_preview.strip().splitlines()
        if result.exit_code != 127 and not (
            lines
            and re.search(
                r"(?:ModuleNotFoundError|ImportError|python[\d.]*): No module named", lines[-1]
            )
        ):
            return None
        key = missing.split(",")[0]
        key = ALIASES.get(key, key)
        if key in RECIPES:
            return key
        argv = action.arguments.get("argv")
        if (
            result.exit_code == 127
            and isinstance(argv, list)
            and argv
            and missing == argv[0]
            and re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,79}", missing)
        ):
            return "apt:" + missing
        return None
    if (
        "Executable doesn't exist at" in result.stderr_preview
        and "playwright" in result.stderr_preview
    ):
        return "playwright"
    return None


def project_check(action: ProposedAction) -> bool:
    argv = action.arguments.get("argv")
    if not isinstance(argv, list) or not argv:
        return False
    if len(argv) == 1:
        return argv[0] == "pytest"
    cmd = " ".join(str(x) for x in argv)
    if re.search(r"(?:^|[\s;|&])(?:which|whereis|command -v|--version|--help)(?:\s|$)", cmd):
        return False
    if any(a in ("-V", "-v", "--version", "--help") for a in argv[1:]) and len(argv) == 2:
        return False
    # An inline import/print is an environment probe. Require an operation on project data.
    if re.search(
        r"\b(?:find_spec|shutil\.which|process\.version|(?:pip|npm) (?:list|show|view))\b", cmd
    ):
        return False
    if any(arg in ("-c", "-lc", "-e", "-p", "--eval", "--print") for arg in argv):
        return bool(
            re.search(
                r"(?:\.(?:html?|js|ts|py|json|css|toml)\b|\b(?:pytest|assert|unittest)\b|page\.goto\()",
                cmd,
            )
        )
    return True


def pending_request(events: list[Event]) -> Event | None:
    for event in reversed(events):
        if event.kind == "dependency.requested":
            return event
        if event.kind in {"dependency.decided", "dependency.failed", "dependency.ready"}:
            break
    return None


def decide(store: SQLiteStore, run_id: str, request_id: str, choice: str) -> None:
    if choice not in {"install", "skip"}:
        raise ValueError("请选择安装或跳过")
    with store.transaction():
        event = pending_request(store.events(run_id))
        if (
            store.read_run(run_id).status != "RUNNING"
            or not event
            or event.payload["request"] != request_id
        ):
            raise ValueError("该请求已处理或任务已结束")
        store._event(run_id, "dependency.decided", {**event.payload, "choice": choice})


def _packages(event: Event) -> set[str]:
    """Read both legacy single-package receipts and explicitly requested batches."""
    if event.payload.get("kind") == "explicit":
        names = event.payload.get("packages")
        if isinstance(names, list):
            return {name for name in names if isinstance(name, str)}
    package = event.payload.get("package")
    return {package} if isinstance(package, str) else set()


def _blocked(history: list[Event], packages: list[str]) -> tuple[str, str] | None:
    for event in reversed(history):
        if event.kind == "dependency.failed":
            status = "failed"
        elif event.kind == "dependency.decided" and event.payload.get("choice") == "skip":
            status = "skipped"
        else:
            continue
        affected = _packages(event)
        for package in packages:
            if package in affected:
                return status, package
    return None


class DependencyApproval:
    def __init__(self, store: SQLiteStore, runner: DockerRunner, images: ImageCache):
        self.store, self.runner, self.images = store, runner, images
        self.ready = False
        self.explicit_enabled = False
        self.environment: ProjectEnvironment | None = None
        self.installed: set[str] = set()
        self.rechecking: str | None = None

    async def initialize(self) -> None:
        if self.ready or self.environment is not None:
            return
        self.ready = True
        run_id = self.runner.run_id
        for event in self.store.events(run_id):
            if event.kind == "dependency.selected":
                self.runner.task_image = str(event.payload["image"])
                recorded = event.payload.get("packages")
                if isinstance(recorded, list):
                    self.installed.update(str(p) for p in recorded)
            elif event.kind == "dependency.ready":
                self.runner.task_image = str(event.payload["image"])
                self.installed.update(_packages(event))
        if self.runner.task_image:
            return
        try:
            image, packages = await self.images.current()
        except (OSError, ValueError, DockerRPCError, TimeoutError):
            self.store.event(run_id, "dependency.cache_error", {"detail": "未载入额外验证工具。"})
            return
        self.runner.task_image = image
        self.installed = packages
        self.store.event(
            run_id, "dependency.selected", {"image": image, "packages": sorted(packages)}
        )

    def feedback(self, action: ProposedAction, result: ToolResult) -> ToolResult:
        run_id = self.runner.run_id
        if (
            action.tool_name == "run_command"
            and "verification_stop" in result.data
            and not project_check(action)
        ):
            data = dict(result.data)
            data["discovery_note"] = data.pop("verification_stop")
            result = result.model_copy(update={"data": data})
        if self.environment is not None:
            self.environment.changed(action)
            if self.environment.notice and action.tool_name in {
                "run_command",
                "background_process",
            }:
                result = result.model_copy(
                    update={"data": {**result.data, "project_environment": self.environment.notice}}
                )
                self.environment.notice = ""
        hint = ""
        if self.store.read_run(run_id).tool_calls == 1:
            hint = EXPLICIT_HINT if self.explicit_enabled else DESKTOP_HINT
        if action.tool_name == "run_command" and result.status == "failed":
            if project_check(action) and (package := package_for(action, result)):
                hint = EXPLICIT_HINT if self.explicit_enabled and package in RECIPES else HINT
        if not hint:
            return result
        return result.model_copy(update={"data": {**result.data, "verification_guidance": hint}})

    def finished(self, result: ToolResult) -> None:
        if self.rechecking:
            self.store.event(
                self.runner.run_id,
                "dependency.rechecked",
                {
                    "request": self.rechecking,
                    "call": result.tool_call_id,
                    "status": result.status,
                    "exit_code": result.exit_code,
                },
            )
            self.rechecking = None

    async def _build_requested(self, packages: list[str]) -> str:
        """Keep Stop responsive while Docker builds or waits for another build's lock."""
        building = asyncio.create_task(self.images.install_many(packages))
        try:
            while not building.done():
                if self.store.read_run(self.runner.run_id).cancel_requested:
                    raise CancellationRequested()
                await asyncio.wait({building}, timeout=0.5)
            if self.store.read_run(self.runner.run_id).cancel_requested:
                raise CancellationRequested()
            return building.result()
        finally:
            if not building.done():
                building.cancel()
            await asyncio.gather(building, return_exceptions=True)

    async def request_packages(self, packages: list[str], reason: str) -> dict[str, JsonValue]:
        """Ask once for a preset batch, install on the current project image, keep the volume."""
        try:
            args = RequestDependency.model_validate({"packages": packages, "reason": reason})
            requested = normalize_packages(packages)
        except ValueError:
            return {
                "status": "unsupported",
                "message": "请选择支持的依赖，并用一行文字说明本次任务的用途。",
                "packages": [],
                "supported": list(EXPLICIT_PACKAGES),
            }
        run_id = self.runner.run_id
        if self.store.read_run(run_id).cancel_requested:
            raise CancellationRequested()
        await self.initialize()
        if self.environment:
            selected = await self.environment.prepare()
            if selected is not None:
                self.images, self.installed = selected
        missing = [p for p in requested if p not in self.installed]
        if not missing:
            return {
                "status": "ready",
                "packages": list(requested),
                "message": "当前镜像已有所需依赖，请直接运行实际验证。",
            }
        blocked = _blocked(self.store.events(run_id), missing)
        if blocked:
            status, package = blocked
            cause = "用户已跳过" if status == "skipped" else "构建已失败"
            return {
                "status": status,
                "packages": list(missing),
                "message": f"{recipe_for(package)[0]} {cause}。请勿重复申请，请说明未验证的内容。",
            }
        request_id = new_id("dep")
        request: dict[str, object] = {
            "kind": "explicit",
            "request": request_id,
            "package": missing[0],
            "packages": missing,
            "name": "、".join(recipe_for(p)[0] for p in missing),
            "check": args.reason,
        }
        self.store.event(run_id, "dependency.requested", request)
        with approval_time():
            if not await wait_for_decision(self.store, run_id, request_id):
                return {
                    "status": "skipped",
                    "packages": list(missing),
                    "message": "用户跳过了安装，请勿重复申请，请说明尚未验证的内容。",
                }
            self.store.event(run_id, "dependency.building", request)
            try:
                image = await self._build_requested(missing)
            except (OSError, ValueError, DockerRPCError, TimeoutError):
                detail = "镜像构建失败，请检查 Docker、网络和软件源。当前工作区仍可使用。"
                self.store.event(run_id, "dependency.failed", {**request, "detail": detail})
                return {"status": "failed", "packages": list(missing), "message": detail}
            await self.runner.release_idle_container()
            self.runner.task_image = image
            self.installed.update(missing)
            self.store.event(
                run_id,
                "dependency.ready",
                {**request, "image": image, "volume": "harness-" + run_id},
            )
        return {
            "status": "ready",
            "packages": list(requested),
            "installed": list(missing),
            "message": "已切换沙箱镜像，工作区已保留。请重新启动所需进程并执行实际验证。",
        }

    async def before_retry(self, action: ProposedAction, attempts: list[ToolAttempt]) -> str | None:
        if self.environment:
            selected = await self.environment.prepare()
            if selected is not None:
                self.images, self.installed = selected
                return None
        if action.tool_name != "run_command":
            return None
        check = action.arguments.get("verification")
        if not isinstance(check, str) or not check.strip() or not project_check(action):
            return None
        previous = next(
            (
                a
                for a in reversed(attempts)
                if a.result
                and a.result.status in {"succeeded", "failed"}
                and a.action.tool_name == "run_command"
                and a.action.arguments.get("argv") == action.arguments["argv"]
                and a.action.arguments.get("cwd") == action.arguments["cwd"]
            ),
            None,
        )
        if (
            not previous
            or not previous.result
            or not (package := package_for(previous.action, previous.result))
        ):
            return None
        run_id = self.runner.run_id
        history = self.store.events(run_id)
        if package in self.installed:
            # A previous failure in the old image says nothing about the newly installed tool.
            for event in reversed(history):
                if (
                    event.kind == "tool.failed"
                    and event.payload.get("attempt_id") == previous.attempt_id
                ):
                    break
                if (
                    event.kind == "dependency.ready"
                    and event.payload.get("kind") == "explicit"
                    and package in _packages(event)
                ):
                    self.rechecking = str(event.payload["request"])
                    return None
            return f"尚未验证「{check}」。镜像已包含 {recipe_for(package)[0]}，请检查实际错误。"
        if blocked := _blocked(history, [package]):
            reason = "镜像构建失败" if blocked[0] == "failed" else "你已选择跳过安装"
            return f"尚未验证「{check}」。{recipe_for(package)[0]}：{reason}。"
        request = next(
            (
                e.payload
                for e in history
                if e.kind == "dependency.requested"
                and e.payload.get("kind") != "explicit"
                and e.payload.get("package") == package
            ),
            None,
        )
        if request is None:
            request = {
                "request": new_id("dep"),
                "package": package,
                "name": recipe_for(package)[0],
                "check": check,
                "failed_call": previous.tool_call_id,
            }
            self.store.event(run_id, "dependency.requested", dict(request))
        with approval_time():
            if not await wait_for_decision(self.store, run_id, str(request["request"])):
                return f"按你的选择跳过「{check}」：缺少 {request['name']}。"
            self.store.event(run_id, "dependency.building", dict(request))
            try:
                image = await self.images.install(package)
            except (OSError, ValueError, DockerRPCError, TimeoutError) as exc:
                self.store.event(run_id, "dependency.failed", {**request, "detail": str(exc)})
                return f"尚未验证「{check}」：{request['name']} 镜像构建失败。{exc}"
            await self.runner.release_idle_container()
            self.runner.task_image = image
            self.installed.add(package)
            self.rechecking = str(request["request"])
            self.store.event(
                run_id,
                "dependency.ready",
                {**request, "image": image, "volume": "harness-" + run_id},
            )
            return None
