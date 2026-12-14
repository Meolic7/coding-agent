"""Use real local grading artifacts and simulated Docker responses, including on Windows."""

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from coding_harness.contracts.types import RunStatus
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    "case", ["pass", "fail", "invalid", "artifact", "metadata", "event", "output", "rm_error"]
)
async def test_only_durable_grades_retire_their_temporary_inputs(
    case: str, tmp_path: Path, store: SQLiteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    helpers = importlib.import_module("test_docker_grader")
    fixture = helpers.bundle()
    failed = case == "fail"
    client = helpers.GradingDocker(fixture, failed=failed, missing=case == "invalid")
    original_call, original_event = client.call, store.event
    removed: list[str] = []

    async def call(args: list[str], **kwargs: Any) -> DockerOutput:
        if args[0] == "ps":
            return DockerOutput(0, b"", b"")
        if args[:4] == ["volume", "inspect", "--format", "{{json .}}"]:
            volume = dict(
                Name=f"harness-{client.run_id}",
                Driver="local",
                Scope="local",
                CreatedAt="test",
                Options=None,
                Labels={
                    "com.coding-harness.managed": "true",
                    "com.coding-harness.run": client.run_id,
                    "com.coding-harness.volume-attempt": client.volume_attempt,
                    "com.coding-harness.workspace-layout": "project",
                },
            )
            return DockerOutput(0, json.dumps(volume).encode(), b"")
        if args[:2] == ["volume", "rm"]:
            removed.append(args[-1])
            if case == "rm_error":
                raise OSError("test daemon offline")
        response: DockerOutput = await original_call(args, **kwargs)
        return response

    def record(rid: str, kind: str, payload: dict[str, object] | None = None) -> None:
        if kind == "grading.result_prepared" and payload:
            artifact = tmp_path / "control" / rid / "artifacts" / str(payload["artifact_id"])
            if case == "event":
                payload = {**payload, "status": "FAILED_TESTS"}
            elif case == "artifact":
                artifact.write_bytes(b"{}")
            elif case == "metadata":
                artifact.with_suffix(".json").write_bytes(b"{}")
        original_event(rid, kind, payload)

    original_transition = store.transition

    def transition(rid: str, status: RunStatus, **updates: object) -> Any:
        if case == "output" and status == RunStatus.COMPLETED:
            updates["final_output"] = "{}"
        return original_transition(rid, status, **updates)

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(store, "event", record)
    monkeypatch.setattr(store, "transition", transition)
    grade = await helpers.backend(fixture, store, tmp_path, client).evaluate(
        fixture,
        fixture.original if failed else fixture.reference,
        "original" if failed else "reference",
    )
    run = store.read_run(grade.run_id)
    assert run.status == RunStatus.COMPLETED
    assert grade.status == {"fail": "FAILED_TESTS", "invalid": "INFRA_ERROR"}.get(case, "PASSED")
    assert removed == ([f"harness-{grade.run_id}"] if case in {"pass", "fail", "rm_error"} else [])
    kinds = [e.kind for e in store.events(grade.run_id)]
    if case in {"pass", "fail"}:
        assert run.cleanup_status == "CLEANED" and not client.volume_exists
        assert (
            kinds.index("grading.result_prepared")
            < kinds.index("run.completed")
            < kinds.index("workspace.cleaned")
        )
        assert run.final_output == grade.model_dump_json()
    else:
        assert run.cleanup_status != "CLEANED" and client.volume_exists
        if case != "invalid":
            assert "workspace.cleanup_blocked" in kinds
