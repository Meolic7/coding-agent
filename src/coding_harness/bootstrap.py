import json
from pathlib import Path
from typing import Literal

from coding_harness.config import Config
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.interfaces import TextSink
from coding_harness.contracts.types import (
    ErrorInfo,
    ModelError,
    ModelEvent,
    StopReason,
    TextDelta,
    ToolCallDelta,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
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
