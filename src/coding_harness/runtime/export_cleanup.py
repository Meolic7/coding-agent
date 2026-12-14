"""Retire a detached Docker workspace only after verifying its durable replacement."""

import asyncio
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Event, Run, RunStatus, content_hash, utc_now
from coding_harness.runtime.docker_cleanup import (
    CleanupBlocked,
    CleanupPlan,
    CleanupReceipt,
    _validate_run,
    _volume_creation_attempt,
)
from coding_harness.runtime.docker_client import DockerTransport
from coding_harness.runtime.docker_recovery import VOLUME_ATTEMPT_LABEL, DockerReconciler
from coding_harness.runtime.docker_runner import VOLUME_LAYOUT_LABEL
from coding_harness.runtime.frozen_export import frozen_export_receipt


@dataclass(frozen=True)
class Retention:
    containers: bool
    volume: bool
    reason: str
    attempt: str | None


UNVERIFIED = Retention(False, False, "任务记录无法核验", None)


def export_policy(
    store: StateStore, run: Run, events: list[Event], *, grader: bool = False
) -> Retention:
    """Cheap preview based on run evidence. Removal also requires a byte-for-byte check."""
    rid = run.run_id
    if (
        not re.fullmatch(r"run_[a-f0-9]{32}", rid)
        or run.purpose != ("grader" if grader else "agent")
        or run.approval_checkpoint is not None
        or run.cleanup_status in {"INCOMPLETE", "CLEANED"}
        or any(
            e.run_id != rid or e.seq != i or e.kind == "workspace.cleaned"
            for i, e in enumerate(events, 1)
        )
    ):
        return UNVERIFIED
    attempt = _volume_creation_attempt(rid, events)
    try:
        _validate_run(run, store.attempts(rid), events)
    except CleanupBlocked:
        return Retention(False, False, "任务未结束或仍需恢复", attempt)
    if run.status != RunStatus.COMPLETED:
        return Retention(True, False, "未成功完成，保留工作区供恢复", attempt)
    (terminal,) = [e for e in events if e.kind == "run.completed"]
    if (
        not attempt
        or run.cancel_requested
        or run.error
        or terminal.payload.get("status") != "COMPLETED"
        or not run.created_at <= terminal.timestamp <= utc_now()
    ):
        return UNVERIFIED
    (created,) = [e for e in events if e.kind == "workspace.volume_created"]
    (prepared,) = [e for e in events if e.kind == "workspace.prepared"]
    (exported,) = [e for e in events if e.kind == "workspace.exported"]
    if (
        not created.seq < prepared.seq < exported.seq < terminal.seq
        or prepared.payload.get("volume_name") != f"harness-{rid}"
        or exported.payload.get("complete") is not True
        or exported.payload.get("reasons") != []
    ):
        return Retention(True, False, "补丁未完整导出", attempt)
    return Retention(True, True, "补丁已完整导出，续聊无需旧卷", attempt)


def verify_export(root: Path, events: list[Event], project_id: str) -> str:
    """Also verifies every unchanged, replaced and newly exported file and the rendered diff."""
    prepared = next(e.payload for e in events if e.kind == "workspace.prepared")
    exported = next(e.payload for e in events if e.kind == "workspace.exported")
    receipt = frozen_export_receipt(root)
    if (
        receipt["snapshot_id"] != prepared.get("snapshot_id")
        or receipt["manifest_hash"] != prepared.get("manifest_hash")
        or receipt["project_id"] != project_id
        or receipt["changeset_hash"] != exported.get("changeset_hash")
    ):
        raise CleanupBlocked("CLEANUP_EXPORT_MISMATCH")
    return receipt["patch_hash"]


async def _detached(
    client: DockerTransport, observer: DockerReconciler, rid: str, attempt: str
) -> str:
    # Constant number of calls even for very long runs. A stopped container still counts
    # as a mount. This path never removes a container to make a volume eligible.
    volume, mounted = await observer.volume_inventory(rid)
    labels = volume[2]
    if (
        mounted
        or labels.get(VOLUME_ATTEMPT_LABEL) != attempt
        or labels.get(VOLUME_LAYOUT_LABEL) != "project"
        or any(not k.startswith("com.coding-harness.") for k in labels)
    ):
        raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")
    remaining = await client.call(
        [
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"label=com.coding-harness.run={rid}",
            "--format",
            "{{.ID}}",
        ],
        limit=4096,
    )
    if remaining.returncode or remaining.truncated or remaining.stdout.strip():
        raise CleanupBlocked("CLEANUP_RESOURCES_UNVERIFIED")
    return content_hash(json.dumps(volume, sort_keys=True))


async def _retire(
    store: StateStore, client: DockerTransport, root: Path, rid: str, grader_project_id: str | None
) -> bool:
    run = store.read_run(rid)
    if run.run_id != rid or run.status != RunStatus.COMPLETED or run.cleanup_status == "CLEANED":
        return False
    events = store.events(rid)
    policy = export_policy(store, run, events, grader=grader_project_id is not None)
    if not policy.volume or not policy.attempt:
        raise CleanupBlocked("CLEANUP_EXPORT_NOT_SETTLED")
    project_id = (
        grader_project_id
        if grader_project_id is not None
        else store.read_session(run.session_id).project_id
    )
    observer = DockerReconciler(client)
    before = await _detached(client, observer, rid, policy.attempt)
    started = [e for e in events if e.kind == "workspace.cleanup_started"]
    plan = CleanupPlan(volume_hash=before, execution_ids=[])
    if started and (len(started) != 1 or CleanupPlan.model_validate(started[0].payload) != plan):
        raise CleanupBlocked("CLEANUP_RESOURCES_CHANGED")
    patch_hash = await asyncio.to_thread(verify_export, root, events, project_id)
    if not started:
        store.event(rid, "workspace.cleanup_started", plan.model_dump(mode="json"))
    if (
        await _detached(client, observer, rid, policy.attempt) != before
        or store.read_run(rid) != run
    ):
        raise CleanupBlocked("CLEANUP_RESOURCES_CHANGED")
    name = f"harness-{rid}"
    result = await client.call(["volume", "rm", name], limit=4096)
    if result.returncode or result.truncated or await observer.workspace_presence(rid) != "MISSING":
        raise CleanupBlocked("CLEANUP_VOLUME_REMOVAL_UNCONFIRMED")
    receipt = CleanupReceipt(run_id=rid, workspace="REMOVED")
    store.record_cleanup(
        run,
        {
            **receipt.model_dump(mode="json"),
            "volume_name": name,
            "patch_hash": patch_hash,
        },
    )
    return True


async def retire_exported_volume(
    store: StateStore,
    client: DockerTransport,
    root: Path,
    rid: str,
    *,
    grader_project_id: str | None = None,
) -> bool:
    """Caller holds the run lock. Cleanup cannot change the outcome of a completed run."""
    try:
        async with asyncio.timeout(60):
            return await _retire(store, client, root, rid, grader_project_id)
    except Exception as exc:
        code = str(exc) if isinstance(exc, CleanupBlocked) else "CLEANUP_UNCONFIRMED"
        # A failed audit write must not erase an already committed model result.
        with suppress(Exception):
            store.event(rid, "workspace.cleanup_blocked", {"error_code": code})
        return False
