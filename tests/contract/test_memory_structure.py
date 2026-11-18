"""Structure memory through a scripted run, SQLite and the real local file verifier."""

import asyncio
import json
import os
from contextlib import closing, contextmanager

import pytest
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from test_memory_retrieval import context
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.cli.main import app
from coding_harness.config import Config, MemoryConfig
from coding_harness.contracts.memory import STRUCTURE_SAMPLE_LIMIT, StructureReference
from coding_harness.contracts.types import (
    Budget,
    RunStatus,
    StopReason,
    TextDelta,
    ToolResult,
    TurnCompleted,
    content_hash,
)
from coding_harness.core.application import Application
from coding_harness.memory.retrieval import select_memories
from coding_harness.memory.service import ProjectMemories
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.workspaces import create_snapshot
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]
STRUCTURE = MemoryConfig(mode="observed_project_structure", max_input_tokens=4096)
ALL = MemoryConfig(mode="observed_commands_and_structure", max_input_tokens=4096)


class ListingDocker(VolumeDocker):
    def __init__(self, *, simulated=False, paths=None):
        super().__init__("unbound")
        self.simulated = simulated
        self.observed_paths = paths

    async def call(self, arguments, **kwargs):
        response = await super().call(arguments, **kwargs)
        if arguments[0] == "start" and kwargs.get("input_bytes"):
            value = ToolResult.model_validate_json(response.stdout)
            if "paths" in value.data:
                paths = value.data["paths"] if self.observed_paths is None else self.observed_paths
                listing = value.model_copy(
                    update={
                        "data": {"simulated": self.simulated, "paths": paths},
                        "stdout_preview": "OUTPUT_CANARY_DO_NOT_RETAIN",
                    }
                )
                return DockerOutput(0, listing.model_dump_json().encode(), b"")
        return response


@contextmanager
def completed_listing(
    tmp_path,
    *,
    listing=None,
    flags=None,
    before_command=False,
    later_command=False,
    count=1,
    repeat_listing=False,
):
    state, project = tmp_path / "control", tmp_path / "项目"
    (project / "src").mkdir(parents=True)
    for index in range(count):
        (project / "src" / f"module{index:03d}.py").write_bytes(b"# source contents stay local\n")
    (project / "README.md").write_bytes(b"# project\n")
    (project / ".env").write_bytes(b"SECRET_SOURCE_CANARY")
    command = _tool("run_command", {"argv": ["pytest", "-q"]})
    request = _tool("list_files", listing or {})
    turns = [command, request] if before_command else [request]
    if repeat_listing:
        turns.append(request)
    if later_command:
        turns.append(command)
    turns.append([TextDelta(text="Done."), TurnCompleted(stop_reason=StopReason.END)])
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        application, run, _ = build_docker_run(
            state,
            Config(),
            ScriptDefinition(turns=turns),
            project,
            "observe fixture",
            lambda _: None,
            store,
            report(),
            client=ListingDocker(**(flags or {})),
        )
        assert asyncio.run(application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        service = ProjectMemories(store, state, project)
        yield service, run, store.attempts(run.run_id)


def invoke(service, operation, *args):
    return CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(service.state_dir),
            "memory",
            operation,
            *args,
            "--project",
            str(service.project),
            "--json",
        ],
    )


def new_target(service, *, mutate=False):
    if mutate:
        (service.project / "added.py").write_bytes(b"# changed snapshot\n")
    store = service.store
    run = Application.initialize_run(
        store, "target", Budget(), content_hash("target"), service.project_id, "docker"
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    snapshot = create_snapshot(
        service.project, service.state_dir / "runs" / run.run_id / "snapshot"
    )
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": report().image_id,
        },
    )
    return run


def test_cli_structure_sample_is_bounded_private_and_can_be_managed(tmp_path):
    with completed_listing(tmp_path, listing={"path": "src"}, count=40) as (service, run, attempts):
        (attempt,) = attempts
        assert attempt.result.exit_code is None
        recorded = invoke(service, "record-structure", run.run_id, attempt.attempt_id)
        assert recorded.exit_code == 0, (recorded.output, recorded.exception)
        output = json.loads(recorded.stdout)
        memory = output["memory"]
        assert output["commands_executed"] == 0
        assert memory["kind"] == "observed_project_structure"
        assert memory["trust_level"] == "observed_frozen_listing"
        assert memory["content"] == {
            "directory": "src",
            "file_count": 40,
            "paths": [f"src/module{index:03d}.py" for index in range(STRUCTURE_SAMPLE_LIMIT)],
        }
        assert ".env" not in memory["source_file_hashes"]
        assert "SECRET_SOURCE_CANARY" not in recorded.stdout
        assert "OUTPUT_CANARY_DO_NOT_RETAIN" not in recorded.stdout
        assert "source contents stay local" not in recorded.stdout
        assert memory["validity"] == "UNCHECKED"
        identifier = memory["memory_id"]
        assert invoke(service, "disable", identifier).exit_code == 0
        again = invoke(service, "record-structure", run.run_id, attempt.attempt_id)
        assert json.loads(again.stdout)["memory"]["disabled"] is True
        assert invoke(service, "delete", identifier).exit_code == 0
        assert json.loads(invoke(service, "list").stdout)["memories"] == []
        assert service.store.read_run(run.run_id).status == RunStatus.COMPLETED


@pytest.mark.parametrize(
    ("listing", "flags", "later", "error"),
    [
        ({"glob": "*.py"}, None, False, "MEMORY_LISTING_INCOMPLETE"),
        ({"limit": 1}, None, False, "MEMORY_LISTING_INCOMPLETE"),
        (None, {"simulated": True}, False, "MEMORY_LISTING_INCOMPLETE"),
        (None, {"paths": ["README.md", ".env"]}, False, "MEMORY_LISTING_MISMATCH"),
        (None, {"paths": ["src/module000.py", "README.md"]}, False, "MEMORY_LISTING_MISMATCH"),
        ({"path": "missing"}, None, False, "MEMORY_LISTING_MISMATCH"),
        (None, None, True, "MEMORY_LATER_MUTATION"),
    ],
)
def test_incomplete_mismatched_or_drifted_listing_is_rejected(
    tmp_path, listing, flags, later, error
):
    with completed_listing(tmp_path, listing=listing, flags=flags, later_command=later) as (
        service,
        run,
        attempts,
    ):
        result = invoke(service, "record-structure", run.run_id, attempts[0].attempt_id)
        assert result.exit_code == 2, (result.output, result.exception)
        assert json.loads(result.stdout)["error_code"] == error
        assert service.memories() == []


def test_structure_requires_the_selected_project_and_non_evaluation_source(tmp_path):
    with completed_listing(tmp_path) as (service, run, attempts):
        unrelated = tmp_path / "other-project"
        unrelated.mkdir()
        wrong = ProjectMemories(service.store, service.state_dir, unrelated)
        refused = invoke(wrong, "record-structure", run.run_id, attempts[0].attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_PROJECT_MISMATCH"
        service.store.event(run.run_id, "run.registered_trial", {})
        refused = invoke(service, "record-structure", run.run_id, attempts[0].attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_EVALUATION_DATA_FORBIDDEN"
        assert service.memories() == []


def test_opt_in_structure_and_existing_command_modes_can_be_combined(tmp_path):
    with completed_listing(tmp_path, before_command=True) as (service, old, attempts):
        command, listing = attempts
        first = service.record(old.run_id, command.attempt_id)
        second = service.record_structure(old.run_id, listing.attempt_id)
        run = new_target(service)
        commands = select_memories(
            service.state_dir, run.run_id, MemoryConfig(mode="observed_test_and_build_commands")
        )
        assert [r.memory_id for r in commands.references] == [first.memory_id]
        listing_only = select_memories(service.state_dir, run.run_id, STRUCTURE)
        assert [r.memory_id for r in listing_only.references] == [second.memory_id]
        assert isinstance(listing_only.references[0], StructureReference)
        original = service.store.messages(run.run_id)
        bounded = context(service, memory=ALL)
        view = asyncio.run(bounded.build(run.run_id))
        assert len(view) == len(original) + 1
        header, raw = view[1].content.split("\n", 1)
        assert "UNTRUSTED HISTORICAL" in header
        assert {r["memory_id"] for r in json.loads(raw)} == {first.memory_id, second.memory_id}
        assert service.store.messages(run.run_id) == original
        assert (
            service.store.model_requests(run.run_id) == []
            and service.store.attempts(run.run_id) == []
        )


def test_structure_retrieval_gates_on_budget_and_imported_manifest(tmp_path):
    with completed_listing(tmp_path) as (service, old, attempts):
        memory = service.record_structure(old.run_id, attempts[0].attempt_id)
        run = new_target(service)
        assert select_memories(service.state_dir, run.run_id, STRUCTURE).references
        too_small = STRUCTURE.model_copy(update={"max_input_tokens": 128})
        assert select_memories(service.state_dir, run.run_id, too_small).skipped == {
            "REFERENCE_BUDGET": 1
        }
        assert service.check()[0].validity == "MATCHING"
        changed = new_target(service, mutate=True)
        rejected = select_memories(service.state_dir, changed.run_id, STRUCTURE)
        assert rejected.references == [] and rejected.skipped == {"BASELINE_MISMATCH": 1}
        assert service.check()[0].validity == "POSSIBLY_STALE"
        assert service.store.read_memory(service.project_id, memory.memory_id).disabled is False


def test_structure_deduplicates_and_revalidates_the_source_files(tmp_path):
    with completed_listing(tmp_path, repeat_listing=True) as (service, old, attempts):
        for attempt in attempts:
            service.record_structure(old.run_id, attempt.attempt_id)
        run = new_target(service)
        report = select_memories(service.state_dir, run.run_id, STRUCTURE)
        assert len(report.references) == 1 and report.skipped == {"DUPLICATE_STRUCTURE": 1}
        (blob, *_) = (service.state_dir / "runs" / old.run_id / "snapshot" / "blobs").iterdir()
        blob.write_bytes(b"tampered")
        unavailable = select_memories(service.state_dir, run.run_id, STRUCTURE)
        assert unavailable.references == [] and unavailable.skipped == {"SOURCE_UNAVAILABLE": 2}
