"""Bind a frozen Agent export to authoritative source-run audit records and a trusted fixture."""

import json
import re
from pathlib import Path
from typing import Protocol

from coding_harness.contracts.evaluation import CandidateSource, GradingPolicy
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Run, RunStatus, content_hash
from coding_harness.evaluation.candidates import CandidateRejected, ValidatedCandidate
from coding_harness.evaluation.catalog import FixtureBundle
from coding_harness.evaluation.files import inspect_candidate_with_policy

_GRADABLE = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED}


class ExportIdentity(Protocol):
    @property
    def snapshot_id(self) -> str: ...
    @property
    def baseline_manifest_hash(self) -> str: ...
    @property
    def changeset_hash(self) -> str: ...


def _run(store: StateStore, run_id: str) -> Run:
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
        raise CandidateRejected("SOURCE_RUN_ID_INVALID")
    try:
        run = store.read_run(run_id)
    except KeyError:
        raise CandidateRejected("SOURCE_RUN_NOT_FOUND") from None
    if run.run_id != run_id:
        raise CandidateRejected("SOURCE_RUN_ID_MISMATCH")
    if run.purpose != "agent" or run.execution_mode != "docker" or run.status not in _GRADABLE:
        raise CandidateRejected("SOURCE_RUN_NOT_GRADABLE")
    return run


def source_evidence(store: StateStore, run_id: str, review: ExportIdentity) -> CandidateSource:
    run = _run(store, run_id)
    events = store.events(run_id)
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    exported = [event for event in events if event.kind == "workspace.exported"]
    configured = [event for event in events if event.kind == "model.configured"]
    if len(configured) > 1:
        raise CandidateRejected("SOURCE_MODEL_CONFIG_AMBIGUOUS")
    provider = configured[0].payload.get("provider") if configured else "unknown"
    if not isinstance(provider, str) or provider not in {
        "scripted",
        "openai_compatible",
        "anthropic",
    }:
        provider = "unknown"
    if provider in {"openai_compatible", "anthropic"} and (
        configured[0].payload.get("profile_hash") != run.model_config_hash
    ):
        raise CandidateRejected("SOURCE_MODEL_CONFIG_MISMATCH")
    if len(prepared) != 1 or len(exported) != 1 or prepared[0].seq >= exported[0].seq:
        raise CandidateRejected("SOURCE_AUDIT_INCOMPLETE")
    if (
        prepared[0].payload.get("snapshot_id") != review.snapshot_id
        or prepared[0].payload.get("manifest_hash") != review.baseline_manifest_hash
        or exported[0].payload.get("complete") is not True
        or exported[0].payload.get("changeset_hash") != review.changeset_hash
    ):
        raise CandidateRejected("SOURCE_AUDIT_MISMATCH")
    image_id = prepared[0].payload.get("image_id")
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise CandidateRejected("SOURCE_AUDIT_INCOMPLETE")
    fields = {
        "run_id": run_id,
        "run_status": run.status,
        "stop_code": run.error.code if run.error is not None else None,
        "model_config_hash": run.model_config_hash,
        "provider": provider,
        "image_id": image_id,
        "budget_hash": content_hash(run.budget.model_dump_json()),
        "task_hash": content_hash(run.task_text),
        "policy_revision": run.policy_revision,
        "model_turns": run.model_turns,
        "tool_calls": run.tool_calls,
        "snapshot_id": review.snapshot_id,
        "baseline_manifest_hash": review.baseline_manifest_hash,
        "changeset_hash": review.changeset_hash,
    }
    evidence_hash = content_hash(
        json.dumps(
            {
                "source": fields,
                "configured": [event.model_dump(mode="json") for event in configured],
                "prepared": prepared[0].model_dump(mode="json"),
                "exported": exported[0].model_dump(mode="json"),
            },
            sort_keys=True,
            ensure_ascii=True,
        )
    )
    return CandidateSource.model_validate({**fields, "evidence_hash": evidence_hash})


def load_agent_candidate(
    fixture: FixtureBundle, state_dir: Path, store: StateStore, run_id: str
) -> tuple[ValidatedCandidate, CandidateSource]:
    _run(store, run_id)  # Validate identity/purpose/state before constructing any local path.
    root = state_dir / "runs" / run_id
    policy = GradingPolicy(
        fixture_id=fixture.manifest.fixture_id,
        fixture_version=fixture.manifest.version,
        baseline_manifest_hash=fixture.manifest.baseline_manifest_hash,
        editable_paths=fixture.manifest.editable_paths,
    )
    candidate = inspect_candidate_with_policy(root / "snapshot", root / "changes", policy)
    return candidate, source_evidence(store, run_id, candidate.review)
