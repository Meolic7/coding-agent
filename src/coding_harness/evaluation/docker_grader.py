"""Trusted grader composition. Fresh volumes, fixed pytest argv, no model and no host execution."""

import asyncio
import hashlib
import json
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from coding_harness import __version__
from coding_harness.config import SandboxConfig
from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain, HarnessError
from coding_harness.contracts.evaluation import CandidateSource, GradeCase, GradingResult
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.types import (
    ErrorInfo,
    PolicyContext,
    RunStatus,
    ToolCall,
    content_hash,
    new_id,
)
from coding_harness.contracts.workspace import ChangeSet
from coding_harness.core.application import Application
from coding_harness.evaluation.candidates import CandidateRejected, ValidatedCandidate
from coding_harness.evaluation.catalog import FixtureBundle
from coding_harness.evaluation.files import EvaluationDirectory, _json, parse_control_json
from coding_harness.evaluation.reports import parse_junit, report_status
from coding_harness.evaluation.sources import source_evidence
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.docker_client import DockerCLI, DockerTransport
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import RegistryRejected, TrialRegistry
from coding_harness.tools.executor import Gateway
from coding_harness.tools.schema import RunCommand, normalize


def grading_argv(bundle: FixtureBundle) -> list[str]:
    argv = [
        "env",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "PYTEST_ADDOPTS=",
        "PYTEST_PLUGINS=",
        "python",
        "-I",
        "-m",
        "pytest",
        "-c",
        "/dev/null",
        "--rootdir=/workspace",
        "--noconftest",
        "--import-mode=importlib",
        "-o",
        "pythonpath=/workspace",
        "-o",
        "addopts=",
        "-p",
        "no:cacheprovider",
        "--junitxml=grader/results.xml",
        "-q",
        *bundle.manifest.fail_to_pass,
        *bundle.manifest.pass_to_pass,
    ]
    normalize(
        "run_command",
        RunCommand(argv=argv, timeout_seconds=bundle.manifest.grader_timeout_seconds).model_dump(
            mode="json"
        ),
    )
    return argv


def _materialize(bundle: FixtureBundle, candidate: ValidatedCandidate, project: Path) -> None:
    if candidate.review.baseline_manifest_hash != bundle.manifest.baseline_manifest_hash:
        raise CandidateRejected("CANDIDATE_FIXTURE_MISMATCH")
    for item in (*candidate.files, *bundle.grader_files):
        path = project / item.entry.path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("xb") as stream:
            stream.write(item.data)
        path.chmod(0o755 if item.entry.executable else 0o644)


def _verify_grade(
    store: SQLiteStore, artifacts: LocalArtifacts, reference: str, grade: GradingResult
) -> None:
    """Require the exact scored result in the run, audit log and durable artifact."""
    run = store.read_run(artifacts.run_id)
    events = store.events(artifacts.run_id)
    (start,) = [e for e in events if e.kind == "grading.prepared"]
    (export,) = [e for e in events if e.kind == "workspace.exported"]
    (result,) = [e for e in events if e.kind == "grading.result_prepared"]
    (end,) = [e for e in events if e.kind == "run.completed"]
    expected = grade.model_dump_json()
    if (
        run.run_id != grade.run_id
        or run.run_id != artifacts.run_id
        or run.purpose != "grader"
        or run.status != RunStatus.COMPLETED
        or run.error is not None
        or run.final_output != expected
        or not start.seq < export.seq < result.seq < end.seq
        or start.payload
        != {
            "fixture_id": grade.fixture_id,
            "fixture_version": grade.fixture_version,
            "manifest_hash": grade.manifest_hash,
            "candidate_hash": grade.final_manifest_hash,
            "case": grade.case,
            "image_id": grade.image_id,
        }
        or result.payload != {"artifact_id": reference, "status": grade.status}
    ):
        raise ValueError("GRADING_RESULT_AUDIT_MISMATCH")
    data = expected.encode()
    with EvaluationDirectory(artifacts.root) as directory:
        raw = directory.read_relative(reference, len(data))
        details = parse_control_json(directory.read_relative(f"{reference}.json", 1024))
    if raw != data or details != {
        "artifact_id": reference,
        "run_id": grade.run_id,
        "kind": "grading-result",
        "size": len(data),
        "content_hash": hashlib.sha256(data).hexdigest(),
    }:
        raise ValueError("GRADING_RESULT_ARTIFACT_MISMATCH")


class DockerGrader:
    def __init__(
        self,
        state_dir: Path,
        config: SandboxConfig,
        report: DockerReport,
        store: SQLiteStore,
        *,
        client: DockerTransport | None = None,
        on_created: Callable[[str], None] | None = None,
        trial: TrialReference | None = None,
    ) -> None:
        self.state_dir, self.config, self.report, self.store = state_dir, config, report, store
        self.client = client or DockerCLI()
        self.on_created = on_created
        self.trial = trial

    async def evaluate(
        self,
        bundle: FixtureBundle,
        candidate: ValidatedCandidate,
        case: GradeCase,
        *,
        source: CandidateSource | None = None,
    ) -> GradingResult:
        metadata = bundle.manifest
        if (
            self.config.image != metadata.image_ref
            or self.report.image_reference != metadata.image_ref
            or self.report.image_id != metadata.image_ref
        ):
            raise CandidateRejected("GRADING_IMAGE_BINDING_MISMATCH")
        argv = grading_argv(bundle)
        create_plan(self.config, self.report, new_id("run"), new_id("attempt"), argv)
        if (
            candidate.review.baseline_manifest_hash != metadata.baseline_manifest_hash
            or candidate.review.policy_hash != bundle.original.review.policy_hash
            or candidate.review.fixture_id != metadata.fixture_id
            or candidate.review.fixture_version != metadata.version
        ):
            raise CandidateRejected("CANDIDATE_FIXTURE_MISMATCH")
        expected_hash = (
            bundle.reference.review.final_manifest_hash
            if case == "reference"
            else bundle.original.review.final_manifest_hash
            if case in {"original", "empty"}
            else None
        )
        if expected_hash is not None and candidate.review.final_manifest_hash != expected_hash:
            raise CandidateRejected("GRADING_CASE_BINDING_MISMATCH")
        if (case == "candidate") != (source is not None):
            raise CandidateRejected("GRADING_SOURCE_BINDING_REQUIRED")
        if (
            source is not None
            and source_evidence(self.store, source.run_id, candidate.review) != source
        ):
            raise CandidateRejected("GRADING_SOURCE_EVIDENCE_MISMATCH")
        plan_hash = content_hash(
            json.dumps(
                {
                    "kind": "trusted-grader-v1",
                    "source": source.model_dump(mode="json") if source is not None else None,
                    "fixture": metadata.model_dump(mode="json"),
                    "candidate": candidate.review.final_manifest_hash,
                    "case": case,
                    "image_id": self.report.image_id,
                    "argv": argv,
                },
                sort_keys=True,
            )
        )
        task = f"Trusted grading {metadata.fixture_id} {case}"
        if self.trial is None:
            run = Application.initialize_run(
                self.store,
                task,
                metadata.budget,
                plan_hash,
                metadata.baseline_manifest_hash,
                "docker",
                purpose="grader",
            )
        else:
            if source is None:
                raise RegistryRejected("TRIAL_GRADING_REQUIRES_AGENT_SOURCE")
            registry = TrialRegistry(self.store)
            slots = [
                slot
                for slot in registry.record(self.trial.plan_id).plan.trials
                if slot.trial_id == self.trial.trial_id
            ]
            if len(slots) != 1 or (
                slots[0].fixture_id != metadata.fixture_id
                or slots[0].fixture_version != metadata.version
                or slots[0].fixture_manifest_hash != content_hash(metadata.model_dump_json())
            ):
                raise RegistryRejected("TRIAL_GRADER_FIXTURE_MISMATCH")
            run = registry.allocate_grader(
                self.trial,
                agent_run_id=source.run_id,
                task=task,
                budget=metadata.budget,
                model_hash=plan_hash,
                project_id=metadata.baseline_manifest_hash,
            )
        if self.on_created is not None:
            self.on_created(run.run_id)
        artifacts = LocalArtifacts(self.state_dir, run.run_id)
        runner = DockerRunner(self.config, self.report, run.run_id, self.client, artifacts)
        workspace = DockerWorkspace(runner, self.state_dir, self.store)
        gateway = Gateway(runner, WorkspacePolicy(), self.store, guard=workspace)
        started = time.perf_counter()
        preparation_seconds = execution_seconds = 0.0
        status, error_code, exit_code, tests = "INFRA_ERROR", None, None, []
        uncertain = monitor_failed = False
        project_id: str | None = None
        with run_lock(self.state_dir / "locks", run.run_id):
            self.store.transition(run.run_id, RunStatus.RUNNING, phase="preparing")
            self.store.event(
                run.run_id,
                "grading.prepared",
                {
                    "fixture_id": metadata.fixture_id,
                    "fixture_version": metadata.version,
                    "manifest_hash": content_hash(metadata.model_dump_json()),
                    "candidate_hash": candidate.review.final_manifest_hash,
                    "case": case,
                    "image_id": self.report.image_id,
                },
            )

            async def watch_cancel() -> None:
                nonlocal monitor_failed
                try:
                    while True:
                        if self.store.read_run(run.run_id).cancel_requested:
                            await workspace.request_cancel(run.run_id)
                            return
                        await asyncio.sleep(0.05)
                except Exception:
                    monitor_failed = True

            monitor = asyncio.create_task(watch_cancel())
            try:
                async with asyncio.timeout(180):
                    with tempfile.TemporaryDirectory(prefix="harness-grade-input-") as temporary:
                        project = Path(temporary) / "project"
                        project.mkdir(mode=0o700)
                        _materialize(bundle, candidate, project)
                        # Grader sessions identify the fixture, not this temporary input path.
                        project_id = content_hash(str(project.absolute()))
                        await workspace.prepare(project)
                    preparation_seconds = time.perf_counter() - started
                    workspace.cancel_checkpoint()
                    if monitor_failed:
                        raise ExecutionUncertain("Grading cancellation monitor failed")
                    self.store.set_phase(run.run_id, "grading")
                    execution_started = time.perf_counter()
                    result = await gateway.execute(
                        ToolCall(
                            tool_call_id=new_id("call"),
                            model_turn_id=new_id("grading"),
                            tool_name="run_command",
                            arguments=RunCommand(
                                argv=argv, timeout_seconds=metadata.grader_timeout_seconds
                            ).model_dump(mode="json"),
                        ),
                        PolicyContext(run_id=run.run_id, revision=run.policy_revision),
                    )
                    execution_seconds = time.perf_counter() - execution_started
                    exit_code = result.exit_code
                    workspace.cancel_checkpoint()
                    if monitor_failed:
                        raise ExecutionUncertain("Grading cancellation monitor failed")
                    if result.error is not None:
                        status = (
                            "TIMEOUT" if result.error.code == "COMMAND_TIMEOUT" else "INFRA_ERROR"
                        )
                        error_code = result.error.code
                    else:
                        self.store.set_phase(run.run_id, "exporting")
                        exported = await workspace.export()
                        if exported.get("complete") is not True:
                            raise CandidateRejected("GRADING_EXPORT_INCOMPLETE")
                        with EvaluationDirectory(workspace.root / "changes") as output:
                            changes = ChangeSet.model_validate(
                                _json(output.read_file("changes.json", 8 * 1024 * 1024))
                            )
                        if any(
                            change.path.startswith("grader/")
                            and change.path != "grader/results.xml"
                            for change in changes.changes
                        ):
                            status, error_code = "INVALID_CHANGESET", "GRADING_TEST_FILES_MODIFIED"
                        else:
                            report = next(
                                (
                                    change
                                    for change in changes.changes
                                    if change.path == "grader/results.xml"
                                ),
                                None,
                            )
                            if (
                                report is None
                                or report.new_hash is None
                                or report.size > 1024 * 1024
                            ):
                                raise CandidateRejected("GRADING_REPORT_MISSING")
                            with EvaluationDirectory(workspace.root / "changes" / "blobs") as blobs:
                                raw = blobs.read(report.new_hash, report.size)
                            if (
                                len(raw) != report.size
                                or hashlib.sha256(raw).hexdigest() != report.new_hash
                            ):
                                raise CandidateRejected("GRADING_REPORT_HASH_MISMATCH")
                            tests = parse_junit(raw, metadata.fail_to_pass + metadata.pass_to_pass)
                            status, error_code = report_status(
                                exit_code if exit_code is not None else -1, tests
                            )
            except CancellationRequested:
                status, error_code = "CANCELLED", "CANCEL_REQUESTED"
            except CandidateRejected as exc:
                status, error_code = "INFRA_ERROR", str(exc)
            except HarnessError as exc:
                status, error_code = "INFRA_ERROR", exc.error.code
            except (Exception, asyncio.CancelledError):
                uncertain = True
                status, error_code = "INFRA_ERROR", "GRADING_EXECUTION_UNCERTAIN"
            finally:
                if self.store.read_run(run.run_id).cancel_requested:
                    try:
                        async with asyncio.timeout(30):
                            await asyncio.shield(monitor)
                            await workspace.request_cancel(run.run_id)
                            cancellation = await workspace.confirm_cancel(run.run_id)
                        if monitor_failed:
                            raise ExecutionUncertain("Cancellation monitor failed")
                        self.store.record_cancel(cancellation)
                        status = "CANCELLED" if cancellation.stopped else "INFRA_ERROR"
                        error_code = (
                            "CANCEL_REQUESTED"
                            if cancellation.stopped
                            else "GRADING_STOP_UNCONFIRMED"
                        )
                    except (Exception, asyncio.CancelledError):
                        uncertain = True
                        status, error_code = "INFRA_ERROR", "GRADING_STOP_UNCONFIRMED"
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
            grade = GradingResult.model_validate(
                {
                    "run_id": run.run_id,
                    "fixture_id": metadata.fixture_id,
                    "fixture_version": metadata.version,
                    "case": case,
                    "status": status,
                    "image_id": self.report.image_id,
                    "sandbox_config_hash": content_hash(self.config.model_dump_json()),
                    "effective_timeout_seconds": min(
                        metadata.grader_timeout_seconds, self.config.command_timeout_seconds
                    ),
                    "manifest_hash": content_hash(metadata.model_dump_json()),
                    "final_manifest_hash": candidate.review.final_manifest_hash,
                    "exit_code": exit_code,
                    "tests": tests,
                    "error_code": error_code,
                    "preparation_seconds": preparation_seconds,
                    "execution_seconds": execution_seconds,
                    "total_seconds": time.perf_counter() - started,
                    "package_version": __version__,
                    "source": source,
                }
            )
            reference = artifacts.save("grading-result", grade.model_dump_json().encode())
            self.store.event(
                run.run_id,
                "grading.result_prepared",
                {
                    "artifact_id": reference,
                    "status": status,
                },
            )
            current = self.store.read_run(run.run_id)
            if current.status == RunStatus.RUNNING:
                self.store.transition(
                    run.run_id,
                    RunStatus.RECOVERY_REQUIRED if uncertain else RunStatus.COMPLETED,
                    phase="recovery" if uncertain else "done",
                    final_output=grade.model_dump_json(),
                    error=ErrorInfo(
                        code=error_code, layer="environment", message="Grading needs inspection"
                    )
                    if error_code
                    else None,
                )
                if project_id and grade.status in {"PASSED", "FAILED_TESTS"}:
                    # A failed test is a valid grade. A cleanup failure cannot reverse it.
                    try:
                        _verify_grade(self.store, artifacts, reference, grade)
                        await workspace.cleanup_graded_volume(project_id)
                    except Exception:
                        with suppress(Exception):
                            self.store.event(
                                run.run_id,
                                "workspace.cleanup_blocked",
                                {"error_code": "GRADING_CLEANUP_UNCONFIRMED"},
                            )
            return grade
