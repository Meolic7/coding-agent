"""Retire explicitly chosen, settled Docker resources while preserving run history."""

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    Contract,
    Event,
    ExecutionIdentity,
    Run,
    RunCancellation,
    RunStatus,
    ToolAttempt,
    content_hash,
)
from coding_harness.runtime.docker_client import DockerRPCError, DockerTransport
from coding_harness.runtime.docker_recovery import (
    VOLUME_ATTEMPT_LABEL,
    DockerReconciler,
    ObservationUnavailable,
)
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore

_SETTLED = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED, RunStatus.CANCELLED}
_SHA256 = r"^[a-f0-9]{64}$"
type Digest = Annotated[str, Field(pattern=_SHA256)]


class CleanupBlocked(ValueError):
    """Fixed diagnostics for cleanup whose safety or completion could not be verified."""


class CleanupPlan(Contract):
    volume_hash: Digest | None
    execution_ids: list[Digest] = Field(max_length=512)


class CleanupReceipt(Contract):
    run_id: str
    status: Literal["CLEANED"] = "CLEANED"
    removed_executions: list[str] = Field(default_factory=list)
    workspace: Literal["REMOVED", "ABSENT", "ALREADY_CLEANED"]


@dataclass(frozen=True)
class ObservedResources:
    volume_hash: str | None
    executions: tuple[ExecutionIdentity, ...]

    @property
    def execution_ids(self) -> set[str]:
        return {identity.execution_id for identity in self.executions}


def _validate_run(run: Run, attempts: list[ToolAttempt], events: list[Event]) -> None:
    if run.execution_mode != "docker":
        raise CleanupBlocked("CLEANUP_NOT_DOCKER")
    if run.status not in _SETTLED or run.cleanup_status == "INCOMPLETE":
        raise CleanupBlocked("CLEANUP_RUN_UNSETTLED")
    if run.status == RunStatus.CANCELLED:
        proof = [event for event in events if event.kind == "cancel.observed"]
        if not proof or not run.cancel_requested:
            raise CleanupBlocked("CLEANUP_CANCELLATION_UNVERIFIED")
        observed = RunCancellation.model_validate(proof[-1].payload)
        if (
            observed.run_id != run.run_id
            or not observed.stopped
            or observed.blockers
            or any(not item.stopped for item in observed.executions)
        ):
            raise CleanupBlocked("CLEANUP_CANCELLATION_UNVERIFIED")
    elif any(attempt.result is None or attempt.status == "UNKNOWN" for attempt in attempts):
        raise CleanupBlocked("CLEANUP_RUN_UNSETTLED")


def _volume_creation_attempt(run_id: str, events: list[Event]) -> str | None:
    name = f"harness-{run_id}"
    intents = [event for event in events if event.kind == "workspace.prepare_intent"]
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    created = [event for event in events if event.kind == "workspace.volume_created"]
    if len(intents) != 1 or intents[0].payload.get("volume_name") != name:
        raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")
    intent = intents[0]
    if created:
        attempt = intent.payload.get("attempt_id")
        if (
            len(created) != 1
            or intent.seq >= created[0].seq
            or created[0].payload.get("volume_name") != name
            or created[0].payload.get("attempt_id") != attempt
            or not isinstance(attempt, str)
            or re.fullmatch(r"attempt_[a-f0-9]{32}", attempt) is None
        ):
            raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")
        return attempt
    image = intent.payload.get("image_id")
    if (
        len(prepared) == 1
        and intent.seq < prepared[0].seq
        and prepared[0].payload.get("volume_name") == name
        and isinstance(image, str)
        and re.fullmatch(r"sha256:[a-f0-9]{64}", image) is not None
        and image == prepared[0].payload.get("image_id")
    ):
        return None  # Legacy volumes predate the creation-attempt label.
    raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")


async def _observe(
    observer: DockerReconciler, run: Run, attempts: list[ToolAttempt], events: list[Event]
) -> ObservedResources:
    report = await observer.inspect_stopped(run, attempts, events)
    if set(report.blockers) - {"EXPLICIT_REPLAN_REQUIRED", "WORKSPACE_MISSING"}:
        raise CleanupBlocked("CLEANUP_RESOURCES_UNVERIFIED")
    executions = tuple(
        observation.identity
        for observation in report.observations
        if observation.state == "STOPPED" and observation.identity is not None
    )
    if report.workspace == "MISSING":
        return ObservedResources(None, executions)
    if report.workspace != "AVAILABLE":
        raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")
    attempt = _volume_creation_attempt(run.run_id, events)
    volume, mounted = await observer.volume_inventory(run.run_id)
    if volume[2].get(VOLUME_ATTEMPT_LABEL) != attempt:
        raise CleanupBlocked("CLEANUP_VOLUME_UNVERIFIED")
    if set(mounted) - {identity.execution_id for identity in executions}:
        raise CleanupBlocked("CLEANUP_FOREIGN_MOUNT")
    return ObservedResources(content_hash(json.dumps(volume, sort_keys=True)), executions)


async def cleanup_stopped_containers(
    store: StateStore, client: DockerTransport, run_id: str
) -> None:
    """Called under the run lock. Retire only stopped containers; keep the task volume."""
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
        raise ValueError("Invalid run ID")
    observer = DockerReconciler(client)
    try:
        listed = await client.call(
            [
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                "label=com.coding-harness.managed=true",
                "--filter",
                f"label=com.coding-harness.run={run_id}",
                "--filter",
                "status=created",
                "--filter",
                "status=exited",
                "--format",
                "{{.ID}} {{.Names}}",
            ],
            limit=65536,
        )
        if listed.returncode or listed.truncated:
            raise CleanupBlocked("容器清单不完整")
        for row in listed.stdout.decode("ascii").splitlines():
            match = re.fullmatch(r"([a-f0-9]{64}) (harness-(attempt_[a-f0-9]{32}))", row)
            if not match:
                store.event(run_id, "container.cleanup_skipped", {"reason": "容器标识不匹配"})
                continue
            cid, name, attempt = match.groups()
            identity = ExecutionIdentity(
                backend="docker",
                execution_id=cid,
                run_id=run_id,
                container_name=name,
                attempt_id=attempt,
            )
            try:
                if not await observer.confirm_stopped(identity):
                    continue
                result = await client.call(["rm", cid], limit=4096)
                if result.returncode or result.truncated:
                    raise CleanupBlocked("Docker 未确认删除")
                store.event(run_id, "container.removed", {"execution_id": cid})
            except (
                ObservationUnavailable,
                DockerRPCError,
                TimeoutError,
                OSError,
                CleanupBlocked,
            ) as exc:
                store.event(
                    run_id,
                    "container.cleanup_skipped",
                    {"execution_id": cid, "reason": str(exc) or type(exc).__name__},
                )
    except (DockerRPCError, TimeoutError, OSError, UnicodeError, CleanupBlocked) as exc:
        store.event(run_id, "container.cleanup_skipped", {"reason": str(exc) or type(exc).__name__})


async def cleanup_docker_run(
    state_dir: Path, store: SQLiteStore, client: DockerTransport, run_id: str
) -> CleanupReceipt:
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise CleanupBlocked("RUN_ID_INVALID")
    with run_lock(state_dir / "locks", run_id):
        run = store.read_run(run_id)
        if run.run_id != run_id:
            raise CleanupBlocked("CLEANUP_HISTORY_INVALID")
        attempts, events = store.attempts(run_id), store.events(run_id)
        _validate_run(run, attempts, events)
        volume_name = f"harness-{run_id}"
        completed = [event for event in events if event.kind == "workspace.cleaned"]
        if completed:
            if len(completed) != 1 or completed[0].payload.get("volume_name") != volume_name:
                raise CleanupBlocked("CLEANUP_HISTORY_INVALID")
            return CleanupReceipt(run_id=run_id, workspace="ALREADY_CLEANED")
        if run.cleanup_status == "CLEANED":
            raise CleanupBlocked("CLEANUP_HISTORY_INVALID")
        try:
            async with asyncio.timeout(60):
                receipt = await _remove_resources(store, client, run, attempts, events)
        except (ObservationUnavailable, DockerRPCError, TimeoutError, OSError) as exc:
            store.event(run_id, "workspace.cleanup_blocked", {"error_code": "CLEANUP_UNCONFIRMED"})
            raise CleanupBlocked("CLEANUP_UNCONFIRMED") from exc
        except CleanupBlocked as exc:
            store.event(run_id, "workspace.cleanup_blocked", {"error_code": str(exc)})
            raise
        store.record_cleanup(run, {**receipt.model_dump(mode="json"), "volume_name": volume_name})
        return receipt


async def _remove_resources(
    store: SQLiteStore,
    client: DockerTransport,
    run: Run,
    attempts: list[ToolAttempt],
    events: list[Event],
) -> CleanupReceipt:
    observer = DockerReconciler(client)
    started = [event for event in events if event.kind == "workspace.cleanup_started"]
    if len(started) > 1:
        raise CleanupBlocked("CLEANUP_HISTORY_INVALID")
    before = await _observe(observer, run, attempts, events)
    if started:
        plan = CleanupPlan.model_validate(started[0].payload)
        if before.execution_ids - set(plan.execution_ids) or (
            before.volume_hash is not None and before.volume_hash != plan.volume_hash
        ):
            raise CleanupBlocked("CLEANUP_RESOURCES_CHANGED")
    else:
        plan = CleanupPlan(
            volume_hash=before.volume_hash, execution_ids=sorted(before.execution_ids)
        )
        store.event(run.run_id, "workspace.cleanup_started", plan.model_dump(mode="json"))

    removed = []
    for identity in before.executions:
        if not await observer.confirm_stopped(identity):
            continue
        result = await client.call(["rm", identity.execution_id], limit=4096)
        if result.returncode or result.truncated or await observer.confirm_stopped(identity):
            raise CleanupBlocked("CLEANUP_EXECUTION_REMOVAL_UNCONFIRMED")
        removed.append(identity.execution_id)
        store.event(
            run.run_id,
            "workspace.cleanup_removed_execution",
            {"execution_id": identity.execution_id},
        )

    after = await _observe(observer, run, attempts, events)
    if after.executions or after.volume_hash not in (None, before.volume_hash):
        raise CleanupBlocked("CLEANUP_RESOURCES_CHANGED")
    workspace: Literal["REMOVED", "ABSENT"] = "ABSENT"
    if after.volume_hash is not None:
        result = await client.call(["volume", "rm", f"harness-{run.run_id}"], limit=4096)
        if (
            result.returncode
            or result.truncated
            or await observer.workspace_presence(run.run_id) != "MISSING"
        ):
            raise CleanupBlocked("CLEANUP_VOLUME_REMOVAL_UNCONFIRMED")
        workspace = "REMOVED"
    return CleanupReceipt(run_id=run.run_id, removed_executions=removed, workspace=workspace)
