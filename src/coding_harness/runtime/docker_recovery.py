"""Conservative Docker reconciliation. No create, start, exec, copy or deletion operations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from coding_harness.contracts.types import (
    Event,
    ExecutionIdentity,
    RecoveryObservation,
    RecoveryReport,
    Run,
    ToolAttempt,
    action_hash,
    content_hash,
)
from coding_harness.runtime.docker_client import DockerOutput, DockerTransport
from coding_harness.runtime.docker_runner import _INSPECT, TASK_LABEL

_ATTEMPT = re.compile(r"attempt_[a-f0-9]{32}")
_ID = re.compile(r"[a-f0-9]{64}")
VOLUME_ATTEMPT_LABEL = "com.coding-harness.volume-attempt"


class ObservationUnavailable(Exception):
    pass


class OwnershipMismatch(Exception):
    pass


@dataclass(frozen=True)
class WorkspaceInventory:
    volume_hash: str
    inventory_hash: str
    attached: tuple[ExecutionIdentity, ...]


def committed_ptc_read(
    identity: ExecutionIdentity, attempts: list[ToolAttempt], events: list[Event]
) -> bool:
    """Match a verified task container to a settled child and its persisted parent result."""
    kinds = ["ptc.started", "workspace.execution_created", "ptc.finished"]
    records = [
        e
        for e in events
        if e.run_id == identity.run_id
        and e.kind in kinds
        and e.payload.get("attempt_id") == identity.attempt_id
    ]
    if [e.kind for e in records] != kinds:
        return False
    start, created, finish = records
    parent_id = start.payload.get("parent_attempt_id")
    tool = start.payload.get("tool_name")
    arguments = start.payload.get("arguments")
    status = finish.payload.get("status")
    if (
        identity.backend != "docker"
        or created.payload != identity.model_dump(mode="json")
        or not start.seq < created.seq < finish.seq
        or finish.payload.get("parent_attempt_id") != parent_id
        or finish.payload.get("tool_name") != tool
        or not isinstance(tool, str)
        or tool not in ("search", "read_file")
        or not isinstance(arguments, dict)
        or start.payload.get("arguments_hash") != action_hash(tool, arguments)
        or status not in ("succeeded", "failed")
    ):
        return False
    boundary = [
        e
        for e in events
        if e.run_id == identity.run_id
        and e.kind in {"tool.started", "tool.completed", "tool.failed"}
        and e.payload.get("attempt_id") == parent_id
    ]
    return any(
        parent.run_id == identity.run_id
        and parent.attempt_id == parent_id
        and parent.action.tool_name == "read_ptc"
        and parent.decision.effect == "ALLOW"
        and parent.status in {"SUCCEEDED", "FAILED"}
        and parent.result is not None
        and parent.result.tool_call_id == parent.tool_call_id
        and parent.result.status.upper() == parent.status
        and (status == "succeeded" or parent.status == "FAILED")
        and len(boundary) == 2
        and boundary[0].kind == "tool.started"
        and boundary[1].payload.get("status") == parent.result.status
        and boundary[1].payload.get("tool_call_id") == parent.tool_call_id
        and boundary[0].seq < start.seq < finish.seq < boundary[1].seq
        for parent in attempts
    )


class DockerReconciler:
    def __init__(self, client: DockerTransport) -> None:
        self.client = client

    async def _call(self, arguments: list[str], *, limit: int = 16384) -> DockerOutput:
        try:
            return await self.client.call(arguments, timeout_seconds=10, limit=limit)
        except Exception as exc:
            raise ObservationUnavailable from exc

    async def _inspect(
        self,
        run_id: str,
        attempt_id: str,
        expected: ExecutionIdentity | None,
    ) -> tuple[ExecutionIdentity, dict[str, object]] | None:
        name = expected.container_name if expected else f"harness-{attempt_id}"
        if not name or not name.startswith("harness-") or not _ATTEMPT.fullmatch(name[8:]):
            raise OwnershipMismatch
        output = await self._call(["inspect", "--format", _INSPECT, name])
        if output.returncode or output.truncated:
            # An inspect error alone cannot distinguish absence from daemon failure.
            inventory = await self._call(
                ["ps", "--all", "--no-trunc", "--filter", f"name=^/{name}$", "--format", "{{.ID}}"],
                limit=4096,
            )
            if (
                inventory.returncode == 0
                and not inventory.truncated
                and not inventory.stdout.strip()
            ):
                return None
            raise ObservationUnavailable
        try:
            data = json.loads(output.stdout)
            labels, state = data["labels"], data["state"]
            if (
                not isinstance(data["id"], str)
                or _ID.fullmatch(data["id"]) is None
                or data["name"] != f"/{name}"
                or labels.get("com.coding-harness.managed") != "true"
                or labels.get("com.coding-harness.run") != run_id
                or labels.get("com.coding-harness.attempt") != name[8:]
                or (name != f"harness-{attempt_id}" and labels.get(TASK_LABEL) != "true")
                or (
                    expected is not None
                    and (
                        expected.backend != "docker"
                        or expected.run_id != run_id
                        or expected.attempt_id != attempt_id
                        or expected.execution_id != data["id"]
                        or expected.container_name != name
                    )
                )
            ):
                raise OwnershipMismatch
            if (
                not isinstance(state, dict)
                or type(state.get("Running")) is not bool
                or type(state.get("Paused")) is not bool
            ):
                raise ObservationUnavailable
            identity = ExecutionIdentity(
                backend="docker",
                execution_id=data["id"],
                container_name=name,
                run_id=run_id,
                attempt_id=attempt_id,
            )
            return identity, {**state, "task_container": labels.get(TASK_LABEL) == "true"}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ObservationUnavailable from exc

    async def _observe(
        self,
        run_id: str,
        attempt_id: str,
        expected: ExecutionIdentity | None,
        persisted: bool,
        *,
        stop_running: bool,
    ) -> RecoveryObservation:
        identity = None
        try:
            found = await self._inspect(run_id, attempt_id, expected)
            if found is None:
                return RecoveryObservation(
                    attempt_id=attempt_id,
                    state="ABSENT",
                    reason="EXECUTION_NOT_FOUND",
                    result_persisted=persisted,
                )
            identity, state = found
            if not stop_running and expected is None:
                raise OwnershipMismatch
            stopped_here = False
            if state["Running"] or state["Paused"]:
                if not stop_running:
                    raise ObservationUnavailable
                stopped_here = True
                await self._call(["stop", "--time", "2", identity.execution_id], limit=4096)
                found = await self._inspect(run_id, attempt_id, identity)
                if found is None:
                    raise ObservationUnavailable
                identity, state = found
                if state["Running"] or state["Paused"]:
                    await self._call(["kill", identity.execution_id], limit=4096)
                    found = await self._inspect(run_id, attempt_id, identity)
                    if found is None:
                        raise ObservationUnavailable
                    identity, state = found
            if (
                state["Running"]
                or state["Paused"]
                or state.get("Status") not in {"created", "exited", "dead"}
            ):
                raise ObservationUnavailable
            code = state.get("ExitCode")
            return RecoveryObservation(
                attempt_id=attempt_id,
                identity=identity,
                state="STOPPED_BY_RECOVERY" if stopped_here else "STOPPED",
                reason="TASK_CONTAINER_SETTLED"
                if state.get("task_container")
                else "RESULT_PERSISTED"
                if persisted
                else "RESULT_OR_START_OUTCOME_UNCONFIRMED",
                result_persisted=persisted,
                exit_code=code if state.get("Status") == "exited" and type(code) is int else None,
            )
        except OwnershipMismatch:
            return RecoveryObservation(
                attempt_id=attempt_id,
                state="UNTRUSTED",
                reason="EXECUTION_OWNERSHIP_MISMATCH",
                result_persisted=persisted,
            )
        except ObservationUnavailable:
            return RecoveryObservation(
                attempt_id=attempt_id,
                identity=identity,
                state="UNAVAILABLE",
                reason="EXECUTION_STOP_OR_QUERY_UNCONFIRMED",
                result_persisted=persisted,
            )

    async def workspace_presence(self, run_id: str) -> str:
        name = f"harness-{run_id}"
        try:
            listed = await self._call(
                ["volume", "ls", "--filter", f"name=^{name}$", "--format", "{{.Name}}"],
                limit=4096,
            )
            if listed.returncode or listed.truncated:
                return "UNAVAILABLE"
            if not listed.stdout.strip():
                return "MISSING"
            if listed.stdout.decode().strip() != name:
                return "UNTRUSTED"
            output = await self._call(
                [
                    "volume",
                    "inspect",
                    "--format",
                    '{"name":{{json .Name}},"labels":{{json .Labels}}}',
                    name,
                ],
                limit=4096,
            )
            if output.returncode or output.truncated:
                return "UNAVAILABLE"
            data = json.loads(output.stdout)
            if (
                data["name"] != name
                or data["labels"].get("com.coding-harness.managed") != "true"
                or data["labels"].get("com.coding-harness.run") != run_id
            ):
                return "UNTRUSTED"
            return "AVAILABLE"
        except (ObservationUnavailable, ValueError, KeyError, TypeError, AttributeError):
            return "UNAVAILABLE"

    async def volume_inventory(
        self, run_id: str
    ) -> tuple[tuple[str, str, dict[str, str]], list[str]]:
        """Read an owned local volume's identity and all its mounts, including foreign ones."""
        name = f"harness-{run_id}"
        output = await self._call(["volume", "inspect", "--format", "{{json .}}", name], limit=8192)
        listed = await self._call(
            ["ps", "--all", "--no-trunc", "--filter", f"volume={name}", "--format", "{{.ID}}"],
            limit=65536,
        )
        if output.returncode or output.truncated or listed.returncode or listed.truncated:
            raise ObservationUnavailable
        try:
            volume = json.loads(output.stdout)
            created_at = volume["CreatedAt"]
            labels = volume["Labels"]
            ids = sorted(listed.stdout.decode("ascii").split())
            if (
                volume["Name"] != name
                or volume["Driver"] != "local"
                or volume["Scope"] != "local"
                or volume["Options"] not in (None, {})
                or not isinstance(created_at, str)
                or not created_at
                or labels.get("com.coding-harness.managed") != "true"
                or labels.get("com.coding-harness.run") != run_id
                or len(ids) > 512
                or len(ids) != len(set(ids))
                or any(_ID.fullmatch(container) is None for container in ids)
            ):
                raise ObservationUnavailable
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ObservationUnavailable from exc
        return (name, created_at, labels), ids

    async def workspace_inventory(
        self,
        report: RecoveryReport,
        previous_helpers: set[str],
        helper: ExecutionIdentity | None = None,
    ) -> WorkspaceInventory:
        """Confirm the owned local volume and every currently attached container are settled."""
        run_id = report.run_id
        volume, ids = await self.volume_inventory(run_id)
        known = {
            observation.identity.execution_id: observation
            for observation in sorted(report.observations, key=lambda item: item.result_persisted)
            if observation.identity is not None
            and observation.state in {"STOPPED", "STOPPED_BY_RECOVERY"}
        }
        if helper is not None:
            if helper.execution_id not in ids or helper.execution_id in known:
                raise ObservationUnavailable
            found = await self._inspect(run_id, helper.attempt_id, helper)
            if (
                found is None
                or found[1].get("Status") != "created"
                or any(found[1][flag] for flag in ("Running", "Paused"))
            ):
                raise ObservationUnavailable
            ids.remove(helper.execution_id)

        states: list[tuple[str, dict[str, object]]] = []
        identities = []
        for container in ids:
            observation = known.get(container)
            if observation is None or observation.identity is None:
                raise ObservationUnavailable
            identity = observation.identity
            found = await self._inspect(run_id, identity.attempt_id, identity)
            if found is None:
                raise ObservationUnavailable
            _, state = found
            identities.append(identity)
            if (
                identity.attempt_id in previous_helpers
                and state.get("Status") == "created"
                and not (state["Running"] or state["Paused"])
            ):
                states.append((container, state))
                continue
            if (
                state["Running"]
                or state["Paused"]
                or state.get("Status") != "exited"
                or type(state.get("ExitCode")) is not int
                or state["ExitCode"] != observation.exit_code
            ):
                raise ObservationUnavailable
            states.append((container, state))
        return WorkspaceInventory(
            volume_hash=content_hash(json.dumps(volume, sort_keys=True)),
            inventory_hash=content_hash(json.dumps([*volume, states], sort_keys=True)),
            attached=tuple(identities),
        )

    async def reconcile(
        self, run: Run, attempts: list[ToolAttempt], events: list[Event]
    ) -> RecoveryReport:
        return await self._reconcile(run, attempts, events, stop_running=True)

    async def inspect_stopped(
        self, run: Run, attempts: list[ToolAttempt], events: list[Event]
    ) -> RecoveryReport:
        return await self._reconcile(run, attempts, events, stop_running=False)

    async def confirm_stopped(self, identity: ExecutionIdentity) -> bool:
        """Confirm the recorded container is stopped or absent, without changing Docker state."""
        observed = await self._observe(
            identity.run_id, identity.attempt_id, identity, False, stop_running=False
        )
        if observed.state not in {"STOPPED", "ABSENT"}:
            raise ObservationUnavailable
        return observed.state == "STOPPED"

    async def _reconcile(
        self,
        run: Run,
        attempts: list[ToolAttempt],
        events: list[Event],
        *,
        stop_running: bool,
    ) -> RecoveryReport:
        if re.fullmatch(r"run_[a-f0-9]{32}", run.run_id) is None:
            raise ValueError("Invalid recovery run")
        records: dict[str, tuple[ExecutionIdentity | None, bool]] = {}
        blockers = ["EXPLICIT_REPLAN_REQUIRED"]
        for attempt in sorted(attempts, key=lambda item: item.result is not None):
            if attempt.run_id != run.run_id or _ATTEMPT.fullmatch(attempt.attempt_id) is None:
                raise ValueError("Invalid recovery attempt")
            records[attempt.attempt_id] = (attempt.execution_identity, attempt.result is not None)
        for event in events:
            if event.run_id != run.run_id:
                raise ValueError("Foreign recovery event")
            if event.kind == "recovery.observed":
                previous = RecoveryReport.model_validate(event.payload)
                for observation in previous.observations:
                    identity = observation.identity
                    if identity is not None and identity.attempt_id in records:
                        expected, persisted = records[identity.attempt_id]
                        if expected is None:
                            records[identity.attempt_id] = (identity, persisted)
                        elif expected != identity:
                            blockers.append("CONFLICTING_RESOURCE_RECORD")
            if event.kind in {
                "workspace.prepare_intent",
                "workspace.export_intent",
                "workspace.monitor_intent",
                "investigation.read_intent",
                "ptc.started",
                "workspace.fingerprint_intent",
                "workspace.recovery_capture_intent",
                "workspace.execution_created",
            }:
                attempt_id = event.payload.get("attempt_id")
                if not isinstance(attempt_id, str) or _ATTEMPT.fullmatch(attempt_id) is None:
                    blockers.append("INVALID_HELPER_RECORD")
                    continue
                if event.kind == "workspace.execution_created":
                    try:
                        identity = ExecutionIdentity.model_validate(event.payload)
                        if identity.run_id != run.run_id or identity.backend != "docker":
                            raise ValueError("Foreign helper")
                        # Replace an earlier intent's missing identity.
                        expected, persisted = records.get(attempt_id, (None, False))
                        if expected is None:
                            records[attempt_id] = (identity, persisted)
                        elif expected != identity:
                            blockers.append("CONFLICTING_RESOURCE_RECORD")
                    except ValueError:
                        blockers.append("INVALID_HELPER_RECORD")
                else:
                    records.setdefault(attempt_id, (None, False))
        if len(records) > 512:
            blockers.append("RECOVERY_RESOURCE_LIMIT")
        observations = []
        for attempt_id, (expected, persisted) in list(records.items())[:512]:
            observations.append(
                await self._observe(
                    run.run_id, attempt_id, expected, persisted, stop_running=stop_running
                )
            )
        try:
            inventory = await self._call(
                [
                    "ps",
                    "--all",
                    "--no-trunc",
                    *(
                        ["--filter", "label=com.coding-harness.managed=true"]
                        if stop_running
                        else []
                    ),
                    "--filter",
                    f"label=com.coding-harness.run={run.run_id}",
                    "--format",
                    "{{.ID}}",
                ],
                limit=65536,
            )
            if inventory.returncode or inventory.truncated:
                raise ObservationUnavailable
            ids = inventory.stdout.decode("ascii").split()
            if (
                len(ids) > 512
                or len(ids) != len(set(ids))
                or any(_ID.fullmatch(value) is None for value in ids)
            ):
                raise ObservationUnavailable
            observed_ids = {
                item.identity.execution_id for item in observations if item.identity is not None
            }
            if set(ids) - observed_ids:
                blockers.append("UNRECORDED_EXECUTION_RESOURCE")
        except (ObservationUnavailable, UnicodeError):
            blockers.append("RUN_INVENTORY_UNAVAILABLE")
        workspace = await self.workspace_presence(run.run_id)
        if workspace != "AVAILABLE":
            blockers.append(f"WORKSPACE_{workspace}")
        if any(item.state in {"UNAVAILABLE", "UNTRUSTED"} for item in observations):
            blockers.append("EXECUTION_RECONCILIATION_INCOMPLETE")
        return RecoveryReport.model_validate(
            {
                "run_id": run.run_id,
                "observations": observations,
                "workspace": workspace,
                "blockers": sorted(set(blockers)),
            }
        )
