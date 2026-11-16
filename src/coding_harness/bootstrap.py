import json
from pathlib import Path
from typing import Literal

from coding_harness.config import Config
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import TextSink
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
    application = Application(
        model=model,
        context=HistoryContext(store),
        tools=Gateway(runner, WorkspacePolicy(), store),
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
    runner = DockerRunner(config.sandbox, report, run.run_id, client or DockerCLI(), artifacts)
    workspace = DockerWorkspace(runner, state_dir, store)
    application = Application(
        model,
        HistoryContext(store),
        Gateway(runner, WorkspacePolicy(), store, guard=workspace),
        store,
        lambda run_id: run_lock(state_dir / "locks", run_id),
        sink,
        finalizer=workspace,
        preparer=ProjectPreparer(workspace, project),
        stop_handler=workspace,
        canceller=workspace,
    )
    return application, run, workspace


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
