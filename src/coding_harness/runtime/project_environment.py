"""Desktop-only selection of project images at command boundaries."""

from __future__ import annotations

import asyncio
import tarfile
from pathlib import Path

from coding_harness.contracts.errors import CancellationRequested
from coding_harness.contracts.types import ProposedAction, new_id
from coding_harness.core.active_clock import approval_time
from coding_harness.runtime.dependency_images import ImageCache
from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.environment_build import EnvironmentCache
from coding_harness.runtime.environment_live import live_inputs
from coding_harness.runtime.environment_plan import MANIFESTS, EnvironmentPlan
from coding_harness.runtime.environment_source import (
    EnvironmentOptions,
    archive_inputs,
    preferences,
)
from coding_harness.runtime.workspaces import load_snapshot
from coding_harness.state.sqlite import SQLiteStore


async def wait_for_decision(store: SQLiteStore, run_id: str, request: str) -> bool:
    while True:
        if store.read_run(run_id).cancel_requested:
            raise CancellationRequested()
        decision = store.db.execute(
            "SELECT json_extract(data,'$.payload.choice') FROM events WHERE run_id=? "
            "AND json_extract(data,'$.kind')='dependency.decided' "
            "AND json_extract(data,'$.payload.request')=? ORDER BY seq DESC LIMIT 1",
            (run_id, request),
        ).fetchone()
        if decision:
            return bool(decision[0] == "install")
        await asyncio.sleep(0.3)


class ProjectEnvironment:
    def __init__(
        self, store: SQLiteStore, runner: DockerRunner, state: Path, project: str, base: str
    ) -> None:
        self.store, self.runner, self.state = store, runner, state
        self.run_id, self.project, self.base = runner.run_id, project, base
        self.cache = EnvironmentCache(state, base, runner.client)
        self.options = EnvironmentOptions()
        self.files: dict[str, bytes] = {}
        self.active_key = ""
        self.dirty = True
        self.notice = ""
        self.problem = ""

    def capture(self, archive: Path) -> None:
        """Inspect the final imported tar, including inherited, unapplied changes."""
        try:
            self.options = preferences(self.state, self.project)
            if self.options.mode == "auto":
                baseline = load_snapshot(archive.parent / "snapshot")
                if any(e.path in MANIFESTS for e in baseline.exclusions):
                    self.options = EnvironmentOptions(mode="base")
                    self.dirty = False
                    self.active_key = "incomplete"
                    self._failed(ValueError("快照排除了依赖清单或锁文件，已暂停自动构建。"))
                    return
            self.files = archive_inputs(archive, self.options)
            self.dirty = False
            plan = self.options.plan(self.files, self.base, self.project)
        except (ValueError, OSError, tarfile.TarError) as exc:
            self._failed(exc)
            return
        note = ""
        if plan.kind != "base":
            note = (
                f"Desktop sandbox environment: {plan.kind} {plan.runtime}. The first command "
                "can trigger user-approved dependency setup. Commands run offline. Update "
                "the project's dependency files together with their locks when required. "
                "The next command checks the updated environment. Never assume host sync."
            )
        self.store.publish_task_context(
            self.run_id, "environment.detected", note, self._metadata(plan)
        )

    def _metadata(self, plan: EnvironmentPlan) -> dict[str, object]:
        return {
            "key": plan.key,
            "manager": plan.kind,
            "runtime": plan.runtime,
            "files": sorted(self.files if self.options.mode != "auto" else plan.files),
            "packages": list(plan.packages),
            "warning": plan.warning,
        }

    def changed(self, action: ProposedAction) -> None:
        if self.options.mode in {"base", "image"}:
            return
        if action.tool_name in {"run_command", "background_process"}:
            self.dirty = True
        elif action.tool_name in {"edit_file", "create_file", "delete_file"}:
            if self.options.mode != "auto" or action.arguments.get("path") in MANIFESTS:
                self.dirty = True

    def _failed(self, exc: Exception) -> None:
        reason = str(exc) if isinstance(exc, ValueError) else "无法读取或构建项目环境。"
        if self.problem != reason:
            self.store.event(self.run_id, "environment.failed", {"detail": reason})
        self.problem = reason
        self.notice = f"项目环境未就绪，使用基础环境继续。{reason}"

    async def _build(self, plan: EnvironmentPlan) -> str:
        building = asyncio.create_task(self.cache.build(plan))
        try:
            while not building.done():
                if self.store.read_run(self.run_id).cancel_requested:
                    raise CancellationRequested()
                await asyncio.wait({building}, timeout=0.5)
            return building.result()
        finally:
            if not building.done():
                building.cancel()
                await asyncio.gather(building, return_exceptions=True)

    async def _select(self, plan: EnvironmentPlan) -> str:
        meta = self._metadata(plan)
        image = await self.cache.lookup(plan)
        if image is not None and not (plan.kind == "image" and self.options.mode == "devcontainer"):
            self.store.event(self.run_id, "environment.cached", {**meta, "image": image})
            return image
        request = new_id("dep")
        message = (
            "Dev Container 指定了本地镜像，请核对并确认使用 " + str(image)
            if image
            else "任务工作区的依赖尚未缓存。确认后只用清单构建环境，再执行本次命令。"
        )
        if plan.kind == "dockerfile":
            message = "请确认以下项目镜像构建指令。\n" + plan.files["Dockerfile"].decode("utf-8")
        details = {
            **meta,
            "request": request,
            "kind": "environment",
            "package": "environment:" + plan.key,
            "name": f"{plan.kind} {plan.runtime}".strip(),
            "check": message,
        }
        self.store.event(self.run_id, "dependency.requested", details)
        if not await wait_for_decision(self.store, self.run_id, request):
            self.notice = "用户跳过了项目环境准备，本次使用基础环境。"
            self.store.event(self.run_id, "environment.skipped", meta)
            return self.base
        if image:
            return image
        self.store.event(self.run_id, "environment.building", meta)
        return await self._build(plan)

    async def prepare(self) -> tuple[ImageCache, set[str]] | None:
        """Run just before a command, never during a read-only question or pending edit."""
        if self.active_key == "incomplete":
            self.active_key = "invalid"
            return ImageCache(self.state, self.base, self.runner.client, scope=self.project), set()
        if not self.dirty and self.active_key:
            return None
        plan = None
        with approval_time():
            try:
                if self.dirty:
                    if not self.active_key or self.active_key == "invalid":
                        self.options = preferences(self.state, self.project)
                    self.files = await live_inputs(self.runner, self.options, self.files)
                    self.dirty = False
                plan = self.options.plan(self.files, self.base, self.project)
                if plan.key == self.active_key:
                    return None
                if self.active_key:
                    self.store.event(self.run_id, "environment.changed", self._metadata(plan))
                self.notice = self.problem = ""
                self.active_key = plan.key
                image = await self._select(plan)
                if not self.notice and plan.kind != "base":
                    self.notice = f"已载入项目环境 {plan.kind} {plan.runtime}。"
            except (ValueError, OSError, TimeoutError, DockerRPCError) as exc:
                self._failed(exc)
                self.active_key = plan.key if plan else "invalid"
                image = self.base
            # Keep the original one-off verification tools, on top of this exact
            # project's chosen image. They must never replace another project's image.
            extra = ImageCache(self.state, image, self.runner.client, scope=self.project)
            packages: set[str] = set()
            if not self.problem and not (self.notice and image == self.base):
                try:
                    image, packages = await extra.current()
                except (ValueError, OSError, TimeoutError, DockerRPCError):
                    self.store.event(
                        self.run_id, "dependency.cache_error", {"detail": "未载入额外验证工具。"}
                    )
            if image != (self.runner.task_image or self.base):
                await self.runner.release_idle_container()
            self.runner.task_image = image
            self.store.event(
                self.run_id,
                "environment.selected",
                {
                    "key": self.active_key,
                    "image": image,
                    "volume": "harness-" + self.run_id,
                    "packages": sorted(packages),
                    "notice": self.notice,
                },
            )
            return extra, packages
