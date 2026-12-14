"""Preview and retire only individually verified resources on this PC."""

import asyncio
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Any

from desktop_retention import retention, retire_volume
from sandbox_docker import (
    CID,
    RUN,
    Inventory,
    LocalDocker,
    Row,
    Unavailable,
    byte_size,
    container_owner,
    image_group,
    stopped,
    volume_identity,
)

from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.state.locks import run_lock

REPORTS = Path(__file__).resolve().parents[1] / "evals" / "swebench"
DESKTOP = "桌面任务"
BENCH = "SWE-bench"
LOCAL_EVAL = "本地代码评测"
UNKNOWN = "归属待核实"
PROTECTED = "找不到对应的本机任务或评测记录"
ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error, DockerRPCError, TimeoutError)


def _graded(value: Any, local: bool) -> Iterator[str]:
    if isinstance(value, list):
        for item in value:
            yield from _graded(item, local)
    if isinstance(value, dict):
        rid = value.get("run_id")
        if (
            isinstance(rid, str)
            and RUN.fullmatch(rid)
            and (
                (isinstance(value.get("passed"), bool) and value.get("checks"))
                if local
                else value.get("stop") in {"COMPLETED", "stop"}
                and value.get("result") in {"resolved", "unresolved", "empty", "patch_apply_failed"}
            )
            and CID.fullmatch(str(value.get("patch_sha256", "")))
        ):
            yield rid
        for item in value.values():
            yield from _graded(item, local)


def published_runs() -> dict[str, str]:
    """Shipped scorecards only. Never scan a user's project for possible cleanup authority."""
    runs: dict[str, str] = {}
    local = REPORTS.parent / "symbol_search" / "results.json"
    for path in [*REPORTS.glob("lite-*.json"), local]:
        try:
            if path.is_symlink() or path.stat().st_size > 8 << 20:
                continue
            scorecard = json.loads(path.read_text(encoding="utf-8-sig"))
            for rid in _graded(scorecard, path == local):
                runs[rid] = LOCAL_EVAL if path == local else BENCH
        except (OSError, ValueError, RecursionError):
            continue
    return runs


@dataclass(frozen=True)
class Target:
    kind: str
    rid: str
    group: str
    resource: Row
    volume: Row


@dataclass
class Plan:
    token: str
    created: float
    engine: tuple[str, str]
    eligible: dict[str, Target]


def classify(state: Path, inv: Inventory) -> tuple[Plan, list[Row]]:
    desktop = retention(state, {name.removeprefix("harness-") for name in inv.volumes})
    graded = published_runs()
    plan = Plan(secrets.token_hex(16), time.monotonic(), inv.engine, {})
    items: list[Row] = []
    owners: dict[str, tuple[str, bool, bool, str]] = {}
    for name, v in inv.volumes.items():
        identity = volume_identity(v)
        rid = name.removeprefix("harness-")
        group, containers, allowed, reason = UNKNOWN, False, False, PROTECTED
        if not identity:
            reason = "工作卷标签或存储驱动不符合要求"
        elif rid in desktop:
            policy = desktop[rid]
            group = DESKTOP
            if identity[1] != policy.attempt:
                reason = "无法确认工作卷创建记录"
            else:
                containers, allowed, reason = policy.containers, policy.volume, policy.reason
        elif rid in graded:
            group, containers, allowed, reason = graded[rid], True, True, "已记录评分与补丁摘要"
        owners[rid] = (group, containers, allowed, reason)
        linked = name not in inv.detached
        if linked:
            allowed, reason = False, "仍有关联容器，移除后请重新核对"
        if allowed:
            plan.eligible[name] = Target("volume", rid, group, v, v)
        items.append(
            dict(
                key=name,
                kind="volume",
                name=name,
                group=group,
                size=inv.sizes.get(name),
                state="已挂载" if linked else "未挂载",
                reason=reason,
                eligible=allowed,
            )
        )
    for cid, c in inv.containers.items():
        name = c["Name"].removeprefix("/")
        rid = container_owner(c) or ""
        group, allowed, _, reason = owners.get(rid, (UNKNOWN, False, False, PROTECTED))
        if name.startswith("sweb.eval."):
            group, reason = BENCH, "评分容器缺少本机任务归属凭据"
        if not stopped(c):
            allowed, reason = False, "运行中或配置了自动重启"
        if allowed:
            reason = "任务已结束，工作卷单独保留"
            plan.eligible[cid] = Target("container", rid, group, c, inv.volumes[f"harness-{rid}"])
        status = {
            "created": "未启动",
            "exited": "已退出",
            "running": "运行中",
            "paused": "已暂停",
        }.get(c["State"]["Status"], "其他状态")
        items.append(
            dict(
                key=cid,
                kind="container",
                name=name,
                group=group,
                size=inv.sizes.get(name),
                state=status,
                reason=reason,
                eligible=allowed,
            )
        )
    for image in inv.images:
        name = f"{image['Repository']}:{image['Tag']}"
        items.append(
            dict(
                key="image:" + name,
                kind="image",
                name=name,
                group=image_group(image["Repository"]),
                size=byte_size(image["Size"]),
                state=f"{image['Containers']} 个关联容器",
                reason="含共享层，保留以供复用",
                eligible=False,
            )
        )
    items.sort(key=lambda item: (not item["eligible"], item["kind"], item["group"], item["name"]))
    return plan, items


async def _retire(state: Path, docker: LocalDocker, target: Target) -> bool:
    rid = target.rid
    if target.group == DESKTOP and target.kind == "volume":
        return await retire_volume(state, rid, docker.endpoint)
    if target.group in {BENCH, LOCAL_EVAL} and target.kind == "volume":
        return await docker.remove_evaluation_volume(target.resource)
    with run_lock(state / "locks", rid):
        if target.group == DESKTOP:
            current = retention(state, {rid}).get(rid)
            if not current or not current.containers:
                return False
        return await docker.remove_container(target.resource)


class SandboxManager:
    """The browser can select a subset of a short-lived plan. It cannot name new targets."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.preference = state / "desktop-sandbox.json"
        self.plan: Plan | None = None
        self.lock = Lock()
        self.maintenance = Lock()
        self.closing = Event()
        self.last = ""

    @property
    def auto(self) -> bool:
        try:
            value = json.loads(self.preference.read_text(encoding="utf-8"))
            return isinstance(value, dict) and value.get("auto") is True
        except (OSError, ValueError):
            return False

    def _set_auto(self, enabled: object) -> Row:
        if type(enabled) is not bool:
            raise ValueError("请选择是否开启自动清理。")
        self.state.mkdir(parents=True, exist_ok=True)
        temp = self.state / f"desktop-sandbox-{secrets.token_hex(8)}.tmp"
        try:
            temp.write_text(json.dumps({"auto": enabled}), encoding="utf-8")
            os.replace(temp, self.preference)
        finally:
            temp.unlink(missing_ok=True)
        return dict(ok=True, auto=enabled)

    def request(self, action: str, payload: Row) -> Row:
        if action == "sandbox_auto":
            return self._set_auto(payload.get("enabled"))
        if not self.lock.acquire(blocking=False):
            raise ValueError("沙箱管理正在处理，请稍后刷新。")
        try:
            if action == "sandbox_scan":
                self.plan = None
                return dict(ok=True, sandbox=asyncio.run(self._preview()))
            if action != "sandbox_clean":
                raise ValueError("未知沙箱操作。")
            plan, self.plan = self.plan, None
            keys = payload.get("keys")
            if (
                not plan
                or plan.token != payload.get("token")
                or time.monotonic() - plan.created > 600
                or not isinstance(keys, list)
                or not keys
                or len(keys) > len(plan.eligible)
                or any(not isinstance(k, str) or k not in plan.eligible for k in keys)
                or len(set(keys)) != len(keys)
            ):
                raise ValueError("清单已过期或包含受保护资源，请刷新后重新选择。")
            if not self.maintenance.acquire(blocking=False):
                raise ValueError("启动清理尚未结束，请稍后刷新。")
            try:
                return asyncio.run(self._clean(plan, keys))
            finally:
                self.maintenance.release()
        finally:
            self.lock.release()

    async def _preview(self) -> Row:
        try:
            inventory = await LocalDocker().inventory(True)
            self.plan, items = classify(self.state, inventory)
        except ERRORS as exc:
            message = (
                str(exc)
                if isinstance(exc, Unavailable)
                else "资源或运行记录无法核验，请检查 Docker 并刷新。"
            )
            return dict(token="", auto=self.auto, totals=[], items=[], notice=message)
        notice = (
            "启动清理中。关闭自动清理后将在当前项结束时停止。"
            if self.maintenance.locked()
            else self.last
        )
        if not inventory.totals:
            notice += " 磁盘统计暂不可用，部分资源大小未知。"
        return dict(
            token=self.plan.token,
            auto=self.auto,
            totals=inventory.totals,
            items=items,
            notice=notice.strip(),
        )

    async def _clean(self, plan: Plan, keys: list[str], *, automatic: bool = False) -> Row:
        docker = LocalDocker()
        current, _ = classify(self.state, await docker.inventory(False))
        if current.engine != plan.engine:
            raise ValueError("Docker 引擎已变化，请重新核对清单。")
        removed = 0
        for key in keys:
            if automatic and (self.closing.is_set() or not self.auto):
                return dict(
                    removed=removed,
                    skipped=len(keys) - removed,
                    message=f"已停止，清理了 {removed} 项。",
                )
            target = plan.eligible[key]
            if current.eligible.get(key) != target:
                continue
            try:
                if await _retire(self.state, docker, target):
                    removed += 1
            except ERRORS:
                continue
        skipped = len(keys) - removed
        message = f"已清理 {removed} 项。"
        if skipped:
            message += f"有 {skipped} 项状态已变化或未能核实清理结果，请查看刷新后的清单。"
        return dict(ok=True, removed=removed, skipped=skipped, message=message)

    def startup(self) -> None:
        if not self.auto or not self.maintenance.acquire(blocking=False):
            return
        try:
            plan, _ = classify(self.state, asyncio.run(LocalDocker().inventory(False)))
            keys = [k for k, t in plan.eligible.items() if t.group == DESKTOP]
            if keys and self.auto and not self.closing.is_set():
                self.last = (
                    "本次启动清理 · "
                    + asyncio.run(self._clean(plan, keys, automatic=True))["message"]
                )
        except ERRORS:
            self.last = "启动时未能核实资源，请手动刷新。"
        finally:
            self.maintenance.release()
