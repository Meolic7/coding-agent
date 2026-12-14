"""Local Docker inventory. Never accept a Docker command or endpoint from the WebView."""

import asyncio
import json
import os
import re
from dataclasses import dataclass
from itertools import batched
from typing import Any

from coding_harness.runtime.docker_client import DockerCLI

type Row = dict[str, Any]
PREFIX = "com.coding-harness."
RUN = re.compile(r"run_[0-9a-f]{32}")
ATTEMPT = re.compile(r"attempt_[0-9a-f]{32}")
CID = re.compile(r"[0-9a-f]{64}")
VOLUME = re.compile(r"harness-run_[0-9a-f]{32}")
_STOPPED = {"created", "exited"}
_LOCAL = {
    "npipe:////./pipe/dockerDesktopLinuxEngine",
    "npipe:////./pipe/docker_engine",
    "unix:///var/run/docker.sock",
}
_TYPES = {
    "Images": "image",
    "Local Volumes": "volume",
    "Containers": "container",
    "Build Cache": "cache",
}


class Unavailable(ValueError):
    """Fail closed without putting CLI stderr, configuration or labels in the UI."""


def byte_size(value: str) -> int | None:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kKMGT]?)B", value.partition(" (")[0])
    if not match:
        return None
    unit = " KMGT".index(match[2].upper() or " ")
    return round(float(match[1]) * 1000.0**unit)


def image_group(repo: str) -> str:
    if repo.startswith(
        (
            "swebench/",
            "pi-swebench-",
            "lite-solver-",
            "harness-verified",
            "harness-crossrepo-",
            "coding-harness-benchmark",
        )
    ) or re.match(r"lite\d+-pair-", repo):
        return "SWE-bench"
    return "开发环境" if repo.startswith("coding-harness-") else ""


def volume_identity(row: Row) -> tuple[str, str] | None:
    labels = row.get("Labels") or {}
    rid, attempt = labels.get(PREFIX + "run", ""), labels.get(PREFIX + "volume-attempt", "")
    if (
        RUN.fullmatch(rid)
        and ATTEMPT.fullmatch(attempt)
        and row["Name"] == f"harness-{rid}"
        and row["Driver"] == row["Scope"] == "local"
        and not row["Options"]
        and row["CreatedAt"]
        and labels.get(PREFIX + "managed") == "true"
        and labels.get(PREFIX + "workspace-layout") == "project"
        and all(key.startswith(PREFIX) for key in labels)
    ):
        return rid, attempt
    return None


def container_owner(row: Row) -> str | None:
    """Verify the task's labels and actual workspace mount, not just its display name."""
    labels = row["Config"].get("Labels") or {}
    rid, attempt = labels.get(PREFIX + "run", ""), labels.get(PREFIX + "attempt", "")
    mounts = row["Mounts"]
    if (
        RUN.fullmatch(rid)
        and ATTEMPT.fullmatch(attempt)
        and labels.get(PREFIX + "managed") == "true"
        and labels.get(PREFIX + "worker-protocol")
        and row["Name"] == f"/harness-{attempt}"
        and len(mounts) == 1
        and mounts[0]["Type"] == "volume"
        and mounts[0]["Name"] == f"harness-{rid}"
        and mounts[0]["Destination"] == "/workspace"
        and row["HostConfig"]["NetworkMode"] == "none"
        and not any(key.startswith("com.docker.compose.") for key in labels)
    ):
        return str(rid)
    return None


def stopped(row: Row) -> bool:
    state = row["State"]
    return (
        state["Status"] in _STOPPED
        and not state["Running"]
        and not state["Restarting"]
        and not state["Paused"]
        and row["HostConfig"]["RestartPolicy"]["Name"] in ("", "no")
    )


@dataclass
class Inventory:
    engine: tuple[str, str]
    volumes: dict[str, Row]
    detached: set[str]
    containers: dict[str, Row]
    totals: list[Row]
    images: list[Row]
    sizes: dict[str, int | None]


class LocalDocker:
    def __init__(self) -> None:
        self.cli = DockerCLI()
        self.endpoint = ""

    async def call(self, *args: str, timeout_seconds: int = 15) -> str:
        prefix = ["--host", self.endpoint] if self.endpoint else []
        try:
            output = await self.cli.call(
                [*prefix, *args], limit=2 << 20, timeout_seconds=timeout_seconds
            )
            if output.returncode or output.truncated:
                raise Unavailable("Docker 未确认操作或返回不完整，请检查 Docker Desktop 后刷新。")
            return output.stdout.decode("utf-8").strip()
        except (TimeoutError, OSError, UnicodeError) as exc:
            raise Unavailable("无法读取本机 Docker，请检查 Docker Desktop 后重试。") from exc

    async def connect(self) -> tuple[str, str]:
        self.endpoint = ""
        if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
            raise Unavailable("检测到 Docker 连接覆盖设置。请使用本机默认 Docker 上下文。")
        endpoint = await self.call("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        if endpoint not in _LOCAL:
            raise Unavailable("沙箱管理仅支持本机 Docker Desktop 的 Linux 引擎。")
        self.endpoint = endpoint
        info = await self.call("info", "--format", "{{.OSType}} {{.ID}}")
        if not re.fullmatch(r"linux [\w:-]+", info):
            raise Unavailable("请切换至本机 Docker Linux 引擎。")
        return endpoint, info

    async def inspect(self, kind: str, names: list[str]) -> dict[str, Row]:
        rows: dict[str, Row] = {}
        volume = kind == "volume"
        matcher = VOLUME if volume else CID
        if any(not matcher.fullmatch(name) for name in names):
            raise Unavailable("Docker 资源标识无效。")
        for batch in batched(names, 180 if volume else 24):
            command = ("volume", "inspect") if volume else ("inspect", "--type=container")
            for row in json.loads(await self.call(*command, *batch)):
                if not volume:
                    # Discard env, log paths and host settings outside the ownership checks.
                    row = {
                        **{k: row[k] for k in ("Id", "Name", "Created", "Image", "Mounts")},
                        "Config": {k: row["Config"][k] for k in ("Image", "Labels")},
                        "HostConfig": {
                            k: row["HostConfig"][k] for k in ("NetworkMode", "RestartPolicy")
                        },
                        "State": {
                            k: row["State"][k]
                            for k in (
                                "Status",
                                "Running",
                                "Paused",
                                "Restarting",
                                "FinishedAt",
                                "StartedAt",
                            )
                        },
                    }
                rows[row["Name" if volume else "Id"]] = row
        if set(rows) != set(names):
            raise Unavailable("资源已变化，请刷新后重试。")
        return rows

    async def inventory(self, details: bool) -> Inventory:
        engine = await self.connect()
        ids = await self.call(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            "name=^/harness-attempt_",
            "--filter",
            r"name=^/sweb\.eval\.",
        )
        label = f"label={PREFIX}managed=true"
        names = await self.call("volume", "ls", "-q", "--filter", label)
        volumes = await self.inspect(
            "volume", [n for n in names.splitlines() if VOLUME.fullmatch(n)]
        )
        detached = await self.call(
            "volume", "ls", "-q", "--filter", label, "--filter", "dangling=true"
        )
        containers = await self.inspect("container", ids.splitlines())
        inv = Inventory(engine, volumes, set(detached.splitlines()), containers, [], [], {})
        if details:
            try:
                totals, detail = await asyncio.gather(
                    self.call("system", "df", "--format", "{{json .}}", timeout_seconds=50),
                    self.call("system", "df", "-v", "--format", "{{json .}}", timeout_seconds=50),
                )
                stats = json.loads(detail)
                for key, field in (("Volumes", "Name"), ("Containers", "Names")):
                    for r in stats.get(key) or []:
                        inv.sizes[r[field]] = byte_size(r["Size"])
                inv.images = [r for r in stats.get("Images") or [] if image_group(r["Repository"])]
                for row in map(json.loads, totals.splitlines()):
                    if row["Type"] in _TYPES:
                        inv.totals.append(
                            dict(
                                kind=_TYPES[row["Type"]],
                                count=int(row["TotalCount"]),
                                size=byte_size(row["Size"]),
                            )
                        )
            except (ValueError, TypeError, KeyError):
                inv.totals = []
        return inv

    async def remove_container(self, expected: Row) -> bool:
        cid: str = expected["Id"]
        current = (await self.inspect("container", [cid]))[cid]
        if current != expected or not stopped(current):
            return False
        return (await self.call("rm", cid)) == cid

    async def remove_evaluation_volume(self, expected: Row) -> bool:
        name: str = expected["Name"]
        current = (await self.inspect("volume", [name]))[name]
        if current != expected or not volume_identity(current):
            return False
        if await self.call("ps", "-aq", "--filter", f"volume={name}"):
            return False
        # No --force: Docker also rejects a mount made after this check.
        return (await self.call("volume", "rm", name)) == name
