"""Offline crash/recovery contracts; the fake never launches target project code."""

import hashlib
import json
import subprocess
import sys

import pytest
from filelock import Timeout
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.recovery import CapturedResult
from coding_harness.contracts.types import (
    Budget,
    Decision,
    ExecutionIdentity,
    Message,
    RecoveryObservation,
    RecoveryReport,
    RunStatus,
    ToolAttempt,
    ToolCall,
    ToolResult,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.core.recovery import RecoveryCoordinator
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.runtime.docker_recovery import DockerReconciler
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import normalize

pytestmark = pytest.mark.contract


async def test_fingerprint_intent_without_created_identity_is_reconciled(system, store):
    _, _, _, run = system([])
    store.transition(run.run_id, RunStatus.RUNNING)
    attempt_id = new_id("attempt")
    store.event(
        run.run_id,
        "workspace.fingerprint_intent",
        {"attempt_id": attempt_id, "operation_id": "synthetic", "scope_hash": "0" * 64},
    )
    backend = RecoveryDocker(run.run_id, [])
    backend.add(attempt_id, status="running")
    report = await DockerReconciler(backend).reconcile(
        store.read_run(run.run_id), [], store.events(run.run_id)
    )
    assert report.observations[0].attempt_id == attempt_id
    assert report.observations[0].state == "STOPPED_BY_RECOVERY"
    assert not any(call[0] in {"create", "start", "exec", "cp", "rm"} for call in backend.calls)


class RecoveryDocker:
    def __init__(self, run_id, attempts):
        self.run_id, self.calls = run_id, []
        self.containers = {}
        self.missing_volume = False
        self.unavailable = False
        self.unstoppable = False
        for attempt in attempts:
            self.add(attempt.attempt_id, attempt.execution_identity)

    def add(self, attempt_id, identity=None, status="exited", owner=None):
        name = f"harness-{attempt_id}"
        self.containers[name] = {
            "id": identity.execution_id if identity else hashlib.sha256(name.encode()).hexdigest(),
            "name": f"/{name}",
            "labels": {
                "com.coding-harness.managed": "true",
                "com.coding-harness.run": owner or self.run_id,
                "com.coding-harness.attempt": attempt_id,
            },
            "state": {
                "Status": status,
                "Running": status == "running",
                "Paused": status == "paused",
                "ExitCode": 0,
            },
        }

    async def call(self, arguments, **kwargs):
        self.calls.append(arguments)
        if self.unavailable:
            raise OSError("synthetic daemon outage")
        operation = arguments[0]
        if operation == "inspect":
            found = self.containers.get(arguments[-1])
            return (
                DockerOutput(0, json.dumps(found).encode(), b"")
                if found
                else DockerOutput(1, b"", b"")
            )
        if operation == "ps":
            name_filter = next((arg for arg in arguments if arg.startswith("name=")), None)
            values = list(self.containers.values())
            if name_filter:
                name = name_filter.removeprefix("name=^/").removesuffix("$")
                values = [item for item in values if item["name"] == f"/{name}"]
            else:
                values = [
                    item
                    for item in values
                    if item["labels"]["com.coding-harness.run"] == self.run_id
                ]
            return DockerOutput(0, "\n".join(item["id"] for item in values).encode(), b"")
        if operation in {"stop", "kill"}:
            found = next(item for item in self.containers.values() if item["id"] == arguments[-1])
            if not self.unstoppable:
                found["state"] = {"Status": "exited", "Running": False, "Paused": False}
            return DockerOutput(0, arguments[-1].encode(), b"")
        if operation == "volume":
            name = f"harness-{self.run_id}"
            if arguments[1] == "ls":
                return DockerOutput(0, b"" if self.missing_volume else name.encode(), b"")
            if arguments[1] == "inspect":
                return DockerOutput(
                    0,
                    json.dumps(
                        {
                            "name": name,
                            "labels": {
                                "com.coding-harness.managed": "true",
                                "com.coding-harness.run": self.run_id,
                            },
                        }
                    ).encode(),
                    b"",
                )
        raise AssertionError("Recovery must not create, start, exec, copy or delete")


def interrupted(store, *, started=True, complete=False, project_id="project"):
    run = Application.initialize_run(store, "repair", Budget(), "script", project_id, "docker")
    store.transition(run.run_id, RunStatus.RUNNING)
    call = ToolCall(
        tool_call_id=new_id("call"),
        model_turn_id=new_id("turn"),
        tool_name="run_command",
        arguments={"argv": ["append-marker"]},
    )
    store.append_message(Message(run_id=run.run_id, role="assistant", tool_calls=[call]))
    action = normalize(call.tool_name, call.arguments)
    attempt = ToolAttempt(
        attempt_id=new_id("attempt"),
        run_id=run.run_id,
        tool_call_id=call.tool_call_id,
        action=action,
        decision=Decision(
            effect="ALLOW",
            reason_code="WORKSPACE",
            policy_revision=run.policy_revision,
            action_hash=action.arguments_hash,
        ),
        status="PREPARED",
    )
    store.prepare_attempt(attempt)
    if started:
        identity = ExecutionIdentity(
            backend="docker",
            execution_id="e" * 64,
            run_id=run.run_id,
            attempt_id=attempt.attempt_id,
            container_name=f"harness-{attempt.attempt_id}",
        )
        store.start_attempt(attempt.attempt_id, identity)
    if complete:
        store.finish_attempt(
            attempt.attempt_id,
            ToolResult(tool_call_id=call.tool_call_id, status="succeeded", exit_code=0),
        )
    return run, store.attempts(run.run_id)[0]


def controller(store, transport, tmp_path):
    return RecoveryCoordinator(
        store, DockerReconciler(transport), lambda run_id: run_lock(tmp_path / "locks", run_id)
    )


@pytest.mark.parametrize("status", ["created", "exited", "running", "paused"])
async def test_missing_result_is_unknown_even_after_stop_and_never_replayed(
    store, tmp_path, status
):
    run, attempt = interrupted(store)
    transport = RecoveryDocker(run.run_id, [attempt])
    transport.containers[f"harness-{attempt.attempt_id}"]["state"] = {
        "Status": status,
        "Running": status == "running",
        "Paused": status == "paused",
    }
    coordinator = controller(store, transport, tmp_path)
    report = await coordinator.reconcile(run.run_id)
    assert report.observations[0].state == (
        "STOPPED_BY_RECOVERY" if status in {"running", "paused"} else "STOPPED"
    )
    unknown = store.attempts(run.run_id)[0]
    assert unknown.status == "UNKNOWN" and unknown.result is None
    assert store.read_run(run.run_id).status == RunStatus.RECOVERY_REQUIRED
    assert all(message.role != "tool" for message in store.messages(run.run_id))
    await coordinator.reconcile(run.run_id)
    assert sum(event.kind == "tool.unknown" for event in store.events(run.run_id)) == 1
    assert all(call[0] in {"inspect", "ps", "stop", "kill", "volume"} for call in transport.calls)
    assert all(call[1] in {"ls", "inspect"} for call in transport.calls if call[0] == "volume")
    with pytest.raises(ValueError, match="explicit recovery"):
        store.finish_attempt(
            attempt.attempt_id,
            ToolResult(
                tool_call_id=attempt.tool_call_id,
                status="succeeded",
                exit_code=0,
            ),
        )


@pytest.mark.parametrize(
    "failure", ["wrong_owner", "identity_changed", "missing", "outage", "stop"]
)
async def test_unavailable_or_foreign_execution_never_authorizes_continuation(
    store, tmp_path, failure
):
    run, attempt = interrupted(store)
    transport = RecoveryDocker(run.run_id, [attempt])
    item = transport.containers[f"harness-{attempt.attempt_id}"]
    item["state"] = {"Status": "running", "Running": True, "Paused": False}
    if failure == "wrong_owner":
        item["labels"]["com.coding-harness.run"] = "foreign"
    elif failure == "identity_changed":
        item["id"] = "f" * 64
    elif failure == "missing":
        transport.containers.clear()
        transport.missing_volume = True
    elif failure == "outage":
        transport.unavailable = True
    else:
        transport.unstoppable = True
    report = await controller(store, transport, tmp_path).reconcile(run.run_id)
    assert report.continuation == "REPLAN_REQUIRED"
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    if failure in {"wrong_owner", "identity_changed"}:
        assert report.observations[0].state == "UNTRUSTED"
        assert not any(call[0] in {"stop", "kill"} for call in transport.calls)
    if failure == "missing":
        assert report.workspace == "MISSING" and report.observations[0].state == "ABSENT"
    if failure == "stop":
        assert report.observations[0].state == "UNAVAILABLE"


async def test_create_before_identity_commit_uses_recorded_name_and_leaves_unknown(store, tmp_path):
    run, attempt = interrupted(store, started=False)
    transport = RecoveryDocker(run.run_id, [attempt])
    report = await controller(store, transport, tmp_path).reconcile(run.run_id)
    assert report.observations[0].identity.attempt_id == attempt.attempt_id
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    assert store.attempts(run.run_id)[0].execution_identity == report.observations[0].identity


async def test_helper_intent_is_located_and_recovered_identity_is_bound_for_next_check(
    store, tmp_path
):
    run, attempt = interrupted(store)
    transport = RecoveryDocker(run.run_id, [attempt])
    helper = new_id("attempt")
    store.event(run.run_id, "workspace.monitor_intent", {"attempt_id": helper})
    transport.add(helper, status="running")
    coordinator = controller(store, transport, tmp_path)
    first = await coordinator.reconcile(run.run_id)
    observation = next(item for item in first.observations if item.attempt_id == helper)
    assert observation.state == "STOPPED_BY_RECOVERY"
    transport.containers[f"harness-{helper}"]["id"] = "a" * 64
    second = await coordinator.reconcile(run.run_id)
    observation = next(item for item in second.observations if item.attempt_id == helper)
    assert observation.state == "UNTRUSTED"


async def test_interrupted_reconciliation_keeps_unknown_and_does_not_replay(store, tmp_path):
    run, _ = interrupted(store)

    class Unavailable:
        async def reconcile(self, *_):
            raise TimeoutError("synthetic stop RPC interruption")

    coordinator = RecoveryCoordinator(
        store, Unavailable(), lambda run_id: run_lock(tmp_path / "locks", run_id)
    )
    result = await coordinator.reconcile(run.run_id)
    assert result.blockers == ["RECONCILIATION_INTERRUPTED"]
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    assert store.read_run(run.run_id).status == RunStatus.RECOVERY_REQUIRED


async def test_persisted_result_is_preserved_and_unrecorded_container_is_not_stopped(
    store, tmp_path
):
    run, attempt = interrupted(store, complete=True)
    before = store.messages(run.run_id)
    transport = RecoveryDocker(run.run_id, [attempt])
    transport.add(new_id("attempt"), status="running")
    report = await controller(store, transport, tmp_path).reconcile(run.run_id)
    assert "UNRECORDED_EXECUTION_RESOURCE" in report.blockers
    assert store.attempts(run.run_id)[0] == attempt and store.messages(run.run_id) == before
    assert not any(call[0] in {"stop", "kill"} for call in transport.calls)


async def test_recovery_requires_controller_lock_and_refuses_completed_run(store, tmp_path):
    run, attempt = interrupted(store, complete=True)
    transport = RecoveryDocker(run.run_id, [attempt])
    coordinator = controller(store, transport, tmp_path)
    with run_lock(tmp_path / "locks", run.run_id):
        with pytest.raises(Timeout):
            await coordinator.reconcile(run.run_id)
    assert not transport.calls
    store.transition(run.run_id, RunStatus.COMPLETED)
    with pytest.raises(ValueError, match="recoverable"):
        await coordinator.reconcile(run.run_id)
    assert not transport.calls


def test_recovery_changes_and_events_roll_back_together(store, monkeypatch):
    run, attempt = interrupted(store)
    report = RecoveryReport(
        run_id=run.run_id, observations=[], workspace="UNAVAILABLE", blockers=[]
    )
    before = store.events(run.run_id)
    monkeypatch.setattr(
        store, "_event", lambda *_: (_ for _ in ()).throw(RuntimeError("disk failure"))
    )
    with pytest.raises(RuntimeError):
        store.record_recovery(report)
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    assert store.attempts(run.run_id)[0] == attempt and store.events(run.run_id) == before


def test_recovery_report_cannot_replace_persisted_identity(store):
    run, attempt = interrupted(store)
    changed = attempt.execution_identity.model_copy(update={"execution_id": "f" * 64})
    report = RecoveryReport(
        run_id=run.run_id,
        workspace="AVAILABLE",
        blockers=[],
        observations=[
            RecoveryObservation(
                attempt_id=attempt.attempt_id,
                identity=changed,
                state="STOPPED",
                reason="fixture",
            )
        ],
    )
    with pytest.raises(ValueError, match="persisted execution identity"):
        store.record_recovery(report)
    assert store.attempts(run.run_id)[0] == attempt


def test_resume_missing_state_does_not_create_database_or_query_docker(tmp_path, monkeypatch):
    def forbidden():
        raise AssertionError("No backend should be constructed")

    monkeypatch.setattr("coding_harness.cli.main.build_recovery", forbidden)
    state = tmp_path / "absent"
    result = CliRunner().invoke(app, ["--state-dir", str(state), "resume", "unknown", "--json"])
    assert result.exit_code == 2 and not state.exists()


_CRASH = """
import asyncio, os, sys
from pathlib import Path
from coding_harness.bootstrap import _tool
from coding_harness.context.history import HistoryContext
from coding_harness.contracts.types import Budget, ExecutionIdentity
from coding_harness.core.application import Application
from coding_harness.models.scripted import ScriptedModel
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.result_capture import DockerResultCapture
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.testing import InMemoryRunner
from coding_harness.tools.executor import Gateway
root = Path(sys.argv[1])
store = SQLiteStore(root/'state.sqlite3')
class MarkerRunner(InMemoryRunner):
    async def prepare_execution(self, request):
        return ExecutionIdentity(
            backend='docker', execution_id='e'*64, run_id=request.run_id,
            attempt_id=request.attempt_id, container_name='harness-'+request.attempt_id,
        )
    async def execute(self, request):
        # A fixed trusted test side effect, never an argv/target project process.
        marker = root/'marker'
        marker.write_bytes((marker.read_bytes() if marker.exists() else b'')+b'M')
        return await super().execute(request)
runner = MarkerRunner({}, {('append-marker',):(0,'appended','')})
capture = DockerResultCapture(root/'runs') if len(sys.argv) > 2 else None
application = Application(
    ScriptedModel([_tool('run_command', {'argv':['append-marker']})]),
    HistoryContext(store), Gateway(runner, WorkspacePolicy(), store, result_capture=capture), store,
    lambda run_id: run_lock(root/'locks',run_id), lambda _:None,
)
run = Application.initialize_run(store,'fixture',Budget(),'script','fixture','docker')
if capture:
    (root/'runs'/run.run_id).mkdir(parents=True)
def crash_before_result_commit(*args):
    os._exit(91)
store.finish_attempt = crash_before_result_commit
asyncio.run(application.execute(run.run_id))
"""


def test_real_controller_crash_and_cli_reopen_do_not_repeat_offline_marker(tmp_path, monkeypatch):
    state = tmp_path / "state"
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CRASH, str(state)],
        capture_output=True,
        timeout=15,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode == 91, result.stderr
    assert (state / "marker").read_bytes() == b"M"

    store = SQLiteStore(state / "state.sqlite3")
    try:
        run_id = store.db.execute("SELECT run_id FROM runs").fetchone()[0]
        attempt = store.attempts(run_id)[0]
        assert attempt.status == "STARTED" and attempt.result is None
    finally:
        store.close()
    transport = RecoveryDocker(run_id, [attempt])
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
    cli = CliRunner()
    for _ in range(2):
        recovered = cli.invoke(app, ["--state-dir", str(state), "resume", run_id, "--json"])
        assert recovered.exit_code == 6, recovered.output
        output = json.loads(recovered.stdout)
        assert output["attempts"][0]["status"] == "UNKNOWN"
        assert output["run"]["status"] == "RECOVERY_REQUIRED"
    for _ in range(2):
        abandoned = cli.invoke(
            app,
            [
                "--state-dir",
                str(state),
                "abandon",
                run_id,
                "--observation-hash",
                output["observation_hash"],
                "--reason",
                "Stop this crashed synthetic task",
                "--json",
            ],
        )
        assert abandoned.exit_code == 6, abandoned.output
        choice = json.loads(abandoned.stdout)
        assert choice["run"]["cancel_requested"]
        assert choice["decision"]["unknown_results_resolved"] is False
        assert choice["run"]["status"] == "RECOVERY_REQUIRED"
    assert (state / "marker").read_bytes() == b"M"


def test_resume_restores_controller_capture_after_process_exit(tmp_path, monkeypatch):
    state = tmp_path / "state"
    child = subprocess.run(
        [sys.executable, "-I", "-c", _CRASH, str(state), "capture"],
        capture_output=True,
        timeout=15,
        check=False,
        cwd=tmp_path,
    )
    assert child.returncode == 91, child.stderr
    store = SQLiteStore(state / "state.sqlite3")
    try:
        run_id = store.db.execute("SELECT run_id FROM runs").fetchone()[0]
        attempt = store.attempts(run_id)[0]
        transport = RecoveryDocker(run_id, [attempt])
        monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: transport)
        identity = attempt.execution_identity
        capture = DockerResultCapture(state / "runs")
        receipt = capture.read(identity)
        assert attempt.status == "STARTED" and receipt.result.stdout_preview == "appended"
        cli = CliRunner()
        args = ["--state-dir", str(state), "resume", run_id, "--json"]
        first = cli.invoke(app, args)
        assert (
            first.exit_code == 6 and json.loads(first.stdout)["attempts"][0]["status"] == "UNKNOWN"
        )
        for _ in range(2):
            recovered = cli.invoke(app, [*args, "--recover-results"])
            assert recovered.exit_code == 6, recovered.output
            report = json.loads(recovered.stdout)
            assert report["attempts"][0]["result"] == receipt.result.model_dump(mode="json")
            assert report["run"]["status"] == "RECOVERY_REQUIRED"
        assert capture.read(identity) is None
        results = [m.tool_result for m in store.messages(run_id) if m.role == "tool"]
        assert results == [receipt.result]
        recovered_events = [e for e in store.events(run_id) if e.kind == "tool.result_recovered"]
        assert [e.payload for e in recovered_events] == [
            {"attempt_id": attempt.attempt_id, "capture_hash": receipt.digest}
        ]
        assert [
            args[0] for args in transport.calls if args[0] not in {"inspect", "ps", "volume"}
        ] == []
        assert (state / "marker").read_bytes() == b"M"
    finally:
        store.close()


@pytest.mark.parametrize(
    "failure",
    [
        "corrupt_capture",
        "corrupt_artifact",
        "wrong_action",
        "wrong_exit",
        "live",
        "cancelled",
        "no_start",
    ],
)
async def test_recovery_keeps_unknown_when_capture_evidence_is_incomplete(store, tmp_path, failure):
    run, attempt = interrupted(store, started=failure != "no_start")
    transport = RecoveryDocker(run.run_id, [attempt])
    identity = attempt.execution_identity or ExecutionIdentity(
        backend="docker",
        execution_id=transport.containers[f"harness-{attempt.attempt_id}"]["id"],
        run_id=run.run_id,
        attempt_id=attempt.attempt_id,
        container_name=f"harness-{attempt.attempt_id}",
    )
    artifacts = LocalArtifacts(tmp_path / "runs", run.run_id)
    ref = artifacts.save("stdout", b"original output")
    receipt = CapturedResult(
        identity=identity,
        arguments_hash="0" * 64 if failure == "wrong_action" else attempt.action.arguments_hash,
        result=ToolResult(
            tool_call_id=attempt.tool_call_id,
            status="succeeded",
            exit_code=0,
            artifact_refs=[ref],
        ),
    )
    capture = DockerResultCapture(tmp_path / "runs")
    assert capture.save(receipt)
    assert capture.read(identity) == receipt
    if failure == "corrupt_capture":
        location = artifacts.root.parent / f"result-{attempt.attempt_id}.json"
        location.write_bytes(location.read_bytes().replace(b'"exit_code":0', b'"exit_code":1'))
    if failure == "corrupt_artifact":
        (artifacts.root / ref).write_bytes(b"modified output")
    if failure == "live":
        transport.add(attempt.attempt_id, identity, status="running")
    if failure == "wrong_exit":
        transport.containers[f"harness-{attempt.attempt_id}"]["state"]["ExitCode"] = 1
    if failure == "cancelled":
        store.request_cancel(run.run_id)
    coordinator = RecoveryCoordinator(
        store, DockerReconciler(transport), lambda key: run_lock(tmp_path / "locks", key), capture
    )
    # After plain resume sources without a STARTED event may have an adopted container ID.
    if failure == "no_start":
        await coordinator.reconcile(run.run_id)
    await coordinator.reconcile(run.run_id, recover_results=True)
    if failure == "live":
        # A later matching exit status cannot erase the earlier forced stop observation.
        transport.add(attempt.attempt_id, identity)
        await coordinator.reconcile(run.run_id, recover_results=True)
    assert store.attempts(run.run_id)[0].status == "UNKNOWN"
    assert all(e.kind != "tool.result_recovered" for e in store.events(run.run_id))
    assert all(m.role != "tool" for m in store.messages(run.run_id))


async def test_capture_remains_available_after_rollback_of_result_commit(
    store, tmp_path, monkeypatch
):
    run, attempt = interrupted(store)
    transport = RecoveryDocker(run.run_id, [attempt])
    capture = DockerResultCapture(tmp_path / "runs")
    LocalArtifacts(tmp_path / "runs", run.run_id)
    receipt = CapturedResult(
        identity=attempt.execution_identity,
        arguments_hash=attempt.action.arguments_hash,
        result=ToolResult(tool_call_id=attempt.tool_call_id, status="succeeded", exit_code=0),
    )
    assert capture.save(receipt)
    coordinator = RecoveryCoordinator(
        store, DockerReconciler(transport), lambda key: run_lock(tmp_path / "locks", key), capture
    )

    def fail(_):
        raise OSError("synthetic control write failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_message", fail)
        with pytest.raises(OSError, match="synthetic control write failure"):
            await coordinator.reconcile(run.run_id, recover_results=True)
    assert capture.read(attempt.execution_identity) == receipt
    assert store.attempts(run.run_id)[0] == attempt
    assert all(e.kind != "tool.result_recovered" for e in store.events(run.run_id))
    await coordinator.reconcile(run.run_id, recover_results=True)
    assert store.attempts(run.run_id)[0].result == receipt.result
    assert capture.read(attempt.execution_identity) is None
