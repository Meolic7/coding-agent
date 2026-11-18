"""Failure memories through the controller with deterministic Docker transport."""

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
from coding_harness.contracts.memory import FailureReference
from coding_harness.contracts.types import (
    ErrorInfo,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
)
from coding_harness.memory.retrieval import select_memories
from coding_harness.memory.service import ProjectMemories
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]
FAILURES = MemoryConfig(mode="observed_command_failures", max_input_tokens=4096)
ALL = MemoryConfig(mode="observed_all", max_input_tokens=4096)
PYTEST = ["python", "-m", "pytest", "-q"]
BUILD = ["python", "-m", "build", "--no-isolation", "--wheel"]


@contextmanager
def failed_command(tmp_path, *, argv=PYTEST, code=1, mutate=False, before=False, after=False):
    state, project = tmp_path / "control", tmp_path / "project"
    project.mkdir()
    (project / "test_example.py").write_text("# synthetic test file\n", encoding="utf-8")
    client = VolumeDocker("unbound")

    def start():
        if client.command == argv:
            client.exit_code = code
            if mutate:
                client.volume["generated.py"] = b"# created by pretend command\n"

    client.start_check = start
    observation = _tool("run_command", {"argv": argv})
    other = _tool("run_command", {"argv": ["echo", "another attempt"]})
    turns = [other, observation] if before else [observation]
    if after:
        turns.append(other)
    turns.append([TextDelta(text="Finish."), TurnCompleted(stop_reason=StopReason.END)])
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        application, run, _ = build_docker_run(
            state,
            Config(),
            ScriptDefinition(turns=turns),
            project,
            "Observe a fixture exit",
            lambda _: None,
            store,
            report(),
            client=client,
        )
        assert asyncio.run(application.execute(run.run_id)).run.status == RunStatus.COMPLETED
        service = ProjectMemories(store, state, project)
        yield service, run, store.attempts(run.run_id)[int(before)]


@pytest.mark.parametrize(
    ("argv", "code", "command_kind"),
    [
        (PYTEST, 1, "observed_test_command"),
        (PYTEST, 5, "observed_test_command"),
        (BUILD, 1, "observed_build_command"),
    ],
)
def test_records_only_structured_nonzero_exit(tmp_path, argv, code, command_kind):
    with failed_command(tmp_path, argv=argv, code=code) as (service, run, attempt):
        original = service.store.messages(run.run_id)
        result = invoke(service, "record-failure", run.run_id, attempt.attempt_id)
        assert result.exit_code == 0, (result.output, result.exception)
        payload = json.loads(result.stdout)
        stored = payload["memory"]
        assert payload["commands_executed"] == 0
        assert stored["kind"] == "observed_command_failure"
        assert stored["trust_level"] == "observed_exit_nonzero"
        assert stored["content"] == {
            "argv": argv,
            "cwd": ".",
            "command_kind": command_kind,
            "exit_code": code,
        }
        assert "preset output" not in result.stdout and "preset stderr" not in result.stdout
        assert service.store.messages(run.run_id) == original
        assert service.check()[0].validity == "MATCHING"
        assert service.disable(stored["memory_id"]).disabled
        assert service.record_failure(run.run_id, attempt.attempt_id).disabled
        refused = invoke(service, "record-command", run.run_id, attempt.attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_COMMAND_NOT_OBSERVED"


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"code": 0}, "MEMORY_FAILURE_NOT_OBSERVED"),
        ({"code": 127}, "MEMORY_FAILURE_NOT_OBSERVED"),
        ({"argv": BUILD, "code": 2}, "MEMORY_FAILURE_EXIT_UNSUPPORTED"),
        ({"argv": ["echo", "unsafe free-form output"]}, "MEMORY_COMMAND_NOT_SUPPORTED"),
        ({"mutate": True}, "MEMORY_FAILURE_BASELINE_CHANGED"),
        ({"before": True}, "MEMORY_FAILURE_BASELINE_CHANGED"),
        ({"after": True}, "MEMORY_FAILURE_BASELINE_CHANGED"),
    ],
)
def test_declines_unbound_or_unrepresentable_failure(tmp_path, kwargs, error):
    with failed_command(tmp_path, **kwargs) as (service, run, attempt):
        result = invoke(service, "record-failure", run.run_id, attempt.attempt_id)
        assert result.exit_code == 2, (result.output, result.exception)
        assert json.loads(result.stdout)["error_code"] == error
        assert service.memories() == []


@pytest.mark.parametrize(
    "change",
    [
        {"data": {"simulated": True}},
        {"error": ErrorInfo(code="COMMAND_TIMEOUT", layer="tool", message="fixture")},
    ],
)
def test_declines_simulated_or_infrastructure_failure(tmp_path, change):
    with failed_command(tmp_path) as (service, run, attempt):
        result = attempt.result.model_copy(update=change)
        with service.store.transaction():
            service.store._save_attempt(attempt.model_copy(update={"result": result}))
        refused = invoke(service, "record-failure", run.run_id, attempt.attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_FAILURE_NOT_OBSERVED"


def test_only_opt_in_and_matching_baseline_references_failure(tmp_path):
    with failed_command(tmp_path) as (service, old, attempt):
        memory = service.record_failure(old.run_id, attempt.attempt_id)
        run = new_target(service)
        original = service.store.messages(run.run_id)
        old_mode = MemoryConfig(mode="observed_commands_and_structure")
        assert select_memories(service.state_dir, run.run_id, old_mode).skipped == {
            "MEMORY_KIND_DISABLED": 1
        }
        for mode in (FAILURES, ALL):
            (reference,) = select_memories(service.state_dir, run.run_id, mode).references
            assert (
                isinstance(reference, FailureReference) and reference.memory_id == memory.memory_id
            )
        view = asyncio.run(context(service, memory=FAILURES).build(run.run_id))
        header, payload = view[1].content.split("\n", 1)
        assert "UNTRUSTED HISTORICAL" in header and "observed process" in header
        assert json.loads(payload)[0]["failure"]["exit_code"] == 1
        assert (
            service.store.messages(run.run_id) == original
            and service.store.attempts(run.run_id) == []
        )
        changed = new_target(service, mutate=True)
        assert select_memories(service.state_dir, changed.run_id, FAILURES).skipped == {
            "BASELINE_MISMATCH": 1
        }


def test_failure_revalidates_durable_exit_provenance_and_excludes_evaluations(tmp_path):
    with failed_command(tmp_path) as (service, old, attempt):
        service.record_failure(old.run_id, attempt.attempt_id)
        run = new_target(service)
        wrong_exit = attempt.result.model_copy(update={"exit_code": 5})
        with service.store.transaction():
            service.store._save_attempt(attempt.model_copy(update={"result": wrong_exit}))
        refused = invoke(service, "record-failure", old.run_id, attempt.attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_AUDIT_MISMATCH"
        assert select_memories(service.state_dir, run.run_id, FAILURES).skipped == {
            "SOURCE_UNAVAILABLE": 1
        }
        service.store.event(old.run_id, "run.registered_trial", {})
        refused = invoke(service, "record-failure", old.run_id, attempt.attempt_id)
        assert json.loads(refused.stdout)["error_code"] == "MEMORY_EVALUATION_DATA_FORBIDDEN"
