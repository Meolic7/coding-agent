import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from coding_harness.config import Config
from coding_harness.context.history import HistoryContext
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import ContextManager, ModelBudget, ModelProvider, TextSink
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
)
from coding_harness.core.application import Application
from coding_harness.core.cancellation import CancellationCoordinator
from coding_harness.core.recovery import RecoveryCoordinator
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import invalid, resolve_model
from coding_harness.models.openai_compatible import SYSTEM_PROMPT, OpenAICompatibleModel
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.docker_client import DockerCLI, DockerTransport
from coding_harness.runtime.docker_plan import create_plan
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.docker_runner import DockerRunner
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport
from coding_harness.runtime.workspaces import WorkspaceError
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway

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
    model = ScriptedModel(demo_turns(scenario))
    runner = InMemoryRunner(
        {"calculator.py": ORIGINAL},
        {
            ("pytest", "-q"): (0, "SIMULATED preset: 1 passed\n", ""),
        },
    )
    gateway = Gateway(runner, WorkspacePolicy(), store)
    application = Application(
        model=model,
        context=_build_context(config, store, gateway),
        tools=gateway,
        store=store,
        lock_factory=lambda run_id: run_lock(state_dir / "locks", run_id),
        sink=sink,
    )
    return application, runner


class ProjectPreparer:
    """Bind the explicit project choice to one run; the core receives only a Protocol."""

    def __init__(self, workspace: DockerWorkspace, project: Path) -> None:
        self.workspace, self.project = workspace, project

    async def prepare(self, run_id: str) -> None:
        if run_id != self.workspace.runner.run_id:
            raise ValueError("Project preparation run binding mismatch")
        try:
            await self.workspace.prepare(self.project)
        except WorkspaceError as exc:
            raise HarnessError(
                ErrorInfo(
                    code="WORKSPACE_PREPARATION_FAILED",
                    layer="environment",
                    message="Project snapshot or workspace setup failed",
                )
            ) from exc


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
) -> tuple[Application, Run, DockerWorkspace]:
    # A second immutable plan validation protects non-CLI callers from bypassing preflight.
    create_plan(config.sandbox, report, new_id("run"), new_id("attempt"), ["true"])
    model = ScriptedModel(script.turns, retain_requests=False)
    run = Application.initialize_run(
        store,
        task,
        config.run,
        content_hash(f"scripted:{script.digest}:{config.revision}"),
        content_hash(str(project.resolve())),
        "docker",
    )
    artifacts = LocalArtifacts(state_dir, run.run_id)
    script_path = artifacts.root.parent / "run-script.json"
    with script_path.open("x", encoding="utf-8", newline="\n") as stream:
        script_path.chmod(0o600)
        stream.write(script.model_dump_json())
    store.event(
        run.run_id,
        "model.configured",
        {"provider": "scripted", "script_hash": script.digest, "config_revision": config.revision},
    )
    return _assemble_docker(
        state_dir, config, project, sink, store, report, model, run, artifacts, client=client
    )


@dataclass(frozen=True)
class LiveModelSetup:
    planner: ModelBudgetPlanner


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
) -> tuple[Application, Run, DockerWorkspace]:
    create_plan(config.sandbox, report, new_id("run"), new_id("attempt"), ["true"])
    planner = setup.planner
    if config.model != planner.settings.config or config.pricing != planner.profile.price:
        raise ValueError("Live model setup configuration mismatch")
    planner.validate_budget(config.run)
    run = Application.initialize_run(
        store,
        task,
        config.run,
        planner.profile.identity_hash,
        content_hash(str(project.resolve())),
        "docker",
    )
    artifacts = LocalArtifacts(state_dir, run.run_id)
    profile_path = artifacts.root.parent / "model-profile.json"
    with profile_path.open("x", encoding="utf-8", newline="\n") as stream:
        profile_path.chmod(0o600)
        stream.write(
            json.dumps(
                {
                    "profile": planner.profile.model_dump(mode="json"),
                    "budget": config.run.model_dump(mode="json"),
                    "sandbox": config.sandbox.model_dump(mode="json"),
                    "descriptor": planner.settings.descriptor,
                    "context": config.context.model_dump(mode="json") if config.context else None,
                },
                ensure_ascii=True,
            )
        )
    store.event(
        run.run_id,
        "model.configured",
        {
            "provider": "openai_compatible",
            "profile_hash": planner.profile.identity_hash,
            "price_revision": planner.profile.price.revision if planner.profile.price else None,
            "config_revision": config.revision,
        },
    )
    return _assemble_docker(
        state_dir,
        config,
        project,
        sink,
        store,
        report,
        OpenAICompatibleModel(planner.settings),
        run,
        artifacts,
        client=client,
        model_budget=planner,
        context_window_tokens=planner.settings.config.context_window_tokens,
        max_output_tokens=planner.settings.config.max_output_tokens,
    )


def _assemble_docker(
    state_dir: Path,
    config: Config,
    project: Path,
    sink: TextSink,
    store: SQLiteStore,
    report: DockerReport,
    model: ModelProvider,
    run: Run,
    artifacts: LocalArtifacts,
    *,
    client: DockerTransport | None = None,
    model_budget: ModelBudget | None = None,
    context_window_tokens: int | None = None,
    max_output_tokens: int = 0,
) -> tuple[Application, Run, DockerWorkspace]:
    runner = DockerRunner(config.sandbox, report, run.run_id, client or DockerCLI(), artifacts)
    workspace = DockerWorkspace(runner, state_dir, store)
    gateway = Gateway(runner, WorkspacePolicy(), store, guard=workspace)
    application = Application(
        model,
        _build_context(
            config,
            store,
            gateway,
            context_window_tokens=context_window_tokens,
            max_output_tokens=max_output_tokens,
        ),
        gateway,
        store,
        lambda run_id: run_lock(state_dir / "locks", run_id),
        sink,
        finalizer=workspace,
        preparer=ProjectPreparer(workspace, project),
        stop_handler=workspace,
        canceller=workspace,
        model_budget=model_budget,
    )
    return application, run, workspace


def _build_context(
    config: Config,
    store: SQLiteStore,
    gateway: Gateway,
    *,
    context_window_tokens: int | None = None,
    max_output_tokens: int = 0,
) -> ContextManager:
    if config.context is None:
        return HistoryContext(store)
    return BoundedHistoryContext(
        store,
        config.context,
        gateway.definitions(),
        SYSTEM_PROMPT,
        context_window_tokens=context_window_tokens,
        max_output_tokens=max_output_tokens,
    )


def build_recovery(state_dir: Path, store: SQLiteStore) -> RecoveryCoordinator:
    return RecoveryCoordinator(
        store,
        DockerReconciler(DockerCLI()),
        lambda run_id: run_lock(state_dir / "locks", run_id),
    )


def build_cancellation(state_dir: Path, store: SQLiteStore) -> CancellationCoordinator:
    return CancellationCoordinator(
        store,
        DockerReconciler(DockerCLI()),
        lambda run_id: run_lock(state_dir / "locks", run_id),
    )
