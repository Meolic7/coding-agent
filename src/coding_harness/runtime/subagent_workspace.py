"""Run role tools on owned Docker volumes and bind frozen candidates to one parent run."""

import asyncio
import io
import json
import re
import tarfile
from dataclasses import dataclass

from pydantic import JsonValue

from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    ExecutionRequest,
    ProposedAction,
    ToolCall,
    ToolResult,
    content_hash,
    new_id,
)
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_runner import VOLUME_LAYOUT_LABEL, DockerRunner
from coding_harness.runtime.subagent_patch import PATCH_WORKER
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.tools.roles import ROLE_TOOLS, Role


@dataclass
class Session:
    role: Role
    runner: DockerRunner
    volume: str | None


class DockerSubagents:
    def __init__(self, parent: DockerRunner, store: StateStore, artifacts: LocalArtifacts) -> None:
        self.parent, self.store, self.artifacts = parent, store, artifacts
        self.open_lock = asyncio.Lock()
        self.sessions: dict[str, Session] = {}

    async def open(self, helper: str, role: Role) -> None:
        if not re.fullmatch(r"helper_[a-f0-9]{32}", helper) or helper in self.sessions:
            raise ValueError("Invalid subagent identity")
        async with self.open_lock:
            if role == "implementer":
                await self.parent.ensure_quiescent()
            parent_layout = await self.parent.verify_volume()
        clone = role == "implementer"
        rid = "run_" + helper[7:] if clone else self.parent.run_id
        runner = DockerRunner(
            self.parent.config,
            self.parent.report,
            rid,
            self.parent.client,
            self.artifacts,
            readonly=not clone,
        )
        runner.task_image = self.parent.task_image
        if runner.task_image:
            runner.report = runner.report.model_copy(update={"image_id": runner.task_image})
        name = "harness-" + rid if clone else None
        self.sessions[helper] = Session(role, runner, None)
        if name:
            existing = await runner.client.call(
                ["volume", "ls", "--format", "{{.Name}}", "--filter", "name=^" + name + "$"]
            )
            if existing.returncode or existing.truncated or existing.stdout.strip():
                del self.sessions[helper]
                raise ExecutionUncertain("Clone volume name already in use or unavailable")
            cmd = [
                "volume",
                "create",
                "--label",
                "com.coding-harness.managed=true",
                "--label",
                "com.coding-harness.run=" + rid,
                "--label",
                "com.coding-harness.parent=" + self.parent.run_id,
                "--label",
                VOLUME_LAYOUT_LABEL + "=project",
                name,
            ]
            self.sessions[helper].volume = name
            creation = asyncio.create_task(runner.client.call(cmd))
            try:
                receipt = await asyncio.shield(creation)
            except asyncio.CancelledError:
                await creation
                raise
            if receipt.returncode or receipt.truncated or receipt.stdout.decode().strip() != name:
                raise ExecutionUncertain("Clone volume creation unconfirmed")
            await self.verify_clone(self.sessions[helper])
            source = (
                "type=volume,src=harness-"
                + self.parent.run_id
                + ",dst=/source,readonly,volume-nocopy"
            )
            if parent_layout == "project":
                source += ",volume-subpath=project"
            await self.control(runner, "clone", mount=source)

    async def verify_clone(self, session: Session) -> None:
        result = await session.runner.client.call(
            ["volume", "inspect", "--format", "{{json .Labels}}", str(session.volume)]
        )
        if result.returncode or result.truncated:
            raise ExecutionUncertain("Cannot verify clone ownership")
        labels = json.loads(result.stdout)
        if (
            not isinstance(labels, dict)
            or session.volume != "harness-" + session.runner.run_id
            or labels.get("com.coding-harness.managed") != "true"
            or labels.get("com.coding-harness.run") != session.runner.run_id
            or labels.get("com.coding-harness.parent") != self.parent.run_id
            or labels.get(VOLUME_LAYOUT_LABEL) != "project"
        ):
            raise ExecutionUncertain("Clone ownership mismatch")

    async def control(
        self,
        runner: DockerRunner,
        op: str,
        *,
        mount: str | None = None,
        payload: bytes | None = None,
    ) -> dict[str, JsonValue]:
        layout = await runner.verify_volume()
        task = new_id("attempt")
        plan = create_plan(
            runner.config,
            self.parent.report,  # Snapshot and merge use the trusted harness image.
            runner.run_id,
            task,
            ["python", "-I", "-c", PATCH_WORKER, op],
            readonly=op in {"freeze", "measure"},
            project_subpath=layout == "project" and op in {"apply", "measure"},
        )
        argv = plan.argv[1:]
        if mount:
            argv[1:1] = ["--mount", mount]
        creation = asyncio.create_task(runner.client.call(argv))
        cancelled = False
        try:
            created = await asyncio.shield(creation)
        except asyncio.CancelledError:
            created = await creation
            cancelled = True
        cid = created.stdout.decode("ascii", errors="replace").strip()
        if created.returncode or not re.fullmatch(r"[a-f0-9]{64}", cid):
            raise ExecutionUncertain("Candidate control container creation unconfirmed")
        try:
            if cancelled:
                raise asyncio.CancelledError
            if op == "clone":
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tar:
                    for name in ("project", "baseline"):
                        entry = tarfile.TarInfo(name)
                        entry.type = tarfile.DIRTYPE
                        entry.uid = entry.gid = 10001
                        entry.mode = 0o755
                        tar.addfile(entry)
                copied = await runner.client.call(
                    ["cp", "--archive", "-", cid + ":/workspace"], input_bytes=buf.getvalue()
                )
                if copied.returncode:
                    raise ExecutionUncertain("Clone initialization failed")
            result = await runner.client.call(
                ["start", "--attach", "--interactive", cid],
                input_bytes=payload,
                limit=2 * 1024 * 1024,
                timeout_seconds=180,
            )
            if result.returncode or result.truncated:
                if op == "apply":
                    raise ExecutionUncertain("Candidate merge did not confirm completion")
                raise ValueError("Candidate operation failed or exceeded limits")
            value: dict[str, JsonValue] = json.loads(result.stdout)
            return value
        finally:
            removed = await runner.client.call(["rm", "--force", cid])
            if removed.returncode:
                raise ExecutionUncertain("Candidate control container cleanup unconfirmed")

    async def execute(self, helper: str, call: ToolCall, action: ProposedAction) -> ToolResult:
        session = self.sessions[helper]
        if call.tool_name not in ROLE_TOOLS[session.role]:
            raise ValueError("Role cannot execute this tool")
        runner = session.runner
        req = ExecutionRequest(
            run_id=runner.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=call.tool_call_id,
            action=action,
        )
        if call.tool_name == "run_command" and session.volume:
            await self.control(runner, "measure")
        preparing = asyncio.create_task(runner.prepare_execution(req))
        try:
            identity = await asyncio.shield(preparing)
        except asyncio.CancelledError:
            identity = await preparing
            await runner.result_committed(identity)
            raise
        executing = asyncio.create_task(runner.execute(req))
        try:
            result = await asyncio.shield(executing)
        except asyncio.CancelledError:
            # Let the owned runner settle the start RPC and verify the container stop.
            runner.cancel_requested = True
            try:
                await executing
            except CancellationRequested:
                pass
            raise
        finally:
            await runner.result_committed(identity)
        if call.tool_name == "run_command" and session.volume:
            await self.control(runner, "measure")
        return result

    async def freeze(self, helper: str) -> dict[str, JsonValue]:
        session = self.sessions[helper]
        await self.verify_clone(session)
        candidate = await self.control(session.runner, "freeze")
        entries = candidate.get("entries")
        if not isinstance(entries, list):
            raise ValueError("Invalid candidate")
        paths: list[JsonValue] = [e["path"] for e in entries if isinstance(e, dict)]
        raw = json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("Candidate exceeds artifact limit")
        path = "tool-output/" + helper + ".json"
        ref = self.artifacts.save_read(path, raw)
        record: dict[str, JsonValue] = {
            "helper_id": helper,
            "patch_ref": ref,
            "path": path,
            "digest": content_hash(raw.decode()),
            "files": paths,
        }
        self.store.event(self.parent.run_id, "subagent.candidate", dict(record))
        return {**record, "preview": candidate.get("preview")}

    async def apply(self, helper: str, call_id: str) -> ToolResult:
        event = next(
            (
                e
                for e in reversed(self.store.events(self.parent.run_id))
                if e.kind == "subagent.candidate" and e.payload.get("helper_id") == helper
            ),
            None,
        )
        if not event:
            raise ValueError("Unknown candidate for this run")
        raw = self.artifacts.load_read(str(event.payload["path"]), str(event.payload["patch_ref"]))
        if content_hash(raw.decode()) != event.payload["digest"]:
            raise ValueError("Candidate integrity failure")
        await self.parent.ensure_quiescent()
        # Once merge starts, wait for its receipt even if cancellation arrives mid-transaction.
        task = asyncio.create_task(self.control(self.parent, "apply", payload=raw))
        try:
            data = await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        return ToolResult(
            tool_call_id=call_id,
            status="failed" if data.get("conflicts") or data.get("rejected") else "succeeded",
            data=data,
        )

    async def close(self, helper: str) -> None:
        session = self.sessions.get(helper)
        if not session:
            return
        runner = session.runner
        await runner.ensure_quiescent()
        for identity in list(runner.identities.values()):
            await runner.result_committed(identity)
        if runner.uncertain_launches and not session.volume:
            raise ExecutionUncertain("Subagent launch requires reconciliation")
        if session.volume:
            inventory = await runner.client.call(
                [
                    "ps",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    "label=com.coding-harness.managed=true",
                    "--filter",
                    "label=com.coding-harness.run=" + runner.run_id,
                ]
            )
            if inventory.returncode or inventory.truncated:
                raise ExecutionUncertain("Cannot verify clone containers")
            for cid in inventory.stdout.decode().split():
                if (
                    not re.fullmatch(r"[a-f0-9]{64}", cid)
                    or (await runner.client.call(["rm", "--force", cid])).returncode
                ):
                    raise ExecutionUncertain("Clone container cleanup unconfirmed")
            volumes = await runner.client.call(
                [
                    "volume",
                    "ls",
                    "--format",
                    "{{.Name}}",
                    "--filter",
                    "name=^" + session.volume + "$",
                ]
            )
            if volumes.returncode or volumes.truncated:
                raise ExecutionUncertain("Clone volume inventory unavailable")
            if not volumes.stdout.strip():
                del self.sessions[helper]
                return
            await self.verify_clone(session)
            result = await runner.client.call(["volume", "rm", session.volume])
            if result.returncode or result.stdout.decode().strip() != session.volume:
                raise ExecutionUncertain("Clone removal unconfirmed")
        del self.sessions[helper]
