"""Complete a committed final reply without a provider call or tool replay."""

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from test_cli_live import config as live_config
from test_cli_live import environment
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_live_batch_runner import response

from coding_harness.bootstrap import _tool, build_docker_run, build_live_run, prepare_live_model
from coding_harness.config import Config
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted, new_id
from coding_harness.models.openai_compatible import OpenAICompatibleModel
from coding_harness.models.scripts import ScriptDefinition

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]

TEXT = "The saved final reply."


def interrupted_final_reply(tmp_path, monkeypatch, store, *, tool=False, live=False, usage=True):
    state = tmp_path / "control"
    project = tmp_path / "source"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\r\n")
    client = ReopenDocker()
    base = report()
    final = [TextDelta(text=TEXT), TurnCompleted(stop_reason=StopReason.END)]
    calls = []
    if live:
        environment(monkeypatch)
        config = live_config(
            run={"max_model_turns": 1, "max_total_tokens": 10000, "max_cost_usd": "1"}
        )

        def respond(request):
            calls.append(request)
            return response([event.model_dump() for event in final], usage=usage)

        with monkeypatch.context() as patch:
            patch.setattr(
                "coding_harness.bootstrap.OpenAICompatibleModel",
                lambda settings: OpenAICompatibleModel(
                    settings, transport_factory=lambda: httpx.MockTransport(respond)
                ),
            )
            application, run, _ = build_live_run(
                state,
                config,
                prepare_live_model(config),
                project,
                "fixture",
                lambda _: None,
                store,
                base,
                client=client,
            )
    else:
        config = Config.model_validate({"run": {"max_model_turns": 2 if tool else 1}})
        script = ScriptDefinition(
            turns=[_tool("run_command", {"argv": ["append-marker"]}), final] if tool else [final]
        )
        application, run, _ = build_docker_run(
            state, config, script, project, "fixture", lambda _: None, store, base, client=client
        )
    save_turn = store.record_turn

    def crash(message, usage):
        save_turn(message, usage)
        if not message.tool_calls:
            raise OSError("synthetic interruption after final message")

    with monkeypatch.context() as patch:
        patch.setattr(store, "record_turn", crash)
        with pytest.raises(OSError, match="after final message"):
            asyncio.run(application.execute(run.run_id))
    assert len(calls) == int(live)
    assert store.messages(run.run_id)[-1].content == TEXT
    assert store.read_run(run.run_id).status == RunStatus.RUNNING
    assert not any(e.kind == "workspace.export_intent" for e in store.events(run.run_id))
    for name in ("HARNESS_MODEL_BASE_URL", "HARNESS_MODEL_ID", "HARNESS_MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def unexpected(*_args, **_kwargs):
        pytest.fail("Recovered finalization must use only recorded model state")

    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    monkeypatch.setattr("coding_harness.bootstrap.prepare_live_model", unexpected)
    monkeypatch.setattr("coding_harness.bootstrap.resolve_model", unexpected)
    monkeypatch.setattr("coding_harness.bootstrap.OpenAICompatibleModel", unexpected)
    monkeypatch.setattr("coding_harness.models.scripted.ScriptedModel.stream", unexpected)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": base.model_copy(update={"image_reference": sandbox.image}).model_dump()
        },
    )
    return state, run.run_id, project, client


@pytest.mark.parametrize("provider", ["script", "script_after_tool", "live", "live_unknown_usage"])
def test_final_reply_is_exported_without_reserving_another_model_turn(
    tmp_path, monkeypatch, store, provider
):
    tool = provider == "script_after_tool"
    live = provider.startswith("live")
    state, run_id, project, client = interrupted_final_reply(
        tmp_path, monkeypatch, store, tool=tool, live=live, usage=provider != "live_unknown_usage"
    )
    observed = reconcile(state, run_id)
    if not live:
        # Finishing a recorded reply is independent of the script file.
        (state / run_id / "run-script.json").unlink()
    messages = store.messages(run_id)
    tools = store.attempts(run_id)
    usage = store.usages(run_id)
    ledger = store.model_requests(run_id)
    before = len(client.calls)
    complete = continue_run(state, run_id, observed["observation_hash"])
    assert complete.exit_code == 0, (complete.output, complete.exception)
    output = json.loads(complete.stdout)
    assert output["run"]["status"] == "COMPLETED" and output["run"]["final_output"] == TEXT
    assert output["run"]["run_id"] == run_id
    assert output["run"]["model_turns"] == output["run"]["budget"]["max_model_turns"]
    assert store.messages(run_id) == messages and store.attempts(run_id) == tools
    assert store.usages(run_id) == usage and store.model_requests(run_id) == ledger
    if provider == "live_unknown_usage":
        assert ledger[0].accounted_tokens == ledger[0].reservation.tokens
        assert ledger[0].usage.input_tokens is None
    restarted = client.calls[before:]
    assert sum(call[0] == "cp" for call in restarted) == 1
    assert not any(call[0] in {"start", "exec"} for call in restarted)
    assert not any(call[:2] in [["volume", "create"], ["volume", "rm"]] for call in restarted)
    events = store.events(run_id)
    resumed = next(e for e in events if e.kind == "run.recovery_continuing")
    assert resumed.payload["final_message_id"] == messages[-1].message_id
    assert sum(e.kind == "model.started" for e in events) == len(usage)
    assert (project / "code.py").read_bytes() == b"original\r\n"
    assert not (project / "marker.txt").exists()
    changes = json.loads(Path(output["artifacts"]["changes"]).read_bytes())
    assert changes["complete"]
    assert [c["path"] for c in changes["changes"]] == (["marker.txt"] if tool else [])
    if tool:
        assert client.volume["marker.txt"] == b"M"
    summary_id = next(
        e.payload["artifact_id"]
        for e in events
        if e.kind == "artifact.created" and e.payload["kind"] == "run-summary"
    )
    summary = json.loads((state / run_id / "artifacts" / summary_id).read_bytes())
    assert summary["final_output"] == TEXT and summary["status"] == "COMPLETED"
    assert summary["usage"] == output["usage"]


@pytest.mark.parametrize(
    ("fault", "error", "exit_code"),
    [
        ("missing", "RECOVERY_MODEL_HISTORY_UNSETTLED", 2),
        ("reserved", "RECOVERY_MODEL_HISTORY_UNSETTLED", 2),
        ("token_limit", "RECOVERY_BUDGET_EXHAUSTED", 5),
    ],
)
def test_live_finalization_requires_a_settled_and_valid_ledger(
    tmp_path, monkeypatch, store, fault, error, exit_code
):
    state, run_id, _, client = interrupted_final_reply(tmp_path, monkeypatch, store, live=True)
    observed = reconcile(state, run_id)
    row = store.model_requests(run_id)[0]
    if fault == "missing":
        store.db.execute("DELETE FROM model_requests WHERE model_turn_id=?", (row.model_turn_id,))
    else:
        updated = row.model_copy(
            update={"status": "RESERVED"}
            if fault == "reserved"
            else {
                "accounted_tokens": 10001,
            }
        )
        store.db.execute(
            "UPDATE model_requests SET data=? WHERE model_turn_id=?",
            (updated.model_dump_json(), row.model_turn_id),
        )
    previous = list(client.calls)
    rejected = continue_run(state, run_id, observed["observation_hash"])
    assert rejected.exit_code == exit_code, (rejected.output, rejected.exception)
    assert json.loads(rejected.stdout)["error_code"] == error
    assert client.calls == previous
    assert store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("unsettled_model", "RECOVERY_MODEL_HISTORY_UNSETTLED"),
        ("export_started", "RECOVERY_WORKSPACE_HISTORY_CLOSED"),
    ],
)
def test_finalization_preserves_unsettled_model_or_export_evidence(
    tmp_path, monkeypatch, store, fault, error
):
    state, run_id, _, client = interrupted_final_reply(tmp_path, monkeypatch, store)
    if fault == "unsettled_model":
        store.start_model(run_id, new_id("turn"))
    observed = reconcile(state, run_id)
    existing_archive = state / "runs" / run_id / "candidate.tar"
    if fault == "export_started":
        store.event(run_id, "workspace.export_intent", {"attempt_id": new_id("attempt")})
        existing_archive.write_bytes(b"unsettled export")
    previous = list(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 2, (result.output, result.exception)
    assert json.loads(result.stdout)["error_code"] == error
    assert client.calls == previous and store.read_run(run_id).status == RunStatus.RECOVERY_REQUIRED
    if fault == "export_started":
        assert existing_archive.read_bytes() == b"unsettled export"
