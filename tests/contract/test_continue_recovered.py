"""Exercise same-run continuation with real SQLite and an isolated fake Docker transport."""

import asyncio
import json
import os
from datetime import timedelta

import pytest
from test_docker_runner import CONTAINER, report
from test_docker_workspace import VolumeDocker
from typer.testing import CliRunner

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.cli.main import app
from coding_harness.config import Config
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerOutput
from coding_harness.state.locks import run_lock

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.name != "nt" and os.open not in os.supports_dir_fd,
        reason="Secure snapshot reader required",
    ),
]


class ReopenDocker(VolumeDocker):
    def __init__(self):
        super().__init__("unbound")
        self.volume_stamp = "2026-11-18T00:00:00Z"
        self.attached_foreign = False
        self.after_cleanup = lambda: None
        self.command_exit = 0

    async def call(self, arguments, **kwargs):
        operation = arguments[0]
        name = f"harness-{self.attempt_id}"
        active_container = self.attempt_id is not None and self.status != "removed"
        if operation == "inspect" and (
            not active_container or arguments[-1] not in {CONTAINER, name}
        ):
            self.calls.append(arguments)
            return DockerOutput(1, b"", b"")
        if operation == "ps":
            self.calls.append(arguments)
            filters = [
                arguments[index + 1] for index, arg in enumerate(arguments) if arg == "--filter"
            ]
            name_filters = [arg for arg in filters if arg.startswith("name=")]
            matching_name = not name_filters or name_filters == [f"name=^/{name}$"]
            ids = [CONTAINER] if matching_name and active_container else []
            if self.attached_foreign and any(arg.startswith("volume=") for arg in filters):
                ids.append("f" * 64)
            return DockerOutput(0, "\n".join(ids).encode(), b"")
        if operation == "volume" and "{{json .}}" in arguments:
            self.calls.append(arguments)
            return DockerOutput(
                0,
                json.dumps(
                    {
                        "Name": f"harness-{self.run_id}",
                        "Driver": "local",
                        "Scope": "local",
                        "Options": None,
                        "CreatedAt": self.volume_stamp,
                        "Labels": {
                            "com.coding-harness.managed": "true",
                            "com.coding-harness.run": self.run_id,
                        },
                    }
                ).encode(),
                b"",
            )
        command = operation == "start" and self.command == ["append-marker"]
        cleanup = operation == "rm" and self.command == ["append-marker"]
        if command:
            self.volume["marker.txt"] = self.volume.get("marker.txt", b"") + b"M"
            self.exit_code = self.command_exit
        result = await super().call(arguments, **kwargs)
        if cleanup:
            self.after_cleanup()
        return result


def interrupted_run(
    tmp_path, monkeypatch, store, *, pending=True, failed=False, committed=False, repair_json=False
):
    state = tmp_path / "control"
    project = tmp_path / "source"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\n")
    proposed = _tool("run_command", {"argv": ["append-marker"]})
    if pending:
        proposed = [
            *proposed[:-1],
            *[
                event.model_copy(update={"index": 1})
                for event in _tool("read_file", {"path": "marker.txt"})[:-1]
            ],
            proposed[-1],
        ]
    turns = [
        proposed,
        [
            TextDelta(text="Resumed from saved results."),
            TurnCompleted(stop_reason=StopReason.END),
        ],
    ]
    if repair_json:
        rejected = proposed[0].model_copy(update={"arguments_json": "{"})
        turns.insert(0, [rejected, proposed[-1]])
    script = ScriptDefinition(turns=turns)
    client = ReopenDocker()
    if failed:
        client.command_exit = 1
    base = report().model_copy(update={"workspace_fingerprint_version": "1"})
    config = Config.model_validate({"run": {"max_repeated_failures": 1}}) if failed else Config()
    application, run, _ = build_docker_run(
        state,
        config,
        script,
        project,
        "recovery fixture",
        lambda _: None,
        store,
        base,
        client=client,
    )
    original_finish = store.finish_attempt

    def crash(*args):
        if committed:
            original_finish(*args)
        raise OSError("synthetic result transaction interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store, "finish_attempt", crash)
        with pytest.raises(OSError, match="transaction interruption"):
            asyncio.run(application.execute(run.run_id))
    assert store.finish_attempt == original_finish
    # The command has exited but its shared task container survives the controller crash.
    assert client.volume["marker.txt"] == b"M" and client.status == "running"
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": base.model_copy(update={"image_reference": sandbox.image}).model_dump()
        },
    )
    return state, run.run_id, project, client


def reconcile(state, run_id, *, restore=True):
    args = ["--state-dir", str(state), "resume", run_id, "--json"]
    if restore:
        args.append("--recover-results")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 6, (result.output, result.exception)
    return json.loads(result.stdout)


def continue_run(state, run_id, observed, *, live=False):
    return CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "continue-recovered",
            run_id,
            "--observation-hash",
            observed,
            "--json",
            *(["--live"] if live else []),
        ],
    )


def test_recovered_tool_after_json_retry_keeps_its_result(tmp_path, monkeypatch, store):
    state, rid, _, client = interrupted_run(tmp_path, monkeypatch, store, repair_json=True)
    observed = reconcile(state, rid)
    result = continue_run(state, rid, observed["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert store.read_run(rid).status == RunStatus.COMPLETED
    assert store.read_run(rid).model_turns == 3 and client.volume["marker.txt"] == b"M"


@pytest.mark.parametrize(("pending", "committed"), [(True, False), (False, False), (True, True)])
def test_recovered_result_continues_same_script_without_replay(
    tmp_path, monkeypatch, store, pending, committed
):
    state, run_id, project, client = interrupted_run(
        tmp_path, monkeypatch, store, pending=pending, committed=committed
    )
    first = reconcile(state, run_id, restore=not committed)
    before = store.read_run(run_id)
    original_attempt = store.attempts(run_id)[0]
    assert original_attempt.result.exit_code == 0
    assert original_attempt.result.stdout_preview == "preset output"
    assert len(original_attempt.result.artifact_refs) == 2
    assert first["attempts"][0]["status"] == "SUCCEEDED"
    assert len(store.usages(run_id)) == 1
    calls_before = len(client.calls)
    shutdown = continue_run(state, run_id, first["observation_hash"])
    assert shutdown.exit_code == 0, (shutdown.output, shutdown.exception)
    output = json.loads(shutdown.stdout)
    assert output["run"]["run_id"] == run_id and output["run"]["session_id"] == before.session_id
    assert output["run"]["status"] == "COMPLETED" and output["run"]["model_turns"] == 2
    assert output["run"]["final_output"] == "Resumed from saved results."
    assert output["run"]["active_seconds_elapsed"] >= before.active_seconds_elapsed
    assert store.attempts(run_id)[0] == original_attempt
    assert len(store.attempts(run_id)) == (2 if pending else 1)
    assert len(store.usages(run_id)) == 2
    if pending:
        assert store.attempts(run_id)[1].result.data["content"] == "M"
    assert client.volume["marker.txt"] == b"M" and not (project / "marker.txt").exists()
    assert not any(
        args[:2] in [["volume", "create"], ["volume", "rm"]] for args in client.calls[calls_before:]
    )
    assert not any("append-marker" in args for args in client.calls[calls_before:])
    events = store.events(run_id)
    activation = next(e for e in events if e.kind == "run.recovery_continuing")
    measurement = next(
        e for e in events if e.kind == "workspace.measured" and e.payload["stage"] == "after"
    )
    assert measurement.seq < activation.seq
    assert activation.payload["postcheck_attempt_id"] == original_attempt.attempt_id
    assert activation.payload["observation_hash"] == first["observation_hash"]
    assert [e.kind for e in events if e.kind.startswith("workspace.recovery_remov")] == [
        "workspace.recovery_remove_intent",
        "workspace.recovery_removed_execution",
    ]
    after = list(client.calls)
    assert continue_run(state, run_id, first["observation_hash"]).exit_code == 2
    assert client.calls == after and client.volume["marker.txt"] == b"M"


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("unknown", "RECOVERY_TOOL_RESULTS_UNSETTLED"),
        ("stale", "RECOVERY_OBSERVATION_STALE"),
        ("script", "RUN_SCRIPT_BINDING_MISMATCH"),
        ("model_started", "RECOVERY_MODEL_HISTORY_UNSETTLED"),
        ("child_already_started", "RECOVERY_WORKSPACE_HISTORY_CLOSED"),
        ("elapsed", "RECOVERY_BUDGET_EXHAUSTED"),
        ("failures", "RECOVERY_BUDGET_EXHAUSTED"),
    ],
)
def test_invalid_recovery_boundaries_issue_no_docker_rpcs(
    tmp_path, monkeypatch, store, fault, expected
):
    state, run_id, _, client = interrupted_run(
        tmp_path, monkeypatch, store, failed=fault == "failures"
    )
    if fault == "model_started":
        store.start_model(run_id, "turn_extra")
    if fault == "elapsed":
        event = next(e for e in store.events(run_id) if e.kind == "run.started")
        updated = event.model_copy(update={"timestamp": event.timestamp - timedelta(minutes=15)})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (updated.model_dump_json(), run_id, event.seq),
        )
    first = reconcile(state, run_id, restore=fault != "unknown")
    if fault == "stale":
        reconcile(state, run_id)
    if fault == "script":
        path = state / run_id / "run-script.json"
        source = path.read_text().replace("Resumed from saved results.", "Different result.")
        path.write_text(source)
    if fault == "child_already_started":
        store.event(run_id, "recovery.checkpoint_restarted")
    calls = list(client.calls)
    outcome = continue_run(state, run_id, first["observation_hash"])
    assert outcome.exit_code == (5 if fault in {"elapsed", "failures"} else 2), (
        outcome.output,
        outcome.exception,
    )
    assert json.loads(outcome.stdout)["error_code"] == expected
    assert client.calls == calls and client.volume["marker.txt"] == b"M"
    assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED


@pytest.mark.parametrize(
    "fault", ["foreign_mount", "recreated_volume", "cancel", "lock", "preflight"]
)
def test_continuation_checks_current_resources_and_cancellation(
    tmp_path, monkeypatch, store, fault
):
    state, run_id, _, client = interrupted_run(tmp_path, monkeypatch, store)
    first = reconcile(state, run_id)
    if fault == "foreign_mount":
        client.attached_foreign = True
    if fault == "recreated_volume":
        client.after_cleanup = lambda: setattr(client, "volume_stamp", "2026-11-18T02:00:00Z")
    if fault == "cancel":
        client.after_cleanup = lambda: store.request_cancel(run_id)
    if fault == "preflight":
        monkeypatch.setattr(
            "coding_harness.cli.main.doctor",
            lambda _: {"docker": {"status": "BLOCKED_ENVIRONMENT"}},
        )
    previous = len(client.calls)
    if fault == "lock":
        with run_lock(state / "locks", run_id):
            outcome = continue_run(state, run_id, first["observation_hash"])
    else:
        outcome = continue_run(state, run_id, first["observation_hash"])
    assert outcome.exit_code == (4 if fault == "preflight" else 6), (
        outcome.output,
        outcome.exception,
    )
    attempted = client.calls[previous:]
    if fault in {"lock", "preflight"}:
        assert not attempted
    assert not any(call[0] == "start" for call in attempted)
    assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
    assert store.read_run(run_id).model_turns == 1 and client.volume["marker.txt"] == b"M"
    assert len(store.attempts(run_id)) == 1 and len(store.usages(run_id)) == 1


def test_lost_cleanup_reply_can_be_reconciled_before_retry(tmp_path, monkeypatch, store):
    state, run_id, _, client = interrupted_run(tmp_path, monkeypatch, store)
    first = reconcile(state, run_id)

    def lose_reply():
        raise OSError("synthetic removal reply lost")

    client.after_cleanup = lose_reply
    failed = continue_run(state, run_id, first["observation_hash"])
    assert failed.exit_code == 6 and store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
    assert client.status == "removed" and len(store.usages(run_id)) == 1
    client.after_cleanup = lambda: None
    current = reconcile(state, run_id)
    resumed = continue_run(state, run_id, current["observation_hash"])
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert client.volume["marker.txt"] == b"M" and len(store.usages(run_id)) == 2


def test_failed_postcheck_blocks_next_model_turn(tmp_path, monkeypatch, store):
    state, run_id, _, client = interrupted_run(tmp_path, monkeypatch, store)
    first = reconcile(state, run_id)
    client.measurement_override = {"bytes": 300 * 1024 * 1024, "entries": 1}
    refused = continue_run(state, run_id, first["observation_hash"])
    assert refused.exit_code == 6
    assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
    assert len(store.usages(run_id)) == 1 and client.volume["marker.txt"] == b"M"
    assert any(e.kind == "workspace.monitor_failed" for e in store.events(run_id))
