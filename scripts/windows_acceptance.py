"""Run deterministic Windows host acceptance cases and retain their evidence."""

import argparse
import hashlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

BASELINE = b"value = 1\r\n"
CANDIDATE = b"value = 2\r\n"
USER_EDIT = b"value = 9\r\n"
SOURCE = "中文 空格.py"
CANCEL_TASK = "Windows acceptance: interrupt the running fixture"
IMAGE = re.compile(r"(?:sha256:|[A-Za-z0-9._:/-]+@sha256:)[a-f0-9]{64}")
RUN_ID = re.compile(r"run_[a-f0-9]{32}")
type ExitCodes = int | tuple[int, ...]


class AcceptanceError(Exception):
    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def require(condition: object, message: str) -> None:
    if not condition:
        raise AcceptanceError(message)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(value, dict), f"Expected a JSON object in {path.name}")
    return value


class Acceptance:
    def __init__(self, root: Path, phase: str, powershell: str | None) -> None:
        self.root = root
        self.state = root / "控制 状态"
        self.config = root / "config.toml"
        self.logs = (
            Path(tempfile.mkdtemp(prefix="恢复 核对 ", dir=root))
            if phase == "CancelVerify"
            else root
        )
        self.report_path = self.logs / f"{phase}.report.json"
        self.steps: list[dict] = []
        self.report = {
            "schema_version": 1,
            "phase": phase,
            "platform": platform.platform(),
            "windows_host": os.name == "nt",
            "powershell": powershell,
            "python": platform.python_version(),
            "steps": self.steps,
            "evidence": str(root),
            "report": str(self.report_path),
        }

    def result(self, status: str, detail: str | None = None) -> None:
        record = {
            **self.report,
            "status": status,
            "windows_phase_status": status if os.name == "nt" else "NOT_RUN_PLATFORM",
            "detail": detail,
        }
        write_json(self.report_path, record)
        print(json.dumps(record, ensure_ascii=True), flush=True)

    def argv(self, *args: str) -> list[str]:
        return [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-m",
            "coding_harness",
            "--state-dir",
            str(self.state),
            "--config",
            str(self.config),
            *args,
        ]

    def record_step(self, name: str, stdout: Path, stderr: Path, code: int | None) -> None:
        self.steps.append(
            {"step": name, "exit_code": code, "stdout": stdout.name, "stderr": stderr.name}
        )

    def call(self, name: str, *args: str, expected: ExitCodes = 0) -> Path:
        stdout, stderr = self.logs / f"{name}.stdout", self.logs / f"{name}.stderr"
        with stdout.open("wb") as out, stderr.open("wb") as err:
            try:
                process = subprocess.run(
                    self.argv(*args),
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    timeout=180,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                self.record_step(name, stdout, stderr, None)
                raise AcceptanceError(f"{name} timed out. Inspect the recorded state.") from None
        self.record_step(name, stdout, stderr, process.returncode)
        accepted = (expected,) if isinstance(expected, int) else expected
        if process.returncode == 4 and 4 not in accepted:
            raise AcceptanceError(f"{name} reported a platform or Docker blocker", exit_code=4)
        require(
            process.returncode in accepted, f"{name} exit {process.returncode}, expected {expected}"
        )
        return stdout

    def json_step(self, name: str, *args: str, expected: ExitCodes = 0) -> dict:
        return read_json(self.call(name, *args, "--json", expected=expected))

    def trace(self, run_id: str, label: str) -> list[dict]:
        path = self.call(label, "trace", run_id, "--format", "jsonl")
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        require(events and all(e["run_id"] == run_id for e in events), "Trace identity mismatch")
        order = [event["seq"] for event in events]
        require(order == sorted(set(order)), "Trace order is invalid")
        return events

    def preflight(self, *, require_docker: bool) -> None:
        flags = ("--require-docker",) if require_docker else ()
        doctor = self.json_step("doctor", "doctor", *flags, expected=(0, 4) if flags else 0)
        docker = doctor["docker"]
        self.report["docker"] = docker
        if require_docker:
            if docker["status"] == "BLOCKED_ENVIRONMENT":
                raise AcceptanceError(
                    "Docker preflight: " + ", ".join(docker["blockers"]), exit_code=4
                )
            require(
                docker["status"] == "PREFLIGHT_READY_NOT_VERIFIED"
                and self.steps[-1]["exit_code"] == 0,
                "Unexpected Docker preflight result",
            )


def run_id(output: dict) -> str:
    value = output["run"]["run_id"]
    require(isinstance(value, str) and RUN_ID.fullmatch(value), "Run ID is invalid")
    return value


def script_tool(name: str, arguments: dict) -> list[dict]:
    return [
        {
            "kind": "tool_call_delta",
            "index": 0,
            "tool_name": name,
            "arguments_json": json.dumps(arguments, ensure_ascii=True),
        },
        {"kind": "turn_completed", "stop_reason": "tool_calls"},
    ]


def script_file(root: Path, turns: list[list[dict]]) -> Path:
    path = root / "fixture.json"
    write_json(
        path,
        {
            "schema_version": 1,
            "turns": [
                *turns,
                [
                    {"kind": "text_delta", "text": "Acceptance fixture finished."},
                    {"kind": "turn_completed", "stop_reason": "end"},
                ],
            ],
        },
    )
    return path


def offline(case: Acceptance) -> None:
    case.call("help", "--help")
    case.preflight(require_docker=False)
    demo = case.json_step("demo", "demo")
    identifier = run_id(demo)
    status = case.json_step("status", "status", identifier)
    require(
        status["run"]["status"] == "COMPLETED" and status["run"]["execution_mode"] == "simulated",
        "Offline demo did not complete in simulated mode",
    )
    require(not status["model_requests"], "Unexpected paid-model ledger in offline demo")
    events = case.trace(identifier, "trace")
    require(events[-1]["kind"] == "run.completed", "Offline trace does not record completion")
    case.report["run_id"] = identifier


def verify_windows_rollback(
    case: Acceptance, project: Path, source_run: str, apply_id: str, backup: Path
) -> None:
    source = project / SOURCE
    baseline, candidate = backup.stat(), source.stat()
    prepared = case.json_step(
        "prepare-rollback", "prepare-rollback", apply_id, "--project", str(project), expected=3
    )
    operation = prepared["operation"]
    rollback_id = operation["rollback_id"]
    require(re.fullmatch(r"rollback_[a-f0-9]{32}", rollback_id), "Invalid rollback identity")
    case.report["rollback_id"] = rollback_id
    case.json_step("rollback-before-approval", "rollback", rollback_id, expected=3)
    approved = case.json_step("approve-rollback", "approve", source_run, operation["approval_id"])
    require(
        approved["operation_executed"] is False
        and source.read_bytes() == CANDIDATE
        and backup.read_bytes() == BASELINE,
        "Rollback approval unexpectedly modified the files",
    )
    restored = case.json_step("rollback", "rollback", rollback_id)
    journal = restored["file_journal"]
    retained = Path(".harness", rollback_id, "0000.original")
    require(
        restored["status"] == "ROLLED_BACK"
        and restored["files_written"] == 1
        and len(journal) == 1
        and journal[0]["state"] == "RESTORED"
        and journal[0]["slot_path"] == retained.as_posix()
        and journal[0]["windows_moved"]["content_hash"] == hashlib.sha256(BASELINE).hexdigest()
        and journal[0]["windows_displaced"]["content_hash"]
        == hashlib.sha256(CANDIDATE).hexdigest(),
        "Windows rollback did not record both versions",
    )
    counter = project / retained
    current, displaced = source.stat(), counter.stat()
    require(
        source.read_bytes() == BASELINE
        and (current.st_dev, current.st_ino) == (baseline.st_dev, baseline.st_ino)
        and counter.read_bytes() == CANDIDATE
        and candidate.st_ino != 0
        and (displaced.st_dev, displaced.st_ino) == (candidate.st_dev, candidate.st_ino)
        and not backup.exists(),
        "Windows rollback did not preserve the original and displaced file identities",
    )
    evidence = case.json_step(
        "review-rolled-back", "review-rollback-recovery", rollback_id, "--project", str(project)
    )
    observed = evidence["review"]["entries"]
    require(
        len(observed) == 1
        and observed[0]["assessment"] == "RECORDED_RESTORE_OBSERVED"
        and observed[0]["counter_state"] == "EXPECTED_CANDIDATE",
        "Rollback recovery review did not confirm both versions",
    )


def docker_workflow(case: Acceptance, project_parent: Path | None) -> None:
    case.preflight(require_docker=True)
    if project_parent is None:
        project = case.root / "项目 空格"
        project.mkdir()
    else:
        project = Path(tempfile.mkdtemp(prefix="harness 项目 ", dir=project_parent))
    case.report["project"] = str(project)
    case.report["cross_drive"] = (
        os.name == "nt" and project.drive.casefold() != case.state.drive.casefold()
    )
    source = project / SOURCE
    source.write_bytes(BASELINE)
    edit = {
        "path": SOURCE,
        "operation": "update",
        "expected_hash": hashlib.sha256(BASELINE).hexdigest(),
        "content": CANDIDATE.decode("ascii"),
    }
    script = script_file(
        case.root, [script_tool("read_file", {"path": SOURCE}), script_tool("edit_file", edit)]
    )
    result = case.json_step(
        "run",
        "run",
        "--project",
        str(project),
        "--task",
        "Update CRLF fixture",
        "--script",
        str(script),
    )
    identifier = run_id(result)
    case.report["run_id"] = identifier
    require(
        result["run"]["status"] == "COMPLETED" and result["run"]["execution_mode"] == "docker",
        "Docker fixture did not complete",
    )
    require(not result["model_requests"], "Unexpected paid-model ledger for a scripted fixture")
    diff = case.json_step("diff", "diff", identifier)
    changes = diff["changeset"]
    require(
        changes["complete"]
        and [(row["path"], row["operation"]) for row in changes["changes"]] == [(SOURCE, "update")],
        "Frozen export does not match the expected update",
    )
    require(source.read_bytes() == BASELINE, "Docker run modified the host fixture")
    source.write_bytes(USER_EDIT)
    reviewed = case.json_step(
        "review-conflict", "review-apply", identifier, "--project", str(project), expected=7
    )
    require(
        reviewed["review"]["status"] == "CONFLICT" and source.read_bytes() == USER_EDIT,
        "Review failed to preserve the conflicting host edit",
    )
    source.write_bytes(BASELINE)
    plan = case.json_step(
        "prepare", "prepare-apply", identifier, "--project", str(project), expected=3
    )
    operation = plan["operation"]
    apply_id = operation["operation_id"]
    require(re.fullmatch(r"apply_[a-f0-9]{32}", apply_id), "Invalid apply operation identity")
    original = source.stat()
    case.json_step("before-approval", "apply", operation["operation_id"], expected=3)
    approved = case.json_step("approve", "approve", identifier, operation["approval_id"])
    require(
        approved["operation_executed"] is False and source.read_bytes() == BASELINE,
        "Approval unexpectedly modified host bytes",
    )
    applied = case.json_step("apply", "apply", operation["operation_id"])
    require(
        applied["status"] == "APPLIED" and source.read_bytes() == CANDIDATE,
        "Approved writeback did not preserve the expected CRLF bytes",
    )
    retained = Path(".harness", apply_id, "0000.original")
    journal = applied["file_journal"]
    require(
        applied["files_written"] == 1
        and len(journal) == 1
        and journal[0]["state"] == "APPLIED"
        and journal[0]["path"] == SOURCE
        and journal[0]["slot_path"] == retained.as_posix(),
        "Applied file was not recorded with its expected retained slot",
    )
    backup = project / retained
    confirmed = backup.stat()
    require(
        backup.read_bytes() == BASELINE
        and original.st_ino != 0
        and (confirmed.st_dev, confirmed.st_ino) == (original.st_dev, original.st_ino),
        "Writeback did not retain the exact original CRLF file",
    )
    evidence = case.json_step(
        "review-applied", "review-apply-recovery", apply_id, "--project", str(project)
    )
    observed = evidence["review"]["entries"]
    require(
        len(observed) == 1
        and observed[0]["assessment"] == "RECORDED_RESULT_OBSERVED"
        and observed[0]["retained_state"] == "BASELINE",
        "Recovery review did not confirm the applied file and retained baseline",
    )
    if os.name == "nt":
        verify_windows_rollback(case, project, identifier, apply_id, backup)
    cleaned = case.json_step("cleanup", "cleanup", "--run", identifier)
    require(cleaned["status"] == "CLEANED", "Docker cleanup did not confirm completion")
    status = case.json_step("status", "status", identifier)
    require(status["run"]["status"] == "COMPLETED", "Writeback changed the source run status")
    case.trace(identifier, "trace")


def observed_attempt(state: Path) -> tuple[str, dict] | None:
    database = state / "state.sqlite3"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        rows = db.execute("SELECT run_id, data FROM tool_attempts").fetchall()
    if not rows:
        return None
    require(
        len(rows) == 1 and RUN_ID.fullmatch(rows[0][0]), "Unexpected cancellation fixture attempts"
    )
    identifier, raw = rows[0]
    attempt = json.loads(raw)
    require(
        attempt["run_id"] == identifier and attempt["action"]["tool_name"] == "run_command",
        "Cancellation fixture attempt binding is invalid",
    )
    return identifier, attempt


def monitor_cancel_run(state: Path) -> dict | None:
    try:
        observed = observed_attempt(state)
    except sqlite3.OperationalError:
        return None  # The controller may still be creating or committing the database.
    if observed is None:
        return None
    identifier, attempt = observed
    identity = attempt["execution_identity"] or {}
    execution = identity.get("execution_id", "")
    if (
        attempt["status"] != "STARTED"
        or identity.get("backend") != "docker"
        or not re.fullmatch(r"[a-f0-9]{64}", execution)
    ):
        return None
    try:
        inspect = subprocess.run(
            [
                "docker",
                "inspect",
                "--type",
                "container",
                "--format",
                "{{.State.Running}}",
                execution,
            ],
            capture_output=True,
            timeout=3,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if inspect.returncode == 0 and inspect.stdout.strip() == b"true":
        return {
            "run_id": identifier,
            "attempt_id": attempt["attempt_id"],
            "execution_id": execution,
        }
    return None


def cancel_start(case: Acceptance, *, interactive: bool) -> None:
    case.preflight(require_docker=True)
    project = case.root / "项目 取消"
    project.mkdir()
    (project / SOURCE).write_bytes(BASELINE)
    script = script_file(
        case.root,
        [script_tool("run_command", {"argv": ["python", "-c", "import time; time.sleep(55)"]})],
    )
    write_json(case.root / "cancel-case.json", {"schema_version": 1, "task": CANCEL_TASK})
    command = case.argv(
        "run", "--project", str(project), "--task", CANCEL_TASK, "--script", str(script), "--json"
    )
    stdout, stderr = case.root / "cancel-run.stdout", case.root / "cancel-run.stderr"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        process = subprocess.Popen(command, stdout=out, stderr=err)
        marker = None
        interrupted = False
        deadline = time.monotonic() + 180
        try:
            while process.poll() is None and time.monotonic() < deadline:
                if marker is None:
                    marker = monitor_cancel_run(case.state)
                    if marker is not None:
                        write_json(case.root / "running.json", marker)
                        if interactive:
                            print(
                                "Fixture container is running. Press Ctrl+C once now.",
                                file=sys.stderr,
                                flush=True,
                            )
                        else:
                            case.json_step(
                                "cancel-active", "cancel", marker["run_id"], expected=(0, 6, 130)
                            )
                time.sleep(0.25)
        except KeyboardInterrupt:
            interrupted = True
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass  # The next phase can report the active controller without claiming a stop.
    case.record_step("cancel-run", stdout, stderr, process.poll())
    if process.returncode == 4:
        raise AcceptanceError("cancel-run reported a platform blocker", exit_code=4)
    require(marker is not None, "No running container was observed before the interruption")
    case.report["run_id"] = marker["run_id"]
    if process.returncode is None:
        raise AcceptanceError(
            "The original controller is still active. Reopen the evidence to inspect it.",
            exit_code=6,
        )
    if not interactive:
        require(process.returncode in {6, 130}, "The cancellation fixture unexpectedly completed")
        return
    require(
        interrupted or process.returncode in {6, 130, 0xC000013A, -1073741510},
        "The fixture exited without the expected interruption",
    )


def cancel_verify(case: Acceptance) -> None:
    fixture = read_json(case.root / "cancel-case.json")
    require(
        fixture == {"schema_version": 1, "task": CANCEL_TASK}, "Cancellation fixture is invalid"
    )
    marker = read_json(case.root / "running.json")
    identity = observed_attempt(case.state)
    require(identity is not None, "Cancellation fixture does not contain a tool attempt")
    identifier, attempt = identity
    require(
        marker
        == {
            "run_id": identifier,
            "attempt_id": attempt["attempt_id"],
            "execution_id": attempt["execution_identity"]["execution_id"],
        },
        "Observed container identity differs from persistent evidence",
    )
    case.report["run_id"] = identifier
    status = case.json_step("status-interrupted", "status", identifier)
    run = status["run"]
    require(
        run["task_text"] == CANCEL_TASK and run["execution_mode"] == "docker",
        "Run does not belong to the cancellation fixture",
    )
    require(
        run["status"] in {"RUNNING", "RECOVERY_REQUIRED", "CANCELLED"},
        "No interrupted run or durable cancellation to verify",
    )
    if run["status"] != "CANCELLED":
        recovery = case.json_step("resume", "resume", identifier, expected=6)
        if recovery.get("status") == "RECOVERY_PENDING":
            raise AcceptanceError("The original controller still owns the run", exit_code=6)
        require(
            recovery.get("recovery", {}).get("run_id") == identifier,
            "Resume did not record a recovery observation",
        )
    cancelled = case.json_step("cancel", "cancel", identifier, expected=(6, 130))
    if cancelled["cancellation_confirmed"] is not True or cancelled["run"]["status"] != "CANCELLED":
        case.trace(identifier, "cancel-trace")
        raise AcceptanceError(
            "Cancellation remains unconfirmed. Recovery evidence was retained.", exit_code=6
        )
    cleaned = case.json_step("cancel-cleanup", "cleanup", "--run", identifier)
    require(cleaned["status"] == "CLEANED", "Cancellation resources were not cleaned")
    require(
        (case.root / "项目 取消" / SOURCE).read_bytes() == BASELINE,
        "Cancelled fixture unexpectedly modified the host project",
    )
    require(
        observed_attempt(case.state)[1]["attempt_id"] == attempt["attempt_id"],
        "Cancellation replayed or replaced the original attempt",
    )
    case.trace(identifier, "cancel-trace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("Offline", "Docker", "CancelActive", "CancelStart", "CancelVerify")
    )
    parser.add_argument("--powershell")
    parser.add_argument("--image")
    parser.add_argument("--evidence-parent", type=Path)
    parser.add_argument("--project-parent", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.phase == "CancelVerify":
        if args.evidence is None or any((args.image, args.evidence_parent, args.project_parent)):
            parser.error("CancelVerify needs the existing --evidence directory")
        if not args.evidence.is_dir():
            parser.error("--evidence must name an existing fixture directory")
        root = args.evidence.resolve()
        if not (root / "cancel-case.json").is_file():
            parser.error("--evidence does not contain a cancellation fixture")
    else:
        if args.evidence is not None or (
            args.project_parent is not None and args.phase != "Docker"
        ):
            parser.error("--evidence is for CancelVerify and --project-parent is for Docker")
        if args.phase != "Offline" and (not args.image or not IMAGE.fullmatch(args.image)):
            parser.error("Docker and cancellation runs require a local immutable --image reference")
        if args.phase == "Offline" and args.image is not None:
            parser.error("Offline does not take --image")
        parent = args.evidence_parent or Path(tempfile.gettempdir())
        for directory in (parent, args.project_parent):
            if directory is not None and not directory.is_dir():
                parser.error("Fixture parent paths must be existing directories")
        if (
            os.name == "nt"
            and args.project_parent is not None
            and parent.resolve().drive.casefold() == args.project_parent.resolve().drive.casefold()
        ):
            parser.error("--project-parent must be on a different drive from the evidence parent")
        root = Path(tempfile.mkdtemp(prefix="harness 验收 ", dir=parent.resolve()))
    case = Acceptance(root, args.phase, args.powershell)
    print(f"Evidence directory: {root}", file=sys.stderr, flush=True)
    try:
        if args.phase != "CancelVerify":
            configuration = f"[sandbox]\nimage = {json.dumps(args.image)}\n" if args.image else ""
            case.config.write_text(configuration, encoding="utf-8")
        if args.phase == "Offline":
            offline(case)
        elif args.phase == "Docker":
            docker_workflow(case, args.project_parent.resolve() if args.project_parent else None)
        elif args.phase in {"CancelStart", "CancelActive"}:
            interactive = args.phase == "CancelStart"
            cancel_start(case, interactive=interactive)
            if interactive:
                case.result("INTERRUPTED_VERIFY_REQUIRED")
                return 130
            cancel_verify(case)
        else:
            cancel_verify(case)
        case.result("PASS")
        return 0
    except AcceptanceError as exc:
        status = {4: "BLOCKED_ENVIRONMENT", 6: "RECOVERY_REQUIRED"}.get(exc.exit_code, "FAILED")
        case.result(status, str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        case.result("INTERRUPTED_VERIFY_REQUIRED", "Inspect the recorded fixture in a new terminal")
        return 130
    except (
        OSError,
        TypeError,
        KeyError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        case.result("FAILED", f"Acceptance evidence unavailable ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
