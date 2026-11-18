"""Re-export a settled volume after an interruption before output publication."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_recovered_export import ControllerGone, prohibit_runtime, summaries

from coding_harness.bootstrap import _tool, build_docker_run
from coding_harness.config import Config
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime import export_recovery
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.name != "nt" and os.open not in os.supports_dir_fd,
        reason="Secure snapshot reader required",
    ),
]

REPLY = "The marker was written."
PARTIAL = b"partial export from the previous controller"


def intents(store, run_id):
    return [
        event.payload for event in store.events(run_id) if event.kind == "workspace.export_intent"
    ]


def interrupted_attempt(tmp_path, monkeypatch, store, window):
    state, project = tmp_path / "control", tmp_path / "project"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\n")
    client, base = ReopenDocker(), report()
    script = ScriptDefinition(
        turns=[
            _tool("run_command", {"argv": ["append-marker"]}),
            [TextDelta(text=REPLY), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    application, run, workspace = build_docker_run(
        state, Config(), script, project, "fixture", lambda _: None, store, base, client=client
    )
    append, copy_out = store.event, client.copy_out
    docker_call = client.call

    def crash_on_event(run_id, kind, payload=None):
        append(run_id, kind, payload)
        if kind == "workspace.export_intent" and window == "intent":
            raise ControllerGone
        if kind == "workspace.execution_created" and window == "created":
            history = intents(store, run_id)
            if history and history[-1]["attempt_id"] == payload["attempt_id"]:
                raise ControllerGone

    async def interrupted_copy(args, destination):
        await copy_out(args, destination)
        changes = destination.parent / "changes"
        changes.mkdir()
        (changes / "changes.json").write_bytes(PARTIAL)
        raise ControllerGone

    async def lost_create_reply(args, **kwargs):
        result = await docker_call(args, **kwargs)
        if args[0] == "create" and intents(store, run.run_id):
            raise OSError("Synthetic interruption before the Docker create response")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "event", crash_on_event)
        if window == "partial":
            patch.setattr(client, "copy_out", interrupted_copy)
        if window == "lost_create_reply":
            patch.setattr(client, "call", lost_create_reply)
        if window == "promoted":
            promote = export_recovery.publish_export

            def crash_after_promotion(root, attempt):
                promote(root, attempt)
                raise ControllerGone

            patch.setattr(
                "coding_harness.runtime.docker_workspace.publish_export", crash_after_promotion
            )
        if window == "lost_create_reply":
            stopped = asyncio.run(application.execute(run.run_id))
            assert stopped.run.status == RunStatus.RECOVERY_REQUIRED
        else:
            with pytest.raises(ControllerGone):
                asyncio.run(application.execute(run.run_id))
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: client)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor",
        lambda sandbox: {
            "docker": base.model_copy(update={"image_reference": sandbox.image}).model_dump()
        },
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("Export retry must use only the recorded reply and model usage")

    monkeypatch.setattr("coding_harness.models.scripted.ScriptedModel.stream", unexpected)
    monkeypatch.setattr("coding_harness.bootstrap.prepare_live_model", unexpected)
    return state, run.run_id, project, client, workspace.root


@pytest.mark.parametrize("window", ["intent", "lost_create_reply", "created", "partial"])
def test_retry_exports_without_replaying_tools(tmp_path, monkeypatch, store, window):
    state, run_id, project, client, root = interrupted_attempt(tmp_path, monkeypatch, store, window)
    old = intents(store, run_id)[0]["attempt_id"]
    saved = root / "recovery-exports" / old
    archive = (saved / "candidate.tar").read_bytes() if window == "partial" else None
    before = (store.messages(run_id), store.attempts(run_id), store.usages(run_id))
    observed = reconcile(state, run_id, restore=False)
    offset = len(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    output = json.loads(result.stdout)
    assert output["run"]["status"] == "COMPLETED" and output["run"]["final_output"] == REPLY
    assert before == (store.messages(run_id), store.attempts(run_id), store.usages(run_id))
    assert client.volume["marker.txt"] == b"M" and not (project / "marker.txt").exists()
    calls = client.calls[offset:]
    assert not any(
        call[0] in {"start", "exec"} or call[:2] == ["volume", "create"] for call in calls
    )
    assert sum(call[0] == "cp" for call in calls) == 1
    assert sum(call[0] == "rm" for call in calls) == (1 if window == "intent" else 2)
    assert not any(call[0] == "rm" and "--force" in call for call in calls)
    for event in store.events(run_id):
        if event.kind == "run.recovery_continuing":
            assert event.payload["export_attempts"] == [old]
    retry = intents(store, run_id)[-1]
    assert retry["attempt_id"] != old and retry["retry_of"] == old
    assert retry["preserved"] == (["candidate.tar", "changes"] if archive else [])
    changes = json.loads(Path(output["artifacts"]["changes"]).read_bytes())
    assert changes["complete"] and [file["path"] for file in changes["changes"]] == ["marker.txt"]
    if archive:
        assert (saved / "candidate.tar").read_bytes() == archive
        assert (saved / "changes" / "changes.json").read_bytes() == PARTIAL
        published = Path(output["artifacts"]["changes"])
        frozen = published.read_bytes()
        (saved / "changes" / "changes.json").write_bytes(b"late output from old worker")
        assert published.read_bytes() == frozen
    elif saved.exists():
        assert not list(saved.iterdir())
    assert len(summaries(store, run_id)) == 1


def test_retry_after_crash_during_preservation_of_promoted_output(tmp_path, monkeypatch, store):
    state, run_id, _, _, root = interrupted_attempt(tmp_path, monkeypatch, store, "promoted")
    old = intents(store, run_id)[0]["attempt_id"]
    saved = root / "recovery-exports" / old
    old_tar = (saved / "candidate.tar").read_bytes()
    promoted = (root / "changes" / "changes.json").read_bytes()
    observed = reconcile(state, run_id, restore=False)
    move = export_recovery._ExportDirectory.move_changes_to

    def crash_after_move(source, destination):
        move(source, destination)
        raise ControllerGone

    with monkeypatch.context() as patch:
        patch.setattr(export_recovery._ExportDirectory, "move_changes_to", crash_after_move)
        with pytest.raises(ControllerGone):
            continue_run(state, run_id, observed["observation_hash"])
    assert (saved / "candidate.tar").read_bytes() == old_tar
    assert not (root / "changes").exists()
    assert (saved / "changes" / "changes.json").read_bytes() == promoted
    assert len(intents(store, run_id)) == 1
    observed = reconcile(state, run_id, restore=False)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert (saved / "changes" / "changes.json").read_bytes() == promoted
    assert (root / "changes" / "changes.json").read_bytes() == promoted
    assert (saved / "candidate.tar").read_bytes() == old_tar


def test_retried_export_can_be_retried_again_and_finalized_locally(tmp_path, monkeypatch, store):
    state, run_id, _, client, root = interrupted_attempt(tmp_path, monkeypatch, store, "partial")
    first = intents(store, run_id)[0]["attempt_id"]
    observed = reconcile(state, run_id, restore=False)
    save = SQLiteStore.event
    for boundary in ("workspace.export_intent", "workspace.exported"):

        def crash(self, run_id, kind, payload=None, *, boundary=boundary):
            save(self, run_id, kind, payload)
            if kind == boundary:
                raise ControllerGone

        with monkeypatch.context() as patch:
            patch.setattr(SQLiteStore, "event", crash)
            with pytest.raises(ControllerGone):
                continue_run(state, run_id, observed["observation_hash"])
        observed = reconcile(state, run_id, restore=False)

    one, two, three = intents(store, run_id)
    assert one["attempt_id"] == two["retry_of"] == first
    assert two["attempt_id"] == three["retry_of"]
    assert two["preserved"] == ["candidate.tar", "changes"] and three["preserved"] == []
    assert (root / "recovery-exports" / first / "changes" / "changes.json").read_bytes() == PARTIAL
    prohibit_runtime(monkeypatch)
    before = list(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert client.calls == before
    assert len(summaries(store, run_id)) == 1
    assert sum(e.kind == "workspace.exported" for e in store.events(run_id)) == 1


def test_retry_refuses_changed_attachment_or_symlinked_artifact(tmp_path, monkeypatch, store):
    state, run_id, _, client, root = interrupted_attempt(tmp_path, monkeypatch, store, "created")
    observed = reconcile(state, run_id, restore=False)
    client.attached_foreign = True
    before = len(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 6
    assert not any(call[0] in {"rm", "cp"} for call in client.calls[before:])
    assert len(list((root / "recovery-exports").iterdir())) == 1
    client.attached_foreign = False
    foreign = tmp_path / "foreign"
    foreign.write_bytes(b"external bytes")
    source = root / "recovery-exports" / intents(store, run_id)[0]["attempt_id"] / "candidate.tar"
    try:
        source.symlink_to(foreign)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Symlink creation unavailable on this Windows runner")
        raise
    observed = reconcile(state, run_id, restore=False)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 6
    assert len(intents(store, run_id)) == 1 and not summaries(store, run_id)
    assert source.is_symlink() and foreign.read_bytes() == b"external bytes"


def test_retry_refuses_previously_started_export_helper(tmp_path, monkeypatch, store):
    state, run_id, _, client, root = interrupted_attempt(tmp_path, monkeypatch, store, "created")
    client.status = "exited"
    observed = reconcile(state, run_id, restore=False)
    before = list(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 2, (result.output, result.exception)
    assert json.loads(result.stdout)["error_code"] == "RECOVERY_WORKSPACE_HISTORY_CLOSED"
    assert client.calls == before and len(list((root / "recovery-exports").iterdir())) == 1


def test_legacy_partial_export_leaves_shared_paths_untouched(tmp_path, monkeypatch, store):
    state, run_id, _, client, root = interrupted_attempt(tmp_path, monkeypatch, store, "intent")
    intent = next(e for e in store.events(run_id) if e.kind == "workspace.export_intent")
    payload = {key: value for key, value in intent.payload.items() if key != "layout"}
    updated = intent.model_copy(update={"payload": payload})
    store.db.execute(
        "UPDATE events SET data=? WHERE run_id=? AND seq=?",
        (updated.model_dump_json(), run_id, intent.seq),
    )
    (root / "candidate.tar").write_bytes(PARTIAL)
    observed = reconcile(state, run_id, restore=False)
    before = list(client.calls)
    result = continue_run(state, run_id, observed["observation_hash"])
    assert result.exit_code == 2, (result.output, result.exception)
    assert json.loads(result.stdout)["error_code"] == "RECOVERY_LEGACY_EXPORT_RETRY_UNAVAILABLE"
    assert client.calls == before and (root / "candidate.tar").read_bytes() == PARTIAL
