"""Run two real Docker turns, with a deterministic model and no external API."""

import asyncio
import importlib
import json
import os
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool
from coding_harness.cli.main import app
from coding_harness.contracts.types import (
    ModelEvent,
    ModelRequest,
    StopReason,
    TextDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
)
from coding_harness.models.scripted import ScriptedModel
from coding_harness.runtime.docker_client import DockerCLI
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


@pytest.mark.parametrize("recycle", [False, True], ids=["auto", "trash"])
def test_unapplied_export_survives_automatic_cleanup_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recycle: bool
) -> None:
    image = os.environ.get("HARNESS_TEST_IMAGE")
    if not image:
        pytest.fail("BLOCKED_ENVIRONMENT: HARNESS_TEST_IMAGE required", pytrace=False)
    project, state = tmp_path / "临时项目", tmp_path / "state"
    project.mkdir()
    unrelated = project / "existing.txt"
    unrelated.write_bytes(b"original\n")
    draft = project / "draft.txt"
    initial = "alpha\npending\n"
    config = tmp_path / "offline.toml"
    config.write_text(
        '[model]\nprovider = "openai_compatible"\nsupports_tools = true\n'
        "context_window_tokens = 32000\nmax_output_tokens = 2048\n"
        'output_token_field = "max_tokens"\n[run]\nmax_total_tokens = 200000\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", "fixture")
    monkeypatch.setenv("HARNESS_MODEL_ID", "fixture")
    monkeypatch.delenv("HARNESS_DESKTOP_STREAM", raising=False)
    end: list[ModelEvent] = [TextDelta(text="Done."), TurnCompleted(stop_reason=StopReason.END)]
    script = ScriptedModel(
        [
            _tool("edit_file", {"operation": "create", "path": draft.name, "content": initial}),
            end,
            _tool("read_file", {"path": draft.name}),
            _tool(
                "edit_file",
                {"path": draft.name, "edits": [{"old_text": "pending", "new_text": "done"}]},
            ),
            end,
        ]
    )

    async def stream(_model: object, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        yield UsageEvent(usage=Usage(input_tokens=32, output_tokens=12, source="provider"))
        async for event in script.stream(request):
            yield event

    monkeypatch.setattr("coding_harness.bootstrap.OpenAICompatibleModel.stream", stream)
    cli = CliRunner()
    prefix = ["--state-dir", str(state), "--config", str(config)]

    def invoke(*args: str, expected: int = 0) -> dict[str, Any]:
        result = cli.invoke(app, [*prefix, *args, "--json"])
        assert result.exit_code == expected, (result.output, result.exception)
        return dict(json.loads(result.stdout))

    observer = DockerReconciler(DockerCLI())

    def turn(task: str, *args: str) -> dict[str, Any]:
        result = invoke("run", "--project", str(project), "--image", image, "--task", task, *args)
        run = result["run"]
        assert run["status"] == "COMPLETED"
        assert all(item["status"] == "SUCCEEDED" for item in result["attempts"])
        present = asyncio.run(observer.workspace_presence(run["run_id"]))
        if recycle and args:
            assert run["cleanup_status"] != "CLEANED" and present == "AVAILABLE"
        else:
            assert run["cleanup_status"] == "CLEANED" and present == "MISSING"
        assert not draft.exists()
        return dict(run)

    try:
        first = turn("Create the draft.")
        before = invoke("diff", first["run_id"])
        assert before["status"] == "FROZEN_DIFF" and "+pending" in before["patch"]
        if recycle:
            monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
            ui = importlib.import_module("coding_agent_desktop")
            monkeypatch.setattr(ui, "STATE", state)
            session = {"id": first["session_id"]}
            with closing(ui.DesktopController()) as desktop:
                assert desktop.action("delete", session)["ok"]
            with closing(ui.DesktopController()) as desktop:
                (row,) = desktop.action("trash_list")["trash"]["items"]
                assert desktop.action("trash_restore", row)["ok"]
                assert desktop.sid == first["session_id"] and desktop.rid == first["run_id"]

            # Simulate a previous version that left a detached volume after export.
            async def retain(*args: object) -> bool:
                return False

            monkeypatch.setattr(
                "coding_harness.runtime.docker_workspace.retire_exported_volume", retain
            )
        unrelated.write_bytes(b"host edit\n")
        second = turn("Finish the previous draft.", "--continue-from", first["run_id"])
        assert first["session_id"] == second["session_id"]
        assert second["parent_run_id"] == first["run_id"]
        read = script.requests[3].messages[-1].tool_result
        assert read and read.status == "succeeded" and read.data["content"] == initial
        patch = invoke("diff", second["run_id"])["patch"]
        assert "+alpha" in patch and "+done" in patch and "pending" not in patch
        assert invoke("diff", first["run_id"])["patch"] == before["patch"]
        assert invoke("cleanup", "--run", first["run_id"])["workspace"] == "ALREADY_CLEANED"

        proposal = invoke("prepare-apply", second["run_id"], "--project", str(project), expected=3)
        operation = proposal["operation"]
        invoke("approve", second["run_id"], operation["approval_id"])
        assert not draft.exists()
        assert invoke("apply", operation["operation_id"])["status"] == "APPLIED"
        assert draft.read_bytes() == b"alpha\ndone\n"
        assert unrelated.read_bytes() == b"host edit\n"
        if recycle:
            with closing(ui.DesktopController()) as desktop:
                assert desktop.action("delete", session)["ok"]
                (row,) = desktop.action("trash_list")["trash"]["items"]
                assert row["runs"] == 2
                result = desktop.action("trash_purge", row)
                assert result["ok"] and not result["trash"]["items"], result
            assert asyncio.run(observer.workspace_presence(second["run_id"])) == "MISSING"
            for rid in (first["run_id"], second["run_id"]):
                assert not (state / rid).exists() and not (state / "runs" / rid).exists()
            assert draft.read_bytes() == b"alpha\ndone\n"
            assert unrelated.read_bytes() == b"host edit\n"
    finally:
        # Only this temporary state's runs are eligible for a fallback cleanup on failure.
        db = state / "state.sqlite3"
        if db.is_file():
            with closing(SQLiteStore.read_only(db)) as store:
                ids = [
                    r[0]
                    for r in store.db.execute("SELECT run_id FROM runs")
                    if store.read_run(r[0]).cleanup_status != "CLEANED"
                ]
            for rid in ids:
                cli.invoke(app, [*prefix, "cleanup", "--run", rid, "--json"])
