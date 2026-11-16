"""Combine independent original/reference/empty grading jobs; never use model prose."""

from typing import Protocol

from coding_harness.contracts.evaluation import FixtureValidation, GradeCase, GradingResult
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.candidates import ValidatedCandidate
from coding_harness.evaluation.catalog import FixtureBundle


class GradingBackend(Protocol):
    async def evaluate(
        self,
        bundle: FixtureBundle,
        candidate: ValidatedCandidate,
        case: GradeCase,
    ) -> GradingResult: ...


def _original_behavior(bundle: FixtureBundle, result: GradingResult) -> bool:
    observations = {test.node_id: test.outcome for test in result.tests}
    return (
        result.status == "FAILED_TESTS"
        and result.exit_code == 1
        and len(result.tests) == len(observations)
        and set(observations) == set(bundle.manifest.fail_to_pass + bundle.manifest.pass_to_pass)
        and all(observations[node_id] == "FAILED" for node_id in bundle.manifest.fail_to_pass)
        and all(observations[node_id] == "PASSED" for node_id in bundle.manifest.pass_to_pass)
    )


async def validate_fixture(bundle: FixtureBundle, backend: GradingBackend) -> FixtureValidation:
    cases: list[tuple[GradeCase, ValidatedCandidate]] = [
        ("original", bundle.original),
        ("reference", bundle.reference),
        ("empty", bundle.original),
    ]
    results: list[GradingResult] = []
    status, error_code = "VALIDATED", None
    for index, (case, candidate) in enumerate(cases):
        result = await backend.evaluate(bundle, candidate, case)
        if (
            result.fixture_id != bundle.manifest.fixture_id
            or result.fixture_version != bundle.manifest.version
            or result.case != case
            or result.final_manifest_hash != candidate.review.final_manifest_hash
            or result.run_id in {old.run_id for old in results}
            or result.image_id != bundle.manifest.image_ref
            or result.manifest_hash != content_hash(bundle.manifest.model_dump_json())
        ):
            raise ValueError("Grading backend returned mismatched fixture evidence")
        results.append(result)
        if result.status in {"INFRA_ERROR", "TIMEOUT", "CANCELLED", "INVALID_CHANGESET"}:
            return FixtureValidation(
                fixture_id=bundle.manifest.fixture_id,
                fixture_version=bundle.manifest.version,
                status="CANCELLED" if result.status == "CANCELLED" else "INFRA_ERROR",
                results=results,
                error_code=result.error_code or "GRADING_VALIDATION_INTERRUPTED",
                not_run_cases=[name for name, _ in cases[index + 1 :]],
            )
        expected = bundle.manifest.fail_to_pass + bundle.manifest.pass_to_pass
        valid = (
            (
                result.status == "PASSED"
                and result.exit_code == 0
                and len(result.tests) == len(expected)
                and {test.node_id for test in result.tests} == set(expected)
                and all(test.outcome == "PASSED" for test in result.tests)
            )
            if case == "reference"
            else _original_behavior(bundle, result)
        )
        if not valid:
            status, error_code = (
                "INVALID",
                (
                    "REFERENCE_REPAIR_FAILED"
                    if case == "reference"
                    else "EMPTY_CANDIDATE_UNEXPECTED_BEHAVIOR"
                    if case == "empty"
                    else "ORIGINAL_BEHAVIOR_MISMATCH"
                ),
            )
    return FixtureValidation.model_validate(
        {
            "fixture_id": bundle.manifest.fixture_id,
            "fixture_version": bundle.manifest.version,
            "status": status,
            "results": results,
            "error_code": error_code,
        }
    )
