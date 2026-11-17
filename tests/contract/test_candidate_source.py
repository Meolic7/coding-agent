"""Source records are synthetic; fixture modules remain inert bytes throughout these checks."""

import io
import json
import os
import shutil
from pathlib import Path

import pytest

from coding_harness.contracts.types import RunStatus, content_hash
from coding_harness.core.application import Application
from coding_harness.evaluation.candidates import (
    CandidateRejected,
    manifest_hash,
    write_candidate_archive,
)
from coding_harness.evaluation.catalog import load_fixture
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.runtime.workspaces import create_snapshot, export_archive
from coding_harness.state.sqlite import SQLiteStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd, reason="Source artifact adapter requires POSIX"
    ),
]
ROOT = Path(__file__).resolve().parents[2] / "evals/local10"


def synthetic_source(tmp_path, *, status=RunStatus.COMPLETED, purpose="agent", mode="docker"):
    bundle = load_fixture(ROOT / "F01", "F01")
    project = tmp_path / "source-visible"
    shutil.copytree(ROOT / "F01/agent_visible", project)
    state = tmp_path / "state"
    store = SQLiteStore(state / "state.sqlite3")
    run = Application.initialize_run(
        store,
        "SYNTHETIC Agent source only; no model or project execution",
        bundle.manifest.budget,
        content_hash("synthetic-config"),
        content_hash(str(project)),
        mode,
        purpose=purpose,
    )
    store.transition(run.run_id, RunStatus.RUNNING)
    run_root = state / "runs" / run.run_id
    snapshot = create_snapshot(project, run_root / "snapshot")
    raw = io.BytesIO()
    write_candidate_archive(bundle.reference, raw)
    raw.seek(0)
    changes = export_archive(raw, run_root / "snapshot", run_root / "changes")
    store.event(
        run.run_id,
        "workspace.prepared",
        {
            "snapshot_id": snapshot.snapshot_id,
            "manifest_hash": snapshot.manifest_hash,
            "image_id": bundle.manifest.image_ref,
        },
    )
    store.event(
        run.run_id,
        "workspace.exported",
        {
            "complete": changes.complete,
            "changeset_hash": changes.changeset_hash,
            "reasons": [],
        },
    )
    store.record_model_failure(run.run_id, "synthetic-turn", "SYNTHETIC_REPORTED_FAILURE")
    store.transition(run.run_id, status, final_output="SYNTHETIC visible completion text")
    return state, store, run, bundle, run_root


def test_source_binds_frozen_bytes_and_audit_without_changing_terminal_run(tmp_path):
    state, store, run, bundle, _ = synthetic_source(tmp_path)
    try:
        before = store.read_run(run.run_id), store.events(run.run_id), store.messages(run.run_id)
        candidate, source = load_agent_candidate(bundle, state, store, run.run_id)
        assert candidate.review.final_manifest_hash == bundle.reference.review.final_manifest_hash
        assert source.run_id == run.run_id and source.run_status == RunStatus.COMPLETED
        assert source.model_turns == 1 and source.changeset_hash == candidate.review.changeset_hash
        assert source.image_id == bundle.manifest.image_ref
        assert len(source.evidence_hash) == 64
        assert (
            store.read_run(run.run_id),
            store.events(run.run_id),
            store.messages(run.run_id),
        ) == before
        assert store.usages(run.run_id)[0].cost is None
    finally:
        store.close()


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED])
def test_known_stopped_run_can_grade_its_complete_frozen_candidate(tmp_path, status):
    state, store, run, bundle, _ = synthetic_source(tmp_path, status=status)
    try:
        _, source = load_agent_candidate(bundle, state, store, run.run_id)
        assert source.run_status == status
    finally:
        store.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"status": RunStatus.RECOVERY_REQUIRED},
        {"purpose": "grader"},
        {"mode": "simulated"},
    ],
)
def test_unknown_or_non_agent_source_cannot_be_scored(tmp_path, changes):
    state, store, run, bundle, _ = synthetic_source(tmp_path, **changes)
    try:
        with pytest.raises(CandidateRejected, match="SOURCE_RUN_NOT_GRADABLE"):
            load_agent_candidate(bundle, state, store, run.run_id)
    finally:
        store.close()


def test_modified_export_cannot_select_itself_as_the_source_run_result(tmp_path):
    state, store, run, bundle, run_root = synthetic_source(tmp_path)
    try:
        metadata = run_root / "changes/changes.json"
        raw = json.loads(metadata.read_text())
        replacement = b"# different allowed source bytes\n"
        changed = raw["changes"][0]
        digest = content_hash(replacement.decode())
        (run_root / "changes/blobs" / digest).write_bytes(replacement)
        changed.update(new_hash=digest, size=len(replacement))
        raw["changeset_hash"] = manifest_hash(raw["changes"])
        metadata.write_text(json.dumps(raw))
        with pytest.raises(CandidateRejected, match="SOURCE_AUDIT_MISMATCH"):
            load_agent_candidate(bundle, state, store, run.run_id)
    finally:
        store.close()


def test_wrong_fixture_and_ambiguous_export_audit_are_rejected(tmp_path):
    state, store, run, bundle, _ = synthetic_source(tmp_path)
    try:
        with pytest.raises(CandidateRejected, match="FIXTURE_BASELINE_MISMATCH"):
            load_agent_candidate(load_fixture(ROOT / "F02", "F02"), state, store, run.run_id)
        store.event(run.run_id, "workspace.exported", {"complete": True})
        with pytest.raises(CandidateRejected, match="SOURCE_AUDIT_INCOMPLETE"):
            load_agent_candidate(bundle, state, store, run.run_id)
    finally:
        store.close()


def test_source_id_is_validated_before_using_it_in_any_control_path(tmp_path, store):
    bundle = load_fixture(ROOT / "F01", "F01")
    with pytest.raises(CandidateRejected, match="SOURCE_RUN_ID_INVALID"):
        load_agent_candidate(bundle, tmp_path, store, "../../host-canary")


@pytest.mark.parametrize(
    "provider,expected",
    [
        ("scripted", "scripted"),
        ("openai_compatible", "openai_compatible"),
        ({}, "unknown"),
    ],
)
def test_source_preserves_provider_type_without_claiming_a_real_model_score(
    tmp_path,
    provider,
    expected,
):
    state, store, run, fixture, _ = synthetic_source(tmp_path)
    try:
        store.event(
            run.run_id,
            "model.configured",
            {
                "provider": provider,
                "profile_hash": run.model_config_hash,
            },
        )
        _, source = load_agent_candidate(fixture, state, store, run.run_id)
        assert source.provider == expected
    finally:
        store.close()


def test_inconsistent_live_profile_or_multiple_provider_records_are_rejected(tmp_path):
    state, store, run, fixture, _ = synthetic_source(tmp_path)
    try:
        store.event(
            run.run_id,
            "model.configured",
            {
                "provider": "openai_compatible",
                "profile_hash": "0" * 64,
            },
        )
        with pytest.raises(CandidateRejected, match="SOURCE_MODEL_CONFIG_MISMATCH"):
            load_agent_candidate(fixture, state, store, run.run_id)
        store.event(run.run_id, "model.configured", {"provider": "scripted"})
        with pytest.raises(CandidateRejected, match="SOURCE_MODEL_CONFIG_AMBIGUOUS"):
            load_agent_candidate(fixture, state, store, run.run_id)
    finally:
        store.close()
