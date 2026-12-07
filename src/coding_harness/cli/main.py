import asyncio
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Never

import typer
from filelock import Timeout
from platformdirs import user_config_path, user_data_path
from pydantic import ValidationError
from rich.console import Console

from coding_harness import __version__
from coding_harness.applying.cancel import cancel_apply
from coding_harness.applying.execute import apply_in_worker
from coding_harness.applying.prepare import prepare_apply, prepare_apply_resume
from coding_harness.applying.project import ApplyReviewRejected
from coding_harness.applying.recovery import ApplyRecoveryRejected, recovery_review_in_worker
from coding_harness.applying.recovery_decision import read_decision, recovery_decision_in_worker
from coding_harness.applying.review import review_in_worker
from coding_harness.applying.rollback import prepare_rollback, prepare_rollback_continuation
from coding_harness.applying.rollback_cancel import cancel_rollback
from coding_harness.applying.rollback_execute import rollback_in_worker
from coding_harness.applying.rollback_recovery import (
    RollbackRecoveryRejected,
    rollback_recovery_in_worker,
)
from coding_harness.applying.rollback_recovery_decision import (
    read_rollback_decision,
    rollback_decision_in_worker,
)
from coding_harness.applying.version_cleanup import (
    inspect_version_cleanup,
    prepare_version_cleanup,
    review_version_cleanup,
)
from coding_harness.applying.version_cleanup_execute import cleanup_version_in_worker
from coding_harness.bootstrap import (
    DemoScenario,
    build_approval_continuation,
    build_cancellation,
    build_checkpoint_run,
    build_demo,
    build_docker_run,
    build_live_run,
    build_recovered_continuation,
    build_recovery,
    cleanup_run,
    prepare_live_model,
    validate_run_preflight,
)
from coding_harness.config import Config, ContextConfig, PolicyConfig, load_config
from coding_harness.contracts.apply_recovery import ApplyRecoveryChoice
from coding_harness.contracts.checkpoint import (
    CheckpointRejected,
    CheckpointRestart,
    WorkspaceCheckpointSource,
)
from coding_harness.contracts.errors import (
    ApprovalRejected,
    ExecutionUncertain,
    HarnessError,
    RecoveryNotAllowed,
)
from coding_harness.contracts.evaluation import FixtureValidation
from coding_harness.contracts.recovery import RecoveryDecisionRejected, observation_hash
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.rollback_recovery import RollbackRecoveryChoice
from coding_harness.contracts.types import Budget, Run, RunStatus, RunSummary, content_hash, utc_now
from coding_harness.core.application import Application
from coding_harness.evaluation.batch import (
    BatchRejected,
    ScriptedBatchRunner,
    inspect_batch,
    load_batch,
    prepare_batch,
)
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.catalog import inspect_suite, load_fixture
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.evaluation.files import inspect_candidate
from coding_harness.evaluation.live_batch import (
    inspect_live_batch,
    load_live_batch,
    prepare_live_batch,
)
from coding_harness.evaluation.live_runner import LiveBatchRunner
from coding_harness.evaluation.registry import prepare_registration
from coding_harness.evaluation.reporting import load_plan, summarize_plan, summarize_registered_plan
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.evaluation.validation import validate_fixture
from coding_harness.memory.service import ProjectMemories
from coding_harness.memory.sources import MemoryRejected
from coding_harness.models.scripts import load_script
from coding_harness.policy.approvals import ApprovalService
from coding_harness.runtime.checkpoints import inspect_checkpoint
from coding_harness.runtime.diff import DiffRejected, read_run_diff
from coding_harness.runtime.docker_cleanup import CleanupBlocked
from coding_harness.runtime.docker_plan import SandboxUnavailable
from coding_harness.runtime.doctor import DockerReport, doctor
from coding_harness.runtime.host_paths import validate_host_paths
from coding_harness.runtime.recovered_export import finish_recovered_export
from coding_harness.runtime.recovered_workspace import capture_workspace
from coding_harness.runtime.run_setup import SetupRejected, load_setup
from coding_harness.runtime.trace_export import read_otlp_trace
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.apply_recovery import ApplyRecoveryDecisionRejected
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.locks import run_lock
from coding_harness.state.recovered_runs import RecoveredRunRejected, RecoveredRuns
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.rollback_recovery_decision import RollbackRecoveryDecisionRejected
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import RegistryRejected, TrialRegistry
from coding_harness.state.version_cleanup import VersionCleanupRejected

app = typer.Typer(no_args_is_help=True, help="Coding Agent Harness — offline demo and Docker runs.")
eval_app = typer.Typer(no_args_is_help=True, help="Independent evaluation preparation.")
app.add_typer(eval_app, name="eval")
memory_app = typer.Typer(
    no_args_is_help=True, help="Explicit project memory; never executes commands."
)
app.add_typer(memory_app, name="memory")
console = Console(stderr=True, markup=False, highlight=False)
_EXIT = {
    RunStatus.COMPLETED: 0,
    RunStatus.BUDGET_EXCEEDED: 5,
    RunStatus.RECOVERY_REQUIRED: 6,
    RunStatus.FAILED: 7,
    RunStatus.CANCELLED: 130,
    RunStatus.WAITING_APPROVAL: 8,
}


def safe_text(value: str) -> str:
    return "".join(
        char
        if char in "\n\t" or not unicodedata.category(char).startswith("C")
        else f"\\u{ord(char):04x}"
        for char in value
    )


def output(value: object, *, as_json: bool) -> None:
    encoded = json.dumps(value, ensure_ascii=True, indent=None if as_json else 2)
    typer.echo(encoded)


async def execute_cli_run(application: Application, run_id: str) -> RunSummary:
    """Let the active controller settle its RPCs after a terminal interrupt."""
    controller = asyncio.create_task(application.execute(run_id))
    try:
        return await asyncio.shield(controller)
    except asyncio.CancelledError:
        if controller.done():
            return controller.result()
        application.store.request_cancel(run_id)
        return await controller


def interrupted_controller(as_json: bool, run_id: str | None = None) -> Never:
    output(
        {
            "status": "CONTROLLER_INTERRUPTED",
            "run_id": run_id,
            "error_code": "STOP_NOT_CONFIRMED",
            "cancellation_confirmed": False,
        },
        as_json=as_json,
    )
    raise typer.Exit(6) from None


@dataclass(frozen=True)
class Options:
    state_dir: Path
    config_path: Path | None

    def config(self) -> Config:
        try:
            return load_config(self.config_path, user_config_path("coding-harness") / "config.toml")
        except (OSError, ValueError, ValidationError):
            console.print("Invalid or unreadable user configuration (values omitted).")
            raise typer.Exit(2) from None


@app.callback()
def main(
    ctx: typer.Context,
    state_dir: Annotated[Path | None, typer.Option(help="Local control state directory.")] = None,
    config: Annotated[
        Path | None, typer.Option(help="Explicit trusted TOML configuration.")
    ] = None,
) -> None:
    ctx.obj = Options(state_dir or user_data_path("coding-harness"), config)


def options(ctx: typer.Context) -> Options:
    assert isinstance(ctx.obj, Options)
    return ctx.obj


def trial_reference(plan_id: str | None, trial_id: str | None) -> TrialReference | None:
    if (plan_id is None) != (trial_id is None):
        raise RegistryRejected("TRIAL_REFERENCE_REQUIRES_PLAN_AND_TRIAL")
    if plan_id is None or trial_id is None:
        return None
    try:
        return TrialReference(plan_id=plan_id, trial_id=trial_id)
    except ValueError:
        raise RegistryRejected("TRIAL_REFERENCE_INVALID") from None


def _memory_operation(
    ctx: typer.Context,
    project: Path,
    operation: str,
    as_json: bool,
    memory_id: str = "",
    run_id: str = "",
    attempt_id: str = "",
    preserve_file: str = "",
) -> None:
    settings = options(ctx)
    store: SQLiteStore | None = None
    try:
        source, control = project.resolve(strict=True), settings.state_dir.resolve()
        if source.is_relative_to(control) or control.is_relative_to(source):
            raise MemoryRejected("MEMORY_CONTROL_DIRECTORY_OVERLAP")
        if not (settings.state_dir / "state.sqlite3").is_file():
            if operation in {"list", "check"}:
                output({"status": "EMPTY", "memories": [], "commands_executed": 0}, as_json=as_json)
                return
            raise KeyError(memory_id)
        store = SQLiteStore(settings.state_dir / "state.sqlite3")
        service = ProjectMemories(store, settings.state_dir, project)
        result: dict[str, object] = {"commands_executed": 0, "project_id": service.project_id}
        recorders = {
            "record": service.record,
            "record-structure": service.record_structure,
            "record-failure": service.record_failure,
        }
        if operation in recorders:
            result.update(
                status="RECORDED",
                memory=recorders[operation](run_id, attempt_id).model_dump(mode="json"),
            )
        elif operation == "record-constraint":
            memory = service.record_constraint(run_id, attempt_id, preserve_file)
            result.update(status="RECORDED", memory=memory.model_dump(mode="json"))
        elif operation in {"list", "check"}:
            memories = service.memories() if operation == "list" else service.check()
            unavailable = operation == "check" and any(
                item.validity == "UNKNOWN" for item in memories
            )
            result.update(
                status="CHECK_UNAVAILABLE"
                if unavailable
                else "LISTED"
                if operation == "list"
                else "CHECKED",
                memories=[item.model_dump(mode="json") for item in memories],
            )
            output(result, as_json=as_json)
            if unavailable:
                raise typer.Exit(6)
            return
        elif operation == "disable":
            result.update(
                status="DISABLED", memory=service.disable(memory_id).model_dump(mode="json")
            )
        elif operation == "delete":
            service.delete(memory_id)
            result.update(status="DELETED", memory_id=memory_id)
        output(result, as_json=as_json)
    except MemoryRejected as exc:
        output({"status": "MEMORY_REJECTED", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "MEMORY_OR_SOURCE_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@memory_app.command(name="record-command")
def memory_record(
    ctx: typer.Context,
    run_id: str,
    attempt_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a supported test or build command from a completed Docker Agent run."""
    _memory_operation(ctx, project, "record", as_json, run_id=run_id, attempt_id=attempt_id)


@memory_app.command(name="record-structure")
def memory_record_structure(
    ctx: typer.Context,
    run_id: str,
    attempt_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record an observed file listing from a completed Docker Agent run."""
    _memory_operation(
        ctx, project, "record-structure", as_json, run_id=run_id, attempt_id=attempt_id
    )


@memory_app.command(name="record-failure")
def memory_record_failure(
    ctx: typer.Context,
    run_id: str,
    attempt_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a supported command's nonzero exit against a verified baseline."""
    _memory_operation(ctx, project, "record-failure", as_json, run_id=run_id, attempt_id=attempt_id)


@memory_app.command(name="record-constraint")
def memory_record_constraint(
    ctx: typer.Context,
    run_id: str,
    attempt_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    preserve_file: Annotated[
        str, typer.Option(help="Confirm preservation of this read_file path.", min=1)
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Confirm a file-preservation constraint bound to a verified Docker read."""
    _memory_operation(
        ctx,
        project,
        "record-constraint",
        as_json,
        run_id=run_id,
        attempt_id=attempt_id,
        preserve_file=preserve_file,
    )


@memory_app.command(name="list")
def memory_list(
    ctx: typer.Context,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List project memories and their last explicit file check; does not scan files."""
    _memory_operation(ctx, project, "list", as_json)


@memory_app.command(name="check")
def memory_check(
    ctx: typer.Context,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Compare bounded project file hashes; never executes or imports project code."""
    _memory_operation(ctx, project, "check", as_json)


@memory_app.command(name="disable")
def memory_disable(
    ctx: typer.Context,
    memory_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Disable a memory within the selected project."""
    _memory_operation(ctx, project, "disable", as_json, memory_id=memory_id)


@memory_app.command(name="delete")
def memory_delete(
    ctx: typer.Context,
    memory_id: str,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Delete a memory row; retain only its audit identity and source evidence hash."""
    _memory_operation(ctx, project, "delete", as_json, memory_id=memory_id)


@app.command()
def version() -> None:
    """Show the installed package version."""
    typer.echo(__version__)


@eval_app.command(name="inspect-candidate")
def inspect_candidate_command(
    baseline: Annotated[Path, typer.Option(help="Explicit original snapshot control directory.")],
    candidate: Annotated[Path, typer.Option(help="Explicit frozen export control directory.")],
    policy_dir: Annotated[Path, typer.Option(help="Trusted directory containing policy.json.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Validate candidate bytes only. Does not execute tests or assign a passing grade."""
    try:
        prepared = inspect_candidate(baseline, candidate, policy_dir)
        output(prepared.review.model_dump(mode="json"), as_json=as_json)
    except CandidateRejected as exc:
        output(
            {
                "status": "INVALID_CHANGESET"
                if str(exc).startswith("CANDIDATE_")
                else "INVALID_EVALUATION_INPUT",
                "error_code": str(exc),
            },
            as_json=as_json,
        )
        raise typer.Exit(2) from None


@eval_app.command(name="inspect-fixtures")
def inspect_fixtures_command(
    fixtures: Annotated[Path, typer.Option(help="Explicit trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check development fixture structure and bytes. Does not run original/reference tests."""
    try:
        inspected = inspect_suite(fixtures)
        output(inspected.model_dump(mode="json"), as_json=as_json)
    except CandidateRejected as exc:
        output({"status": "INVALID_FIXTURE", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None


@eval_app.command(name="register")
def register_evaluation_command(
    ctx: typer.Context,
    plan_dir: Annotated[Path, typer.Option(help="Trusted unbound plan.json directory.")],
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Register an immutable local denominator; never starts Docker or a model."""
    settings = options(ctx)
    store: SQLiteStore | None = None
    try:
        root, control = fixtures.resolve(strict=True), settings.state_dir.resolve()
        if root.is_relative_to(control) or control.is_relative_to(root):
            raise CandidateRejected("EVALUATION_CONTROL_DIRECTORY_OVERLAP")
        prepared = prepare_registration(load_plan(plan_dir), root)
        store = SQLiteStore(settings.state_dir / "state.sqlite3")
        registered = TrialRegistry(store).register(prepared)
        output(
            {
                "status": "REGISTERED_IN_LOCAL_STATE",
                "registration": registered.model_dump(mode="json"),
                "runs_started": 0,
            },
            as_json=as_json,
        )
    except (CandidateRejected, RegistryRejected) as exc:
        output({"status": "INVALID_REGISTRATION", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "REGISTRY_UNAVAILABLE", "error_code": "CONTROL_EVIDENCE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


def _scripted_batch_command(
    ctx: typer.Context,
    registered_plan: str,
    inputs_dir: Path,
    fixtures: Path,
    as_json: bool,
    *,
    execute: bool,
) -> None:
    runner: ScriptedBatchRunner | None = None
    try:
        definition = load_batch(inputs_dir)
        if definition.plan_id != registered_plan:
            raise BatchRejected("BATCH_PLAN_SELECTION_MISMATCH")
        prepared = prepare_batch(definition, fixtures, options(ctx).state_dir)
        if not execute:
            output(inspect_batch(prepared), as_json=as_json)
            return
        runner = ScriptedBatchRunner(prepared)
        result = asyncio.run(runner.run())
        output(result.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(
            4
            if result.status == "BLOCKED_ENVIRONMENT"
            else 8
            if result.status == "WAITING_APPROVAL"
            else 6
            if result.status == "ATTENTION"
            else 0
            if result.report.summary.passed == result.report.summary.planned
            else 7
        )
    except KeyboardInterrupt:
        interrupted_controller(as_json, runner.active_run_id if runner else None)
    except (BatchRejected, CandidateRejected, RegistryRejected) as exc:
        output({"status": "INVALID_BATCH_INPUT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except Timeout:
        output(
            {"status": "BATCH_CONTROLLER_BUSY", "error_code": "BATCH_LOCK_BUSY"}, as_json=as_json
        )
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError, KeyError):
        output(
            {"status": "BATCH_UNAVAILABLE", "error_code": "BATCH_CONTROL_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@eval_app.command(name="inspect-batch")
def inspect_batch_command(
    ctx: typer.Context,
    registered_plan: Annotated[str, typer.Option(help="Immutable local plan ID.")],
    inputs_dir: Annotated[Path, typer.Option(help="Trusted directory containing inputs.json.")],
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Validate every scripted input without Docker probes, credentials or state writes."""
    _scripted_batch_command(ctx, registered_plan, inputs_dir, fixtures, as_json, execute=False)


@eval_app.command(name="run-scripted")
def run_scripted_batch_command(
    ctx: typer.Context,
    registered_plan: Annotated[str, typer.Option(help="Immutable local plan ID.")],
    inputs_dir: Annotated[Path, typer.Option(help="Trusted directory containing inputs.json.")],
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run unallocated scripted trials and independent grading; never calls a live model."""
    _scripted_batch_command(ctx, registered_plan, inputs_dir, fixtures, as_json, execute=True)


@eval_app.command(name="inspect-live")
def inspect_live_batch_command(
    ctx: typer.Context,
    registered_plan: Annotated[str, typer.Option(help="Immutable local plan ID.")],
    inputs_dir: Annotated[Path, typer.Option(help="Trusted live inputs.json directory.")],
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Validate public live-batch inputs; never reads credentials, probes Docker or starts runs."""
    try:
        definition = load_live_batch(inputs_dir)
        if definition.plan_id != registered_plan:
            raise BatchRejected("BATCH_PLAN_SELECTION_MISMATCH")
        result = inspect_live_batch(definition, fixtures, options(ctx).state_dir)
        output(result, as_json=as_json)
    except (BatchRejected, CandidateRejected, RegistryRejected) as exc:
        output({"status": "INVALID_BATCH_INPUT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError, KeyError):
        output(
            {"status": "BATCH_UNAVAILABLE", "error_code": "BATCH_CONTROL_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@eval_app.command(name="run-live")
def run_live_batch_command(
    ctx: typer.Context,
    registered_plan: Annotated[str, typer.Option(help="Immutable local plan ID.")],
    inputs_dir: Annotated[Path, typer.Option(help="Trusted live inputs.json directory.")],
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Explicitly run live model trials and independent grading; may incur provider charges."""
    runner: LiveBatchRunner | None = None
    try:
        definition = load_live_batch(inputs_dir)
        if definition.plan_id != registered_plan:
            raise BatchRejected("BATCH_PLAN_SELECTION_MISMATCH")
        prepared = prepare_live_batch(definition, fixtures, options(ctx).state_dir)
        runner = LiveBatchRunner(prepared)
        result = asyncio.run(runner.run())
        output(result.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(
            4
            if result.status == "BLOCKED_ENVIRONMENT"
            else 8
            if result.status == "WAITING_APPROVAL"
            else 6
            if result.status == "ATTENTION"
            else 0
            if result.report.summary.passed == result.report.summary.planned
            else 7
        )
    except KeyboardInterrupt:
        interrupted_controller(as_json, runner.active_run_id if runner else None)
    except HarnessError as exc:
        output(
            {"status": "INVALID_MODEL_CONFIGURATION", "error_code": exc.error.code},
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    except (BatchRejected, CandidateRejected, RegistryRejected) as exc:
        output({"status": "INVALID_BATCH_INPUT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except Timeout:
        output(
            {"status": "BATCH_CONTROLLER_BUSY", "error_code": "BATCH_LOCK_BUSY"}, as_json=as_json
        )
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError, KeyError):
        output(
            {"status": "BATCH_UNAVAILABLE", "error_code": "BATCH_CONTROL_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@eval_app.command(name="trials")
def evaluation_trials_command(
    ctx: typer.Context,
    plan_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read the complete registered plan and allocated identities without migrating state."""
    store: SQLiteStore | None = None
    try:
        store = SQLiteStore.read_only(options(ctx).state_dir / "state.sqlite3")
        registry = TrialRegistry(store)
        record = registry.record(plan_id)
        bindings = registry.bindings(plan_id)
        output(
            {
                "status": "REGISTERED_IN_LOCAL_STATE",
                "registration": record.model_dump(mode="json"),
                "bindings": [b.model_dump(mode="json") for b in bindings],
                "runs_started": 0,
            },
            as_json=as_json,
        )
    except RegistryRejected as exc:
        output({"status": "INVALID_TRIAL_SELECTION", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError, KeyError):
        output(
            {"status": "REGISTRY_UNAVAILABLE", "error_code": "CONTROL_EVIDENCE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@eval_app.command(name="report")
def evaluation_report_command(
    ctx: typer.Context,
    fixtures: Annotated[Path, typer.Option(help="Trusted local10 fixture directory.")],
    plan_dir: Annotated[
        Path | None, typer.Option(help="Trusted directory containing explicit plan.json.")
    ] = None,
    registered_plan: Annotated[
        str | None, typer.Option(help="Use an immutable local registration.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Summarize all declared trial slots using recorded evidence; never starts a trial."""
    settings = options(ctx)
    try:
        if (plan_dir is None) == (registered_plan is None):
            raise CandidateRejected("EVALUATION_REPORT_REQUIRES_ONE_PLAN_SOURCE")
        root, control = fixtures.resolve(strict=True), settings.state_dir.resolve()
        if root.is_relative_to(control) or control.is_relative_to(root):
            raise CandidateRejected("EVALUATION_CONTROL_DIRECTORY_OVERLAP")
        if registered_plan is not None:
            result = summarize_registered_plan(registered_plan, root, settings.state_dir)
        else:
            assert plan_dir is not None
            result = summarize_plan(load_plan(plan_dir), root, settings.state_dir)
        output(result.model_dump(mode="json"), as_json=as_json)
    except (CandidateRejected, RegistryRejected) as exc:
        output({"status": "INVALID_REPORT_INPUT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError, KeyError):
        output(
            {"status": "REPORT_UNAVAILABLE", "error_code": "CONTROL_EVIDENCE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@eval_app.command(name="validate-fixtures")
def validate_fixtures_command(
    ctx: typer.Context,
    fixtures: Annotated[Path, typer.Option(help="Explicit trusted fixture directory.")],
    suite: Annotated[Literal["local10"], typer.Option()] = "local10",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run original/reference/empty tests in independent strictly preflighted grading volumes."""
    settings = options(ctx)
    config = settings.config()
    try:
        source, control = fixtures.resolve(strict=True), settings.state_dir.resolve()
        if control.is_relative_to(source) or source.is_relative_to(control):
            raise CandidateRejected("EVALUATION_CONTROL_DIRECTORY_OVERLAP")
        inspected = inspect_suite(source)
        bundles = [
            load_fixture(source / item.fixture_id, item.fixture_id) for item in inspected.fixtures
        ]
        reports = {}
        for image_ref in sorted({bundle.manifest.image_ref for bundle in bundles}):
            sandbox = config.sandbox.model_copy(update={"image": image_ref})
            diagnostics = doctor(sandbox)
            docker = diagnostics.get("docker")
            if (
                not isinstance(docker, dict)
                or docker.get("status") != "PREFLIGHT_READY_NOT_VERIFIED"
            ):
                output(
                    {
                        "status": "BLOCKED_ENVIRONMENT",
                        "error_code": "STRICT_DOCKER_PREFLIGHT_REQUIRED",
                        "suite": suite,
                        "fixture_structure": inspected.status,
                        "doctor": diagnostics,
                        "graded_jobs": 0,
                    },
                    as_json=as_json,
                )
                raise typer.Exit(4)
            reports[image_ref] = DockerReport.model_validate(docker)
    except CandidateRejected as exc:
        output({"status": "INVALID_FIXTURE", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (ValueError, OSError):
        output(
            {"status": "INVALID_FIXTURE", "error_code": "FIXTURE_INPUT_INVALID"}, as_json=as_json
        )
        raise typer.Exit(2) from None

    store: SQLiteStore | None = None
    current_run_id: str | None = None
    validations: list[FixtureValidation] = []

    def remember(run_id: str) -> None:
        nonlocal current_run_id
        current_run_id = run_id

    try:
        store = SQLiteStore(settings.state_dir / "state.sqlite3")

        async def execute() -> None:
            assert store is not None
            for bundle in bundles:
                if not as_json:
                    console.print(
                        f"Validating {bundle.manifest.fixture_id} in fresh grading volumes."
                    )
                grader = DockerGrader(
                    settings.state_dir,
                    config.sandbox.model_copy(update={"image": bundle.manifest.image_ref}),
                    reports[bundle.manifest.image_ref],
                    store,
                    on_created=remember,
                )
                validation = await validate_fixture(bundle, grader)
                validations.append(validation)
                if validation.status in {"INFRA_ERROR", "CANCELLED"}:
                    return

        asyncio.run(execute())
        cancelled = any(result.status == "CANCELLED" for result in validations)
        pending = [bundle.manifest.fixture_id for bundle in bundles[len(validations) :]]
        incomplete = bool(pending) or any(result.not_run_cases for result in validations)
        valid = all(result.status == "VALIDATED" for result in validations) and not incomplete
        state = (
            "CANCELLED"
            if cancelled
            else "INCOMPLETE"
            if incomplete
            else ("VALIDATED" if valid else "VALIDATION_FAILED")
        )
        output(
            {
                "status": state,
                "suite": suite,
                "version": inspected.version,
                "development_usage": "DEVELOPMENT_REVIEWED",
                "planned_grading_jobs": len(bundles) * 3,
                "graded_jobs": sum(len(result.results) for result in validations),
                "not_run_fixtures": pending,
                "fixtures": [result.model_dump(mode="json") for result in validations],
                "model_requests": 0,
            },
            as_json=as_json,
        )
        recovery = current_run_id is not None and (
            store.read_run(current_run_id).status == RunStatus.RECOVERY_REQUIRED
        )
        raise typer.Exit(130 if cancelled else 6 if recovery else 0 if valid else 7)
    except KeyboardInterrupt:
        interrupted_controller(as_json, current_run_id)
    except (
        sqlite3.Error,
        OSError,
        ValueError,
        HarnessError,
        ExecutionUncertain,
        Timeout,
        SandboxUnavailable,
    ):
        output(
            {
                "status": "RECOVERY_REQUIRED",
                "error_code": "GRADING_CONTROL_UNAVAILABLE",
                "run_id": current_run_id,
                "completed_fixtures": len(validations),
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@eval_app.command(name="grade-candidate")
def grade_candidate_command(
    ctx: typer.Context,
    run_id: str,
    fixtures: Annotated[Path, typer.Option(help="Explicit trusted local10 fixture directory.")],
    fixture: Annotated[str, typer.Option(help="Fixture ID, F01 through F10.")],
    registered_plan: Annotated[str | None, typer.Option(help="Registered plan ID.")] = None,
    trial_id: Annotated[str | None, typer.Option(help="Registered trial slot ID.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Grade a frozen Agent run against a trusted fixture in a new grading volume."""
    settings = options(ctx)
    config = settings.config()
    store: SQLiteStore | None = None
    grading_run_id: str | None = None

    def remember(created: str) -> None:
        nonlocal grading_run_id
        grading_run_id = created

    try:
        reference = trial_reference(registered_plan, trial_id)
        source_root, control = fixtures.resolve(strict=True), settings.state_dir.resolve()
        if control.is_relative_to(source_root) or source_root.is_relative_to(control):
            raise CandidateRejected("EVALUATION_CONTROL_DIRECTORY_OVERLAP")
        suite = inspect_suite(source_root)
        if fixture not in {item.fixture_id for item in suite.fixtures}:
            raise CandidateRejected("FIXTURE_ID_INVALID")
        bundle = load_fixture(source_root / fixture, fixture)
        database = settings.state_dir / "state.sqlite3"
        if not database.is_file():
            raise CandidateRejected("SOURCE_RUN_NOT_FOUND")
        store = SQLiteStore(database)
        candidate, source = load_agent_candidate(bundle, settings.state_dir, store, run_id)
        sandbox = config.sandbox.model_copy(update={"image": bundle.manifest.image_ref})
        diagnostics = doctor(sandbox)
        docker = diagnostics.get("docker")
        if not isinstance(docker, dict) or docker.get("status") != "PREFLIGHT_READY_NOT_VERIFIED":
            output(
                {
                    "status": "BLOCKED_ENVIRONMENT",
                    "error_code": "STRICT_DOCKER_PREFLIGHT_REQUIRED",
                    "source_run_id": run_id,
                    "doctor": diagnostics,
                    "graded_jobs": 0,
                },
                as_json=as_json,
            )
            raise typer.Exit(4)
        grader = DockerGrader(
            settings.state_dir,
            sandbox,
            DockerReport.model_validate(docker),
            store,
            on_created=remember,
            trial=reference,
        )
        grade = asyncio.run(grader.evaluate(bundle, candidate, "candidate", source=source))
        output(
            {
                "grading": grade.model_dump(mode="json"),
                "source_usage": [item.model_dump(mode="json") for item in store.usages(run_id)],
                "source_model_turns": source.model_turns,
                "grading_model_requests": grade.model_requests,
            },
            as_json=as_json,
        )
        grade_run = store.read_run(grade.run_id)
        raise typer.Exit(
            130
            if grade.status == "CANCELLED"
            else 6
            if grade_run.status == RunStatus.RECOVERY_REQUIRED
            else 0
            if grade.status == "PASSED"
            else 7
        )
    except (CandidateRejected, RegistryRejected) as exc:
        output(
            {
                "status": "INVALID_CHANGESET",
                "error_code": str(exc),
                "source_run_id": run_id,
            },
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    except KeyboardInterrupt:
        interrupted_controller(as_json, grading_run_id)
    except (sqlite3.Error, OSError, ValueError, HarnessError, ExecutionUncertain, Timeout):
        output(
            {
                "status": "RECOVERY_REQUIRED",
                "error_code": "GRADING_CONTROL_UNAVAILABLE",
                "run_id": grading_run_id,
                "source_run_id": run_id,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command(name="doctor")
def doctor_command(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    require_docker: Annotated[
        bool, typer.Option(help="Fail if strict Docker preflight is blocked.")
    ] = False,
) -> None:
    """Probe actual environment capabilities without printing credentials."""
    report = doctor(options(ctx).config().sandbox)
    output(report, as_json=as_json)
    docker = report["docker"]
    if require_docker and isinstance(docker, dict) and docker["status"] == "BLOCKED_ENVIRONMENT":
        raise typer.Exit(4)


@app.command()
def demo(
    ctx: typer.Context,
    scenario: Annotated[DemoScenario, typer.Option()] = "success",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run a SIMULATED read/edit/preset-test flow. Never reads a real project."""
    settings = options(ctx)
    config = settings.config()
    if not as_json:
        console.print(
            "SIMULATED: in-memory files and preset command results; no project code runs."
        )
    store: SQLiteStore | None = None
    current_run_id: str | None = None
    try:
        store = SQLiteStore(settings.state_dir / "state.sqlite3")
        application, _ = build_demo(
            settings.state_dir,
            config,
            scenario,
            (lambda _: None) if as_json else (lambda text: console.print(safe_text(text), end="")),
            store,
        )
        budget = config.run if scenario != "budget" else Budget(max_tool_calls=1)
        run = application.create_demo(
            "Fix the simulated calculator",
            budget,
            content_hash(f"scripted-v1:{scenario}:{config.revision}"),
        )
        current_run_id = run.run_id
        summary = asyncio.run(application.execute(run.run_id))
        if not as_json:
            console.print()
        output(summary.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
    except KeyboardInterrupt:
        interrupted_controller(as_json, current_run_id)
    except Timeout:
        console.print("Run already has an active controller.")
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError):
        console.print(
            "State operation failed. Do not replay unfinished tools; inspect persistent state."
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def status(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read persisted run state, including simulation mode and stop reason."""
    store: SQLiteStore | None = None
    try:
        store = SQLiteStore(options(ctx).state_dir / "state.sqlite3")
        run = store.read_run(run_id)
        output(
            {
                "run": run.model_dump(mode="json"),
                "attempts": [attempt.model_dump(mode="json") for attempt in store.attempts(run_id)],
                "model_requests": [
                    row.model_dump(mode="json") for row in store.model_requests(run_id)
                ],
                "usage": [row.model_dump(mode="json") for row in store.usages(run_id)],
            },
            as_json=as_json,
        )
    except KeyError:
        console.print("Run not found in the selected state directory.")
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        console.print("State is unavailable or has an unsupported schema.")
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def diff(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Display the committed change set and patch for one run."""
    try:
        view = asyncio.run(read_run_diff(options(ctx).state_dir, run_id))
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except DiffRejected as exc:
        code = str(exc)
        if code in {"RUN_ID_INVALID", "DIFF_NOT_DOCKER"}:
            status, exit_code = "INVALID_INPUT", 2
        elif code == "DIFF_SECURE_READ_UNSUPPORTED":
            status, exit_code = "BLOCKED_ENVIRONMENT", 4
        else:
            status, exit_code = "DIFF_UNAVAILABLE", 6
        output({"status": status, "error_code": code}, as_json=as_json)
        raise typer.Exit(exit_code) from None
    except (KeyboardInterrupt, OSError, sqlite3.Error, ValueError) as exc:
        code = (
            "DIFF_INTERRUPTED"
            if isinstance(exc, KeyboardInterrupt)
            else "CONTROL_STATE_UNAVAILABLE"
        )
        output({"status": "DIFF_UNAVAILABLE", "error_code": code}, as_json=as_json)
        raise typer.Exit(6) from None
    if as_json:
        output(view.model_dump(mode="json"), as_json=True)
        return
    typer.echo(f"{view.run_id}  {view.status}")
    for reason in view.changeset.reasons:
        typer.echo(safe_text(reason))
    if not view.changeset.changes:
        typer.echo("No recorded file changes.")
    for change in view.changeset.changes:
        typer.echo(safe_text(f"{change.operation:6}  {change.path}"))
    if view.patch:
        typer.echo()
        typer.echo(safe_text(view.patch), nl=False)


@app.command("plan")
def show_plan(
    ctx: typer.Context, run_id: str, as_json: Annotated[bool, typer.Option("--json")] = False
) -> None:
    """Show the latest saved plan for a run."""
    from coding_harness.tools.plan import latest_plan

    try:
        with closing(SQLiteStore.read_only(options(ctx).state_dir / "state.sqlite3")) as store:
            store.read_run(run_id)
            plan = latest_plan(store.events(run_id))
    except (KeyError, OSError, ValueError, sqlite3.Error):
        raise typer.Exit(2) from None
    output(plan.model_dump(mode="json") if plan else {"steps": []}, as_json=as_json)


@app.command()
def trace(
    ctx: typer.Context,
    run_id: str,
    format: Annotated[Literal["text", "jsonl", "otlp-json"], typer.Option()] = "text",
) -> None:
    """Export a local timeline or a sanitized OTLP/JSON trace."""
    store: SQLiteStore | None = None
    try:
        if format == "otlp-json":
            output(read_otlp_trace(options(ctx).state_dir, run_id), as_json=True)
            return
        store = SQLiteStore(options(ctx).state_dir / "state.sqlite3")
        store.read_run(run_id)
        for event in store.events(run_id):
            if format == "jsonl":
                typer.echo(event.model_dump_json())
            else:
                typer.echo(safe_text(f"{event.seq:04d} {event.kind} {event.payload}"))
    except KeyError:
        console.print("Run not found in the selected state directory.")
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        console.print("State is unavailable or has an unsupported schema.")
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def cancel(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Persist a cancel request, then coordinate only when the run controller lock is available."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    try:
        if not database.is_file():
            raise KeyError(run_id)
        store = SQLiteStore(database)
        run = asyncio.run(build_cancellation(settings.state_dir, store).cancel(run_id))
        confirmed = run.status == RunStatus.CANCELLED
        output(
            {"run": run.model_dump(mode="json"), "cancellation_confirmed": confirmed},
            as_json=as_json,
        )
        raise typer.Exit(
            130 if confirmed else 6 if run.status == RunStatus.RECOVERY_REQUIRED else 0
        )
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except Timeout:
        assert store is not None
        try:
            pending = store.read_run(run_id).model_dump(mode="json")
        except (sqlite3.Error, OSError, ValueError, KeyError):
            output(
                {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
                as_json=as_json,
            )
            raise typer.Exit(6) from None
        output(
            {
                "status": "CANCEL_PENDING",
                "cancellation_confirmed": False,
                "run": pending,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def cleanup(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Option("--run", help="Exact run ID to clean up.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Remove stopped Docker resources for one settled run, keeping its local evidence."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    try:
        if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
            raise CleanupBlocked("RUN_ID_INVALID")
        if not database.is_file():
            raise KeyError(run_id)
        with closing(SQLiteStore(database)) as store:
            receipt = asyncio.run(cleanup_run(settings.state_dir, store, run_id))
        output(receipt.model_dump(mode="json"), as_json=as_json)
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except CleanupBlocked as exc:
        code = str(exc)
        invalid = code in {"RUN_ID_INVALID", "CLEANUP_NOT_DOCKER"}
        output(
            {"status": "INVALID_INPUT" if invalid else "CLEANUP_BLOCKED", "error_code": code},
            as_json=as_json,
        )
        raise typer.Exit(2 if invalid else 6) from None
    except (KeyboardInterrupt, Timeout, sqlite3.Error, ValueError, OSError) as exc:
        code = (
            "CLEANUP_INTERRUPTED"
            if isinstance(exc, KeyboardInterrupt)
            else "RUN_CONTROL_LOCK_HELD"
            if isinstance(exc, Timeout)
            else "CONTROL_STATE_UNAVAILABLE"
        )
        output({"status": "CLEANUP_BLOCKED", "error_code": code}, as_json=as_json)
        raise typer.Exit(6) from None


@app.command(name="continue")
def continue_run(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Continue a decided tool approval using the original configuration and existing volume."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    try:
        if not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
            raise SetupRejected("RUN_ID_INVALID")
        if not database.is_file():
            raise SetupRejected("RUN_NOT_FOUND")
        store = SQLiteStore.read_only(database)
        setup = load_setup(store, settings.state_dir, run_id)
        expected_run = store.read_run(run_id)
        grant = store.validate_approval_wait(run_id, utc_now())
        if settings.config_path is not None and settings.config() != setup.config:
            raise SetupRejected("CONTINUATION_CONFIGURATION_OVERRIDE")
        if grant.decision == "PENDING":
            output(
                {
                    "status": "WAITING_APPROVAL",
                    "run": expected_run.model_dump(mode="json"),
                    "approval": grant.model_dump(mode="json"),
                    "operation_executed": False,
                },
                as_json=as_json,
            )
            raise typer.Exit(8)
        store.close()
        store = None
        sandbox = setup.config.sandbox.model_copy(update={"image": setup.image_id})
        diagnostics = doctor(sandbox)
        docker = diagnostics.get("docker")
        if not isinstance(docker, dict):
            raise SandboxUnavailable("STRICT_DOCKER_PREFLIGHT_REQUIRED")
        report = DockerReport.model_validate(docker)
        effective_config = setup.config.model_copy(update={"sandbox": sandbox})
        validate_run_preflight(effective_config, report)
        if report.workspace_fingerprint_version != "1":
            raise SandboxUnavailable("WORKSPACE_FINGERPRINT_REQUIRED")
        # No current default config, project import, budget override or new session.
        store = SQLiteStore(database)
        sink = (
            (lambda _: None) if as_json else lambda value: console.print(safe_text(value), end="")
        )
        application, _, workspace = build_approval_continuation(
            settings.state_dir, setup, expected_run, sink, store, report
        )
        summary = asyncio.run(application.continue_approval(run_id))
        artifacts = {}
        if any(event.kind == "workspace.exported" for event in store.events(run_id)):
            artifacts = {
                "changes": str(workspace.root / "changes" / "changes.json"),
                "patch": str(workspace.root / "changes" / "changes.patch"),
            }
        output({**summary.model_dump(mode="json"), "artifacts": artifacts}, as_json=as_json)
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except SandboxUnavailable as exc:
        output(
            {"status": "BLOCKED_ENVIRONMENT", "run_id": run_id, "error_code": str(exc)},
            as_json=as_json,
        )
        raise typer.Exit(4) from None
    except (SetupRejected, ApprovalRejected) as exc:
        waiting = str(exc) == "WAITING_APPROVAL"
        output(
            {
                "status": "WAITING_APPROVAL" if waiting else "INVALID_CONTINUATION",
                "run_id": run_id,
                "error_code": str(exc),
                "operation_executed": False,
            },
            as_json=as_json,
        )
        raise typer.Exit(8 if waiting else 2) from None
    except HarnessError as exc:
        cancelled = exc.error.code == "CANCEL_REQUESTED"
        budget = exc.error.layer == "budget"
        output(
            {
                "status": "CANCEL_PENDING"
                if cancelled
                else "BUDGET_EXCEEDED"
                if budget
                else "INVALID_CONTINUATION",
                "run_id": run_id,
                "error_code": exc.error.code,
            },
            as_json=as_json,
        )
        raise typer.Exit(6 if cancelled else 5 if budget else 2) from None
    except (
        sqlite3.Error,
        OSError,
        ValueError,
        KeyError,
        ExecutionUncertain,
        Timeout,
        TimeoutError,
    ):
        # Reopening has not activated the run. Do not claim that a durable status changed.
        output(
            {
                "status": "CONTINUATION_BLOCKED",
                "run_id": run_id,
                "error_code": "CONTINUATION_CONTROL_UNAVAILABLE",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def approvals(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List durable operation approvals and their exact bindings; never executes an operation."""
    database = options(ctx).state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    try:
        if not database.is_file():
            raise KeyError(run_id)
        store = SQLiteStore(database)
        output(
            {
                "run_id": run_id,
                "approvals": [
                    {"status": gate.status, **gate.approval.model_dump(mode="json")}
                    for gate in ApprovalService(store).list(run_id)
                ],
            },
            as_json=as_json,
        )
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def approve(
    ctx: typer.Context,
    run_id: str,
    approval_id: str,
    deny: Annotated[bool, typer.Option(help="Record a denial instead of approval.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a local user's decision only; the operation must revalidate before execution."""
    database = options(ctx).state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    try:
        if not database.is_file():
            raise KeyError(approval_id)
        store = SQLiteStore(database)
        decided = ApprovalService(store).decide(run_id, approval_id, not deny)
        output(
            {"approval": decided.model_dump(mode="json"), "operation_executed": False},
            as_json=as_json,
        )
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "APPROVAL_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except ApprovalRejected as exc:
        output({"status": "APPROVAL_REJECTED", "error_code": exc.code}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command(name="continue-recovered")
def continue_recovered_command(
    ctx: typer.Context,
    run_id: str,
    expected_observation_hash: Annotated[
        str, typer.Option("--observation-hash", help="Exact observation_hash returned by resume.")
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
    live: Annotated[
        bool, typer.Option(help="Allow new requests using the saved live model.")
    ] = False,
) -> None:
    """Continue a settled run or export a final reply already recorded in it."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    try:
        if (
            re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None
            or re.fullmatch(r"[a-f0-9]{64}", expected_observation_hash) is None
        ):
            raise RecoveredRunRejected("RECOVERY_CONTINUATION_INPUT_INVALID")
        if not database.is_file():
            raise KeyError(run_id)
        with closing(SQLiteStore.read_only(database)) as reader:
            setup = load_setup(reader, settings.state_dir, run_id)
            plan = RecoveredRuns(reader, setup.model_profile, allow_live=live).inspect(
                run_id, expected_observation_hash
            )
        if settings.config_path is not None and settings.config() != setup.config:
            raise SetupRejected("CONTINUATION_CONFIGURATION_OVERRIDE")
        effective_config = setup.config.model_copy(
            update={"sandbox": setup.config.sandbox.model_copy(update={"image": setup.image_id})}
        )
        report = None
        if plan.frozen is None:
            report = _strict_docker_report(effective_config, as_json)
            validate_host_paths(settings.state_dir)
        sink = (
            (lambda _: None) if as_json else lambda value: console.print(safe_text(value), end="")
        )
        with closing(SQLiteStore(database)) as store:
            if report is None:
                summary = asyncio.run(
                    finish_recovered_export(settings.state_dir, store, setup, plan)
                )
                root = settings.state_dir / "runs" / run_id
            else:
                application, _, workspace = build_recovered_continuation(
                    settings.state_dir, setup, plan, sink, store, report
                )
                summary = asyncio.run(application.continue_recovered(run_id))
                root = workspace.root
            artifacts = {}
            if any(event.kind == "workspace.exported" for event in store.events(run_id)):
                artifacts = {
                    "changes": str(root / "changes" / "changes.json"),
                    "patch": str(root / "changes" / "changes.patch"),
                }
            output({**summary.model_dump(mode="json"), "artifacts": artifacts}, as_json=as_json)
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except SandboxUnavailable as exc:
        output({"status": "BLOCKED_ENVIRONMENT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(4) from None
    except (RecoveredRunRejected, SetupRejected, KeyError) as exc:
        code = "RUN_NOT_FOUND" if isinstance(exc, KeyError) else str(exc)
        exhausted = code == "RECOVERY_BUDGET_EXHAUSTED"
        output(
            {
                "status": "BUDGET_EXCEEDED" if exhausted else "INVALID_CONTINUATION",
                "error_code": code,
            },
            as_json=as_json,
        )
        raise typer.Exit(5 if exhausted else 2) from None
    except (
        HarnessError,
        ExecutionUncertain,
        Timeout,
        TimeoutError,
        sqlite3.Error,
        OSError,
        ValueError,
    ):
        output(
            {
                "status": "CONTINUATION_BLOCKED",
                "run_id": run_id,
                "error_code": "RECOVERY_CONTINUATION_CONTROL_UNAVAILABLE",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command()
def resume(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    recover_results: Annotated[
        bool,
        typer.Option(help="Restore a complete result saved by the original Docker controller."),
    ] = False,
) -> None:
    """Reconcile an interrupted Docker run. Never replays tools or resumes model requests."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2)
    store: SQLiteStore | None = None
    try:
        store = SQLiteStore(settings.state_dir / "state.sqlite3")
        store.read_run(run_id)
        report = asyncio.run(
            build_recovery(settings.state_dir, store).reconcile(
                run_id, recover_results=recover_results
            )
        )
        observed = next(e for e in reversed(store.events(run_id)) if e.kind == "recovery.observed")
        decision = store.recovery_decision(run_id)
        output(
            {
                "run": store.read_run(run_id).model_dump(mode="json"),
                "recovery": report.model_dump(mode="json"),
                "observation_hash": observation_hash(observed),
                "decision": decision.model_dump(mode="json") if decision is not None else None,
                "attempts": [attempt.model_dump(mode="json") for attempt in store.attempts(run_id)],
            },
            as_json=as_json,
        )
        raise typer.Exit(6)
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except Timeout:
        output(
            {"status": "RECOVERY_PENDING", "error_code": "RUN_CONTROLLER_ACTIVE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except RecoveryNotAllowed:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_RECOVERABLE"}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command(name="inspect-checkpoint")
def inspect_checkpoint_command(
    ctx: typer.Context,
    run_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    current_workspace: Annotated[
        bool, typer.Option(help="Inspect the frozen recovery workspace.")
    ] = False,
) -> None:
    """Verify a recovery snapshot or show its allocated successor."""
    state_dir = options(ctx).state_dir
    try:
        if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
            raise CheckpointRejected("CHECKPOINT_RUN_ID_INVALID")
        database = state_dir / "state.sqlite3"
        if not database.is_file():
            raise CheckpointRejected("RUN_NOT_FOUND")
        with closing(SQLiteStore.read_only(database)) as reader:
            existing = Checkpoints(reader).restart(run_id)
        if existing is not None:
            record, child = existing
            output(
                {
                    "status": "CHECKPOINT_ALREADY_ALLOCATED",
                    "restart": record.model_dump(mode="json"),
                    "run": child.model_dump(mode="json"),
                },
                as_json=as_json,
            )
            return
        checkpoint = asyncio.run(
            inspect_checkpoint(state_dir, run_id, current_workspace=current_workspace)
        )
        output(
            {
                "status": "CHECKPOINT_VERIFIED",
                "checkpoint": checkpoint.model_dump(mode="json"),
                "checkpoint_hash": checkpoint.checkpoint_hash,
            },
            as_json=as_json,
        )
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except CheckpointRejected as exc:
        output({"status": "CHECKPOINT_UNAVAILABLE", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "CHECKPOINT_UNAVAILABLE", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


def _strict_docker_report(config: Config, as_json: bool) -> DockerReport:
    diagnostics = doctor(config.sandbox)
    docker = diagnostics.get("docker")
    if not isinstance(docker, dict) or docker.get("status") != "PREFLIGHT_READY_NOT_VERIFIED":
        output(
            {
                "status": "BLOCKED_ENVIRONMENT",
                "error_code": "STRICT_DOCKER_PREFLIGHT_REQUIRED",
                "doctor": diagnostics,
            },
            as_json=as_json,
        )
        raise typer.Exit(4)
    report = DockerReport.model_validate(docker)
    validate_run_preflight(config, report)
    return report


@app.command(name="capture-recovery-workspace")
def capture_recovery_workspace_command(
    ctx: typer.Context,
    run_id: str,
    expected_observation_hash: Annotated[
        str, typer.Option("--observation-hash", help="Exact observation_hash returned by resume.")
    ],
    image: Annotated[str | None, typer.Option(help="Original execution image ID.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Capture a settled recovery volume into a verified snapshot for a new run."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    try:
        if (
            re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None
            or re.fullmatch(r"[a-f0-9]{64}", expected_observation_hash) is None
        ):
            raise CheckpointRejected("RECOVERY_WORKSPACE_INPUT_INVALID")
        if not database.is_file():
            raise KeyError(run_id)
        config = settings.config().model_copy(update={"memory": None})
        if image is not None:
            config = config.model_copy(
                update={"sandbox": config.sandbox.model_copy(update={"image": image})}
            )
        report = _strict_docker_report(config, as_json)
        validate_host_paths(settings.state_dir)
        with closing(SQLiteStore(database)) as store:
            checkpoint = asyncio.run(
                capture_workspace(
                    settings.state_dir,
                    store,
                    run_id,
                    expected_observation_hash,
                    config.sandbox,
                    report,
                )
            )
        output(
            {
                "status": "RECOVERY_WORKSPACE_CAPTURED",
                "checkpoint": checkpoint.model_dump(mode="json"),
                "checkpoint_hash": checkpoint.checkpoint_hash,
            },
            as_json=as_json,
        )
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except SandboxUnavailable as exc:
        output({"status": "BLOCKED_ENVIRONMENT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(4) from None
    except Timeout:
        output(
            {"status": "RECOVERY_PENDING", "error_code": "RUN_CONTROLLER_ACTIVE"}, as_json=as_json
        )
        raise typer.Exit(6) from None
    except (KeyError, CheckpointRejected) as exc:
        code = "RUN_NOT_FOUND" if isinstance(exc, KeyError) else str(exc)
        output({"status": "RECOVERY_WORKSPACE_UNAVAILABLE", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            6
            if code in {"RECOVERY_WORKSPACE_NOT_QUIESCENT", "RECOVERY_WORKSPACE_CAPTURE_FAILED"}
            else 2
        ) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_WORKSPACE_UNAVAILABLE", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


def _recorded_checkpoint_restart(
    existing: tuple[CheckpointRestart, Run],
    request_hash: str,
    as_json: bool,
    current_workspace: bool,
) -> Never:
    record, child = existing
    same_request = (
        record.request_hash == request_hash
        and isinstance(record.checkpoint.source, WorkspaceCheckpointSource) == current_workspace
    )
    output(
        {
            "status": "CHECKPOINT_ALREADY_ALLOCATED" if same_request else "CHECKPOINT_ALREADY_USED",
            "restart": record.model_dump(mode="json"),
            "run": child.model_dump(mode="json"),
        },
        as_json=as_json,
    )
    raise typer.Exit(_EXIT.get(child.status, 6) if same_request else 2)


@app.command(name="restart-checkpoint")
def restart_checkpoint_command(
    ctx: typer.Context,
    run_id: str,
    checkpoint_hash: Annotated[str, typer.Option(help="Hash returned by inspect-checkpoint.")],
    task: Annotated[str, typer.Option(help="Task for the new run.")],
    script: Annotated[Path, typer.Option(help="Explicit JSON script for the new run.")],
    image: Annotated[str | None, typer.Option(help="Local immutable Docker image ID.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    current_workspace: Annotated[
        bool, typer.Option(help="Use the frozen recovery workspace as the new baseline.")
    ] = False,
) -> None:
    """Start a new scripted Docker run from a verified recovery snapshot."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    child_id: str | None = None

    def created(run_id: str) -> None:
        nonlocal child_id
        child_id = run_id

    try:
        if (
            re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None
            or re.fullmatch(r"[a-f0-9]{64}", checkpoint_hash) is None
            or not task.strip()
            or len(task.encode()) > 65536
        ):
            raise CheckpointRejected("CHECKPOINT_RESTART_INPUT_INVALID")
        if not database.is_file():
            raise CheckpointRejected("RUN_NOT_FOUND")
        config = settings.config().model_copy(update={"memory": None})
        if image is not None:
            config = config.model_copy(
                update={"sandbox": config.sandbox.model_copy(update={"image": image})}
            )
        try:
            definition = load_script(script)
        except (OSError, ValueError, RecursionError):
            raise CheckpointRejected("CHECKPOINT_SCRIPT_INVALID") from None
        request_hash = content_hash(
            json.dumps([checkpoint_hash, content_hash(task), definition.digest, config.revision])
        )
        with closing(SQLiteStore.read_only(database)) as reader:
            operations = Checkpoints(reader)
            existing = operations.restart(run_id)
            if existing is not None:
                _recorded_checkpoint_restart(existing, request_hash, as_json, current_workspace)
            operations.source(run_id, current_workspace=current_workspace)

        report = _strict_docker_report(config, as_json)
        validate_host_paths(settings.state_dir)
        sink = (
            (lambda _: None) if as_json else lambda value: console.print(safe_text(value), end="")
        )
        with run_lock(settings.state_dir / "locks", run_id):
            with closing(SQLiteStore.read_only(database)) as reader:
                existing = Checkpoints(reader).restart(run_id)
                if existing is not None:
                    _recorded_checkpoint_restart(existing, request_hash, as_json, current_workspace)
            checkpoint = asyncio.run(
                inspect_checkpoint(settings.state_dir, run_id, current_workspace=current_workspace)
            )
            if checkpoint.checkpoint_hash != checkpoint_hash:
                raise CheckpointRejected("CHECKPOINT_STALE")
            store = SQLiteStore(database)
            record, application, child, workspace = build_checkpoint_run(
                settings.state_dir,
                config,
                definition,
                checkpoint,
                request_hash,
                task,
                sink,
                store,
                report,
                on_created=created,
            )
        summary = asyncio.run(application.execute(child.run_id))
        artifacts = {}
        if any(e.kind == "workspace.exported" for e in store.events(child.run_id)):
            artifacts = {
                "changes": str(workspace.root / "changes" / "changes.json"),
                "patch": str(workspace.root / "changes" / "changes.patch"),
            }
        output(
            {
                **summary.model_dump(mode="json"),
                "restart": record.model_dump(mode="json"),
                "artifacts": artifacts,
            },
            as_json=as_json,
        )
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
    except KeyboardInterrupt:
        interrupted_controller(as_json, child_id)
    except SandboxUnavailable as exc:
        output({"status": "BLOCKED_ENVIRONMENT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(4) from None
    except (KeyError, CheckpointRejected) as exc:
        output(
            {
                "status": "CHECKPOINT_UNAVAILABLE",
                "error_code": "RUN_NOT_FOUND" if isinstance(exc, KeyError) else str(exc),
                "run_id": child_id,
            },
            as_json=as_json,
        )
        raise typer.Exit(2 if child_id is None else 6) from None
    except Timeout:
        output(
            {
                "status": "RECOVERY_PENDING",
                "error_code": "RUN_CONTROLLER_ACTIVE",
                "run_id": child_id or run_id,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {
                "status": "RECOVERY_REQUIRED",
                "error_code": "CHECKPOINT_CONTROL_UNAVAILABLE",
                "run_id": child_id,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command(name="review-rollback-recovery")
def review_rollback_recovery_command(
    ctx: typer.Context,
    rollback_id: str,
    project: Annotated[
        Path,
        typer.Option(help="Original project; current and both retained versions are read only."),
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Review settled rollback journals and all original paths; never resumes or restores."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "ROLLBACK_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2)
    try:
        review = asyncio.run(rollback_recovery_in_worker(settings.state_dir, rollback_id, project))
        hashes = {"observation_hash": review.observation_hash}
        if review.pending_decision is not None:
            hashes["decision_evidence_hash"] = review.decision_evidence_hash
        output(
            {"review": review.model_dump(mode="json"), **hashes},
            as_json=as_json,
        )
        if review.status == "REQUIRES_ATTENTION":
            raise typer.Exit(6)
    except RollbackRecoveryRejected as exc:
        code = str(exc)
        output({"status": "ROLLBACK_RECOVERY_REVIEW_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2
            if code in {"ROLLBACK_OPERATION_NOT_FOUND", "ROLLBACK_OPERATION_ID_INVALID"}
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
        ) from None
    except KeyboardInterrupt:
        output(
            {"status": "ROLLBACK_RECOVERY_REVIEW_INTERRUPTED", "files_written": 0}, as_json=as_json
        )
        raise typer.Exit(130) from None


@contextmanager
def _rollback_decision_errors(as_json: bool) -> Iterator[None]:
    try:
        yield
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "ROLLBACK_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    except (RollbackRecoveryDecisionRejected, RollbackRejected, ApprovalRejected) as exc:
        code = str(exc)
        output(
            {"status": "ROLLBACK_RECOVERY_DECISION_REJECTED", "error_code": code}, as_json=as_json
        )
        invalid = code in {
            "ROLLBACK_OPERATION_NOT_FOUND",
            "ROLLBACK_OPERATION_ID_INVALID",
            "ROLLBACK_RECOVERY_DECISION_HASH_INVALID",
        }
        raise typer.Exit(2 if invalid else 4 if code.endswith("UNSUPPORTED") else 6) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {
                "status": "ROLLBACK_RECOVERY_DECISION_REJECTED",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyboardInterrupt:
        output(
            {
                "status": "ROLLBACK_RECOVERY_DECISION_INTERRUPTED",
                "decision_may_be_recorded": True,
                "files_written": 0,
            },
            as_json=as_json,
        )
        raise typer.Exit(130) from None


@app.command(name="record-rollback-recovery")
def record_rollback_recovery(
    ctx: typer.Context,
    rollback_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    evidence_hash: Annotated[
        str, typer.Option("--decision-evidence-hash", help="Hash from review-rollback-recovery.")
    ],
    choice: Annotated[
        RollbackRecoveryChoice,
        typer.Option(help="Accept the observed state of the unresolved file."),
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record an explicit rollback observation without writing project files."""
    with _rollback_decision_errors(as_json):
        decision = asyncio.run(
            rollback_decision_in_worker(
                options(ctx).state_dir, rollback_id, project, evidence_hash, choice
            )
        )
        output(decision.model_dump(mode="json"), as_json=as_json)


@app.command(name="inspect-rollback-recovery-decision")
def inspect_rollback_recovery_decision(
    ctx: typer.Context,
    rollback_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read an audit decision without opening the original project."""
    with _rollback_decision_errors(as_json):
        decision = read_rollback_decision(options(ctx).state_dir, rollback_id)
        output(
            decision.model_dump(mode="json")
            if decision is not None
            else {"status": "NO_DECISION_RECORDED", "rollback_id": rollback_id},
            as_json=as_json,
        )


@app.command(name="cancel-rollback")
def cancel_rollback_command(
    ctx: typer.Context,
    rollback_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Persist a rollback stop request; keep confirmed restorations and all retained versions."""
    try:
        result = cancel_rollback(options(ctx).state_dir, rollback_id)
        output(result.model_dump(mode="json"), as_json=as_json)
        if result.cancellation_confirmed:
            raise typer.Exit(130)
        if result.status in {"CANCEL_PENDING", "RECOVERY_REQUIRED"}:
            raise typer.Exit(6)
    except RollbackRejected as exc:
        code = str(exc)
        output({"status": "ROLLBACK_CANCEL_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2 if code in {"ROLLBACK_OPERATION_NOT_FOUND", "ROLLBACK_OPERATION_ID_INVALID"} else 6
        ) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {
                "status": "ROLLBACK_CANCEL_PENDING",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
                "cancellation_confirmed": False,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command(name="rollback")
def rollback_command(
    ctx: typer.Context,
    rollback_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Execute one separately approved rollback plan; retains original and displaced versions."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "ROLLBACK_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2)
    try:
        view = asyncio.run(rollback_in_worker(settings.state_dir, rollback_id))
        output(view.model_dump(mode="json"), as_json=as_json)
        if view.status != "ROLLED_BACK":
            raise typer.Exit(
                130
                if view.status == "ROLLBACK_CANCELLED"
                else 6
                if view.status in {"ROLLING_BACK", "ROLLBACK_INCOMPLETE", "CANCEL_PENDING"}
                else 7
            )
    except (RollbackRejected, ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
        output({"status": "ROLLBACK_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            3
            if code == "WAITING_APPROVAL"
            else 4
            if code.endswith("UNSUPPORTED")
            else 2
            if code in {"ROLLBACK_OPERATION_NOT_FOUND", "ROLLBACK_OPERATION_ID_INVALID"}
            else 6
            if code.endswith("ACTIVE")
            or code in {"APPROVAL_ALREADY_CONSUMED", "ROLLBACK_CANCELLATION_UNCONFIRMED"}
            else 7
        ) from None
    except KeyboardInterrupt:
        output(
            {"status": "ROLLBACK_INTERRUPTED_RECOVERY_REQUIRED", "files_written": None},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {"status": "ROLLBACK_RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command(name="prepare-rollback-continuation")
def prepare_rollback_continuation_command(
    ctx: typer.Context,
    rollback_id: str,
    project: Annotated[
        Path, typer.Option(help="Original project directory; full scope is read only.")
    ],
    recovery_decision_id: Annotated[
        str | None, typer.Option(help="Decision ID for a rollback with an unresolved intent.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Prepare a new approval for the remaining rollback files."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "ROLLBACK_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2)
    try:
        view = asyncio.run(
            prepare_rollback_continuation(
                settings.state_dir,
                rollback_id,
                project,
                recovery_decision_id=recovery_decision_id,
            )
        )
        output(view.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(3)
    except (
        RollbackRejected,
        RollbackRecoveryRejected,
        ApplyOperationRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
        output({"status": "ROLLBACK_CONTINUATION_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2
            if code
            in {
                "ROLLBACK_OPERATION_NOT_FOUND",
                "ROLLBACK_OPERATION_ID_INVALID",
                "ROLLBACK_CONTINUATION_DECISION_ID_INVALID",
            }
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
        ) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {"status": "ROLLBACK_CONTINUATION_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyboardInterrupt:
        output(
            {
                "status": "ROLLBACK_CONTINUATION_INTERRUPTED",
                "files_written": 0,
                "operation_may_be_prepared": True,
            },
            as_json=as_json,
        )
        raise typer.Exit(130) from None


@app.command(name="prepare-rollback")
def prepare_rollback_command(
    ctx: typer.Context,
    source_apply_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory; read only.")],
    recovery_decision_id: Annotated[
        str | None,
        typer.Option(
            "--recovery-decision-id", help="Recorded decision for a pending apply intent."
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Prepare an approved inverse of confirmed writes or an explicitly accepted result."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2)
    try:
        view = asyncio.run(
            prepare_rollback(
                settings.state_dir,
                source_apply_id,
                project,
                recovery_decision_id=recovery_decision_id,
            )
        )
        output(view.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(3)
    except (
        RollbackRejected,
        ApplyRecoveryRejected,
        ApplyRecoveryDecisionRejected,
        ApplyOperationRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
        output({"status": "ROLLBACK_PREPARATION_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2
            if code
            in {
                "APPLY_OPERATION_NOT_FOUND",
                "APPLY_OPERATION_ID_INVALID",
                "ROLLBACK_RECOVERY_DECISION_ID_INVALID",
            }
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
        ) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {"status": "ROLLBACK_PREPARATION_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyboardInterrupt:
        output(
            {
                "status": "ROLLBACK_PREPARATION_INTERRUPTED",
                "files_written": 0,
                "operation_may_be_prepared": True,
            },
            as_json=as_json,
        )
        raise typer.Exit(130) from None


@app.command(name="inspect-rollback")
def inspect_rollback_command(
    ctx: typer.Context,
    rollback_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read a rollback proposal and approval without migrating or executing."""
    store: SQLiteStore | None = None
    try:
        database = options(ctx).state_dir / "state.sqlite3"
        if not database.is_file():
            raise KeyError(rollback_id)
        store = SQLiteStore.read_only(database)
        output(RollbackOperations(store).view(rollback_id).model_dump(mode="json"), as_json=as_json)
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "ROLLBACK_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    except (RollbackRejected, ApprovalRejected) as exc:
        output({"status": "ROLLBACK_INSPECTION_REJECTED", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2 if str(exc) == "ROLLBACK_OPERATION_ID_INVALID" else 6) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {"status": "ROLLBACK_INSPECTION_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@contextmanager
def _version_cleanup_errors(as_json: bool, *, executing: bool = False) -> Iterator[None]:
    try:
        yield
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "VERSION_CLEANUP_OPERATION_NOT_FOUND"},
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    except (
        VersionCleanupRejected,
        ApplyRecoveryRejected,
        RollbackRecoveryRejected,
        ApplyReviewRejected,
        ApplyOperationRejected,
        RollbackRejected,
        ApprovalRejected,
    ) as exc:
        code = str(exc)
        output({"status": "VERSION_CLEANUP_REJECTED", "error_code": code}, as_json=as_json)
        invalid = code in {
            "VERSION_CLEANUP_SOURCE_ID_INVALID",
            "VERSION_CLEANUP_ID_INVALID",
            "VERSION_CLEANUP_REVIEW_HASH_INVALID",
            "VERSION_CLEANUP_OPERATION_NOT_FOUND",
            "APPLY_OPERATION_NOT_FOUND",
            "ROLLBACK_OPERATION_NOT_FOUND",
        }
        if code == "WAITING_APPROVAL":
            raise typer.Exit(3) from None
        raise typer.Exit(2 if invalid else 4 if code.endswith("UNSUPPORTED") else 6) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {"status": "VERSION_CLEANUP_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyboardInterrupt:
        output(
            {"status": "VERSION_CLEANUP_INTERRUPTED", "files_removed": None if executing else 0},
            as_json=as_json,
        )
        raise typer.Exit(130) from None


@app.command(name="review-version-cleanup")
def review_version_cleanup_command(
    ctx: typer.Context,
    operation_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read retained file versions and identify active rollback or resume references."""
    with _version_cleanup_errors(as_json):
        state = options(ctx).state_dir
        if not (state / "state.sqlite3").is_file():
            raise KeyError(operation_id)
        review = asyncio.run(review_version_cleanup(state, operation_id, project))
        output(
            {"review": review.model_dump(mode="json"), "review_hash": review.review_hash},
            as_json=as_json,
        )


@app.command(name="prepare-version-cleanup")
def prepare_version_cleanup_command(
    ctx: typer.Context,
    operation_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    index: Annotated[
        int,
        typer.Option("--index", min=0, max=99, help="One explicit version index from the review."),
    ],
    review_hash: Annotated[str, typer.Option(help="Hash returned by review-version-cleanup.")],
    ttl_seconds: Annotated[int, typer.Option(min=1, max=86400)] = 900,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Request approval for one exact retained version without removing it."""
    with _version_cleanup_errors(as_json):
        state = options(ctx).state_dir
        if not (state / "state.sqlite3").is_file():
            raise KeyError(operation_id)
        view = asyncio.run(
            prepare_version_cleanup(
                state, operation_id, project, index, review_hash, ttl_seconds=ttl_seconds
            )
        )
        output(view.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(3)


@app.command(name="inspect-version-cleanup")
def inspect_version_cleanup_command(
    ctx: typer.Context,
    source_run_id: str,
    cleanup_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read the proposal, approval, and cleanup outcome from the source run audit."""
    with _version_cleanup_errors(as_json):
        result = inspect_version_cleanup(options(ctx).state_dir, source_run_id, cleanup_id)
        output(result.model_dump(mode="json"), as_json=as_json)


@app.command(name="execute-version-cleanup")
def execute_version_cleanup_command(
    ctx: typer.Context,
    source_run_id: str,
    cleanup_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Remove the one exact retained version approved for this cleanup."""
    with _version_cleanup_errors(as_json, executing=True):
        result = asyncio.run(
            cleanup_version_in_worker(options(ctx).state_dir, source_run_id, cleanup_id)
        )
        output(result.model_dump(mode="json"), as_json=as_json)
        if result.status != "CLEANED":
            raise typer.Exit(6)


@app.command(name="review-apply-recovery")
def review_apply_recovery(
    ctx: typer.Context,
    operation_id: str,
    project: Annotated[
        Path,
        typer.Option(help="Original project directory; files and retained slots are read only."),
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Compare settled apply journals with current files and retained versions; never restores."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2)
    try:
        review = asyncio.run(recovery_review_in_worker(settings.state_dir, operation_id, project))
        output(
            {
                "review": review.model_dump(mode="json"),
                "observation_hash": review.observation_hash,
                "decision_evidence_hash": review.decision_evidence_hash,
            },
            as_json=as_json,
        )
        if review.status == "REQUIRES_ATTENTION":
            raise typer.Exit(6)
    except ApplyRecoveryRejected as exc:
        code = str(exc)
        output({"status": "APPLY_RECOVERY_REVIEW_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2
            if code in {"APPLY_OPERATION_NOT_FOUND", "APPLY_OPERATION_ID_INVALID"}
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
        ) from None
    except KeyboardInterrupt:
        output({"status": "APPLY_RECOVERY_REVIEW_INTERRUPTED", "files_written": 0}, as_json=as_json)
        raise typer.Exit(130) from None


@app.command(name="record-apply-recovery")
def record_apply_recovery(
    ctx: typer.Context,
    operation_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    evidence_hash: Annotated[
        str, typer.Option("--decision-evidence-hash", help="Hash from review-apply-recovery.")
    ],
    choice: Annotated[ApplyRecoveryChoice, typer.Option(help="Accept the observed file state.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record a local decision about an interrupted apply without dispatching file changes."""
    state = options(ctx).state_dir
    try:
        if not (state / "state.sqlite3").is_file():
            raise ApplyRecoveryDecisionRejected("APPLY_OPERATION_NOT_FOUND")
        decision = asyncio.run(
            recovery_decision_in_worker(state, operation_id, project, evidence_hash, choice)
        )
        output(decision.model_dump(mode="json"), as_json=as_json)
    except ApplyRecoveryDecisionRejected as exc:
        code = str(exc)
        output({"status": "APPLY_RECOVERY_DECISION_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2
            if code
            in {
                "APPLY_OPERATION_NOT_FOUND",
                "APPLY_OPERATION_ID_INVALID",
                "APPLY_RECOVERY_DECISION_HASH_INVALID",
            }
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
        ) from None
    except KeyboardInterrupt:
        output(
            {
                "status": "APPLY_RECOVERY_DECISION_INTERRUPTED",
                "decision_may_be_recorded": True,
                "files_written": 0,
            },
            as_json=as_json,
        )
        raise typer.Exit(130) from None


@app.command(name="inspect-apply-recovery-decision")
def inspect_apply_recovery_decision(
    ctx: typer.Context,
    operation_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read an apply recovery decision from the audit stream without opening the project."""
    try:
        decision = read_decision(options(ctx).state_dir, operation_id)
        output(
            decision.model_dump(mode="json")
            if decision is not None
            else {"status": "NO_DECISION_RECORDED", "operation_id": operation_id},
            as_json=as_json,
        )
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2) from None
    except (ApplyRecoveryDecisionRejected, ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
        output({"status": "APPLY_RECOVERY_DECISION_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(2 if code == "APPLY_OPERATION_ID_INVALID" else 6) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {
                "status": "APPLY_RECOVERY_DECISION_REJECTED",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command(name="cancel-apply")
def cancel_apply_command(
    ctx: typer.Context,
    operation_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Stop dispatching an apply operation; confirmed file changes and backups remain."""
    try:
        result = cancel_apply(options(ctx).state_dir, operation_id)
        output(result.model_dump(mode="json"), as_json=as_json)
        if result.cancellation_confirmed:
            raise typer.Exit(130)
        if result.status in {"CANCEL_PENDING", "RECOVERY_REQUIRED"}:
            raise typer.Exit(6)
    except ApplyOperationRejected as exc:
        code = str(exc)
        output({"status": "APPLY_CANCEL_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            2 if code in {"APPLY_OPERATION_NOT_FOUND", "APPLY_OPERATION_ID_INVALID"} else 6
        ) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {
                "status": "APPLY_CANCEL_PENDING",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
                "cancellation_confirmed": False,
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command(name="apply")
def apply_command(
    ctx: typer.Context,
    operation_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Execute one explicitly approved immutable host apply operation; never runs project code."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2)
    try:
        view = asyncio.run(apply_in_worker(settings.state_dir, operation_id))
        output(view.model_dump(mode="json"), as_json=as_json)
        if view.status != "APPLIED":
            raise typer.Exit(
                130
                if view.status == "CANCELLED"
                else 6
                if view.status in {"APPLYING", "APPLY_INCOMPLETE", "CANCEL_PENDING"}
                else 7
            )
    except (ApplyOperationRejected, ApprovalRejected) as exc:
        code = str(exc)
        output({"status": "APPLY_REJECTED", "error_code": code}, as_json=as_json)
        raise typer.Exit(
            3
            if code == "WAITING_APPROVAL"
            else 4
            if code.endswith("UNSUPPORTED")
            else 6
            if code.endswith("ACTIVE") or code == "APPLY_CANCELLATION_UNCONFIRMED"
            else 2
            if code in {"APPLY_OPERATION_ID_INVALID", "APPLY_OPERATION_NOT_FOUND"}
            else 7
        ) from None
    except KeyboardInterrupt:
        output(
            {"status": "APPLY_INTERRUPTED_RECOVERY_REQUIRED", "files_written": None},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        output(
            {"status": "APPLY_RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None


@app.command(name="prepare-apply")
def prepare_apply_command(
    ctx: typer.Context,
    run_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    ttl_seconds: Annotated[int, typer.Option(min=1, max=86400)] = 900,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Persist a fresh apply proposal and approval request; never writes project files."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output({"status": "INVALID_INPUT", "error_code": "SOURCE_RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2)
    try:
        view = asyncio.run(
            prepare_apply(settings.state_dir, run_id, project, ttl_seconds=ttl_seconds)
        )
        output(view.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(3)
    except (
        ApplyReviewRejected,
        ApplyOperationRejected,
        ApprovalRejected,
        CandidateRejected,
    ) as exc:
        code = str(exc)
        output({"status": "APPLY_PREPARATION_REJECTED", "error_code": code}, as_json=as_json)
        invalid = code in {"APPLY_REVIEW_RUN_ID_INVALID", "SOURCE_RUN_NOT_FOUND"}
        raise typer.Exit(2 if invalid else 4 if code.endswith("UNSUPPORTED") else 7) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {"status": "APPLY_PREPARATION_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(7) from None
    except KeyboardInterrupt:
        output({"status": "PREPARATION_INTERRUPTED", "files_written": 0}, as_json=as_json)
        raise typer.Exit(130) from None


@app.command(name="prepare-apply-resume")
def prepare_apply_resume_command(
    ctx: typer.Context,
    operation_id: str,
    project: Annotated[Path, typer.Option(help="Original project directory.")],
    decision_id: Annotated[
        str, typer.Option("--recovery-decision-id", help="Recorded apply recovery decision.")
    ],
    ttl_seconds: Annotated[int, typer.Option(min=1, max=86400)] = 900,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Request new approval for the remaining writes after an interrupted apply."""
    try:
        view = asyncio.run(
            prepare_apply_resume(
                options(ctx).state_dir, operation_id, project, decision_id, ttl_seconds=ttl_seconds
            )
        )
        output(view.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(3)
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2) from None
    except (
        ApplyReviewRejected,
        ApplyRecoveryRejected,
        ApplyRecoveryDecisionRejected,
        ApplyOperationRejected,
        ApprovalRejected,
        CandidateRejected,
    ) as exc:
        code = str(exc)
        output({"status": "APPLY_RESUME_PREPARATION_REJECTED", "error_code": code}, as_json=as_json)
        invalid = code in {
            "APPLY_OPERATION_ID_INVALID",
            "APPLY_OPERATION_NOT_FOUND",
            "APPLY_RECOVERY_DECISION_ID_INVALID",
            "APPLY_RECOVERY_DECISION_NOT_FOUND",
        }
        raise typer.Exit(2 if invalid else 4 if code.endswith("UNSUPPORTED") else 6) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {
                "status": "APPLY_RESUME_PREPARATION_REJECTED",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except KeyboardInterrupt:
        output({"status": "PREPARATION_INTERRUPTED", "files_written": 0}, as_json=as_json)
        raise typer.Exit(130) from None


@app.command(name="inspect-apply")
def inspect_apply_command(
    ctx: typer.Context,
    operation_id: str,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read a stored apply proposal and its approval; never migrates or executes."""
    store: SQLiteStore | None = None
    try:
        database = options(ctx).state_dir / "state.sqlite3"
        if not database.is_file():
            raise KeyError(operation_id)
        store = SQLiteStore.read_only(database)
        view = ApplyOperations(store).view(operation_id)
        output(view.model_dump(mode="json"), as_json=as_json)
    except KeyError:
        output(
            {"status": "INVALID_INPUT", "error_code": "APPLY_OPERATION_NOT_FOUND"}, as_json=as_json
        )
        raise typer.Exit(2) from None
    except (ApplyOperationRejected, ApprovalRejected) as exc:
        output({"status": "APPLY_INSPECTION_REJECTED", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(7) from None
    except (OSError, sqlite3.Error, ValueError):
        output(
            {"status": "APPLY_INSPECTION_REJECTED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(7) from None
    finally:
        if store is not None:
            store.close()


@app.command(name="review-apply")
def review_apply(
    ctx: typer.Context,
    run_id: str,
    project: Annotated[
        Path, typer.Option(help="Original project directory; affected paths are read only.")
    ],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Review frozen changes against current affected files; grants no write approval."""
    settings = options(ctx)
    if not (settings.state_dir / "state.sqlite3").is_file():
        output({"status": "INVALID_INPUT", "error_code": "SOURCE_RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2)
    try:
        review = asyncio.run(review_in_worker(settings.state_dir, run_id, project))
        output(
            {"review": review.model_dump(mode="json"), "review_hash": review.review_hash},
            as_json=as_json,
        )
        if review.status == "CONFLICT":
            raise typer.Exit(7)
    except ApplyReviewRejected as exc:
        code = str(exc)
        output({"status": "REVIEW_REJECTED", "error_code": code}, as_json=as_json)
        invalid = code in {"APPLY_REVIEW_RUN_ID_INVALID", "SOURCE_RUN_NOT_FOUND"}
        raise typer.Exit(2 if invalid else 4 if code.endswith("UNSUPPORTED") else 7) from None
    except KeyboardInterrupt:
        output({"status": "REVIEW_INTERRUPTED", "files_written": 0}, as_json=as_json)
        raise typer.Exit(130) from None


@app.command()
def abandon(
    ctx: typer.Context,
    run_id: str,
    expected_observation_hash: Annotated[
        str, typer.Option("--observation-hash", help="Exact observation_hash returned by resume.")
    ],
    reason: Annotated[str, typer.Option(help="Local user's reason for abandoning this run.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Abandon work; unknown side effects and resource lifecycle remain unresolved."""
    settings = options(ctx)
    database = settings.state_dir / "state.sqlite3"
    store: SQLiteStore | None = None
    try:
        if not database.is_file():
            raise KeyError(run_id)
        store = SQLiteStore(database)
        store.read_run(run_id)
        decision = asyncio.run(
            build_recovery(settings.state_dir, store).abandon(
                run_id, expected_observation_hash, reason
            )
        )
        observed = next(e for e in reversed(store.events(run_id)) if e.kind == "recovery.observed")
        output(
            {
                "run": store.read_run(run_id).model_dump(mode="json"),
                "decision": decision.model_dump(mode="json"),
                "recovery": observed.payload,
                "observation_hash": observation_hash(observed),
                "status": "ABANDONED_RECOVERY_REQUIRED",
                "execution_stopped_claimed": False,
                "resources_deleted": False,
                "continuation_authorized": False,
            },
            as_json=as_json,
        )
        raise typer.Exit(6)
    except KeyboardInterrupt:
        interrupted_controller(as_json, run_id)
    except KeyError:
        output({"status": "INVALID_INPUT", "error_code": "RUN_NOT_FOUND"}, as_json=as_json)
        raise typer.Exit(2) from None
    except RecoveryDecisionRejected as exc:
        output({"status": "DECISION_REJECTED", "error_code": exc.code}, as_json=as_json)
        raise typer.Exit(2) from None
    except Timeout:
        output(
            {"status": "RECOVERY_PENDING", "error_code": "RUN_CONTROLLER_ACTIVE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {"status": "RECOVERY_REQUIRED", "error_code": "CONTROL_STATE_UNAVAILABLE"},
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()


@app.command()
def run(
    ctx: typer.Context,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    task: Annotated[str, typer.Option(min=1)],
    script: Annotated[Path | None, typer.Option(help="Explicit ScriptedModel JSON data.")] = None,
    image: Annotated[
        str | None, typer.Option(help="Local immutable execution image ID/digest.")
    ] = None,
    registered_plan: Annotated[str | None, typer.Option(help="Registered plan ID.")] = None,
    trial_id: Annotated[str | None, typer.Option(help="Registered trial slot ID.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    plan: Annotated[
        bool, typer.Option("--plan", help="Research the task in read-only planning mode.")
    ] = False,
    continue_from: Annotated[
        str | None, typer.Option(help="Continue a previous live conversation turn.")
    ] = None,
    announce_run: Annotated[
        bool, typer.Option(help="Print a JSON run ID before execution.")
    ] = False,
    stream_events: Annotated[
        bool, typer.Option(envvar="HARNESS_DESKTOP_STREAM", help="Emit live progress with --json.")
    ] = False,
    max_total_tokens: Annotated[int | None, typer.Option(min=1, max=10**12)] = None,
    max_cost_usd: Annotated[
        str | None,
        typer.Option(help="Maximum model spend in USD (requires dated [pricing] in config)."),
    ] = None,
    max_model_turns: Annotated[int | None, typer.Option(min=1, max=1000)] = None,
    max_tool_calls: Annotated[int | None, typer.Option(min=1, max=10000)] = None,
    deepseek_effort: Annotated[Literal["off", "low", "high", "max"] | None, typer.Option()] = None,
    model_input_limit: Annotated[int | None, typer.Option(min=128, max=2000000)] = None,
    model_output_limit: Annotated[int | None, typer.Option(min=1, max=384000)] = None,
    connect_timeout_seconds: Annotated[int | None, typer.Option(min=1, max=300)] = None,
    read_timeout_seconds: Annotated[int | None, typer.Option(min=1, max=300)] = None,
    context_strategy: Annotated[
        Literal["none", "recent_only", "evidence_summary", "structured_summary"] | None,
        typer.Option(),
    ] = None,
) -> None:
    """Run the explicitly configured model or JSON script in Docker and export a frozen diff."""
    if continue_from and (script or registered_plan or trial_id):
        raise typer.BadParameter("--continue-from requires a live project run")
    settings = options(ctx)
    config = settings.config()
    if plan:
        config = config.model_copy(
            update={"policy": PolicyConfig(profile="plan_only"), "planning": True}
        )
    if any(
        value is not None
        for value in (
            deepseek_effort,
            model_input_limit,
            model_output_limit,
            connect_timeout_seconds,
            read_timeout_seconds,
        )
    ):
        if config.model is None or (
            deepseek_effort is not None and config.model.deepseek_thinking is None
        ):
            output(
                {"status": "INVALID_INPUT", "error_code": "MODEL_PROFILE_REQUIRED"}, as_json=as_json
            )
            raise typer.Exit(2)
        profile = config.model.model_dump()
        if connect_timeout_seconds is not None:
            profile["connect_timeout_seconds"] = connect_timeout_seconds
        if read_timeout_seconds is not None:
            profile["read_timeout_seconds"] = read_timeout_seconds
        if deepseek_effort is not None:
            profile["deepseek_thinking"] = "disabled" if deepseek_effort == "off" else "enabled"
            profile["reasoning_effort"] = None if deepseek_effort == "off" else deepseek_effort
        if model_input_limit is not None:
            key = (
                "max_input_tokens"
                if config.model.max_input_tokens is not None
                else "context_window_tokens"
            )
            profile[key] = model_input_limit
        if model_output_limit is not None:
            profile["max_output_tokens"] = model_output_limit
        try:
            config = config.model_copy(update={"model": type(config.model).model_validate(profile)})
        except ValueError:
            output(
                {"status": "INVALID_INPUT", "error_code": "MODEL_LIMITS_INVALID"}, as_json=as_json
            )
            raise typer.Exit(2) from None
    if context_strategy is not None:
        if config.model is None and config.context is None:
            raise typer.BadParameter("A context input limit or model profile is required")
        if config.context is not None:
            values = config.context.model_dump()
        else:
            assert config.model is not None
            values = {"max_input_tokens": config.model.context_window_tokens}
        values["strategy"] = context_strategy
        if context_strategy in {"none", "recent_only"}:
            values["summary_max_input_tokens"] = None
        config = config.model_copy(update={"context": ContextConfig.model_validate(values)})
    run_limits: dict[str, object] = {
        key: value
        for key, value in {
            "max_total_tokens": max_total_tokens,
            "max_cost_usd": max_cost_usd,
            "max_model_turns": max_model_turns,
            "max_tool_calls": max_tool_calls,
        }.items()
        if value is not None
    }
    if run_limits:
        try:
            updated_budget = Budget.model_validate({**config.run.model_dump(), **run_limits})
        except ValidationError:
            output(
                {"status": "INVALID_INPUT", "error_code": "MODEL_LIMITS_INVALID"}, as_json=as_json
            )
            raise typer.Exit(2) from None
        config = config.model_copy(update={"run": updated_budget})
    if image is not None:
        config = config.model_copy(
            update={"sandbox": config.sandbox.model_copy(update={"image": image})}
        )
    if not task.strip():
        output({"status": "INVALID_INPUT", "error_code": "TASK_REQUIRED"}, as_json=as_json)
        raise typer.Exit(2)
    if (
        config.context is not None
        and config.context.strategy == "structured_summary"
        and (script is not None or config.model is None)
    ):
        output(
            {"status": "INVALID_INPUT", "error_code": "CONTEXT_SUMMARY_MODEL_REQUIRED"},
            as_json=as_json,
        )
        raise typer.Exit(2)
    try:
        reference = trial_reference(registered_plan, trial_id)
    except ValueError:
        output(
            {"status": "INVALID_TRIAL_SELECTION", "error_code": "TRIAL_REFERENCE_INVALID"},
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    try:
        report = _strict_docker_report(config, as_json)
        validate_host_paths(settings.state_dir, project=project)
        if reference is not None:
            if config.memory is not None:
                raise RegistryRejected("EVALUATION_MEMORY_DISABLED")
            registry_store = SQLiteStore.read_only(settings.state_dir / "state.sqlite3")
            try:
                TrialRegistry(registry_store).check_available(reference, "agent")
            finally:
                registry_store.close()
        definition = load_script(script) if script is not None else None
        live_setup = prepare_live_model(config) if script is None else None
    except RegistryRejected as exc:
        output({"status": "INVALID_TRIAL_SELECTION", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except SandboxUnavailable as exc:
        output({"status": "BLOCKED_ENVIRONMENT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(4) from None
    except HarnessError as exc:
        is_budget = exc.error.layer == "budget"
        output(
            {
                "status": "BUDGET_EXCEEDED" if is_budget else "INVALID_INPUT",
                "error_code": exc.error.code,
            },
            as_json=as_json,
        )
        raise typer.Exit(5 if is_budget else 2) from None
    except WorkspaceError as exc:
        output({"status": "INVALID_INPUT", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except (OSError, ValueError):
        output(
            {
                "status": "INVALID_INPUT",
                "error_code": "INVALID_SCRIPT_OR_STATE_DIRECTORY",
                "message": "Use a valid JSON script and a state directory outside the project.",
            },
            as_json=as_json,
        )
        raise typer.Exit(2) from None
    store: SQLiteStore | None = None
    current_run_id: str | None = None
    try:
        store = SQLiteStore(settings.state_dir / "state.sqlite3")
        sink = (
            (lambda _: None) if as_json else lambda value: console.print(safe_text(value), end="")
        )
        if definition is not None:
            application, created, workspace = build_docker_run(
                settings.state_dir,
                config,
                definition,
                project,
                task,
                sink,
                store,
                report,
                trial=reference,
            )
        else:
            assert live_setup is not None
            application, created, workspace = build_live_run(
                settings.state_dir,
                config,
                live_setup,
                project,
                task,
                sink,
                store,
                report,
                trial=reference,
                continue_from=continue_from,
            )
        current_run_id = created.run_id
        if as_json and stream_events:
            from coding_harness.cli.stream_events import ProgressModel

            application.loop.model = ProgressModel(
                application.loop.model, lambda event: typer.echo(json.dumps(event))
            )
        if announce_run:
            typer.echo(json.dumps({"event": "run.created", "run_id": created.run_id}))
        summary = asyncio.run(execute_cli_run(application, created.run_id))
        artifacts = {}
        if any(event.kind == "workspace.exported" for event in store.events(created.run_id)):
            artifacts = {
                "changes": str(workspace.root / "changes" / "changes.json"),
                "patch": str(workspace.root / "changes" / "changes.patch"),
            }
        output({**summary.model_dump(mode="json"), "artifacts": artifacts}, as_json=as_json)
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
    except KeyboardInterrupt:
        interrupted_controller(as_json, current_run_id)
    except RegistryRejected as exc:
        output({"status": "INVALID_TRIAL_SELECTION", "error_code": str(exc)}, as_json=as_json)
        raise typer.Exit(2) from None
    except Timeout:
        output({"status": "RECOVERY_REQUIRED", "error_code": "RUN_LOCK_BUSY"}, as_json=as_json)
        raise typer.Exit(6) from None
    except (sqlite3.Error, OSError, ValueError):
        output(
            {
                "status": "RECOVERY_REQUIRED",
                "error_code": "CONTROL_STATE_UNAVAILABLE",
                "message": "Preserve state and inspect unfinished operations before retrying.",
            },
            as_json=as_json,
        )
        raise typer.Exit(6) from None
    finally:
        if store is not None:
            store.close()
