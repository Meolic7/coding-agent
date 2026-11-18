"""Explicit constraint confirmation with a synthetic Docker transport and real durable state."""

import asyncio
import json
import os
from contextlib import closing, contextmanager

import pytest
from test_docker_runner import report
from test_docker_workspace import VolumeDocker
from test_memory_retrieval import context
from test_memory_structure import invoke, new_target

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config, MemoryConfig
from coding_harness.contracts.memory import ConstraintReference
from coding_harness.contracts.types import (
    RunStatus,
    StopReason,
    TextDelta,
    ToolResult,
    TurnCompleted,
    content_hash,
)
from coding_harness.memory.retrieval import select_memories
from coding_harness.memory.service import ProjectMemories
from coding_harness.memory.sources import admit_constraint
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]
MODE = MemoryConfig(mode="confirmed_constraints", max_input_tokens=4096)
PATH = "src/稳定 file.py"
BODY = "PRIVATE_FILE_CONTENT_CANARY\n"


class ReadingDocker(VolumeDocker):
    def __init__(self, *, simulated=False, false_hash=False):
        super().__init__("unbound")
        self.simulated = simulated
        self.false_hash = false_hash

    async def call(self, arguments, **kwargs):
        output = await super().call(arguments, **kwargs)
        if arguments[0] != "start" or not kwargs.get("input_bytes"):
            return output
        result = ToolResult.model_validate_json(output.stdout)
        if "content_hash" not in result.data:
            return output
        data = {**result.data, "simulated": self.simulated}
        if self.false_hash:
            data["content_hash"] = "0" * 64
        result = result.model_copy(update={"data": data, "stdout_preview": "READ_OUTPUT_CANARY"})
        return DockerOutput(0, result.model_dump_json().encode(), b"")


@contextmanager
def completed_read(
    tmp_path, *, simulated=False, false_hash=False, later=False, listing=False, repeated=False
):
    state, project = tmp_path / "control", tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / PATH).write_text(BODY, encoding="utf-8")
    (project / ".env").write_text("UNIMPORTED_SECRET_CANARY", encoding="utf-8")
    read = _tool("read_file", {"path": PATH, "max_bytes": 16})
    turns = [_tool("list_files", {})] if listing else [read]
    if repeated:
        turns.append(read)
    if later:
        turns.append(_tool("run_command", {"argv": ["echo", "synthetic"]}))
    turns.append([TextDelta(text="Done."), TurnCompleted(stop_reason=StopReason.END)])
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        service = ProjectMemories(store, state, project)
        application, run, _ = build_docker_run(
            state,
            Config(),
            ScriptDefinition(turns=turns),
            project,
            "Observe fixture",
            lambda _: None,
            store,
            report(),
            client=ReadingDocker(simulated=simulated, false_hash=false_hash),
        )
        assert asyncio.run(application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        yield service, run, store.attempts(run.run_id)


def confirm(service, run, attempt, path=PATH):
    return invoke(
        service, "record-constraint", run.run_id, attempt.attempt_id, "--preserve-file", path
    )


def confirmations(store, run_id):
    return [e for e in store.events(run_id) if e.kind == "memory.constraint_confirmed"]


def test_confirmation_is_explicit_audited_and_idempotent(tmp_path):
    with completed_read(tmp_path) as (service, run, attempts):
        (read,) = attempts
        assert (
            read.result.truncated
        )  # The worker hashes the entire file before bounding the preview.
        refused = invoke(service, "record-constraint", run.run_id, read.attempt_id)
        assert refused.exit_code == 2 and confirmations(service.store, run.run_id) == []
        provisional = admit_constraint(
            service.store, service.state_dir, service.project_id, run.run_id, read.attempt_id
        )
        with pytest.raises(ValueError, match="explicit matching path"):
            service.store.create_memory(provisional)
        assert service.memories() == []
        result = confirm(service, run, read)
        assert result.exit_code == 0, (result.output, result.exception)
        output = json.loads(result.stdout)
        memory = output["memory"]
        assert output["commands_executed"] == 0
        assert memory["content"] == {
            "rule": "preserve_file",
            "path": PATH,
            "file_hash": content_hash(BODY),
        }
        assert (
            memory["trust_level"] == "user_confirmed"
            and memory["kind"] == "confirmed_project_constraint"
        )
        assert all(
            canary not in result.stdout
            for canary in (
                "READ_OUTPUT_CANARY",
                "PRIVATE_FILE_CONTENT_CANARY",
                "UNIMPORTED_SECRET_CANARY",
            )
        )
        (confirmation,) = confirmations(service.store, run.run_id)
        assert len(memory["source_event_ids"]) == 5
        assert memory["source_event_ids"][-1] == confirmation.event_id
        assert (
            confirmation.payload["path_hash"] == content_hash(PATH)
            and PATH not in confirmation.model_dump_json()
        )
        assert service.check()[0].validity == "MATCHING"
        service.disable(memory["memory_id"])
        assert json.loads(confirm(service, run, read).stdout)["memory"]["disabled"] is True
        assert confirmations(service.store, run.run_id) == [confirmation]
        service.delete(memory["memory_id"])
        replacement = json.loads(confirm(service, run, read).stdout)["memory"]
        assert replacement["memory_id"] != memory["memory_id"]
        assert replacement["source_event_ids"][-1] != confirmation.event_id


@pytest.mark.parametrize(
    ("flags", "path", "error"),
    [
        ({}, "src/other.py", "MEMORY_CONSTRAINT_PATH_MISMATCH"),
        ({}, "../escape.py", "MEMORY_CONSTRAINT_PATH_MISMATCH"),
        ({"simulated": True}, PATH, "MEMORY_CONSTRAINT_FILE_MISMATCH"),
        ({"false_hash": True}, PATH, "MEMORY_CONSTRAINT_FILE_MISMATCH"),
        ({"listing": True}, PATH, "MEMORY_CONSTRAINT_READ_NOT_OBSERVED"),
        ({"later": True}, PATH, "MEMORY_LATER_MUTATION"),
    ],
)
def test_mismatches_leave_no_confirmation(tmp_path, flags, path, error):
    with completed_read(tmp_path, **flags) as (service, run, attempts):
        result = confirm(service, run, attempts[0], path)
        assert result.exit_code == 2, (result.output, result.exception)
        assert json.loads(result.stdout)["error_code"] == error
        assert service.memories() == [] and confirmations(service.store, run.run_id) == []


def test_project_and_evaluation_boundaries(tmp_path):
    with completed_read(tmp_path) as (service, run, attempts):
        other = tmp_path / "unrelated"
        other.mkdir()
        foreign = ProjectMemories(service.store, service.state_dir, other)
        refused = confirm(foreign, run, attempts[0])
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_PROJECT_MISMATCH"
        service.store.event(run.run_id, "run.registered_trial", {})
        refused = confirm(service, run, attempts[0])
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_EVALUATION_DATA_FORBIDDEN"
        assert confirmations(service.store, run.run_id) == []


def test_confirmation_and_memory_insert_are_atomic(tmp_path):
    with completed_read(tmp_path) as (service, run, attempts):
        service.store.db.execute("""CREATE TRIGGER refuse_confirmation BEFORE INSERT ON memories
                                 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        result = confirm(service, run, attempts[0])
        assert result.exit_code == 6, (result.output, result.exception)
        assert confirmations(service.store, run.run_id) == [] and service.memories() == []
        service.store.db.execute("DROP TRIGGER refuse_confirmation")
        assert confirm(service, run, attempts[0]).exit_code == 0


def test_bounds_reference_and_gates_changed_baseline(tmp_path):
    with completed_read(tmp_path, repeated=True) as (service, source, attempts):
        for attempt in attempts:
            assert confirm(service, source, attempt).exit_code == 0
        run = new_target(service)
        old_mode = MemoryConfig(mode="observed_all")
        assert select_memories(service.state_dir, run.run_id, old_mode).skipped == {
            "MEMORY_KIND_DISABLED": 2
        }
        matches = select_memories(service.state_dir, run.run_id, MODE)
        (reference,) = matches.references
        assert isinstance(reference, ConstraintReference) and reference.constraint.path == PATH
        assert matches.skipped == {"DUPLICATE_CONSTRAINT": 1}
        assert select_memories(
            service.state_dir, run.run_id, MemoryConfig(mode="all_project_memories")
        ).references == [reference]
        too_small = MODE.model_copy(update={"max_input_tokens": 128})
        assert select_memories(service.state_dir, run.run_id, too_small).references == []
        original = service.store.messages(run.run_id)
        view = asyncio.run(context(service, memory=MODE).build(run.run_id))
        assert view[0] == original[0] and view[1].role == "assistant"
        assert "past user confirmation" in view[1].content
        assert (
            service.store.messages(run.run_id) == original
            and service.store.attempts(run.run_id) == []
        )
        changed = new_target(service, mutate=True)
        assert select_memories(service.state_dir, changed.run_id, MODE).skipped == {
            "BASELINE_MISMATCH": 2
        }
        assert all(item.validity == "POSSIBLY_STALE" for item in service.check())


@pytest.mark.parametrize("corruption", ["missing", "modified"])
def test_confirmation_event_is_revalidated(tmp_path, corruption):
    with completed_read(tmp_path) as (service, source, attempts):
        assert confirm(service, source, attempts[0]).exit_code == 0
        (event,) = confirmations(service.store, source.run_id)
        if corruption == "missing":
            service.store.db.execute(
                "DELETE FROM events WHERE run_id=? AND seq=?", (source.run_id, event.seq)
            )
        else:
            event = event.model_copy(update={"payload": {**event.payload, "file_hash": "0" * 64}})
            service.store.db.execute(
                "UPDATE events SET data=? WHERE run_id=? AND seq=?",
                (event.model_dump_json(), source.run_id, event.seq),
            )
        run = new_target(service)
        assert select_memories(service.state_dir, run.run_id, MODE).skipped == {
            "SOURCE_UNAVAILABLE": 1
        }
        assert confirm(service, source, attempts[0]).exit_code == 6
