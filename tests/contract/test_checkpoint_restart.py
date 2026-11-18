"""Exercise checkpoint recovery with real control bytes and a fake Docker transport."""

import json
import os
from pathlib import Path

import pytest
from test_cli_docker import ready, scenario
from test_recovery import interrupted
from typer.testing import CliRunner

from coding_harness import bootstrap
from coding_harness.cli.main import app
from coding_harness.contracts.types import RecoveryReport, RunStatus, content_hash
from coding_harness.runtime.workspaces import create_snapshot, load_snapshot
from coding_harness.state.checkpoints import Checkpoints
from coding_harness.state.locks import run_lock

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.name != "nt" and os.open not in os.supports_dir_fd,
        reason="Secure snapshot reader required",
    ),
]


def observed(store, run_id):
    store.record_recovery(
        RecoveryReport(run_id=run_id, observations=[], workspace="MISSING", blockers=["TEST"])
    )


def prepared(store, tmp_path, *, image_id=None):
    project, script, original = scenario(tmp_path)
    state = tmp_path / "control"
    run, _ = interrupted(store, project_id=content_hash(str(project.resolve())))
    snapshot_dir = state / "runs" / run.run_id / "snapshot"
    snapshot = create_snapshot(project, snapshot_dir)
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "volume_name": f"harness-{run.run_id}",
            **({"image_id": image_id} if image_id is not None else {}),
        },
    )
    observed(store, run.run_id)
    return state, run.run_id, project, script, original, snapshot_dir


def inspect(state, run_id):
    return CliRunner().invoke(
        app, ["--state-dir", str(state), "inspect-checkpoint", run_id, "--json"]
    )


def restart(state, run_id, script, checkpoint_hash, task="New work from baseline"):
    return CliRunner().invoke(
        app,
        [
            "--state-dir",
            str(state),
            "restart-checkpoint",
            run_id,
            "--checkpoint-hash",
            checkpoint_hash,
            "--script",
            str(script),
            "--task",
            task,
            "--json",
        ],
    )


def verified_hash(state, run_id):
    result = inspect(state, run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)["checkpoint_hash"]


def test_archive_restart_survives_a_missing_project_and_repeats_without_dispatch(
    tmp_path, monkeypatch, store
):
    state, source_id, project, script, original, directory = prepared(store, tmp_path)
    source_before = store.read_run(source_id)
    attempts, messages, usage = (
        store.attempts(source_id),
        store.messages(source_id),
        store.usages(source_id),
    )
    assert attempts[0].status == "UNKNOWN" and attempts[0].result is None
    old_snapshot = load_snapshot(directory)
    before = list(store.db.iterdump())
    old_project = project.rename(tmp_path / "moved-original")
    checked = verified_hash(state, source_id)
    assert list(store.db.iterdump()) == before
    assert not (state / "locks").exists()
    client = ready(monkeypatch)
    monkeypatch.setattr(
        "coding_harness.bootstrap.resolve_model", lambda _: pytest.fail("Scripted restart only")
    )
    first = restart(state, source_id, script, checked)
    assert first.exit_code == 0, (first.output, first.exception)
    result = json.loads(first.stdout)
    child = store.read_run(result["run"]["run_id"])
    assert child.status == RunStatus.COMPLETED and child.session_id != source_before.session_id
    assert (
        store.read_session(child.session_id).project_id
        == store.read_session(source_before.session_id).project_id
    )
    assert store.messages(child.run_id)[0].content == "New work from baseline"
    assert store.read_run(source_id) == source_before
    assert store.attempts(source_id) == attempts and store.messages(source_id) == messages
    assert store.usages(source_id) == usage
    new_snapshot = load_snapshot(state / "runs" / child.run_id / "snapshot")
    assert new_snapshot.snapshot_id != old_snapshot.snapshot_id
    assert new_snapshot.manifest_hash == old_snapshot.manifest_hash
    assert new_snapshot.source_root_ref == old_snapshot.source_root_ref
    assert load_snapshot(directory) == old_snapshot
    assert client.volume["code.py"] == b"return_value = 2\n"
    assert (old_project / "code.py").read_text() == original
    assert all(source_id not in arg for args in client.calls for arg in args)
    assert not any("append-marker" in call for call in client.calls)
    assert any(f"harness-{child.run_id}" in call for call in client.calls)
    assert json.loads(Path(result["artifacts"]["changes"]).read_text())["complete"]
    previous = list(client.calls)
    monkeypatch.setattr("coding_harness.cli.main.doctor", lambda _: pytest.fail("Historical read"))
    repeated = restart(state, source_id, script, checked)
    assert repeated.exit_code == 0 and client.calls == previous
    again = json.loads(repeated.stdout)
    assert (
        again["status"] == "CHECKPOINT_ALREADY_ALLOCATED" and again["run"]["run_id"] == child.run_id
    )
    historical = inspect(state, source_id)
    assert historical.exit_code == 0 and json.loads(historical.stdout)["run"] == again["run"]
    changed = restart(state, source_id, script, checked, task="Different task")
    assert (
        changed.exit_code == 2 and json.loads(changed.stdout)["status"] == "CHECKPOINT_ALREADY_USED"
    )
    assert client.calls == previous


@pytest.mark.parametrize("damage", ["modified_blob", "link", "missing_manifest"])
def test_checkpoint_inspection_rejects_damaged_or_linked_blobs(tmp_path, store, damage):
    state, run_id, _, _, _, directory = prepared(store, tmp_path)
    if damage == "missing_manifest":
        (directory / "manifest.json").unlink()
    else:
        blob = next((directory / "blobs").iterdir())
        if damage == "link":
            original = blob.rename(tmp_path / "linked-bytes")
            os.link(original, blob)
        else:
            blob.write_bytes(b"changed")
    before = list(store.db.iterdump())
    result = inspect(state, run_id)
    assert (
        result.exit_code == 2
        and json.loads(result.stdout)["error_code"] == "CHECKPOINT_SNAPSHOT_UNAVAILABLE"
    )
    assert list(store.db.iterdump()) == before


def test_stale_observation_or_changed_manifest_requires_a_fresh_inspection(
    tmp_path, monkeypatch, store
):
    state, run_id, _, script, _, directory = prepared(store, tmp_path)
    expected = verified_hash(state, run_id)
    client = ready(monkeypatch)
    observed(store, run_id)
    rejected = restart(state, run_id, script, expected)
    assert (
        rejected.exit_code == 2 and json.loads(rejected.stdout)["error_code"] == "CHECKPOINT_STALE"
    )
    fresh = verified_hash(state, run_id)
    assert fresh != expected
    manifest = directory / "manifest.json"
    metadata = json.loads(manifest.read_text())
    metadata["exclusions"].append({"path": "inert", "reason": "TEST"})
    manifest.write_text(json.dumps(metadata))
    rejected = restart(state, run_id, script, fresh)
    assert (
        rejected.exit_code == 2 and json.loads(rejected.stdout)["error_code"] == "CHECKPOINT_STALE"
    )
    assert not client.calls and Checkpoints(store).restart(run_id) is None


def test_strict_preflight_stops_before_snapshot_reads_or_allocation(tmp_path, monkeypatch, store):
    state, run_id, _, script, _, _ = prepared(store, tmp_path)
    expected = verified_hash(state, run_id)
    monkeypatch.setattr(
        "coding_harness.cli.main.doctor", lambda _: {"docker": {"status": "BLOCKED_ENVIRONMENT"}}
    )
    monkeypatch.setattr(
        "coding_harness.cli.main.inspect_checkpoint", lambda *_: pytest.fail("Blocked preflight")
    )
    before = list(store.db.iterdump())
    result = restart(state, run_id, script, expected)
    assert result.exit_code == 4 and json.loads(result.stdout)["status"] == "BLOCKED_ENVIRONMENT"
    assert list(store.db.iterdump()) == before
    assert not (state / "locks").exists()


def test_source_lock_and_atomic_audit_failure_prevent_allocation(tmp_path, monkeypatch, store):
    state, run_id, _, script, _, _ = prepared(store, tmp_path)
    expected = verified_hash(state, run_id)
    client = ready(monkeypatch)
    with run_lock(state / "locks", run_id):
        busy = restart(state, run_id, script, expected)
    assert busy.exit_code == 6 and json.loads(busy.stdout)["error_code"] == "RUN_CONTROLLER_ACTIVE"
    before = list(store.db.iterdump())
    store.db.execute(
        "CREATE TRIGGER test_checkpoint_failure BEFORE INSERT ON events "
        "WHEN json_extract(NEW.data, '$.kind') = 'recovery.checkpoint_restarted' "
        "BEGIN SELECT RAISE(ABORT, 'test'); END"
    )
    failed = restart(state, run_id, script, expected)
    assert failed.exit_code == 6
    assert not client.calls and Checkpoints(store).restart(run_id) is None
    store.db.execute("DROP TRIGGER test_checkpoint_failure")
    assert list(store.db.iterdump()) == before


def test_changed_bytes_after_allocation_never_reach_a_new_volume(tmp_path, monkeypatch, store):
    state, run_id, _, script, _, directory = prepared(store, tmp_path)
    expected = verified_hash(state, run_id)
    client = ready(monkeypatch)

    def allocate_and_damage(*args, **kwargs):
        result = bootstrap.build_checkpoint_run(*args, **kwargs)
        next((directory / "blobs").iterdir()).write_bytes(b"late change")
        return result

    monkeypatch.setattr("coding_harness.cli.main.build_checkpoint_run", allocate_and_damage)
    result = restart(state, run_id, script, expected)
    assert result.exit_code == 7, (result.output, result.exception)
    child = json.loads(result.stdout)["run"]
    assert child["status"] == "FAILED" and child["model_turns"] == child["tool_calls"] == 0
    assert child["error"]["code"] == "CHECKPOINT_WORKSPACE_PREPARATION_FAILED"
    assert not client.calls
    assert not (state / "runs" / child["run_id"] / "snapshot" / "manifest.json").exists()
    repeated = restart(state, run_id, script, expected)
    assert repeated.exit_code == 7 and json.loads(repeated.stdout)["run"] == child


def test_checkpoint_requires_existing_recovery_observation_and_state(tmp_path, store):
    state = tmp_path / "control"
    run, _ = interrupted(store)
    missing = inspect(tmp_path / "missing", run.run_id)
    assert missing.exit_code == 2 and not (tmp_path / "missing").exists()
    running = inspect(state, run.run_id)
    assert (
        running.exit_code == 2
        and json.loads(running.stdout)["error_code"] == "CHECKPOINT_SOURCE_NOT_RECOVERABLE"
    )
    store.transition(run.run_id, RunStatus.RECOVERY_REQUIRED)
    unobserved = inspect(state, run.run_id)
    assert unobserved.exit_code == 2
    assert json.loads(unobserved.stdout)["error_code"] == "CHECKPOINT_RECOVERY_OBSERVATION_REQUIRED"
    observed(store, run.run_id)
    missing_baseline = inspect(state, run.run_id)
    assert missing_baseline.exit_code == 2
    assert json.loads(missing_baseline.stdout)["error_code"] == "CHECKPOINT_BASELINE_NOT_RECORDED"
