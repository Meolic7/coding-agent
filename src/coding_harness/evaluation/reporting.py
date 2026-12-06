"""Summarize every declared attempt from a consistent read-only control-state snapshot."""

import json
from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path

from coding_harness.contracts.evaluation import GradingResult
from coding_harness.contracts.reporting import (
    EvaluationPlan,
    EvaluationReport,
    OutcomeSummary,
    RegistryEvidence,
    TokenSummary,
    TrialOutcome,
    TrialReport,
    TrialSlot,
    UsageSummary,
)
from coding_harness.contracts.types import Event, Run, RunStatus, content_hash
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.catalog import FixtureBundle, load_fixture
from coding_harness.evaluation.files import EvaluationDirectory
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.state.accounting import money
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import TrialRegistry


def load_plan(directory: Path) -> EvaluationPlan:
    try:
        with EvaluationDirectory(directory) as control:
            return EvaluationPlan.model_validate(control.read_json("plan.json", 4 << 20))
    except (OSError, ValueError, RecursionError):
        raise CandidateRejected("EVALUATION_PLAN_INVALID") from None


def _outcomes(trials: list[TrialReport]) -> OutcomeSummary:
    counts = {
        str(key): value for key, value in sorted(Counter(trial.outcome for trial in trials).items())
    }
    passed = counts.get("PASSED", 0)
    return OutcomeSummary(
        planned=len(trials),
        passed=passed,
        end_to_end_success_rate=passed / len(trials),
        outcomes=counts,
        completed_agent_failed_tests=sum(
            trial.agent_status == RunStatus.COMPLETED
            and trial.grading_run_id is not None
            and trial.outcome in {"FAILED_TESTS", "INVALID_CHANGESET"}
            for trial in trials
        ),
        completed_agent_grading_errors=sum(
            trial.agent_status == RunStatus.COMPLETED
            and trial.grading_run_id is not None
            and trial.outcome in {"INFRA_ERROR", "TIMEOUT", "EVIDENCE_ERROR"}
            for trial in trials
        ),
    )


def _usage(trials: list[TrialReport]) -> UsageSummary:
    rows = [usage for trial in trials for usage in trial.usage]
    unavailable = sum(trial.usage_unavailable for trial in trials)
    unreported = sum(max(0, trial.model_requests_started - len(trial.usage)) for trial in trials)
    unsettled = sum(trial.unsettled_model_requests for trial in trials)
    incomplete = sum(trial.model_accounting_incomplete for trial in trials)

    def tokens(field: str) -> TokenSummary:
        values = [getattr(usage, field) for usage in rows]
        unknown = sum(value is None for value in values) + unreported
        subtotal = sum(value for value in values if value is not None)
        return TokenSummary(
            reported_sum=subtotal,
            unknown_records=unknown,
            total=None if unknown or unavailable or unsettled or incomplete else subtotal,
        )

    priced = [
        usage
        for usage in rows
        if usage.cost_usd is not None
        and usage.cost_source == "configured_price"
        and usage.price_revision is not None
    ]
    unknown_cost = len(rows) - len(priced) + unreported
    with localcontext() as context:
        context.prec = 80
        cost = money(
            sum(
                (Decimal(usage.cost_usd) for usage in priced if usage.cost_usd is not None),
                Decimal(0),
            )
        )
    return UsageSummary(
        input_tokens=tokens("input_tokens"),
        output_tokens=tokens("output_tokens"),
        cached_input_tokens=tokens("cached_input_tokens"),
        model_turns=sum(trial.model_turns for trial in trials),
        model_requests_started=sum(trial.model_requests_started for trial in trials),
        tool_calls=sum(trial.tool_calls for trial in trials),
        reported_request_count=sum(usage.request_count for usage in rows),
        unreported_model_turns=unreported,
        unavailable_trials=unavailable,
        unsettled_model_requests=unsettled,
        model_accounting_incomplete_trials=incomplete,
        usage_source_records=dict(sorted(Counter(usage.source for usage in rows).items())),
        known_cost_usd_subtotal=cost,
        unknown_cost_records=unknown_cost,
        cost_usd_total=None if unknown_cost or unavailable or unsettled or incomplete else cost,
    )


def _duration(events: list[Event], start: str, end: str) -> float | None:
    starts = [event for event in events if event.kind == start]
    ends = [event for event in events if event.kind == end]
    if len(starts) != 1 or len(ends) != 1 or starts[0].seq >= ends[0].seq:
        return None
    if starts[0].timestamp.utcoffset() is None or ends[0].timestamp.utcoffset() is None:
        return None
    delta = (ends[0].timestamp - starts[0].timestamp).total_seconds()
    return (
        delta if delta >= 0 else None
    )  # Wall clock estimates, not monotonic active-time measurements.


def _stopped(run: Run) -> tuple[TrialOutcome, str]:
    code = run.error.code if run.error else "NO_INDEPENDENT_GRADE"
    if run.status == RunStatus.BUDGET_EXCEEDED:
        return "BUDGET_EXCEEDED", code
    if run.status == RunStatus.CANCELLED:
        return "CANCELLED", code
    if run.status in {
        RunStatus.CREATED,
        RunStatus.RUNNING,
        RunStatus.RECOVERY_REQUIRED,
        RunStatus.WAITING_APPROVAL,
    }:
        return "INCOMPLETE", code
    if run.status == RunStatus.FAILED:
        if code.endswith("_TIMEOUT"):
            return "TIMEOUT", code
        if run.error is not None and run.error.layer in {"model", "protocol"}:
            return "MODEL_ERROR", code
        return "INFRA_ERROR", code
    return "NOT_GRADED", code


def _trial(
    slot: TrialSlot,
    bundle: FixtureBundle,
    store: SQLiteStore | None,
    state_dir: Path,
) -> TrialReport:
    report = TrialReport(
        trial_id=slot.trial_id,
        fixture_id=slot.fixture_id,
        fixture_version=slot.fixture_version,
        variant=slot.variant,
        repetition=slot.repetition,
        outcome="NOT_RUN",
        agent_run_id=slot.agent_run_id,
        grading_run_id=slot.grading_run_id,
    )
    if slot.agent_run_id is None:
        return report.model_copy(update={"reason": "NO_AGENT_RUN_BOUND"})
    if store is None:
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "STATE_DATABASE_MISSING"}
        )
    try:
        run = store.read_run(slot.agent_run_id)
    except KeyError:
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "AGENT_RUN_NOT_FOUND"}
        )
    if run.run_id != slot.agent_run_id:
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "AGENT_RUN_ID_MISMATCH"}
        )
    usages = store.usages(run.run_id)
    events = store.events(run.run_id)
    outcome, reason = _stopped(run)
    report = report.model_copy(
        update={
            "agent_status": run.status,
            "model_config_hash": run.model_config_hash,
            "budget": run.budget,
            "task_hash": content_hash(run.task_text),
            "policy_revision": run.policy_revision,
            "model_turns": run.model_turns,
            "tool_calls": run.tool_calls,
            "usage": usages,
            "usage_unavailable": False,
            "outcome": outcome,
            "reason": reason,
            "agent_preparation_seconds_estimated": _duration(
                events, "workspace.prepare_intent", "workspace.prepared"
            ),
            "agent_after_preparation_seconds_estimated": _duration(
                events, "workspace.prepared", f"run.{run.status.value.lower()}"
            ),
        }
    )
    configured = [event for event in events if event.kind == "model.configured"]
    config_revision = configured[0].payload.get("config_revision") if len(configured) == 1 else None
    if isinstance(config_revision, str):
        report = report.model_copy(update={"config_revision": config_revision})
    provider = configured[0].payload.get("provider") if len(configured) == 1 else "unknown"
    records = store.model_requests(run.run_id)
    started = max(
        run.model_turns,
        len(records),
        sum(event.kind in {"model.started", "investigation.model_started"} for event in events),
    )
    if isinstance(provider, str) and provider in {"scripted", "openai_compatible", "anthropic"}:
        report = report.model_copy(update={"provider": provider})
    report = report.model_copy(
        update={
            "unsettled_model_requests": sum(record.status != "SETTLED" for record in records),
            "model_requests_started": started,
            "model_accounting_incomplete": provider in {"openai_compatible", "anthropic"}
            and len(records) != started,
            "model": records[0].reservation.profile.model if records else None,
            "request_prompt_hashes": [record.reservation.prompt_hash for record in records],
        }
    )
    if any(
        record.run_id != run.run_id
        or record.reservation.profile.identity_hash != run.model_config_hash
        for record in records
    ):
        return report.model_copy(
            update={
                "outcome": "EVIDENCE_ERROR",
                "reason": "MODEL_ACCOUNTING_BINDING_MISMATCH",
                "usage_unavailable": True,
            }
        )
    prepared = [event for event in events if event.kind == "workspace.prepared"]
    if len(prepared) == 1 and isinstance(prepared[0].payload.get("image_id"), str):
        report = report.model_copy(update={"agent_image_id": prepared[0].payload.get("image_id")})
    if (
        run.run_id != slot.agent_run_id
        or run.purpose != "agent"
        or run.execution_mode != "docker"
        or run.model_config_hash != slot.expected_model_config_hash
        or content_hash(run.budget.model_dump_json()) != slot.expected_budget_hash
        or content_hash(run.task_text) != slot.expected_task_hash
        or run.policy_revision != slot.expected_policy_revision
        or len(prepared) > 1
        or (prepared and prepared[0].payload.get("image_id") != slot.expected_agent_image_id)
        or (run.status == RunStatus.COMPLETED and not prepared)
    ):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "PLANNED_AGENT_BINDING_MISMATCH"}
        )
    if len(configured) > 1 or (
        provider in {"openai_compatible", "anthropic"}
        and configured[0].payload.get("profile_hash") != run.model_config_hash
    ):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "SOURCE_MODEL_CONFIG_MISMATCH"}
        )
    if len(configured) == 1 and configured[0].payload.get("memory_mode", "disabled") != "disabled":
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "EVALUATION_MEMORY_NOT_DISABLED"}
        )
    if slot.expected_config_revision is not None and (
        (configured and config_revision != slot.expected_config_revision)
        or (run.status != RunStatus.CREATED and not configured)
    ):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "PLANNED_CONFIGURATION_MISMATCH"}
        )
    if slot.grading_run_id is None:
        return report
    try:
        grading = store.read_run(slot.grading_run_id)
        if grading.purpose != "grader" or grading.execution_mode != "docker":
            return report.model_copy(
                update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_RUN_WRONG_PURPOSE"}
            )
        if grading.status == RunStatus.CANCELLED:
            return report.model_copy(update={"outcome": "CANCELLED", "reason": "GRADING_CANCELLED"})
        if grading.status in {RunStatus.CREATED, RunStatus.RUNNING, RunStatus.RECOVERY_REQUIRED}:
            return report.model_copy(
                update={"outcome": "INCOMPLETE", "reason": "GRADING_NOT_CONFIRMED"}
            )
        candidate, source = load_agent_candidate(bundle, state_dir, store, run.run_id)
        grade = GradingResult.model_validate_json(grading.final_output or "null")
    except KeyError:
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_RUN_NOT_FOUND"}
        )
    except (CandidateRejected, ValueError, OSError, RecursionError):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_EVIDENCE_INVALID"}
        )
    try:
        shared_session = (
            store.read_session(grading.session_id).session_id
            == store.read_session(run.session_id).session_id
        )
    except KeyError:
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_SESSION_MISSING"}
        )
    if (
        grading.run_id != slot.grading_run_id
        or grading.purpose != "grader"
        or grading.execution_mode != "docker"
        or grading.status != RunStatus.COMPLETED
        or grade.run_id != grading.run_id
        or grade.case != "candidate"
        or grade.source != source
        or grade.fixture_id != slot.fixture_id
        or grade.fixture_version != slot.fixture_version
        or grade.manifest_hash != slot.fixture_manifest_hash
        or grade.image_id != bundle.manifest.image_ref
        or grade.final_manifest_hash != candidate.review.final_manifest_hash
        or grading.model_turns != 0
        or store.model_requests(grading.run_id)
        or store.usages(grading.run_id)
        or any(
            event.kind in {"model.started", "model.reserved"}
            for event in store.events(grading.run_id)
        )
        or shared_session
    ):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_BINDING_MISMATCH"}
        )
    expected = set(bundle.manifest.fail_to_pass + bundle.manifest.pass_to_pass)
    observed = {test.node_id: test.outcome for test in grade.tests}
    if grade.status in {"PASSED", "FAILED_TESTS"} and (
        len(grade.tests) != len(observed)
        or set(observed) != expected
        or any(value not in {"PASSED", "FAILED"} for value in observed.values())
        or (grade.status == "PASSED") != (all(value == "PASSED" for value in observed.values()))
        or grade.exit_code != (0 if grade.status == "PASSED" else 1)
        or (grade.status == "PASSED" and grade.error_code is not None)
    ):
        return report.model_copy(
            update={"outcome": "EVIDENCE_ERROR", "reason": "GRADING_TEST_RESULTS_INCONSISTENT"}
        )
    return report.model_copy(
        update={
            "outcome": grade.status,
            "reason": grade.error_code,
            "grading_preparation_seconds": grade.preparation_seconds,
            "grading_execution_seconds": grade.execution_seconds,
            "grading_total_seconds": grade.total_seconds,
            "source_evidence_hash": source.evidence_hash,
            "grading_image_id": grade.image_id,
            "grading_sandbox_config_hash": grade.sandbox_config_hash,
            "final_manifest_hash": grade.final_manifest_hash,
        }
    )


def validate_plan_fixtures(plan: EvaluationPlan, fixtures: Path) -> dict[str, FixtureBundle]:
    bundles: dict[str, FixtureBundle] = {}
    for slot in plan.trials:
        if slot.fixture_id not in bundles:
            bundles[slot.fixture_id] = load_fixture(fixtures / slot.fixture_id, slot.fixture_id)
        metadata = bundles[slot.fixture_id].manifest
        if slot.fixture_version != metadata.version or slot.fixture_manifest_hash != content_hash(
            metadata.model_dump_json()
        ):
            raise CandidateRejected("EVALUATION_PLAN_FIXTURE_MISMATCH")
    return bundles


def summarize_plan(plan: EvaluationPlan, fixtures: Path, state_dir: Path) -> EvaluationReport:
    bundles = validate_plan_fixtures(plan, fixtures)
    database = state_dir / "state.sqlite3"
    store = SQLiteStore.read_only(database) if database.exists() else None
    try:
        return _summarize(plan, bundles, state_dir, store)
    finally:
        if store is not None:
            store.close()


def summarize_registered_plan(plan_id: str, fixtures: Path, state_dir: Path) -> EvaluationReport:
    store = SQLiteStore.read_only(state_dir / "state.sqlite3")
    try:
        registry = TrialRegistry(store)
        record = registry.record(plan_id)
        bindings = registry.bindings(plan_id)
        bundles = validate_plan_fixtures(record.plan, fixtures)
        if record.baseline_hashes != {
            key: bundle.manifest.baseline_manifest_hash for key, bundle in bundles.items()
        }:
            raise CandidateRejected("EVALUATION_REGISTERED_BASELINE_MISMATCH")
        bound = {(b.reference.trial_id, b.role): b.run_id for b in bindings}
        plan = EvaluationPlan.model_validate(
            {
                **record.plan.model_dump(),
                "trials": [
                    slot.model_copy(
                        update={
                            "agent_run_id": bound.get((slot.trial_id, "agent")),
                            "grading_run_id": bound.get((slot.trial_id, "grader")),
                        }
                    )
                    for slot in record.plan.trials
                ],
            }
        )
        result = _summarize(plan, bundles, state_dir, store)
        return result.model_copy(
            update={
                "plan_provenance": "REGISTERED_IN_LOCAL_STATE",
                "registry": RegistryEvidence(
                    registered_plan_hash=record.plan_hash,
                    registered_record_hash=record.record_hash,
                    registered_at=record.registered_at,
                    bindings_hash=content_hash(
                        json.dumps([b.model_dump(mode="json") for b in bindings], sort_keys=True)
                    ),
                    allocated_agents=sum(b.role == "agent" for b in bindings),
                    allocated_graders=sum(b.role == "grader" for b in bindings),
                ),
            }
        )
    finally:
        store.close()


def _summarize(
    plan: EvaluationPlan,
    bundles: dict[str, FixtureBundle],
    state_dir: Path,
    store: SQLiteStore | None,
) -> EvaluationReport:
    trials = [_trial(slot, bundles[slot.fixture_id], store, state_dir) for slot in plan.trials]
    return EvaluationReport(
        plan_id=plan.plan_id,
        plan_hash=content_hash(plan.model_dump_json()),
        declared_harness_commit=plan.declared_harness_commit,
        declared_prompt_hash=plan.declared_prompt_hash,
        declared_parameter_hash=plan.declared_parameter_hash,
        summary=_outcomes(trials),
        by_task={
            key: _outcomes(
                [
                    trial
                    for trial in trials
                    if f"{trial.fixture_id}@{trial.fixture_version}:{trial.variant}" == key
                ]
            )
            for key in sorted(
                {f"{trial.fixture_id}@{trial.fixture_version}:{trial.variant}" for trial in trials}
            )
        },
        by_variant={
            key: _outcomes([trial for trial in trials if trial.variant == key])
            for key in sorted({trial.variant for trial in trials})
        },
        by_provider={
            key: _outcomes([trial for trial in trials if trial.provider == key])
            for key in sorted({trial.provider for trial in trials})
        },
        usage=_usage(trials),
        trials=trials,
    )
