import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from coding_harness.config import Config
from coding_harness.context.history import HistoryContext
from coding_harness.context.memory import ProjectMemoryContext
from coding_harness.context.structured import StructuredSummarizer
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.checkpoint import (
    CheckpointRejected,
    CheckpointRestart,
    RecoveryCheckpoint,
)
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import ContextManager, ModelProvider, TextSink
from coding_harness.contracts.registry import TrialReference
from coding_harness.contracts.types import (
    ErrorInfo,
    ModelError,
    ModelEvent,
    Run,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.core.application import Application
from coding_harness.core.cancellation import CancellationCoordinator
from coding_harness.core.recovery import RecoveryCoordinator
from coding_harness.evaluation.files import write_new_control_file
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import invalid, resolve_model
from coding_harness.models.openai_compatible import OpenAICompatibleModel, system_prompt
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.dependency_approval import DependencyApproval
from coding_harness.runtime.dependency_images import ImageCache, desktop_enabled
from coding_harness.runtime.docker_approvals import DockerApprovalBinder
from coding_harness.runtime.docker_cleanup import CleanupReceipt, cleanup_docker_run
from coding_harness.runtime.docker_client import DockerCLI, DockerTransport
from coding_harness.runtime.docker_plan import SandboxUnavailable, create_plan
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.project_rules import bind_rules, load_saved_rules
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.runtime.run_setup import (
    RunSetup,
    SetupRejected,
    load_saved_script,
    load_setup,
    save_setup,
)
from coding_harness.runtime.vision import VisualReviewer, vision_planner
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.locks import run_lock
from coding_harness.state.recovered_runs import RecoveredRun, RecoveredRunRejected, RecoveredRuns
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import RegistryRejected, TrialRegistry
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.compact import CompactResults
from coding_harness.tools.executor import Gateway
from coding_harness.tools.hooks import (
    PythonSyntaxHook,
    RuffDiagnosticHook,
    UnresolvedSyntaxStopHook,
)

type DemoScenario = Literal["success", "denied", "budget", "model-error", "stream-interrupted"]

ORIGINAL = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"


def _tool(name: str, args: dict[str, object]) -> list[ModelEvent]:
    encoded = json.dumps(args)
    midpoint = len(encoded) // 2
    return [
        ToolCallDelta(index=0, tool_name=name, arguments_json=encoded[:midpoint]),
        ToolCallDelta(index=0, arguments_json=encoded[midpoint:]),
        TurnCompleted(stop_reason=StopReason.TOOLS),
    ]


def demo_turns(scenario: DemoScenario) -> list[list[ModelEvent]]:
    if scenario == "model-error":
        return [
            [
                ModelError(
                    error=ErrorInfo(
                        code="SCRIPTED_MODEL_ERROR",
                        layer="model",
                        message="Intentional offline model failure",
                    )
                )
            ]
        ]
    if scenario == "stream-interrupted":
        return [[ToolCallDelta(index=0, tool_name="edit_file", arguments_json='{"path":')]]
    if scenario == "denied":
        return [
            _tool("read_file", {"path": "../host-canary"}),
            [
                TextDelta(text="Simulated: gateway rejected the out-of-workspace path."),
                TurnCompleted(stop_reason=StopReason.END),
            ],
        ]
    return [
        _tool("read_file", {"path": "calculator.py"}),
        _tool(
            "edit_file",
            {
                "path": "calculator.py",
                "operation": "update",
                "expected_hash": content_hash(ORIGINAL),
                "content": FIXED,
            },
        ),
        _tool("run_command", {"argv": ["pytest", "-q"]}),
        [
            TextDelta(text="Simulated: changed add() to addition. "),
            TextDelta(text="The preset test response was 1 passed; no code was executed."),
            TurnCompleted(stop_reason=StopReason.END),
        ],
    ]


def build_demo(
    state_dir: Path, config: Config, scenario: DemoScenario, sink: TextSink, store: SQLiteStore
) -> tuple[Application, InMemoryRunner]:
    _validate_scripted_context(config)
    model = ScriptedModel(demo_turns(scenario))
    runner = InMemoryRunner(
        {"calculator.py": ORIGINAL},
        {
            ("pytest", "-q"): (0, "SIMULATED preset: 1 passed\n", ""),
        },
    )
    gateway = Gateway(
        runner,
        WorkspacePolicy(plan_only=config.policy.profile == "plan_only"),
        store,
        planning=config.planning_enabled,
        post_tool_hooks=(PythonSyntaxHook(runner),),
    )
    application = Application(
        model=model,
        context=_build_context(config, store, gateway, state_dir=state_dir),
        tools=gateway,
        store=store,
        lock_factory=lambda run_id: run_lock(state_dir / "locks", run_id),
        sink=sink,
    )
    if config.hooks and config.hooks.unresolved_syntax_stop:
        application.loop.stop_hooks = (UnresolvedSyntaxStopHook(store),)
        application.loop.max_stop_hook_retries = config.hooks.max_stop_hook_retries
    return application, runner


class ProjectPreparer:
    """Bind the explicit project choice to one run; the core receives only a Protocol."""

    def __init__(
        self,
        workspace: DockerWorkspace,
        project: Path | RecoveryCheckpoint,
        expected_baseline: str | None = None,
    ) -> None:
        self.workspace, self.project = workspace, project
        self.expected_baseline = expected_baseline

    async def prepare(self, run_id: str) -> None:
        if run_id != self.workspace.runner.run_id:
            raise ValueError("Project preparation run binding mismatch")
        try:
            if isinstance(self.project, RecoveryCheckpoint):
                await self.workspace.prepare_checkpoint(self.project)
            else:
                await self.workspace.prepare(self.project)
            if self.expected_baseline is not None:
                prepared = [
                    e for e in self.workspace.store.events(run_id) if e.kind == "workspace.prepared"
                ]
                if (
                    len(prepared) != 1
                    or prepared[0].payload.get("manifest_hash") != self.expected_baseline
                ):
                    raise HarnessError(
                        ErrorInfo(
                            code="TRIAL_BASELINE_MISMATCH",
                            layer="environment",
                            message="The imported workspace does not match the registered fixture",
                        )
                    )
        except WorkspaceError as exc:
            if isinstance(self.project, RecoveryCheckpoint):
                raise HarnessError(
                    ErrorInfo(
                        code="CHECKPOINT_WORKSPACE_PREPARATION_FAILED",
                        layer="environment",
                        message="Verified checkpoint could not be imported into the new workspace",
                    )
                ) from exc
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_PREPARATION_FAILED",
                    layer="environment",
                    message="Project snapshot or workspace setup failed",
                )
            ) from exc


def validate_run_preflight(config: Config, report: DockerReport) -> None:
    if config.memory is not None and config.context is None:
        raise ValueError("Memory requires a bounded context")
    create_plan(config.sandbox, report, new_id("run"), new_id("attempt"), ["true"])
    if config.policy.profile == "ask_writes" and report.workspace_fingerprint_version != "1":
        raise SandboxUnavailable("WORKSPACE_FINGERPRINT_REQUIRED")


def _validate_scripted_context(config: Config) -> None:
    if config.context is not None and config.context.strategy == "structured_summary":
        raise ValueError("Structured summaries require a budgeted live model")


def _initialize_agent(
    store: SQLiteStore,
    task: str,
    config: Config,
    model_hash: str,
    project: Path,
    report: DockerReport,
    trial: TrialReference | None,
    parent: Run | None = None,
    vision_profile_hash: str | None = None,
) -> Run:
    if trial and config.visual:
        raise RegistryRejected("EVALUATION_VISUAL_TOOLS_DISABLED")
    if trial is not None and config.memory is not None:
        raise RegistryRejected("EVALUATION_MEMORY_DISABLED")
    project_id = content_hash(str(project.resolve()))
    if trial is not None:
        assert report.image_id is not None
        return TrialRegistry(store).allocate_agent(
            trial,
            task=task,
            budget=config.run,
            model_hash=model_hash,
            project_id=project_id,
            policy_revision=config.policy_revision,
            image_id=report.image_id,
            config_revision=config.revision,
        )
    return Application.initialize_run(
        store,
        task,
        config.run,
        model_hash,
        project_id,
        "docker",
        policy_revision=config.policy_revision,
        parent=parent,
        vision_profile_hash=vision_profile_hash,
    )


class ContinuationPreparer:
    def __init__(
        self, workspace: DockerWorkspace, state_dir: Path, setup: RunSetup, expected_run: Run
    ) -> None:
        self.workspace, self.state_dir = workspace, state_dir
        self.setup, self.expected_run = setup, expected_run

    async def prepare(self, run_id: str) -> None:
        store = self.workspace.store
        # Recheck under the controller lock: a different controller may have paused again
        # after the CLI read its snapshot and constructed a scripted model cursor.
        if run_id != self.setup.run_id or store.read_run(run_id) != self.expected_run:
            raise SetupRejected("CONTINUATION_STATE_CHANGED")
        if load_setup(store, self.state_dir, run_id) != self.setup:
            raise SetupRejected("CONTINUATION_SETUP_CHANGED")
        store.validate_approval_wait(run_id, utc_now())
        if self.setup.provider == "scripted":
            load_saved_script(self.state_dir, self.setup, self.expected_run.model_turns)
        await self.workspace.reopen()


class RecoveredContinuationPreparer:
    def __init__(
        self,
        workspace: DockerWorkspace,
        state_dir: Path,
        setup: RunSetup,
        operations: RecoveredRuns,
        plan: RecoveredRun,
    ) -> None:
        self.workspace, self.state_dir, self.setup = workspace, state_dir, setup
        self.operations, self.plan = operations, plan

    async def prepare(self, run_id: str) -> None:
        if (
            run_id != self.setup.run_id
            or self.operations.inspect(run_id, self.plan.observation_hash) != self.plan
        ):
            raise RecoveredRunRejected("RECOVERY_STATE_CHANGED")
        if load_setup(self.operations.store, self.state_dir, run_id) != self.setup:
            raise SetupRejected("CONTINUATION_SETUP_CHANGED")
        if self.plan.final_message_id is None and self.setup.provider == "scripted":
            load_saved_script(self.state_dir, self.setup, self.plan.run.model_turns)
        volume_hash = await self.workspace.reopen_recovered(
            self.plan.observation,
            self.plan.postcheck_attempt_id,
            export_attempts=self.plan.export_attempts,
        )
        self.operations.begin(self.plan, volume_hash)


def build_docker_run(
    state_dir: Path,
    config: Config,
    script: ScriptDefinition,
    project: Path,
    task: str,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    *,
    client: DockerTransport | None = None,
    trial: TrialReference | None = None,
    on_created: Callable[[str], None] | None = None,
) -> tuple[Application, Run, DockerWorkspace]:
    # A second immutable plan validation protects non-CLI callers from bypassing preflight.
    _validate_scripted_context(config)
    validate_run_preflight(config, report)
    run = _initialize_agent(
        store,
        task,
        config,
        content_hash(f"scripted:{script.digest}:{config.revision}"),
        project,
        report,
        trial,
    )
    if on_created is not None:
        on_created(run.run_id)
    return _assemble_scripted(
        state_dir,
        config,
        script,
        project,
        sink,
        store,
        report,
        run,
        client=client,
        expected_baseline=TrialRegistry(store).baseline_hash(trial) if trial else None,
    )


def build_checkpoint_run(
    state_dir: Path,
    config: Config,
    script: ScriptDefinition,
    checkpoint: RecoveryCheckpoint,
    request_hash: str,
    task: str,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    *,
    on_created: Callable[[str], None],
) -> tuple[CheckpointRestart, Application, Run, DockerWorkspace]:
    _validate_scripted_context(config)
    validate_run_preflight(config, report)
    if config.memory is not None:
        raise CheckpointRejected("CHECKPOINT_REQUIRES_FRESH_CONTEXT")
    assert report.image_id is not None
    record, run = Checkpoints(store).allocate(
        checkpoint,
        request_hash,
        task,
        config.run,
        content_hash(f"scripted:{script.digest}:{config.revision}"),
        config.policy_revision,
        report.image_id,
    )
    on_created(run.run_id)
    application, run, workspace = _assemble_scripted(
        state_dir,
        config,
        script,
        checkpoint,
        sink,
        store,
        report,
        run,
    )
    return record, application, run, workspace


def _assemble_scripted(
    state_dir: Path,
    config: Config,
    script: ScriptDefinition,
    project: Path | RecoveryCheckpoint,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    run: Run,
    *,
    client: DockerTransport | None = None,
    expected_baseline: str | None = None,
) -> tuple[Application, Run, DockerWorkspace]:
    model = ScriptedModel(script.turns, retain_requests=False)
    artifacts = LocalArtifacts(state_dir, run.run_id)
    script_path = artifacts.root.parent / "run-script.json"
    write_new_control_file(script_path, script.model_dump_json().encode(), durable=False)
    store.event(
        run.run_id,
        "model.configured",
        {
            "provider": "scripted",
            "script_hash": script.digest,
            "config_revision": config.revision,
            **({"memory_mode": config.memory.mode} if config.memory else {}),
        },
    )
    assert report.image_id is not None
    save_setup(
        store, state_dir, run, config, report.image_id, "scripted", script_hash=script.digest
    )
    return _assemble_docker(
        state_dir,
        config,
        project,
        sink,
        store,
        report,
        model,
        run,
        artifacts,
        client=client,
        expected_baseline=expected_baseline,
    )


@dataclass(frozen=True)
class LiveModelSetup:
    planner: ModelBudgetPlanner


def _traced_model(planner: ModelBudgetPlanner, store: SQLiteStore) -> OpenAICompatibleModel:
    from coding_harness.models.anthropic import AnthropicMessagesModel

    provider = (
        AnthropicMessagesModel
        if planner.settings.config.provider == "anthropic"
        else OpenAICompatibleModel
    )
    model = provider(planner.settings)
    model.transport_observer = store.event
    return model


def prepare_live_model(config: Config) -> LiveModelSetup:
    if config.model is None:
        raise invalid("MODEL_CONFIGURATION_REQUIRED")
    settings = resolve_model(config.model)
    planner = ModelBudgetPlanner(settings, config.pricing)
    planner.validate_budget(config.run)
    if config.context is not None and (
        config.model.context_window_tokens
        <= config.model.max_output_tokens + config.context.reserve_tool_result_tokens
    ):
        raise invalid("CONTEXT_RESERVE_EXCEEDS_WINDOW")
    return LiveModelSetup(planner)


def _desktop_dependency_requests() -> bool:
    return (
        desktop_enabled()
        and os.environ.get("HARNESS_DESKTOP_ENVIRONMENT") == "1"
        and os.environ.get("HARNESS_DESKTOP_REQUEST_DEPENDENCY") == "1"
    )


def build_live_run(
    state_dir: Path,
    config: Config,
    setup: LiveModelSetup,
    project: Path,
    task: str,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    *,
    client: DockerTransport | None = None,
    trial: TrialReference | None = None,
    on_created: Callable[[str], None] | None = None,
    continue_from: str | None = None,
) -> tuple[Application, Run, DockerWorkspace]:
    validate_run_preflight(config, report)
    parent = store.read_run(continue_from) if continue_from else None
    if parent:
        if (
            trial
            or parent.purpose != "agent"
            or parent.status not in {"COMPLETED", "FAILED", "BUDGET_EXCEEDED", "CANCELLED"}
        ):
            raise ValueError("SESSION_PARENT_UNAVAILABLE")
        if not any(e.kind == "workspace.exported" for e in store.events(parent.run_id)):
            raise ValueError("SESSION_PARENT_HAS_NO_EXPORT")
    planner = setup.planner
    if config.model != planner.settings.config or config.pricing != planner.profile.price:
        raise ValueError("Live model setup configuration mismatch")
    planner.validate_budget(config.run)
    vision = vision_planner(config, planner)
    run = _initialize_agent(
        store,
        task,
        config,
        planner.profile.identity_hash,
        project,
        report,
        trial,
        parent,
        vision_profile_hash=vision.profile.identity_hash if vision else None,
    )
    if on_created is not None:
        on_created(run.run_id)
    artifacts = LocalArtifacts(state_dir, run.run_id)
    profile_path = artifacts.root.parent / "model-profile.json"
    profile_bytes = json.dumps(
        {
            "profile": planner.profile.model_dump(mode="json"),
            "budget": config.run.model_dump(mode="json"),
            "sandbox": config.sandbox.model_dump(mode="json"),
            "descriptor": planner.settings.descriptor,
            "context": config.context.model_dump(mode="json") if config.context else None,
        },
        ensure_ascii=True,
    ).encode()
    write_new_control_file(profile_path, profile_bytes, durable=False)
    store.event(
        run.run_id,
        "model.configured",
        {
            "provider": planner.profile.provider,
            "profile_hash": planner.profile.identity_hash,
            "price_revision": planner.profile.price.revision if planner.profile.price else None,
            "config_revision": config.revision,
            **({"memory_mode": config.memory.mode} if config.memory else {}),
        },
    )
    assert report.image_id is not None
    request_dependency = (
        trial is None and config.policy.profile != "plan_only" and _desktop_dependency_requests()
    )
    save_setup(
        store,
        state_dir,
        run,
        config,
        report.image_id,
        planner.profile.provider,
        model_profile=planner.profile,
        request_dependency=request_dependency,
    )
    return _assemble_docker(
        state_dir,
        config,
        project,
        sink,
        store,
        report,
        _traced_model(planner, store),
        run,
        artifacts,
        client=client,
        model_budget=planner,
        request_dependency=request_dependency,
        context_window_tokens=planner.settings.config.context_window_tokens,
        max_output_tokens=planner.settings.config.max_output_tokens,
        expected_baseline=TrialRegistry(store).baseline_hash(trial) if trial else None,
    )


def _assemble_docker(
    state_dir: Path,
    config: Config,
    project: Path | RecoveryCheckpoint | None,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    model: ModelProvider,
    run: Run,
    artifacts: LocalArtifacts,
    *,
    client: DockerTransport | None = None,
    model_budget: ModelBudgetPlanner | None = None,
    context_window_tokens: int | None = None,
    max_output_tokens: int = 0,
    continuation: RunSetup | None = None,
    recovered: RecoveredRun | None = None,
    expected_baseline: str | None = None,
    request_dependency: bool = False,
) -> tuple[Application, Run, DockerWorkspace]:
    runner = DockerRunner(config.sandbox, report, run.run_id, client or DockerCLI(), artifacts)
    workspace = DockerWorkspace(runner, state_dir, store)
    desktop_run = (
        any(
            os.environ.get("HARNESS_DESKTOP_" + feature) == "1"
            for feature in ("RULES", "ENVIRONMENT", "EXPERIENCE", "SKILLS")
        )
        and isinstance(project, Path)
        and run.purpose == "agent"
        and expected_baseline is None
        and not any(e.kind == "run.registered_trial" for e in store.events(run.run_id))
    )
    if desktop_run and os.environ.get("HARNESS_DESKTOP_SKILLS") == "1":
        workspace.skill_library = state_dir / ".agents" / "skills"
    if desktop_run and os.environ.get("HARNESS_DESKTOP_RULES") == "1":
        project_id = store.read_session(run.session_id).project_id
        store.publish_task_context(
            run.run_id,
            "desktop.preference_confirmation",
            "Desktop memory: when a user asks to remember a preference, acknowledge it for "
            "this chat and tell them they can review the suggestion and choose between the two "
            "save scopes, 仅当前项目 or 所有项目. Until they confirm in the desktop UI, never "
            "claim the preference is saved or "
            "remembered (e.g. 已记住, 我记下了). Only edit files for a preference if the user "
            "explicitly asks for a file change.",
            {},
        )
        rules, notice = load_saved_rules(state_dir, project_id)
        bind_rules(store, run.run_id, rules, notice)
    # A CLI resume must never wait on a desktop prompt. Only re-enable the tool
    # under the original desktop contract with a project-scoped environment.
    if continuation is not None:
        request_dependency = continuation.request_dependency and _desktop_dependency_requests()
    desktop_environment = request_dependency or (
        desktop_run and os.environ.get("HARNESS_DESKTOP_ENVIRONMENT") == "1"
    )
    dependencies = (
        DependencyApproval(store, runner, ImageCache(state_dir, report.image_id, runner.client))
        if desktop_enabled()
        and (model_budget is not None or desktop_environment)
        and report.image_id
        else None
    )
    if dependencies and desktop_environment and report.image_id:
        from coding_harness.runtime.project_environment import ProjectEnvironment

        project_id = store.read_session(run.session_id).project_id
        workspace.project_environment = ProjectEnvironment(
            store, runner, state_dir, project_id, report.image_id
        )
        dependencies.environment = workspace.project_environment
    investigations = None
    if config.parallel_investigation and model_budget is not None and run.purpose == "agent":
        from coding_harness.core.investigations import Investigations
        from coding_harness.runtime.investigation_reads import DockerInvestigationReads

        investigations = Investigations(
            model, store, model_budget, DockerInvestigationReads(runner, store)
        )
    from coding_harness.runtime.mcp_services import mcp_registry

    external = (
        mcp_registry(config, run.run_id, report.image_id or "", store, artifacts)
        if config.mcp_servers
        else None
    )
    reviewer = None
    if config.visual and model_budget and run.vision_profile_hash:
        vision = vision_planner(config, model_budget)
        if vision is None or vision.profile.identity_hash != run.vision_profile_hash:
            raise SetupRejected("VISION_PROFILE_MISMATCH")
        reviewer = VisualReviewer(
            store, state_dir, _traced_model(vision, store), vision, config.visual.max_reviews
        )
    gateway = Gateway(
        runner,
        WorkspacePolicy(
            external_read_only=external.read_only if external else None,
            ask_writes=config.policy.profile == "ask_writes",
            plan_only=config.policy.profile == "plan_only",
        ),
        store,
        guard=workspace,
        persistent_shell=config.sandbox.persistent_shell,
        command_timeout_limit=config.sandbox.command_timeout_seconds,
        background_processes=config.sandbox.background_processes,
        code_intelligence=config.code_intelligence,
        read_only_ptc=config.read_only_ptc,
        external=external,
        approval_binder=DockerApprovalBinder(workspace, external=external)
        if config.policy.profile == "ask_writes" or continuation is not None
        else None,
        result_capture=DockerResultCapture(state_dir / "runs", artifact_root=state_dir),
        dependency_approval=dependencies,
        request_dependency=request_dependency,
        investigations=investigations,
        visual_tools=config.visual.tools if config.visual and model_budget else (),
        reviewer=reviewer,
        planning=config.planning_enabled,
        compact_results=CompactResults(artifacts, mode=config.model.tool_result_format)
        if config.model and config.model.tool_result_format != "full"
        else None,
        post_tool_hooks=(PythonSyntaxHook(runner), RuffDiagnosticHook(runner))
        if config.hooks and config.hooks.ruff_diagnostics
        else (PythonSyntaxHook(runner),),
    )
    if config.subagents and model_budget is not None and run.purpose == "agent":
        from coding_harness.core.subagents import Subagents
        from coding_harness.runtime.subagent_workspace import DockerSubagents

        gateway.subagents = Subagents(
            model,
            store,
            model_budget,
            DockerSubagents(runner, store, artifacts),
            # The parent separately approves this scoped role and any later merge.
            WorkspacePolicy(plan_only=config.policy.profile == "plan_only"),
            config.subagents.max_delegations,
        )
    application = Application(
        model,
        _build_context(
            config,
            store,
            gateway,
            context_window_tokens=context_window_tokens,
            max_output_tokens=max_output_tokens,
            state_dir=state_dir,
            desktop_experience=desktop_run and os.environ.get("HARNESS_DESKTOP_EXPERIENCE") == "1",
            summarizer=StructuredSummarizer(store, config.context, model, model_budget)
            if config.context is not None
            and config.context.strategy == "structured_summary"
            and model_budget is not None
            else None,
        ),
        gateway,
        store,
        lambda run_id: run_lock(state_dir / "locks", run_id),
        sink,
        finalizer=workspace,
        preparer=ProjectPreparer(workspace, project, expected_baseline)
        if project is not None
        else None,
        approval_preparer=ContinuationPreparer(workspace, state_dir, continuation, run)
        if continuation is not None and recovered is None
        else None,
        recovery_preparer=RecoveredContinuationPreparer(
            workspace,
            state_dir,
            continuation,
            RecoveredRuns(store, continuation.model_profile, allow_live=recovered.dispatch_live),
            recovered,
        )
        if continuation is not None and recovered is not None
        else None,
        stop_handler=workspace,
        canceller=workspace,
        model_budget=model_budget,
    )
    if config.hooks and config.hooks.unresolved_syntax_stop:
        application.loop.stop_hooks = (UnresolvedSyntaxStopHook(store),)
        application.loop.max_stop_hook_retries = config.hooks.max_stop_hook_retries
    application.external = external
    return application, run, workspace


def _saved_live_planner(setup: RunSetup) -> ModelBudgetPlanner:
    planner = prepare_live_model(setup.config).planner
    if planner.profile != setup.model_profile:
        raise SetupRejected("CONTINUATION_MODEL_CONFIGURATION_CHANGED")
    return planner


def build_approval_continuation(
    state_dir: Path,
    setup: RunSetup,
    expected_run: Run,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    *,
    client: DockerTransport | None = None,
) -> tuple[Application, Run, DockerWorkspace]:
    config = setup.config.model_copy(
        update={"sandbox": setup.config.sandbox.model_copy(update={"image": setup.image_id})}
    )
    validate_run_preflight(config, report)
    if report.image_id != setup.image_id or report.workspace_fingerprint_version != "1":
        raise SetupRejected("CONTINUATION_IMAGE_MISMATCH")
    if expected_run.run_id != setup.run_id:
        raise SetupRejected("CONTINUATION_RUN_MISMATCH")
    model: ModelProvider
    planner: ModelBudgetPlanner | None = None
    window: int | None = None
    max_output = 0
    if setup.provider == "scripted":
        script = load_saved_script(state_dir, setup, expected_run.model_turns)
        model = ScriptedModel(script.turns[expected_run.model_turns :], retain_requests=False)
    else:
        planner = _saved_live_planner(setup)
        model = _traced_model(planner, store)
        window = planner.settings.config.context_window_tokens
        max_output = planner.settings.config.max_output_tokens
    return _assemble_docker(
        state_dir,
        config,
        None,
        sink,
        store,
        report,
        model,
        expected_run,
        LocalArtifacts(state_dir, expected_run.run_id),
        client=client,
        model_budget=planner,
        context_window_tokens=window,
        max_output_tokens=max_output,
        continuation=setup,
    )


def build_recovered_continuation(
    state_dir: Path,
    setup: RunSetup,
    plan: RecoveredRun,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    *,
    client: DockerTransport | None = None,
) -> tuple[Application, Run, DockerWorkspace]:
    run = plan.run
    if plan.frozen is not None:
        raise SetupRejected("RECOVERY_FROZEN_EXPORT_ALREADY_SAVED")
    if setup.run_id != run.run_id:
        raise SetupRejected("CONTINUATION_RUN_MISMATCH")
    config = setup.config.model_copy(
        update={"sandbox": setup.config.sandbox.model_copy(update={"image": setup.image_id})}
    )
    validate_run_preflight(config, report)
    if report.image_id != setup.image_id:
        raise SetupRejected("CONTINUATION_IMAGE_MISMATCH")
    model: ModelProvider
    planner: ModelBudgetPlanner | None = None
    if plan.final_message_id is not None:
        model = ScriptedModel([], retain_requests=False)
    elif setup.provider == "scripted":
        script = load_saved_script(state_dir, setup, run.model_turns)
        remaining = script.turns[run.model_turns :]
        if not remaining:
            raise SetupRejected("RECOVERY_SCRIPT_EXHAUSTED")
        model = ScriptedModel(remaining, retain_requests=False)
    else:
        if not plan.dispatch_live:
            raise SetupRejected("RECOVERY_LIVE_OPT_IN_REQUIRED")
        try:
            planner = _saved_live_planner(setup)
        except HarnessError as exc:
            if exc.error.layer == "budget":
                raise RecoveredRunRejected("RECOVERY_BUDGET_EXHAUSTED") from None
            raise SetupRejected(exc.error.code) from None
        model = _traced_model(planner, store)
    return _assemble_docker(
        state_dir,
        config,
        None,
        sink,
        store,
        report,
        model,
        run,
        LocalArtifacts(state_dir, run.run_id),
        client=client,
        model_budget=planner,
        context_window_tokens=planner.profile.context_window_tokens if planner else None,
        max_output_tokens=planner.profile.max_output_tokens if planner else 0,
        continuation=setup,
        recovered=plan,
    )


def _build_context(
    config: Config,
    store: SQLiteStore,
    gateway: Gateway,
    *,
    context_window_tokens: int | None = None,
    max_output_tokens: int = 0,
    state_dir: Path | None = None,
    summarizer: StructuredSummarizer | None = None,
    desktop_experience: bool = False,
) -> ContextManager:
    if config.context is None:
        return HistoryContext(store)
    if config.memory is not None and state_dir is None:
        raise ValueError("Memory context requires its control directory")
    provider = None
    if desktop_experience and state_dir is not None and config.memory is None:
        from coding_harness.memory.experience_context import ExperienceContext

        provider = ExperienceContext(store, state_dir).for_run
    return BoundedHistoryContext(
        store,
        config.context,
        gateway.definitions(),
        system_prompt(config.model, gateway.definitions()),
        save_observation=(lambda rid, p, b: LocalArtifacts(state_dir, rid).save_read(p, b))
        if state_dir is not None
        else None,
        dynamic_tools=gateway.definitions if config.mcp_servers else None,
        context_window_tokens=context_window_tokens,
        max_output_tokens=max_output_tokens,
        max_input_tokens=config.model.max_input_tokens if config.model else None,
        augmenter=ProjectMemoryContext(
            store,
            state_dir,
            config.memory,
            estimate_source=(
                "token_heuristic"
                if config.context.estimate_mode == "provider_usage"
                else "utf8_json_bytes_estimated"
            ),
        )
        if config.memory is not None and state_dir is not None
        else None,
        augmenter_provider=provider,
        summarizer=summarizer,
    )


def build_recovery(state_dir: Path, store: SQLiteStore) -> RecoveryCoordinator:
    return RecoveryCoordinator(
        store,
        DockerReconciler(DockerCLI()),
        lambda run_id: run_lock(state_dir / "locks", run_id),
        DockerResultCapture(state_dir / "runs", artifact_root=state_dir),
    )


def build_cancellation(state_dir: Path, store: SQLiteStore) -> CancellationCoordinator:
    return CancellationCoordinator(
        store,
        DockerReconciler(DockerCLI()),
        lambda run_id: run_lock(state_dir / "locks", run_id),
    )


async def cleanup_run(state_dir: Path, store: SQLiteStore, run_id: str) -> CleanupReceipt:
    return await cleanup_docker_run(state_dir, store, DockerCLI(), run_id)
