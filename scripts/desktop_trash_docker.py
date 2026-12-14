"""Remove only the stopped Docker resources proven to belong to a trashed session."""

import json
import re

from sandbox_docker import (
    PREFIX,
    RUN,
    LocalDocker,
    Row,
    Unavailable,
    container_owner,
    stopped,
    volume_identity,
)

from coding_harness.contracts.types import Event, ExecutionIdentity, RunStatus, content_hash
from coding_harness.runtime.docker_cleanup import CleanupPlan, _volume_creation_attempt
from coding_harness.runtime.docker_client import DockerRPCError
from coding_harness.state.sqlite import SQLiteStore

_BUSY = "沙箱仍在运行、被占用或归属无法核实。请在沙箱管理中检查后重试。"
_CHANGED = "沙箱资源已发生变化，请检查后重试。"


def _container_matches(row: Row, rid: str, known: list[ExecutionIdentity]) -> bool:
    # Global skills can add a second, read-only mount of the very same volume.
    mounts = row["Mounts"]
    if len(mounts) == 2:
        library = [
            m
            for m in mounts
            if m["Destination"] == "/coding-agent"
            and m["Type"] == "volume"
            and m["Name"] == f"harness-{rid}"
            and m["RW"] is False
        ]
        if len(library) != 1:
            return False
        row = {**row, "Mounts": [m for m in mounts if m != library[0]]}
    return (
        container_owner(row) == rid
        and stopped(row)
        and any(
            identity.run_id == rid
            and identity.backend == "docker"
            and identity.execution_id == row["Id"]
            and identity.container_name == row["Name"][1:]
            and identity.attempt_id == row["Config"]["Labels"][PREFIX + "attempt"]
            for identity in known
        )
    )


def _pending(
    store: SQLiteStore, run_ids: list[str]
) -> tuple[dict[str, list[Event]], dict[str, str]]:
    pending = {}
    clones: dict[str, str] = {}
    sessions = set()
    for rid in run_ids:
        run = store.read_run(rid)
        sessions.add(run.session_id)
        if (
            not RUN.fullmatch(rid)
            or rid != run.run_id
            or run.purpose != "agent"
            or len(sessions) != 1
            or not store.read_session(run.session_id).deleted_at
            or run.status in {RunStatus.CREATED, RunStatus.RUNNING, RunStatus.WAITING_APPROVAL}
        ):
            raise Unavailable(_BUSY)
        if run.execution_mode != "docker":
            continue
        events = store.events(rid)
        if any(e.run_id != rid or e.seq != i for i, e in enumerate(events, 1)):
            raise Unavailable(_BUSY)
        for e in events:
            if (
                e.kind not in {"subagent.started", "subagent.closed"}
                or e.payload.get("role") != "implementer"
            ):
                continue
            helper = str(e.payload.get("helper_id"))
            if not re.fullmatch("helper_[0-9a-f]{32}", helper):
                raise Unavailable(_BUSY)
            child = "run_" + helper[7:]
            if e.kind == "subagent.closed":
                if clones.pop(child, None) != rid:
                    raise Unavailable(_BUSY)
            elif (
                child in clones
                or store.db.execute("SELECT 1 FROM runs WHERE run_id=?", (child,)).fetchone()
            ):
                raise Unavailable(_BUSY)
            else:
                clones[child] = rid
        receipts = [e.payload for e in events if e.kind == "workspace.cleaned"]
        if run.cleanup_status == "CLEANED" or receipts:
            if (
                run.cleanup_status != "CLEANED"
                or len(receipts) != 1
                or receipts[0].get("volume_name") != f"harness-{rid}"
                or receipts[0].get("run_id") != rid
            ):
                raise Unavailable(_BUSY)
            continue
        if any(e.kind.startswith("workspace.") for e in events) or run.cleanup_status in {
            "INCOMPLETE",
            "WORKSPACE_RETAINED",
        }:
            pending[rid] = events
    return pending, clones


async def _detached_clone(docker: LocalDocker, child: str, parent: str) -> Row | None:
    """Implementer workspace names derive from the persisted helper ID, not a run attempt."""
    name = f"harness-{child}"
    listed = await docker.call("volume", "ls", "-q", "--filter", f"name=^{name}$")
    if not listed:
        return None
    if listed != name:
        raise Unavailable(_BUSY)
    row = (await docker.inspect("volume", [name]))[name]
    if (
        row["Driver"] != "local"
        or row["Scope"] != "local"
        or row["Options"]
        or not row["CreatedAt"]
        or row["Labels"]
        != {
            PREFIX + "run": child,
            PREFIX + "parent": parent,
            PREFIX + "managed": "true",
            PREFIX + "workspace-layout": "project",
        }
        or await docker.call("ps", "-aq", "--filter", f"volume={name}")
    ):
        raise Unavailable(_BUSY)
    return row


async def _inspect_run(
    docker: LocalDocker, store: SQLiteStore, rid: str, events: list[Event]
) -> tuple[list[Row], Row | None]:
    name = f"harness-{rid}"
    listed = await docker.call("volume", "ls", "-q", "--filter", f"name=^{name}$")
    containers = await docker.call(
        "ps", "-aq", "--no-trunc", "--filter", f"label={PREFIX}run={rid}"
    )
    if not listed and not containers:
        return [], None  # A previous purge may have succeeded before a process interruption.
    if listed != name:
        raise Unavailable(_BUSY)
    volume = (await docker.inspect("volume", [name]))[name]
    attempt = _volume_creation_attempt(rid, events)
    if (
        not attempt
        or volume_identity(volume) != (rid, attempt)
        or PREFIX + "parent" in volume["Labels"]
    ):
        raise Unavailable(_BUSY)
    mounted = await docker.call("ps", "-aq", "--no-trunc", "--filter", f"volume={name}")
    if set(containers.splitlines()) != set(mounted.splitlines()):
        raise Unavailable(_BUSY)
    # An interrupted runtime cleanup has already pinned the creation time and labels.
    for event in events:
        if event.kind == "workspace.cleanup_started":
            plan = CleanupPlan.model_validate(event.payload)
            key = (name, volume["CreatedAt"], volume["Labels"])
            if plan.volume_hash != content_hash(json.dumps(key, sort_keys=True)) or set(
                mounted.splitlines()
            ) - set(plan.execution_ids):
                raise Unavailable(_CHANGED)
    if not containers:
        return [], volume
    known = [
        ExecutionIdentity.model_validate(e.payload)
        for e in events
        if e.kind == "workspace.execution_created"
    ]
    known.extend(
        t.execution_identity
        for t in store.attempts(rid)
        if t.run_id == rid
        and t.execution_identity
        and t.attempt_id == t.execution_identity.attempt_id
    )
    rows = await docker.inspect("container", containers.splitlines())
    if not all(_container_matches(row, rid, known) for row in rows.values()):
        raise Unavailable(_BUSY)
    return list(rows.values()), volume


async def cleanup_session_docker(store: SQLiteStore, run_ids: list[str]) -> None:
    """Caller holds run locks and keeps all ownership records until this returns."""
    try:
        pending, clones = _pending(store, run_ids)
        if not pending and not clones:
            return
        docker = LocalDocker()
        await docker.connect()
        # Preflight the entire session before the first destructive operation. Each
        # removal then checks identity and mounts again and never forces deletion.
        plans = [await _inspect_run(docker, store, rid, events) for rid, events in pending.items()]
        copies = {child: await _detached_clone(docker, child, rid) for child, rid in clones.items()}
        for child, copy in copies.items():
            if copy and (
                await _detached_clone(docker, child, clones[child]) != copy
                or await docker.call("volume", "rm", copy["Name"]) != copy["Name"]
            ):
                raise Unavailable(_CHANGED)
        for containers, volume in plans:
            for container in containers:
                if not await docker.remove_container(container):
                    raise Unavailable(_CHANGED)
            if volume and not await docker.remove_evaluation_volume(volume):
                raise Unavailable(_CHANGED)
    except Unavailable:
        raise
    except (OSError, DockerRPCError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("无法确认 Docker 沙箱已清理，请检查 Docker Desktop 后重试。") from exc
