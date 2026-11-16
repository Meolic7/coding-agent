import asyncio
import json
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer
from filelock import Timeout
from platformdirs import user_config_path, user_data_path
from pydantic import ValidationError
from rich.console import Console

from coding_harness import __version__
from coding_harness.bootstrap import DemoScenario, build_demo
from coding_harness.config import Config, load_config
from coding_harness.contracts.types import Budget, RunStatus, content_hash
from coding_harness.runtime.doctor import doctor
from coding_harness.state.sqlite import SQLiteStore

app = typer.Typer(no_args_is_help=True, help="Coding Agent Harness — M0 offline baseline.")
console = Console(stderr=True, markup=False, highlight=False)
_EXIT = {
    RunStatus.COMPLETED: 0,
    RunStatus.BUDGET_EXCEEDED: 5,
    RunStatus.RECOVERY_REQUIRED: 6,
    RunStatus.FAILED: 7,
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


@app.command()
def version() -> None:
    """Show the installed package version."""
    typer.echo(__version__)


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
        summary = asyncio.run(application.execute(run.run_id))
        if not as_json:
            console.print()
        output(summary.model_dump(mode="json"), as_json=as_json)
        raise typer.Exit(_EXIT.get(summary.run.status, 6))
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
def trace(
    ctx: typer.Context,
    run_id: str,
    format: Annotated[Literal["text", "jsonl"], typer.Option()] = "text",
) -> None:
    """Export the SQLite event timeline; JSONL stdout contains only events."""
    store: SQLiteStore | None = None
    try:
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
def run(
    ctx: typer.Context,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    task: Annotated[str, typer.Option(min=1)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Fail closed: production project execution is deferred to M1."""
    report = doctor(options(ctx).config().sandbox)
    output(
        {
            "status": "BLOCKED_ENVIRONMENT",
            "error_code": "PRODUCTION_RUNNER_NOT_IMPLEMENTED",
            "message": "M0 supports only the explicit simulated demo; real execution requires M1.",
            "doctor": report,
        },
        as_json=as_json,
    )
    raise typer.Exit(4)
