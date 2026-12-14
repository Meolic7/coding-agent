"""Trusted volume provisioning/export, isolated from model-controlled tool arguments."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from coding_harness.contracts.checkpoint import RecoveryCheckpoint
from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain, HarnessError
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    ErrorInfo,
    ExecutionRequest,
    RecoveryReport,
    Run,
    RunCancellation,
    RunStatus,
    content_hash,
    new_id,
)
from coding_harness.contracts.workspace import EXPORT_ATTEMPT_LAYOUT, WorkspaceFingerprint
from coding_harness.runtime.delivery_check import CHECK_COMMAND, check_delivery
from coding_harness.runtime.docker_cleanup import cleanup_stopped_containers
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_recovery import (
    VOLUME_ATTEMPT_LABEL,
    DockerReconciler,
    ObservationUnavailable,
    OwnershipMismatch,
    committed_ptc_read,
)
from coding_harness.runtime.docker_runner import VOLUME_LAYOUT_LABEL, DockerRunner
from coding_harness.runtime.export_cleanup import retire_exported_volume
from coding_harness.runtime.export_recovery import (
    prepare_export,
    preserve_export,
    publish_export,
)
from coding_harness.runtime.global_skills import prepare_catalog
from coding_harness.runtime.project_environment import ProjectEnvironment
from coding_harness.runtime.project_rules import bind_rules
from coding_harness.runtime.project_skills import GLOBAL_PREFIX, publish
from coding_harness.runtime.run_setup import SetupRejected, validate_snapshot
from coding_harness.runtime.run_summary import completed_summary
from coding_harness.runtime.workspace_jobs import checkpoint_directory, checkpoint_snapshot, run_job
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.tools.schema import RunCommand, normalize


def export_failure_detail(exc: Exception) -> str:
    parts: list[str] = []
    cause: BaseException | None = exc
    while cause is not None and len(parts) < 3:
        parts.append(
            f"{type(cause).__name__}: {str(cause)[:200]}" if str(cause) else type(cause).__name__
        )
        cause = cause.__cause__
    return " ← ".join(parts)


class DockerWorkspace:
    def __init__(self, runner: DockerRunner, state_root: Path, store: StateStore) -> None:
        self.runner, self.store = runner, store
        self.root = state_root / "runs" / runner.run_id
        self.runner.baseline_snapshot_dir = self.root / "snapshot"
        self.project_environment: ProjectEnvironment | None = None
        self.skill_library: Path | None = None
        self.volume_name = f"harness-{runner.run_id}"
        self.ready = False
        self.cancel_requested = False
        self.reading_cancelled_volume = False
        self.control_uncertain = False
        self.volume_created = False
        self.export_retry: tuple[str, tuple[str, ...]] | None = None
        self.exporter = DockerRunner(
            runner.config,
            runner.report,
            runner.run_id,
            runner.client,
            runner.artifacts,
            readonly=True,
        )

    def cancel_checkpoint(self) -> None:
        run = self.store.read_run(self.runner.run_id)
        if (
            self.reading_cancelled_volume
            and run.status == "CANCELLED"
            and not self.cancel_requested
        ):
            return  # A new read-only export under the run lock, after confirmed cancellation.
        if self.cancel_requested or run.cancel_requested:
            self.cancel_requested = self.runner.cancel_requested = (
                self.exporter.cancel_requested
            ) = True
            raise CancellationRequested()

    async def prepare(self, project: Path) -> None:
        request = self._prepare_request()
        source = await asyncio.to_thread(project.resolve, strict=True)
        project_reference = await asyncio.to_thread(project.absolute)
        control = self.root.resolve()
        if control.is_relative_to(source) or source.is_relative_to(control):
            raise WorkspaceError("CONTROL_DIRECTORY_OVERLAPS_PROJECT")
        # Even an empty or excluded directory may occupy the alias on the host.
        if self.skill_library is not None and await asyncio.to_thread(
            os.path.lexists, source / GLOBAL_PREFIX
        ):
            self.skill_library = None
        self._prepare_intent(request, {"source_root_ref": str(project_reference)})
        with self._prep_stage("生成项目快照"):
            snapshot = await run_job("snapshot", project, self.root / "snapshot")
        await self._import_snapshot(request, snapshot["snapshot_id"], snapshot["manifest_hash"])

    async def prepare_checkpoint(self, checkpoint: RecoveryCheckpoint) -> None:
        request = self._prepare_request()
        source = checkpoint.source
        if source.run_id == self.runner.run_id:
            raise WorkspaceError("CHECKPOINT_REQUIRES_NEW_RUN")
        self._prepare_intent(request, {"checkpoint_hash": checkpoint.checkpoint_hash})
        receipt = await checkpoint_snapshot(
            checkpoint_directory(self.root.parent, source),
            source,
            copy_to=self.root / "snapshot",
            expected_hash=checkpoint.snapshot_hash,
        )
        if (
            receipt.snapshot_id == source.snapshot_id
            or receipt.manifest_hash != source.manifest_hash
            or receipt.file_count != checkpoint.file_count
            or receipt.total_bytes != checkpoint.total_bytes
        ):
            raise WorkspaceError("CHECKPOINT_COPY_MISMATCH")
        await self._import_snapshot(request, receipt.snapshot_id, receipt.manifest_hash)

    def _prepare_request(self) -> ExecutionRequest:
        self.cancel_checkpoint()
        # No project or snapshot reads before the strict sandbox check.
        request = self._helper_request(
            ["python", "-I", "-m", "coding_harness.runtime.sandbox_worker", "measure"]
        )
        create_plan(
            self.runner.config, self.runner.report, self.runner.run_id, request.attempt_id, ["true"]
        )
        return request

    def _prepare_intent(self, request: ExecutionRequest, provenance: dict[str, object]) -> None:
        self.cancel_checkpoint()
        self.root.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.store.event(
            self.runner.run_id,
            "workspace.prepare_intent",
            {
                "volume_name": self.volume_name,
                "attempt_id": request.attempt_id,
                "image_id": self.runner.report.image_id,
                **provenance,
            },
        )

    async def _import_snapshot(
        self, request: ExecutionRequest, snapshot_id: object, manifest_hash: object
    ) -> None:
        self.cancel_checkpoint()
        with self._prep_stage("打包待导入工作区"):
            parent = self.store.read_run(self.runner.run_id).parent_run_id
            if parent:
                from coding_harness.runtime.frozen_export import write_conversation_import

                await asyncio.to_thread(
                    write_conversation_import,
                    self.root,
                    self.root.parent / parent,
                    self.root / "import.tar",
                )
            else:
                await run_job("volume-archive", self.root / "snapshot", self.root / "import.tar")
        self.cancel_checkpoint()
        archive = self.root / "import.tar"
        with self._prep_stage("核对任务技能"):
            skills, skipped, rules, notice = await asyncio.to_thread(
                prepare_catalog,
                archive,
                self.skill_library,
                self.store.read_run(self.runner.run_id).task_text,
            )
        self.cancel_checkpoint()
        await self._provision_volume(request.attempt_id)
        self.volume_created = True
        self.control_uncertain = False
        self.store.event(
            self.runner.run_id,
            "workspace.volume_created",
            {"volume_name": self.volume_name, "attempt_id": request.attempt_id},
        )
        self.cancel_checkpoint()
        with self._prep_stage("准备导入容器"):
            identity = await self.runner.prepare_execution(request, import_volume_root=True)
        self.store.event(self.runner.run_id, "workspace.execution_created", identity.model_dump())
        self.cancel_checkpoint()
        self.control_uncertain = True
        with self._prep_stage("复制项目到任务卷"):
            await self.runner.client.copy_in(
                ["cp", "--archive", "-", f"{identity.execution_id}:/workspace"],
                self.root / "import.tar",
            )
        self.control_uncertain = False
        self.cancel_checkpoint()
        # The import container is never started. Measure using the same subpath as every tool.
        self.store.event(
            self.runner.run_id, "workspace.imported", {"attempt_id": request.attempt_id}
        )
        with self._prep_stage("释放导入容器"):
            await self.runner.result_committed(identity)
        request = self._prepare_request()
        self.store.event(
            self.runner.run_id,
            "workspace.monitor_intent",
            {"attempt_id": request.attempt_id, "stage": "import"},
        )
        with self._prep_stage("验证导入后的工作区"):
            identity = await self.runner.prepare_execution(request)
            self.store.event(
                self.runner.run_id, "workspace.execution_created", identity.model_dump()
            )
            measurement = await self.runner.execute(request, workspace_control=True)
            self.cancel_checkpoint()
            if measurement.status != "succeeded":
                raise WorkspaceError("WORKSPACE_INITIALIZATION_FAILED")
        self.store.event(
            self.runner.run_id,
            "workspace.prepared",
            {
                "snapshot_id": snapshot_id,
                "manifest_hash": manifest_hash,
                "volume_name": self.volume_name,
                "image_id": self.runner.report.image_id,
            },
        )
        self.ready = True
        with self._prep_stage("释放验证容器"):
            await self.runner.result_committed(identity)
        self.runner.global_skills = any(skill.path.startswith(GLOBAL_PREFIX) for skill in skills)
        if self.store.read_run(self.runner.run_id).purpose == "agent":
            bind_rules(self.store, self.runner.run_id, rules, notice)
        publish(self.store, self.runner.run_id, skills, skipped)
        if self.project_environment:
            self.project_environment.capture(archive)
        archive.unlink()
        self.runner.task_mode = True

    async def reopen(self) -> None:
        """Attach only to a paused run's existing volume; never create or import anything."""
        self.cancel_checkpoint()
        run = self.store.read_run(self.runner.run_id)
        if run.status != RunStatus.WAITING_APPROVAL or run.approval_checkpoint is None:
            raise SetupRejected("WORKSPACE_NOT_PAUSED")
        if self.runner.report.workspace_fingerprint_version != "1":
            raise SetupRejected("WORKSPACE_FINGERPRINT_REQUIRED")
        await self._validate_reopen(run)
        await self._fingerprint_quiescent()
        self._reopened()

    async def reopen_recovered(
        self,
        report: RecoveryReport,
        postcheck_attempt_id: str | None,
        *,
        export_attempts: tuple[str, ...] = (),
    ) -> str:
        """Adopt a settled volume after verifying and retiring known containers."""
        run = self.store.read_run(self.runner.run_id)
        if run.status != RunStatus.RECOVERY_REQUIRED or report.run_id != run.run_id:
            raise SetupRejected("WORKSPACE_NOT_RECOVERED")
        await self._validate_reopen(run, allow_export_intent=bool(export_attempts))
        reconciler = DockerReconciler(self.runner.client)
        try:
            before = await reconciler.workspace_inventory(report, set(export_attempts))
            attempts = self.store.attempts(run.run_id)
            committed = {
                attempt.execution_identity.execution_id
                for attempt in attempts
                if attempt.execution_identity is not None
                and attempt.result is not None
                and attempt.status in {"SUCCEEDED", "FAILED"}
            }
            if any(
                identity.execution_id not in committed
                and identity.attempt_id not in export_attempts
                and not committed_ptc_read(identity, attempts, self.store.events(run.run_id))
                for identity in before.attached
            ):
                raise ExecutionUncertain("Task volume has an unverified attached execution")
            for identity in before.attached:
                self.cancel_checkpoint()
                payload: dict[str, object] = {"identity": identity.model_dump(mode="json")}
                self.store.event(run.run_id, "workspace.recovery_remove_intent", payload)
                removed = await self.runner.client.call(["rm", identity.execution_id], limit=4096)
                if removed.returncode or removed.truncated:
                    raise ExecutionUncertain("Recovered execution removal could not be confirmed")
                self.store.event(run.run_id, "workspace.recovery_removed_execution", payload)
            await self._verify_recovered_inventory(reconciler, report, before.volume_hash)
            await self._fingerprint_quiescent()
            if export_attempts:
                self.cancel_checkpoint()
                last_attempt = export_attempts[-1]
                kept = preserve_export(self.root, last_attempt)
                self.export_retry = last_attempt, kept
            self._reopened()
            if postcheck_attempt_id is not None:
                await self.check(run.run_id, postcheck_attempt_id, "after")
                await self.runner.release_idle_container()
                await self._verify_recovered_inventory(reconciler, report, before.volume_hash)
            return before.volume_hash
        except (ObservationUnavailable, OwnershipMismatch) as exc:
            raise ExecutionUncertain(
                "Recovered workspace inventory could not be confirmed"
            ) from exc

    async def _verify_recovered_inventory(
        self, reconciler: DockerReconciler, report: RecoveryReport, volume_hash: str
    ) -> None:
        current = await reconciler.workspace_inventory(report, set())
        if current.attached or current.volume_hash != volume_hash:
            raise ExecutionUncertain("Recovered workspace changed before continuation")

    async def _validate_reopen(self, run: Run, *, allow_export_intent: bool = False) -> None:
        self.cancel_checkpoint()
        if self.ready or run.purpose != "agent" or run.execution_mode != "docker":
            raise SetupRejected("WORKSPACE_REOPEN_SCOPE_INVALID")
        create_plan(self.runner.config, self.runner.report, run.run_id, new_id("attempt"), ["true"])
        events = self.store.events(run.run_id)
        prepared = [event for event in events if event.kind == "workspace.prepared"]
        if (
            len(prepared) != 1
            or prepared[0].payload.get("volume_name") != self.volume_name
            or prepared[0].payload.get("image_id") != self.runner.report.image_id
            or any(
                event.kind in {"workspace.exported", "workspace.cleaned"}
                or event.kind == "workspace.export_intent"
                and not allow_export_intent
                for event in events
            )
        ):
            raise SetupRejected("WORKSPACE_REOPEN_AUDIT_MISMATCH")
        await asyncio.to_thread(
            validate_snapshot,
            self.root / "snapshot",
            self.store.read_session(run.session_id).project_id,
            prepared[0].payload.get("snapshot_id"),
            prepared[0].payload.get("manifest_hash"),
        )
        self.cancel_checkpoint()

    def _reopened(self) -> None:
        self.cancel_checkpoint()
        # Resume the frozen library that travelled with this task, never today's host files.
        self.runner.global_skills = any(
            e.kind == "skills.discovered" and bool(e.payload.get("global_names"))
            for e in self.store.events(self.runner.run_id)
        )
        self.store.event(
            self.runner.run_id,
            "workspace.reopened",
            {"volume_name": self.volume_name, "image_id": self.runner.report.image_id},
        )
        self.volume_created = self.ready = True
        self.runner.task_mode = True

    def _helper_request(self, command: list[str]) -> ExecutionRequest:
        return ExecutionRequest(
            run_id=self.runner.run_id,
            attempt_id=new_id("attempt"),
            tool_call_id=new_id("control"),
            action=normalize("run_command", RunCommand(argv=command).model_dump(mode="json")),
        )

    @contextmanager
    def _prep_stage(self, label: str, attempt: int = 1) -> Iterator[None]:
        stage = {"label": label, "attempt": attempt, "id": new_id("step")}
        started = time.monotonic()
        self.store.event(self.runner.run_id, "workspace.stage_started", stage)
        status = "SUCCEEDED"
        try:
            yield
        except TimeoutError:
            status = "TIMEOUT"
            raise
        except (CancellationRequested, asyncio.CancelledError):
            status = "INTERRUPTED"
            raise
        except Exception:
            status = "FAILED"
            raise
        finally:
            self.store.event(
                self.runner.run_id,
                "workspace.stage_finished",
                {**stage, "status": status, "seconds": round(time.monotonic() - started, 3)},
            )

    async def _provision_volume(self, attempt_id: str) -> None:
        for number in (1, 2):
            self.cancel_checkpoint()
            try:
                with self._prep_stage("查询已有任务卷", number):
                    output = await self.runner.client.call(
                        [
                            "volume",
                            "ls",
                            "--filter",
                            f"name=^{self.volume_name}$",
                            "--format",
                            "{{.Name}}",
                        ],
                        timeout_seconds=30,
                        limit=4096,
                    )
                    if output.returncode or output.truncated or output.stdout.strip():
                        self.control_uncertain = True
                        raise ExecutionUncertain(
                            "Task volume is existing or could not be inspected"
                        )
                break
            except TimeoutError:
                if number == 2:
                    raise HarnessError(
                        ErrorInfo(
                            code="DOCKER_VOLUME_QUERY_TIMEOUT",
                            layer="environment",
                            message="查询 Docker 任务卷连续两次超时，每次等待 30 秒。",
                            retryable=True,
                        )
                    ) from None
        self.cancel_checkpoint()
        self.control_uncertain = True
        label = "核对新卷归属"
        try:
            with self._prep_stage("创建任务卷"):
                created = await self.runner.client.call(
                    [
                        "volume",
                        "create",
                        "--label",
                        "com.coding-harness.managed=true",
                        "--label",
                        f"com.coding-harness.run={self.runner.run_id}",
                        "--label",
                        f"{VOLUME_ATTEMPT_LABEL}={attempt_id}",
                        "--label",
                        f"{VOLUME_LAYOUT_LABEL}=project",
                        self.volume_name,
                    ],
                    timeout_seconds=30,
                    limit=4096,
                )
                if (
                    created.returncode
                    or created.truncated
                    or created.stdout.decode().strip() != self.volume_name
                ):
                    raise ExecutionUncertain("Task volume creation was not confirmed")
        except TimeoutError:
            label = "创建超时，检查本次任务卷是否已建立"
        for number in (1, 2):
            self.cancel_checkpoint()
            try:
                with self._prep_stage(label, number):
                    await self._verify_volume(attempt_id=attempt_id)
                break
            except TimeoutError:
                if number == 2:
                    raise

    async def _verify_volume(self, *, attempt_id: str | None = None) -> None:
        output = await self.runner.client.call(
            [
                "volume",
                "inspect",
                "--format",
                '{"name":{{json .Name}},"labels":{{json .Labels}}}',
                self.volume_name,
            ],
            timeout_seconds=30 if attempt_id else 10,
            limit=4096,
        )
        try:
            data = json.loads(output.stdout)
            if (
                output.returncode
                or output.truncated
                or data["name"] != self.volume_name
                or data["labels"]["com.coding-harness.managed"] != "true"
                or data["labels"]["com.coding-harness.run"] != self.runner.run_id
                or (
                    attempt_id is not None
                    and (
                        data["labels"].get(VOLUME_ATTEMPT_LABEL) != attempt_id
                        or data["labels"].get(VOLUME_LAYOUT_LABEL) != "project"
                    )
                )
            ):
                raise ValueError("Ownership mismatch")
        except (ValueError, KeyError, TypeError) as exc:
            raise ExecutionUncertain("Task volume ownership could not be verified") from exc

    @contextmanager
    def _export_step(self, stage: str) -> Iterator[None]:
        try:
            yield
        except Exception as exc:
            self.store.event(
                self.runner.run_id,
                "workspace.export_error",
                {"stage": stage, "detail": export_failure_detail(exc)},
            )
            raise

    async def export(
        self, *, verify_copy: Callable[[str], Awaitable[None]] | None = None
    ) -> dict[str, object]:
        with self._export_step("核验卷并准备导出"):
            self.cancel_checkpoint()
            if not self.ready:
                raise WorkspaceError("WORKSPACE_NOT_READY")
            await self.runner.ensure_quiescent()
            await self.exporter.ensure_quiescent()
            await self._verify_volume()
            readonly = self.exporter
            request = self._helper_request(CHECK_COMMAND)
            intent: dict[str, object] = {
                "attempt_id": request.attempt_id,
                "volume_name": self.volume_name,
                "layout": EXPORT_ATTEMPT_LAYOUT,
            }
            if self.export_retry is not None:
                previous, kept = self.export_retry
                intent.update(retry_of=previous, preserved=list(kept))
            self.store.event(self.runner.run_id, "workspace.export_intent", intent)
        with self._export_step("创建补丁暂存目录"):
            staging = prepare_export(self.root, request.attempt_id)
        with self._export_step("创建只读导出容器"):
            identity = await readonly.prepare_execution(request)
            self.store.event(
                self.runner.run_id, "workspace.execution_created", identity.model_dump()
            )
            archive = staging / "candidate.tar"
        with self._export_step("从任务卷复制文件"):
            await self.runner.client.copy_out(
                ["cp", f"{identity.execution_id}:/workspace/.", "-"], archive
            )
            self.cancel_checkpoint()
            if verify_copy is not None:
                await verify_copy(identity.execution_id)
        with self._export_step("对比原始快照并生成补丁"):
            result = await run_job("export", archive, self.root / "snapshot", staging / "changes")
            self.cancel_checkpoint()
        check = await check_delivery(
            staging / "changes", result["changeset_hash"], readonly.client, identity.execution_id
        )
        result["delivery_check"] = check.model_dump(mode="json")
        self.cancel_checkpoint()
        with self._export_step("发布补丁并记录导出结果"):
            publish_export(self.root, staging)
            self.cancel_checkpoint()
            self.store.event(self.runner.run_id, "workspace.exported", result)
        with self._export_step("清理只读导出容器"):
            await readonly.result_committed(identity)
            archive.unlink()
            staging.rmdir()
        return result

    async def _fingerprint_quiescent(self) -> None:
        if (
            self.control_uncertain
            or self.runner.uncertain_launches
            or self.exporter.uncertain_launches
            or self.runner.active
            or self.exporter.active
        ):
            raise ExecutionUncertain("Fingerprint requires settled workspace control")
        await self.runner.release_idle_container()
        # An empty run-wide inventory also catches resources absent from these in-memory managers.
        output = await self.runner.client.call(
            [
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"label=com.coding-harness.run={self.runner.run_id}",
                "--format",
                "{{.ID}}",
            ],
            limit=16384,
        )
        if output.returncode or output.truncated or output.stdout.strip():
            raise ExecutionUncertain("Fingerprint requires an empty execution inventory")
        if self.runner.identities or self.exporter.identities:
            raise ExecutionUncertain("Fingerprint execution records need reconciliation")
        await self._verify_volume()

    def _fingerprint_scope(self) -> dict[str, object]:
        if (
            self.runner.config != self.exporter.config
            or self.runner.report != self.exporter.report
            or self.runner.client is not self.exporter.client
            or self.runner.run_id != self.exporter.run_id
            or self.volume_name != f"harness-{self.runner.run_id}"
            or not self.exporter.readonly
        ):
            raise ExecutionUncertain("Fingerprint sandbox binding mismatch")
        return {
            "contract": "docker-tools-v2",
            "run_id": self.runner.run_id,
            "volume_name": self.volume_name,
            "image_id": self.runner.report.image_id,
            "sandbox": self.runner.config.model_copy(
                update={"image": self.runner.report.image_id}
            ).model_dump(mode="json"),
            "tool_volume_readonly": self.runner.readonly,
            "worker_protocol": self.runner.report.worker_protocol,
            "fingerprint_version": self.runner.report.workspace_fingerprint_version,
        }

    async def capture_fingerprint(self, operation_id: str) -> tuple[WorkspaceFingerprint, str]:
        self.cancel_checkpoint()
        if (
            not self.ready
            or self.store.read_run(self.runner.run_id).status != RunStatus.RUNNING
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", operation_id)
        ):
            raise ExecutionUncertain("Fingerprint workspace or operation is invalid")
        request = self._helper_request(
            [
                "python",
                "-I",
                "-m",
                "coding_harness.runtime.sandbox_worker",
                "fingerprint",
            ]
        )
        # Validate hard restrictions before any Docker resource is created or inspected.
        try:
            create_plan(
                self.exporter.config,
                self.exporter.report,
                self.runner.run_id,
                request.attempt_id,
                ["true"],
                readonly=True,
            )
        except ValueError as exc:
            raise HarnessError(
                ErrorInfo(
                    code="STRICT_DOCKER_PREFLIGHT_REQUIRED",
                    layer="environment",
                    message="Strict fingerprint sandbox is unavailable",
                )
            ) from exc
        if (
            self.runner.report.workspace_fingerprint_version != "1"
            or self.runner.report.worker_protocol != "1"
        ):
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_FINGERPRINT_UNAVAILABLE",
                    layer="environment",
                    message="Execution image does not advertise fingerprint v1",
                )
            )
        prepared = [
            event
            for event in self.store.events(self.runner.run_id)
            if event.kind == "workspace.prepared"
        ]
        if (
            len(prepared) != 1
            or prepared[0].payload.get("volume_name") != self.volume_name
            or prepared[0].payload.get("image_id") != self.runner.report.image_id
        ):
            raise ExecutionUncertain("Fingerprint preparation evidence mismatch")
        scope = self._fingerprint_scope()
        scope_hash = content_hash(json.dumps(scope, sort_keys=True, ensure_ascii=True))
        await self._fingerprint_quiescent()
        self.cancel_checkpoint()
        self.store.event(
            self.runner.run_id,
            "workspace.fingerprint_intent",
            {
                "attempt_id": request.attempt_id,
                "operation_id": operation_id,
                "scope": scope,
                "scope_hash": scope_hash,
            },
        )
        identity = await self.exporter.prepare_execution(request)
        self.store.event(self.runner.run_id, "workspace.execution_created", identity.model_dump())
        result = await self.exporter.execute(request, workspace_control=True)
        self.cancel_checkpoint()
        try:

            def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
                values: dict[str, object] = {}
                for key, value in pairs:
                    if key in values:
                        raise ValueError("Duplicate fingerprint field")
                    values[key] = value
                return values

            raw = json.loads(result.stdout_preview, object_pairs_hook=unique)
            if (
                result.status != "succeeded"
                or result.exit_code != 0
                or result.truncated
                or result.error is not None
                or result.stderr_preview
                or not isinstance(raw, dict)
                or set(raw) != {"schema_version", "manifest_hash", "bytes", "files", "entries"}
            ):
                raise ValueError("Incomplete fingerprint result")
            fingerprint = WorkspaceFingerprint.model_validate(raw)
        except (ValueError, TypeError, RecursionError):
            self.store.event(
                self.runner.run_id,
                "workspace.fingerprint_failed",
                {
                    "attempt_id": request.attempt_id,
                    "operation_id": operation_id,
                    "status": result.status,
                    "exit_code": result.exit_code,
                    "artifact_refs": result.artifact_refs,
                },
            )
            await self.exporter.result_committed(identity)
            await self._fingerprint_quiescent()
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_FINGERPRINT_FAILED",
                    layer="environment",
                    message="Workspace fingerprint was not complete",
                )
            ) from None
        self.store.event(
            self.runner.run_id,
            "workspace.fingerprinted",
            {
                "attempt_id": request.attempt_id,
                "operation_id": operation_id,
                "scope_hash": scope_hash,
                "fingerprint": fingerprint.model_dump(),
                "artifact_refs": result.artifact_refs,
            },
        )
        await self.exporter.result_committed(identity)
        await self._fingerprint_quiescent()
        self.cancel_checkpoint()
        if (
            self._fingerprint_scope() != scope
            or self.store.read_run(self.runner.run_id).status != RunStatus.RUNNING
        ):
            raise ExecutionUncertain("Fingerprint execution scope changed during capture")
        return fingerprint, scope_hash

    async def check(self, run_id: str, attempt_id: str, stage: str) -> None:
        self.cancel_checkpoint()
        if run_id != self.runner.run_id or not self.ready or stage not in {"before", "after"}:
            raise ExecutionUncertain("Workspace monitor binding or readiness is unknown")
        max_attempts = 2 if stage == "before" else 1
        for probe_attempt in range(1, max_attempts + 1):
            request = self._helper_request(
                ["python", "-I", "-m", "coding_harness.runtime.sandbox_worker", "measure"]
            )
            self.store.event(
                run_id,
                "workspace.monitor_intent",
                {
                    "attempt_id": request.attempt_id,
                    "parent_attempt_id": attempt_id,
                    "stage": stage,
                },
            )
            try:
                identity = await self.runner.prepare_execution(request)
                self.store.event(run_id, "workspace.execution_created", identity.model_dump())
                result = await self.runner.execute(request, workspace_control=True)
            except TimeoutError:
                if probe_attempt < max_attempts and not self.runner.cancel_requested:
                    self.cancel_checkpoint()
                    continue
                raise
            self.cancel_checkpoint()
            if (
                result.error is not None
                and result.error.code == "COMMAND_TIMEOUT"
                and probe_attempt < max_attempts
                and not self.runner.cancel_requested
            ):
                await self.runner.result_committed(identity)
                continue
            break
        try:
            measurement = json.loads(result.stdout_preview)
            if (
                result.status != "succeeded"
                or result.truncated
                or type(measurement["bytes"]) is not int
                or type(measurement["entries"]) is not int
                or not 0 <= measurement["bytes"] <= 200 * 1024 * 1024
                or not 0 <= measurement["entries"] <= 10000
            ):
                raise ValueError("Workspace limit or incomplete measurement")
        except (ValueError, TypeError, KeyError) as exc:
            self.store.event(
                run_id,
                "workspace.monitor_failed",
                {
                    "stage": stage,
                    "parent_attempt_id": attempt_id,
                    "result": result.model_dump(mode="json"),
                },
            )
            await self.runner.result_committed(identity)
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_MONITOR_FAILED",
                    layer="budget",
                    message="Workspace cannot be safely enumerated within limits",
                )
            ) from exc
        self.store.event(
            run_id,
            "workspace.measured",
            {
                "stage": stage,
                "parent_attempt_id": attempt_id,
                "bytes": measurement["bytes"],
                "entries": measurement["entries"],
            },
        )
        await self.runner.result_committed(identity)

    async def cleanup_stopped_containers(self, run_id: str) -> None:
        if run_id != self.runner.run_id:
            raise ExecutionUncertain("Cleanup run binding mismatch")
        if not any(e.kind == "workspace.volume_created" for e in self.store.events(run_id)):
            return  # Preparation stopped before this run could create a container.
        await cleanup_stopped_containers(self.store, self.runner.client, run_id)
        if self.store.read_run(run_id).status == RunStatus.COMPLETED:
            await retire_exported_volume(self.store, self.runner.client, self.root, run_id)

    async def cleanup_graded_volume(self, project_id: str) -> None:
        """The grader verifies and records the score before releasing its temporary inputs."""
        rid = self.runner.run_id
        await cleanup_stopped_containers(self.store, self.runner.client, rid)
        await retire_exported_volume(
            self.store, self.runner.client, self.root, rid, grader_project_id=project_id
        )

    async def cleanup(self) -> None:
        # A caller's teardown may follow automatic cleanup. Never touch a replacement volume.
        if self.store.read_run(self.runner.run_id).cleanup_status == "CLEANED":
            return
        for manager in (self.runner, self.exporter):
            await manager.ensure_quiescent()
            for identity in list(manager.identities.values()):
                await manager.result_committed(identity)
        await self._verify_volume()
        result = await self.runner.client.call(["volume", "rm", self.volume_name], limit=4096)
        if result.returncode:
            raise ExecutionUncertain("Task volume removal failed")
        self.store.event(self.runner.run_id, "workspace.cleaned", {"volume_name": self.volume_name})

    async def finalize(self, run_id: str, final_output: str) -> None:
        if run_id != self.runner.run_id:
            raise ExecutionUncertain("Finalizer run binding mismatch")
        try:
            changes = await self.export()
            if changes.get("complete") is not True:
                raise WorkspaceError("INCOMPLETE_CHANGESET")
            run = self.store.read_run(run_id)
            report = completed_summary(
                self.store,
                run,
                final_output,
                self.runner.report.image_id,
                changes["changeset_hash"],
            )
            reference = self.runner.artifacts.save("run-summary", report)
            self.store.event(
                run_id, "artifact.created", {"artifact_id": reference, "kind": "run-summary"}
            )
        except (ExecutionUncertain, CancellationRequested, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise HarnessError(
                ErrorInfo(
                    code="EXPORT_FAILED",
                    layer="environment",
                    message="Final artifacts could not be completed",
                )
            ) from exc

    async def stopped(self, run_id: str, status: RunStatus, error: ErrorInfo | None) -> None:
        if run_id != self.runner.run_id or not self.ready or status == RunStatus.RECOVERY_REQUIRED:
            return
        if any(
            event.kind in {"workspace.export_intent", "workspace.exported"}
            for event in self.store.events(run_id)
        ):
            return  # Leave evidence from the original export attempt intact.
        code = error.code if error else "RUN_STOPPED"
        if code.startswith("WORKSPACE_"):
            await self.runner.ensure_quiescent()
            reason_file = self.root / "blocked-export.json"
            await asyncio.to_thread(
                reason_file.write_text, json.dumps(code[:128]), encoding="utf-8"
            )
            result = await run_job(
                "blocked", self.root / "snapshot", self.root / "changes", reason_file
            )
            self.store.event(run_id, "workspace.exported", result)
        else:
            result = await self.export()
        record = {
            "schema_version": 1,
            "run_id": run_id,
            "status": status.value,
            "verification": "NOT_GRADED",
            "stop_reason": code,
            "changeset_hash": result["changeset_hash"],
            "complete_changes": result["complete"],
            "delivery_check": result.get("delivery_check"),
        }
        reference = self.runner.artifacts.save("run-summary", json.dumps(record).encode())
        self.store.event(
            run_id, "artifact.created", {"artifact_id": reference, "kind": "run-summary"}
        )

    async def request_cancel(self, run_id: str) -> None:
        if run_id != self.runner.run_id or not self.store.read_run(run_id).cancel_requested:
            raise ValueError("Cancellation requires the bound durable request")
        self.cancel_requested = self.runner.cancel_requested = self.exporter.cancel_requested = True
        for manager in (self.runner, self.exporter):
            for identity in list(manager.identities.values()):
                await manager.cancel(identity)

    async def confirm_cancel(self, run_id: str) -> RunCancellation:
        if run_id != self.runner.run_id or not self.store.read_run(run_id).cancel_requested:
            raise ValueError("Cancellation requires the bound durable request")
        managers = (self.runner, self.exporter)
        blockers = []
        observations = []
        if self.control_uncertain or any(manager.uncertain_launches for manager in managers):
            blockers.append("CONTROL_RPC_OUTCOME_UNKNOWN")
        if any(manager.active for manager in managers):
            blockers.append("EXECUTION_RPC_PENDING")
        for manager in managers:
            for identity in list(manager.identities.values()):
                observations.append(await manager.cancel(identity))
        if any(not observation.stopped for observation in observations):
            blockers.append("EXECUTION_STOP_UNCONFIRMED")
        if self.runner.task_container is not None and not blockers:
            try:
                for identity in list(self.runner.identities.values()):
                    await self.runner.result_committed(identity)
                await self.runner.release_idle_container()
            except Exception:
                blockers.append("EXECUTION_STOP_UNCONFIRMED")
        retained = self.volume_created or self.ready or bool(observations)
        if self.volume_created or self.ready:
            try:
                await self._verify_volume()
            except Exception:
                blockers.append("WORKSPACE_OWNERSHIP_UNCONFIRMED")
        if retained:
            try:
                inventory = await self.runner.client.call(
                    [
                        "ps",
                        "--all",
                        "--no-trunc",
                        "--filter",
                        "label=com.coding-harness.managed=true",
                        "--filter",
                        f"label=com.coding-harness.run={run_id}",
                        "--format",
                        "{{.ID}}",
                    ],
                    limit=65536,
                )
                if inventory.returncode or inventory.truncated:
                    raise ValueError("Incomplete run inventory")
                ids = set(inventory.stdout.decode("ascii").split())
                known = {
                    identity.execution_id
                    for manager in managers
                    for identity in manager.identities.values()
                }
                if ids - known:
                    blockers.append("UNRECORDED_EXECUTION_RESOURCE")
            except Exception:
                blockers.append("RUN_INVENTORY_UNAVAILABLE")
        return RunCancellation(
            run_id=run_id,
            stopped=not blockers,
            executions=observations,
            blockers=blockers,
            cleanup_status="INCOMPLETE"
            if blockers
            else ("WORKSPACE_RETAINED" if retained else "NOT_REQUIRED"),
        )
