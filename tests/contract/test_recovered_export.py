"""Complete from verified frozen artifacts after interruption, using real local archives."""

import asyncio
import hashlib
import json
import os
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from test_continue_recovered import ReopenDocker, continue_run, reconcile
from test_docker_runner import report
from test_finalize_recovered import interrupted_final_reply

from coding_harness.bootstrap import _tool, build_docker_run, build_recovered_continuation
from coding_harness.config import Config
from coding_harness.contracts.recovery import observation_hash
from coding_harness.contracts.types import RunStatus, StopReason, TextDelta, TurnCompleted
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.run_setup import load_setup
from coding_harness.state.recovered_runs import RecoveredRuns
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="POSIX snapshot reader"),
]

OUTPUT = "The changes are complete."


class ControllerGone(BaseException):
    pass


def crash_at_export(store, monkeypatch, application, run_id, summary_saved):
    save_event = store.event

    def crash(identity, kind, payload=None):
        save_event(identity, kind, payload)
        if (
            not summary_saved
            and kind == "workspace.exported"
            or summary_saved
            and kind == "artifact.created"
            and payload["kind"] == "run-summary"
        ):
            raise ControllerGone

    with monkeypatch.context() as patch:
        patch.setattr(store, "event", crash)
        with pytest.raises(ControllerGone):
            asyncio.run(application.execute(run_id))
    assert store.read_run(run_id).status == RunStatus.RUNNING


def interrupted_export(tmp_path, monkeypatch, store, *, summary_saved=False):
    state = tmp_path / "control"
    project = tmp_path / "source"
    project.mkdir()
    (project / "code.py").write_bytes(b"original\r\n")
    (project / "missing-link").symlink_to("not-imported")
    docker = ReopenDocker()
    docker.after_command = lambda: docker.volume.update({"binary.dat": b"\0\x01\x02"})
    config = Config()
    script = ScriptDefinition(
        turns=[
            _tool("run_command", {"argv": ["append-marker"]}),
            [TextDelta(text=OUTPUT), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    application, run, _ = build_docker_run(
        state, config, script, project, "fixture", lambda _: None, store, report(), client=docker
    )
    crash_at_export(store, monkeypatch, application, run.run_id, summary_saved)
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", lambda: docker)
    return state, run.run_id, project, docker


def summaries(store, run_id):
    return [
        e
        for e in store.events(run_id)
        if e.kind == "artifact.created" and e.payload["kind"] == "run-summary"
    ]


def prohibit_runtime(monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Frozen finalization must stay in local control state")

    monkeypatch.setattr("coding_harness.cli.main.doctor", unexpected)
    monkeypatch.setattr("coding_harness.bootstrap.DockerCLI", unexpected)
    monkeypatch.setattr("coding_harness.bootstrap.prepare_live_model", unexpected)
    monkeypatch.setattr("coding_harness.models.scripted.ScriptedModel.stream", unexpected)


@pytest.mark.parametrize(
    ("summary_saved", "legacy"), [(False, False), (True, False), (False, True)]
)
def test_complete_export_finishes_without_docker_and_reuses_existing_summary(
    tmp_path, monkeypatch, store, summary_saved, legacy
):
    state, run_id, project, docker = interrupted_export(
        tmp_path, monkeypatch, store, summary_saved=summary_saved
    )
    old_summaries = summaries(store, run_id)
    root = state / "runs" / run_id
    intent = next(e for e in store.events(run_id) if e.kind == "workspace.export_intent")
    archive = root / "recovery-exports" / intent.payload["attempt_id"] / "candidate.tar"
    if legacy:
        payload = {key: item for key, item in intent.payload.items() if key != "layout"}
        changed = intent.model_copy(update={"payload": payload})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (changed.model_dump_json(), run_id, intent.seq),
        )
        archive = archive.rename(root / "candidate.tar")
    if summary_saved:
        docker.volume_exists = False
    observation = reconcile(state, run_id, restore=False)
    assert observation["recovery"]["workspace"] == ("MISSING" if summary_saved else "AVAILABLE")
    if summary_saved:
        assert len(old_summaries) == 1
        old_artifact = state / run_id / "artifacts" / old_summaries[0].payload["artifact_id"]
        old_summary = old_artifact.read_bytes()
    else:
        assert not old_summaries
        assert any(o["state"] == "STOPPED" for o in observation["recovery"]["observations"])
    moved = project.rename(tmp_path / "moved-project")
    (state / run_id / "run-script.json").unlink()
    prohibit_runtime(monkeypatch)
    before = len(docker.calls)
    messages, attempts, usage = store.messages(run_id), store.attempts(run_id), store.usages(run_id)
    export_paths = [root / "changes" / filename for filename in ("changes.json", "changes.patch")]
    exports = [item.read_bytes() for item in export_paths]
    report = continue_run(state, run_id, observation["observation_hash"])
    assert report.exit_code == 0, (report.output, report.exception)
    result = json.loads(report.stdout)
    assert result["run"]["status"] == "COMPLETED" and result["run"]["final_output"] == OUTPUT
    assert [
        Path(result["artifacts"][name]).read_bytes() for name in ("changes", "patch")
    ] == exports
    assert b"No newline at end of file" in exports[1] and b"Binary files differ" in exports[1]
    assert messages == store.messages(run_id) and attempts == store.attempts(run_id)
    assert usage == store.usages(run_id)
    assert len(docker.calls) == before and not (moved / "marker.txt").exists()
    events = store.events(run_id)
    evidence = next(e.payload for e in events if e.kind == "recovery.frozen_export_finalized")
    assert evidence["patch_hash"] == hashlib.sha256(exports[1]).hexdigest()
    assert evidence["final_message_id"] == messages[-1].message_id
    assert len(summaries(store, run_id)) == 1
    assert sum(event.kind == "workspace.exported" for event in events) == 1
    if summary_saved:
        assert summaries(store, run_id) == old_summaries
        assert old_artifact.read_bytes() == old_summary
    else:
        assert archive.is_file()
    assert continue_run(state, run_id, observation["observation_hash"]).exit_code == 2
    assert len(summaries(store, run_id)) == 1


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        ("patch", "RECOVERY_FROZEN_EXPORT_INVALID"),
        ("blob", "RECOVERY_FROZEN_EXPORT_INVALID"),
        ("manifest", "RECOVERY_FROZEN_EXPORT_INVALID"),
        ("bad_lineage", "RECOVERY_FROZEN_EXPORT_AUDIT_MISMATCH"),
        ("summary", "RECOVERY_FROZEN_SUMMARY_INVALID"),
    ],
)
def test_corrupted_or_unbound_exports_are_kept_for_inspection(
    tmp_path, monkeypatch, store, damage, code
):
    state, run_id, _, _ = interrupted_export(
        tmp_path, monkeypatch, store, summary_saved=damage == "summary"
    )
    root = state / "runs" / run_id
    if damage == "patch":
        target = root / "changes" / "changes.patch"
        target.write_bytes(target.read_bytes() + b"unrelated")
    elif damage == "blob":
        changes = json.loads((root / "changes" / "changes.json").read_bytes())
        marker = next(entry for entry in changes["changes"] if entry["path"] == "marker.txt")
        target = root / "changes" / "blobs" / marker["new_hash"]
        target.write_bytes(b"damaged")
    elif damage == "manifest":
        target = root / "snapshot" / "manifest.json"
        snapshot = json.loads(target.read_bytes())
        snapshot["snapshot_id"] = "snapshot_" + "1" * 32
        target.write_text(json.dumps(snapshot))
    elif damage == "bad_lineage":
        target = root / "changes" / "changes.json"
        event = next(e for e in store.events(run_id) if e.kind == "workspace.export_intent")
        replaced = event.model_copy(update={"payload": {**event.payload, "volume_name": "foreign"}})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (replaced.model_dump_json(), run_id, event.seq),
        )
    else:
        target = state / run_id / "artifacts" / summaries(store, run_id)[0].payload["artifact_id"]
        target.write_bytes(b"altered summary")
    observation = reconcile(state, run_id, restore=False)
    prohibit_runtime(monkeypatch)
    image = target.read_bytes()
    database = list(store.db.iterdump())
    refused = continue_run(state, run_id, observation["observation_hash"])
    assert refused.exit_code == 2, (refused.output, refused.exception)
    assert json.loads(refused.stdout)["error_code"] == code
    assert target.read_bytes() == image and list(store.db.iterdump()) == database


def test_failed_completion_transaction_retries_without_duplicate_publication(
    tmp_path, monkeypatch, store
):
    state, run_id, _, _ = interrupted_export(tmp_path, monkeypatch, store)
    observation = reconcile(state, run_id, restore=False)
    prohibit_runtime(monkeypatch)
    append = SQLiteStore._event

    def fail(self, identity, kind, payload=None):
        if kind == "run.completed":
            raise sqlite3.OperationalError("synthetic transaction interruption")
        append(self, identity, kind, payload)

    before = list(store.db.iterdump())
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "_event", fail)
        assert continue_run(state, run_id, observation["observation_hash"]).exit_code == 6
    assert before == list(store.db.iterdump())
    assert not summaries(store, run_id)
    success = continue_run(state, run_id, observation["observation_hash"])
    assert success.exit_code == 0, (success.output, success.exception)
    assert len(summaries(store, run_id)) == 1


def test_frozen_live_run_uses_the_committed_model_ledger(tmp_path, monkeypatch, store):
    state, run_id, _, docker = interrupted_final_reply(tmp_path, monkeypatch, store, live=True)
    current = reconcile(state, run_id, restore=False)
    setup = load_setup(store, state, run_id)
    plan = RecoveredRuns(store, setup.model_profile).inspect(run_id, current["observation_hash"])
    preflight = report().model_copy(update={"image_reference": setup.image_id})
    application, _, _ = build_recovered_continuation(
        state, setup, plan, lambda _: None, store, preflight, client=docker
    )
    save = store.event

    def crash(identity, kind, payload=None):
        save(identity, kind, payload)
        if kind == "workspace.exported":
            raise ControllerGone

    with monkeypatch.context() as patch:
        patch.setattr(store, "event", crash)
        with pytest.raises(ControllerGone):
            asyncio.run(application.continue_recovered(run_id))
    observed = reconcile(state, run_id, restore=False)
    prohibit_runtime(monkeypatch)
    ledger = store.model_requests(run_id)
    result = continue_run(state, run_id, observed["observation_hash"], live=True)
    assert result.exit_code == 0, (result.output, result.exception)
    assert store.model_requests(run_id) == ledger and len(ledger) == 1


def test_late_observation_uses_the_committed_export_time(tmp_path, monkeypatch, store):
    state, run_id, _, _ = interrupted_export(tmp_path, monkeypatch, store)
    reconcile(state, run_id, restore=False)
    observed = None
    for event in store.events(run_id):
        if not event.kind.startswith("recovery."):
            continue
        updated = event.model_copy(update={"timestamp": event.timestamp + timedelta(hours=1)})
        store.db.execute(
            "UPDATE events SET data=? WHERE run_id=? AND seq=?",
            (updated.model_dump_json(), run_id, event.seq),
        )
        if event.kind == "recovery.observed":
            observed = updated
    assert observed is not None
    prohibit_runtime(monkeypatch)
    result = continue_run(state, run_id, observation_hash(observed))
    assert result.exit_code == 0, (result.output, result.exception)
    active = json.loads(result.stdout)["run"]["active_seconds_elapsed"]
    assert 0 <= active < store.read_run(run_id).budget.max_active_seconds
