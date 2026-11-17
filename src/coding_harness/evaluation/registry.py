"""Validate trusted fixture pins before constructing a local preregistration record."""

from pathlib import Path

from coding_harness import __version__
from coding_harness.contracts.registry import RegisteredPlan
from coding_harness.contracts.reporting import EvaluationPlan
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.reporting import validate_plan_fixtures
from coding_harness.state.trials import RegistryRejected


def prepare_registration(plan: EvaluationPlan, fixtures: Path) -> RegisteredPlan:
    if any(slot.agent_run_id or slot.grading_run_id for slot in plan.trials):
        raise RegistryRejected("TRIAL_REGISTRATION_REQUIRES_UNBOUND_PLAN")
    if any(slot.expected_config_revision is None for slot in plan.trials):
        raise RegistryRejected("TRIAL_REGISTRATION_REQUIRES_CONFIGURATION_PIN")
    bundles = validate_plan_fixtures(plan, fixtures)
    return RegisteredPlan(
        plan=plan,
        plan_hash=content_hash(plan.model_dump_json()),
        package_version=__version__,
        baseline_hashes={
            key: bundle.manifest.baseline_manifest_hash for key, bundle in bundles.items()
        },
    )
