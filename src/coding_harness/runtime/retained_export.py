"""Recover a frozen patch from a terminal run without replaying tools or editing its source."""

import asyncio
import json
from contextlib import closing
from pathlib import Path

from pydantic import JsonValue

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import ExecutionUncertain
from coding_harness.runtime.diff import RunDiff, read_run_diff
from coding_harness.runtime.docker_cleanup import cleanup_stopped_containers
from coding_harness.runtime.docker_client import DockerCLI, DockerTransport
from coding_harness.runtime.docker_recovery import VOLUME_ATTEMPT_LABEL, DockerReconciler
from coding_harness.runtime.docker_runner import _INSPECT, DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace, export_failure_detail
from coding_harness.runtime.doctor import docker_report
from coding_harness.runtime.export_recovery import preserve_export
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore


async def settled_volume(
    client: DockerTransport, rid: str, owner_attempt: JsonValue, *, helper_id: str | None = None
) -> tuple[tuple[str, str, dict[str, str]], dict[str, dict[str, JsonValue]]]:
    volume, containers = await DockerReconciler(client).volume_inventory(rid)
    if volume[2].get(VOLUME_ATTEMPT_LABEL) != owner_attempt:
        raise ExecutionUncertain("卷与原始创建记录不匹配")
    states: dict[str, dict[str, JsonValue]] = {}
    for cid in containers:
        output = await client.call(["inspect", "--format", _INSPECT, cid], limit=16384)
        if output.returncode or output.truncated:
            raise ExecutionUncertain("无法核实挂载该卷的容器状态")
        record = json.loads(output.stdout)
        labels, state = record["labels"], record["state"]
        if (
            record["id"] != cid
            or labels.get("com.coding-harness.managed") != "true"
            or labels.get("com.coding-harness.run") != rid
            or state.get("Running") is not False
            or state.get("Paused") is not False
            or state.get("Status") not in {"created", "exited"}
        ):
            raise ExecutionUncertain("任务卷仍被运行中或归属不明的容器挂载")
        if cid != helper_id:
            states[cid] = state
    if helper_id is not None and helper_id not in containers:
        raise ExecutionUncertain("只读导出容器已脱离任务卷")
    return volume, states


async def recover_retained_export(state_dir: Path, rid: str) -> RunDiff:
    with (
        run_lock(state_dir / "locks", rid),
        closing(SQLiteStore(state_dir / "state.sqlite3")) as store,
    ):
        run = store.read_run(rid)
        events = store.events(rid)
        if any(e.kind == "workspace.exported" for e in events):
            diff = await read_run_diff(state_dir, rid)
            if run.status in {"COMPLETED", "FAILED", "BUDGET_EXCEEDED", "CANCELLED"}:
                await cleanup_stopped_containers(store, DockerCLI(), rid)
            return diff
        stage = "核对运行和工作区快照"
        try:
            confirmed = run.status == "CANCELLED" and run.cleanup_status == "WORKSPACE_RETAINED"
            if (
                not confirmed and run.status not in {"FAILED", "BUDGET_EXCEEDED"}
            ) or run.execution_mode != "docker":
                raise ValueError("当前运行尚未停稳或不支持重新导出")
            prepared = [e for e in events if e.kind == "workspace.prepared"]
            created = [e for e in events if e.kind == "workspace.volume_created"]
            if len(prepared) != 1 or len(created) != 1:
                raise ValueError("找不到唯一的工作区准备及卷创建记录")
            config = SandboxConfig.model_validate({"image": prepared[0].payload["image_id"]})
            report = await asyncio.to_thread(docker_report, config)
            if report.blockers:
                raise ValueError(", ".join(report.blockers))
            client = DockerCLI()
            workspace = DockerWorkspace(
                DockerRunner(config, report, rid, client, LocalArtifacts(state_dir, rid)),
                state_dir,
                store,
            )
            workspace.reading_cancelled_volume = confirmed
            await workspace._validate_reopen(run, allow_export_intent=True)
            stage = "核对任务卷与后台进程"
            owner = created[0].payload["attempt_id"]
            before = await settled_volume(client, rid, owner)

            async def verify_copy(helper_id: str) -> None:
                if await settled_volume(client, rid, owner, helper_id=helper_id) != before:
                    raise ExecutionUncertain("导出期间卷或挂载容器发生变化")

            intents = [e for e in events if e.kind == "workspace.export_intent"]
            if intents:
                stage = "保留上次导出的临时文件"
                previous = intents[-1].payload["attempt_id"]
                if not isinstance(previous, str):
                    # Preserve the regex error recorded in workspace.reexport_failed.
                    raise TypeError(
                        f"expected string or bytes-like object, got '{type(previous).__name__}'"
                    )
                workspace.export_retry = previous, preserve_export(workspace.root, previous)
            workspace.ready = True
            stage = "重新导出补丁"
            await workspace.export(verify_copy=verify_copy)
            stage = "核验导出的补丁"
            diff = await read_run_diff(state_dir, rid)
            await workspace.cleanup_stopped_containers(rid)
            return diff
        except Exception as exc:
            store.event(
                rid,
                "workspace.reexport_failed",
                {"stage": stage, "detail": export_failure_detail(exc)},
            )
            raise
