"""Run isolated helpers and reuse a task-owned container for workspace tools."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Protocol

from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain, HarnessError
from coding_harness.contracts.types import (
    CancellationResult,
    ErrorInfo,
    ExecutionIdentity,
    ExecutionRequest,
    ToolResult,
    action_hash,
)
from coding_harness.runtime.docker_client import DockerOutput, DockerRPCError, DockerTransport
from coding_harness.runtime.docker_plan import SandboxUnavailable, create_plan, require_sandbox
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.edit_worker import edit_command
from coding_harness.runtime.file_read import READ_WORKER, ReadSnapshots, page_frame
from coding_harness.runtime.project_skills import GLOBAL_PREFIX
from coding_harness.runtime.repo_map_worker import static_command
from coding_harness.runtime.shell_session import CLIENT_COMMAND, KEEPER
from coding_harness.runtime.symbol_search_worker import symbol_command, uses_symbol_search
from coding_harness.runtime.task_command import SUPERVISOR
from coding_harness.runtime.text_search_worker import (
    text_search_command,
    uses_extended_text_search,
)
from coding_harness.runtime.visual_tools import MAX_REPLY, visual_command, visual_result
from coding_harness.runtime.workspace_diff_worker import (
    diff_frame,
    diff_input_payload,
    unavailable_diff_result,
    workspace_diff_command,
)
from coding_harness.tools.file_pages import MAX_FILE_BYTES
from coding_harness.tools.hooks import SyntaxDiagnostic
from coding_harness.tools.schema import DesktopCheckCommand, relative_path
from coding_harness.tools.search_context import merge_search_context

_WORKER = ["python", "-I", "-m", "coding_harness.runtime.sandbox_worker"]
_READ_ONLY_TOOLS = frozenset({"list_files", "read_file", "search", "repo_map", "workspace_diff"})
_EDIT_SYNTAX_COMPILE = """
import hashlib, json, os, re, sys
from pathlib import Path

path, expected = json.load(sys.stdin)
p = Path(path)
if p.is_symlink() or not p.is_file():
    print(json.dumps({"ok": True}))
    raise SystemExit(0)
source = p.read_bytes()
if len(source) > 2 * 1024 * 1024 or hashlib.sha256(source).hexdigest() != expected:
    print(json.dumps({"ok": True}))
    raise SystemExit(0)
shebang = re.compile(
    rb"^#![ \\t]*(?:\\S*/)?(?:env[ \\t]+(?:-S[ \\t]+)?)?(?:python|pypy)(?:[0-9.]+)?(?:\\s|$)"
)
if p.suffix.lower() not in {".py", ".pyw", ".pyi"} and not shebang.match(source[:256]):
    print(json.dumps({"ok": True}))
    raise SystemExit(0)
try:
    compile(source, path, "exec", dont_inherit=True)
except (SyntaxError, ValueError) as exc:
    msg = (type(exc).__name__ + ": " + str(getattr(exc, "msg", exc)))[:240]
    print(json.dumps({
        "ok": False,
        "version": sys.version.split()[0],
        "line": getattr(exc, "lineno", None),
        "message": msg,
    }))
else:
    print(json.dumps({"ok": True}))
"""
_EDIT_SYNTAX_COMMAND = [
    "sh",
    "-c",
    'exec "${HARNESS_PROJECT_BIN:+$HARNESS_PROJECT_BIN/}python" -I -S -B -W ignore -c "$1"',
    "edit-syntax-check",
    _EDIT_SYNTAX_COMPILE,
]


def _library_path(request: ExecutionRequest) -> bool:
    path = request.action.arguments.get("path")
    return isinstance(path, str) and (
        path.startswith(GLOBAL_PREFIX) or path == GLOBAL_PREFIX.rstrip("/")
    )


def _worker_command(request: ExecutionRequest, *, global_skills: bool = False) -> list[str]:
    if request.action.tool_name in {"browser", "view_image"}:
        return visual_command()
    if request.action.tool_name in {"repo_map", "diagnostics"}:
        return static_command()
    if request.action.tool_name == "workspace_diff":
        return workspace_diff_command()
    if request.action.tool_name == "edit_file":
        return edit_command()
    if request.action.tool_name == "read_file":
        return (
            [*READ_WORKER, "library"] if global_skills and _library_path(request) else READ_WORKER
        )
    if uses_symbol_search(request):
        return symbol_command()
    if uses_extended_text_search(request):
        return text_search_command()
    return _WORKER


TASK_LABEL = "com.coding-harness.task-container"
VOLUME_LAYOUT_LABEL = "com.coding-harness.workspace-layout"
_INSPECT = (
    '{"id":{{json .Id}},"name":{{json .Name}},'
    '"labels":{{json .Config.Labels}},"state":{{json .State}}}'
)


class ArtifactWriter(ReadSnapshots, Protocol):
    def save(self, kind: str, data: bytes) -> str: ...


class DockerRunner:
    workspace_guard_required = True

    def __init__(
        self,
        config: SandboxConfig,
        report: DockerReport,
        run_id: str,
        client: DockerTransport,
        artifacts: ArtifactWriter,
        *,
        readonly: bool = False,
    ) -> None:
        self.config, self.report, self.run_id = config, report, run_id
        self.client, self.artifacts = client, artifacts
        self.readonly = readonly

        self.identities: dict[str, ExecutionIdentity] = {}
        self.active: dict[str, asyncio.Task[DockerOutput]] = {}
        self.bindings: dict[str, tuple[str, str]] = {}
        self.monitor_interval_seconds = 2.0
        self.task_mode = False
        self.task_image: str | None = None
        self.task_container: ExecutionIdentity | None = None
        self.launched: set[str] = set()
        self.readonly_attempts: set[str] = set()
        self._task_start_lock = asyncio.Lock()
        self.cancel_requested = False
        self.uncertain_launches = False
        self.cancelled_attempts: set[str] = set()
        self.baseline_snapshot_dir: Path | None = None
        self.global_skills = False

    @property
    def managed_processes(self) -> bool:
        return not self.readonly and (
            self.config.persistent_shell or self.config.background_processes
        )

    def cancel_checkpoint(self) -> None:
        if self.cancel_requested:
            raise CancellationRequested()

    async def prepare_execution(
        self, request: ExecutionRequest, *, import_volume_root: bool = False
    ) -> ExecutionIdentity:
        self.cancel_checkpoint()
        if request.run_id != self.run_id or request.attempt_id in self.identities:
            raise ExecutionUncertain("Duplicate or foreign execution attempt")
        if request.action.tool_name == "run_command":
            params = DesktopCheckCommand.model_validate(request.action.arguments)
            command, cwd = params.argv, params.cwd
        else:
            command, cwd = _worker_command(request, global_skills=self.global_skills), "."
        if self.task_mode:
            is_readonly = request.action.tool_name in _READ_ONLY_TOOLS
            has_conflict = (
                bool(self.identities)
                if not is_readonly
                else not self.identities.keys() <= self.readonly_attempts
            )
            if has_conflict or self.uncertain_launches:
                raise ExecutionUncertain("Task container is busy or requires reconciliation")
            if self.task_container is not None:
                identity = self.task_container.model_copy(update={"attempt_id": request.attempt_id})
                self.identities[request.attempt_id] = identity
                self.bindings[request.attempt_id] = (
                    request.tool_call_id,
                    request.action.arguments_hash,
                )
                if is_readonly:
                    self.readonly_attempts.add(request.attempt_id)
                return identity
            # PID 1 survives between exec calls and reaps orphaned children.
            command = [
                "python",
                "-I",
                "-c",
                "import signal; signal.signal(signal.SIGCHLD, signal.SIG_IGN); signal.pause()",
            ]
            if self.managed_processes:
                command = ["python", "-I", "-c", KEEPER]
            cwd = "."
        try:
            require_sandbox(self.config, self.report)
            layout = await self.verify_volume()
            if import_volume_root and layout != "project":
                raise ExecutionUncertain("New task volume layout was not confirmed")
            plan = create_plan(
                self.config,
                self.report.model_copy(update={"image_id": self.task_image})
                if self.task_mode and self.task_image
                else self.report,
                request.run_id,
                request.attempt_id,
                command,
                cwd=cwd,
                readonly=self.readonly,
                project_subpath=layout == "project" and not import_volume_root,
                global_skills=self.global_skills,
            )
        except SandboxUnavailable as exc:
            raise HarnessError(
                ErrorInfo(
                    code="STRICT_DOCKER_PREFLIGHT_REQUIRED",
                    layer="environment",
                    message="Required Docker capabilities are unavailable",
                )
            ) from exc
        self.cancel_checkpoint()
        try:
            argv = plan.argv[1:]
            if self.task_mode:
                argv.remove("--init")
                argv[1:1] = ["--label", f"{TASK_LABEL}=true"]
            output = await self.client.call(argv)
        except BaseException as exc:
            # The deterministic name and persisted PREPARED attempt allow later reconciliation.
            self.uncertain_launches = True
            raise ExecutionUncertain("Docker create result is uncertain") from exc
        container_id = output.stdout.decode("ascii", errors="ignore").strip()
        if (
            output.returncode
            or output.truncated
            or re.fullmatch(r"[a-f0-9]{64}", container_id) is None
        ):
            self.uncertain_launches = True
            detail = output.stderr[:400].decode("utf-8", errors="replace").strip()
            raise ExecutionUncertain(
                "Docker create did not confirm an execution identity "
                f"(exit {output.returncode}): {detail}"
            )
        identity = ExecutionIdentity(
            backend="docker",
            execution_id=container_id,
            container_name=plan.container_name,
            run_id=request.run_id,
            attempt_id=request.attempt_id,
        )
        if self.task_mode:
            self.task_container = identity
            if request.action.tool_name in _READ_ONLY_TOOLS:
                self.readonly_attempts.add(request.attempt_id)
        self.identities[request.attempt_id] = identity
        self.bindings[request.attempt_id] = (request.tool_call_id, request.action.arguments_hash)
        try:
            await self._inspect(identity)
        except BaseException:
            self.uncertain_launches = True
            raise
        self.cancel_checkpoint()
        return identity

    async def verify_volume(self) -> str | None:
        for attempt in (1, 2):
            self.cancel_checkpoint()
            try:
                output = await self.client.call(
                    [
                        "volume",
                        "inspect",
                        "--format",
                        '{"name":{{json .Name}},"labels":{{json .Labels}}}',
                        f"harness-{self.run_id}",
                    ],
                    timeout_seconds=30,
                    limit=4096,
                )
                break
            except TimeoutError:
                if attempt == 2:
                    raise
        try:
            data = json.loads(output.stdout)
            if (
                output.returncode
                or output.truncated
                or data["name"] != f"harness-{self.run_id}"
                or data["labels"]["com.coding-harness.managed"] != "true"
                or data["labels"]["com.coding-harness.run"] != self.run_id
            ):
                raise ValueError("Ownership mismatch")
            layout = data["labels"].get(VOLUME_LAYOUT_LABEL)
            if layout is None:
                return None  # Existing runs mount the volume root.
            if layout != "project":
                raise ValueError("Unknown workspace layout")
            return "project"
        except (ValueError, KeyError, TypeError) as exc:
            raise ExecutionUncertain("Task volume is missing or ownership is unknown") from exc

    async def _inspect(self, identity: ExecutionIdentity) -> dict[str, object]:
        for attempt in (1, 2):
            try:
                output = await self.client.call(
                    ["inspect", "--format", _INSPECT, identity.execution_id],
                    timeout_seconds=15,
                    limit=16384,
                )
                break
            except TimeoutError:
                if attempt == 2 or self.cancel_requested:
                    raise
        if output.returncode or output.truncated:
            raise ExecutionUncertain("Cannot inspect the execution container")
        try:
            result = json.loads(output.stdout)
            labels = result["labels"]
            if (
                identity.backend != "docker"
                or identity.run_id != self.run_id
                or result["id"] != identity.execution_id
                or result["name"] != f"/{identity.container_name}"
                or labels.get("com.coding-harness.managed") != "true"
                or labels.get("com.coding-harness.run") != identity.run_id
                or identity.container_name != f"harness-{labels.get('com.coding-harness.attempt')}"
                or (
                    identity.container_name != f"harness-{identity.attempt_id}"
                    and labels.get(TASK_LABEL) != "true"
                )
                or not isinstance(result["state"], dict)
            ):
                raise ValueError("Identity mismatch")
            return dict(result["state"])
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ExecutionUncertain("Execution ownership could not be verified") from exc

    async def _stop(self, identity: ExecutionIdentity) -> bool:
        state = await self._inspect(identity)
        if state.get("Running") is True or state.get("Paused") is True:
            await self.client.call(["kill", identity.execution_id], timeout_seconds=10, limit=4096)
        state = await self._inspect(identity)
        return (
            state.get("Running") is False
            and state.get("Paused") is False
            and state.get("Status") in {"created", "exited", "dead"}
        )

    async def cancel(self, identity: ExecutionIdentity) -> CancellationResult:
        try:
            task = self.active.get(identity.attempt_id)
            state = await self._inspect(identity)
            if task is not None and state.get("Status") == "created":
                # The start RPC can take effect while its attach call is still pending.
                async with asyncio.timeout(5):
                    while state.get("Status") == "created" and not task.done():
                        await asyncio.wait([task], timeout=0.1)
                        state = await self._inspect(identity)
            if state.get("Running") is True or state.get("Paused") is True:
                if self.cancel_requested:
                    self.cancelled_attempts.add(identity.attempt_id)
                await self.client.call(
                    ["stop", "--time", "2", identity.execution_id], timeout_seconds=10, limit=4096
                )
            if not await self._stop(identity):
                raise ExecutionUncertain("Container still active")
            if task is not None:
                # The attach/start RPC must settle before a final stop verification.
                async with asyncio.timeout(5):
                    await asyncio.shield(task)
            stopped = await self._stop(identity)
            return CancellationResult(
                execution_id=identity.execution_id,
                stopped=stopped,
                reason="STOP_CONFIRMED" if stopped else "STOP_UNCONFIRMED",
            )
        except (Exception, asyncio.CancelledError):
            return CancellationResult(
                execution_id=identity.execution_id, stopped=False, reason="RECONCILIATION_REQUIRED"
            )

    async def _measure(self, identity: ExecutionIdentity, *, active: bool) -> None:
        # A stopped container cannot exec. Tools themselves check the volume before/after file ops;
        # running commands are monitored through the same container resource boundary.
        if not active:
            return
        output = await self.client.call(
            ["exec", identity.execution_id, *_WORKER, "measure"], timeout_seconds=15, limit=4096
        )
        if output.returncode or output.truncated:
            state = await self._inspect(identity)
            if state.get("Running") is False:
                return  # The post-command guard will measure the now-quiescent volume.
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_MONITOR_FAILED",
                    layer="budget",
                    message="Workspace could not be reliably enumerated",
                )
            )
        try:
            data = json.loads(output.stdout)
            if (
                type(data["bytes"]) is not int
                or type(data["entries"]) is not int
                or not 0 <= data["bytes"] <= 200 * 1024 * 1024
                or not 0 <= data["entries"] <= 10000
            ):
                raise ValueError("Workspace limit")
        except (ValueError, TypeError, KeyError) as exc:
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_SIZE_LIMIT",
                    layer="budget",
                    message="Workspace exceeded its soft monitoring limit",
                )
            ) from exc

    async def execute(
        self, request: ExecutionRequest, *, workspace_control: bool = False
    ) -> ToolResult:
        self.cancel_checkpoint()
        identity = self.identities.get(request.attempt_id)
        if identity is None or request.run_id != self.run_id:
            raise ExecutionUncertain("Execution was not prepared")
        if (
            self.bindings.get(request.attempt_id)
            != (request.tool_call_id, request.action.arguments_hash)
            or action_hash(request.action.tool_name, request.action.arguments)
            != request.action.arguments_hash
        ):
            raise ExecutionUncertain("Execution action changed after preparation")
        if self.task_mode:
            if request.attempt_id in self.launched:
                raise ExecutionUncertain("Refusing to replay a task execution")
            async with self._task_start_lock:
                state = await self._inspect(identity)
                if state.get("Status") in {"created", "exited"}:
                    started = await self.client.call(["start", identity.execution_id])
                    if started.returncode:
                        raise ExecutionUncertain("Task container could not start")
                elif state.get("Status") != "running":
                    raise ExecutionUncertain("Task container is unavailable")
            self.launched.add(request.attempt_id)
        else:
            state = await self._inspect(identity)
            if state.get("Status") != "created":
                raise ExecutionUncertain("Refusing to replay an existing execution")
        self.cancel_checkpoint()
        if (
            self.global_skills
            and request.action.tool_name == "edit_file"
            and _library_path(request)
        ):
            return ToolResult(
                tool_call_id=request.tool_call_id,
                status="failed",
                error=ErrorInfo(
                    code="GLOBAL_SKILL_READ_ONLY",
                    layer="tool",
                    message="Global skills are read-only and outside the project.",
                ),
            )
        command = request.action.tool_name == "run_command"
        reading = request.action.tool_name == "read_file"
        visual = request.action.tool_name in {"browser", "view_image"}
        diffing = request.action.tool_name == "workspace_diff"
        if diffing and (
            self.baseline_snapshot_dir is None
            or not (self.baseline_snapshot_dir / "manifest.json").exists()
        ):
            return unavailable_diff_result(request.tool_call_id)
        timeout = (
            min(
                DesktopCheckCommand.model_validate(request.action.arguments).timeout_seconds,
                self.config.command_timeout_seconds,
            )
            if command
            else 30
        )
        arguments = ["start", "--attach", "--interactive", identity.execution_id]
        persistent = (
            self.task_mode and command and self.config.persistent_shell and not workspace_control
        )
        background = (
            self.task_mode
            and self.config.background_processes
            and request.action.tool_name == "background_process"
        )
        managed = persistent or background
        if self.task_mode:
            arguments = ["exec", "-i"]
            if workspace_control:
                arguments.extend(["--env", "HARNESS_PROJECT_BIN="])
            if managed:
                arguments.extend([identity.execution_id, *CLIENT_COMMAND])
            elif command:
                params = DesktopCheckCommand.model_validate(request.action.arguments)
                cwd = relative_path(params.cwd, directory=True)
                arguments.extend(
                    [
                        "--workdir",
                        "/workspace/" + cwd,
                        identity.execution_id,
                        "python",
                        "-I",
                        "-c",
                        SUPERVISOR,
                        *params.argv,
                    ]
                )
            else:
                arguments.extend(
                    [
                        identity.execution_id,
                        *_worker_command(request, global_skills=self.global_skills),
                    ]
                )
        worker_input: bytes | None
        if command and not managed:
            worker_input = None
        elif diffing:
            assert self.baseline_snapshot_dir is not None
            worker_input = await asyncio.to_thread(
                diff_input_payload, request, self.baseline_snapshot_dir
            )
        else:
            worker_input = request.model_dump_json().encode("utf-8")
        output_limit = (
            MAX_REPLY
            if visual
            else 6 * 1024 * 1024
            if diffing
            else MAX_FILE_BYTES + 1024
            if reading
            else 1024 * 1024
        )
        task = asyncio.create_task(
            self.client.call(
                arguments,
                input_bytes=worker_input,
                timeout_seconds=timeout + 15,
                limit=output_limit,
            )
        )
        self.active[request.attempt_id] = task
        error: ErrorInfo | None = None
        try:
            async with asyncio.timeout(timeout):
                while not task.done():
                    if self.cancel_requested:
                        cancellation = await self.cancel(identity)
                        if not cancellation.stopped:
                            self.uncertain_launches = True
                            raise ExecutionUncertain("Cancellation could not settle the start RPC")
                        break
                    done, _ = await asyncio.wait([task], timeout=self.monitor_interval_seconds)
                    if done:
                        break
                    if command and not workspace_control:
                        state = await self._inspect(identity)
                        if state.get("Running") is True:
                            await self._measure(identity, active=True)
                output = await asyncio.shield(task)
        except (TimeoutError, HarnessError) as exc:
            cancellation = await self.cancel(identity)
            if not cancellation.stopped:
                self.uncertain_launches = True
                raise ExecutionUncertain("Timed execution could not be reconciled") from exc
            error = (
                exc.error
                if isinstance(exc, HarnessError)
                else ErrorInfo(
                    code="COMMAND_TIMEOUT", layer="tool", message="Container execution timed out"
                )
            )
            output = task.result()
        except BaseException as exc:
            self.uncertain_launches = True
            cancellation = await asyncio.shield(self.cancel(identity))
            if not cancellation.stopped:
                # Reap any local client; this does not claim the remote execution stopped.
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise ExecutionUncertain("Execution interrupted; inspect before continuing") from exc
        finally:
            self.active.pop(request.attempt_id, None)
        cancelled = request.attempt_id in self.cancelled_attempts
        if error is not None or cancelled:
            if not await self._stop(identity):
                raise ExecutionUncertain("Container stop was not confirmed")
        state = await self._inspect(identity)
        if self.task_mode and error is None and not cancelled:
            if state.get("Status") != "running":
                raise ExecutionUncertain("Task container stopped during execution")
            if (command or visual) and not workspace_control and self.managed_processes:
                audit = await self.client.call(
                    ["exec", "-i", identity.execution_id, *CLIENT_COMMAND],
                    input_bytes=b'{"action":{"tool_name":"audit"}}',
                    timeout_seconds=15,
                    limit=1024,
                )
                if audit.returncode and not await self._stop(identity):
                    raise ExecutionUncertain("Unowned process cleanup was not confirmed")
            if (command or visual) and not workspace_control and not self.managed_processes:
                # Even if a command terminated its supervisor, no surviving process
                # may write into the next turn. PID 1 is the trusted keeper.
                probe = (
                    "import os,sys; sys.exit(any(p.isdigit() and int(p) not in (1,os.getpid()) "
                    "for p in os.listdir('/proc')))"
                )
                clean = await self.client.call(
                    ["exec", identity.execution_id, "python", "-I", "-c", probe],
                    timeout_seconds=15,
                )
                if clean.returncode and not await self._stop(identity):
                    raise ExecutionUncertain("Background process cleanup was not confirmed")
        code = output.returncode if self.task_mode else state.get("ExitCode")
        if type(code) is not int:
            raise ExecutionUncertain("Container exit code was not confirmed")
        if (
            error is None
            and not cancelled
            and not self.task_mode
            and (
                state.get("Status") != "exited"
                or state.get("Running") is not False
                or state.get("Paused") is not False
                or code != output.returncode
            )
        ):
            await self._stop(identity)
            raise ExecutionUncertain("Docker attach and exited state did not agree")
        if cancelled:
            error = CancellationRequested().error
        if visual:
            if error is not None:
                return ToolResult(
                    tool_call_id=request.tool_call_id,
                    status="cancelled" if cancelled else "failed",
                    error=error,
                )
            return await asyncio.to_thread(
                visual_result,
                request,
                output.stdout if not output.truncated and not code else b"",
                self.artifacts,
            )
        if reading and output.stdout.startswith(b"READ/1 "):
            try:
                if output.truncated or code != 0:
                    raise ValueError("Incomplete read")
                page = page_frame(request, output.stdout, self.artifacts)
                output = DockerOutput(
                    output.returncode, page.model_dump_json().encode(), b"", False
                )
            except ValueError:
                output = DockerOutput(output.returncode, b"", b"", True)
        if diffing and output.stdout.startswith(b"DIFF/1 "):
            try:
                if output.truncated or code != 0 or self.baseline_snapshot_dir is None:
                    raise ValueError("Incomplete workspace diff")
                framed = await asyncio.to_thread(
                    diff_frame, request, output.stdout, self.baseline_snapshot_dir
                )
                output = DockerOutput(
                    output.returncode, framed.model_dump_json().encode(), b"", False
                )
            except ValueError:
                output = DockerOutput(output.returncode, b"", b"", True)
        refs = [
            self.artifacts.save(kind, raw)
            for kind, raw in (("stdout", output.stdout), ("stderr", output.stderr))
            if raw
        ]
        if not command and error is None:
            try:
                if output.truncated or code != 0:
                    raise ValueError("Worker failed")
                result = ToolResult.model_validate_json(output.stdout)
                if result.tool_call_id != request.tool_call_id:
                    raise ValueError("Result identity mismatch")
                if request.action.tool_name == "search":
                    # Protocol-v1 images may still return a window for each hit.
                    result = merge_search_context(result)
                return result.model_copy(update={"artifact_refs": refs})
            except ValueError:
                error = ErrorInfo(
                    code="WORKER_PROTOCOL_ERROR",
                    layer="tool",
                    message="Sandbox worker returned an invalid result",
                )
        return ToolResult(
            tool_call_id=request.tool_call_id,
            status="cancelled"
            if cancelled
            else "succeeded"
            if code == 0 and error is None
            else "failed",
            exit_code=code,
            stdout_preview=output.stdout[:16384].decode("utf-8", errors="replace"),
            stderr_preview=output.stderr[:16384].decode("utf-8", errors="replace"),
            artifact_refs=refs,
            error=error,
            truncated=output.truncated or len(output.stdout) > 16384 or len(output.stderr) > 16384,
            data={"simulated": False},
        )

    async def result_committed(self, identity: ExecutionIdentity) -> None:
        if self.task_mode:
            if (
                self.identities.get(identity.attempt_id) != identity
                or identity.attempt_id in self.active
            ):
                raise ExecutionUncertain("Task tool completion is not settled")
            del self.identities[identity.attempt_id]
            self.bindings.pop(identity.attempt_id)
            self.launched.discard(identity.attempt_id)
            self.readonly_attempts.discard(identity.attempt_id)
            self.cancelled_attempts.discard(identity.attempt_id)
            return
        if identity.attempt_id not in self.identities or not await self._stop(identity):
            raise ExecutionUncertain("Cleanup ownership or stop state is unknown")
        output = await self.client.call(["rm", identity.execution_id])
        if output.returncode:
            raise ExecutionUncertain("Stopped container removal failed")
        del self.identities[identity.attempt_id]
        self.cancelled_attempts.discard(identity.attempt_id)
        self.bindings.pop(identity.attempt_id, None)

    async def release_idle_container(self) -> None:
        identity = self.task_container
        if identity is None:
            return
        if self.active or self.identities or not await self._stop(identity):
            raise ExecutionUncertain("Cannot release an unsettled task container")
        output = await self.client.call(["rm", identity.execution_id])
        if output.returncode:
            raise ExecutionUncertain("Task container removal failed")
        self.task_container = None

    async def ensure_quiescent(self) -> None:
        await self.release_idle_container()
        if self.active:
            raise ExecutionUncertain("An execution RPC is still pending")
        for identity in list(self.identities.values()):
            if not await self._stop(identity):
                raise ExecutionUncertain("An execution has not stopped")

    async def ruff_diagnostics(self, path: str, expected_hash: str) -> list[str]:
        if not self.task_mode or self.task_container is None or self.cancel_requested:
            return []
        from coding_harness.runtime.ruff_diagnostics import RUFF_SCRIPT

        reply = await self.client.call(
            ["exec", "-i", self.task_container.execution_id, "python", "-I", "-c", RUFF_SCRIPT],
            input_bytes=json.dumps([path, expected_hash]).encode(),
            timeout_seconds=7,
            limit=8192,
        )
        if reply.returncode or reply.truncated:
            return []
        issues = json.loads(reply.stdout)
        if not isinstance(issues, list):
            return []
        return [item[:240] for item in issues[:12] if isinstance(item, str)]

    async def check_python_syntax(self, path: str, expected_hash: str) -> SyntaxDiagnostic | None:
        if not self.task_mode or self.task_container is None or self.cancel_requested:
            return None
        try:
            output = await self.client.call(
                ["exec", "-i", self.task_container.execution_id, *_EDIT_SYNTAX_COMMAND],
                input_bytes=json.dumps([path, expected_hash]).encode("utf-8"),
                timeout_seconds=10,
                limit=16384,
            )
        except (DockerRPCError, TimeoutError, OSError):
            return None
        if output.returncode or output.truncated:
            return None
        try:
            payload = json.loads(output.stdout)
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("ok") is not False:
            return None
        line = payload.get("line")
        message = payload.get("message")
        version = payload.get("version")
        if (
            not isinstance(message, str)
            or not isinstance(version, str)
            or (line is not None and type(line) is not int)
        ):
            return None
        return SyntaxDiagnostic(line=line, message=message, python_version=version)
