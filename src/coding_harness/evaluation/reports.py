"""Strict bounded JUnit evidence parsing; no grade comes from Agent prose or aggregate counts."""

import xml.etree.ElementTree as ET

from coding_harness.contracts.evaluation import TestObservation
from coding_harness.evaluation.candidates import CandidateRejected


def parse_junit(raw: bytes, expected: list[str]) -> list[TestObservation]:
    if not expected or len(expected) > 200:
        raise CandidateRejected("GRADING_REPORT_TEST_MISMATCH")
    if (
        len(raw) > 1024 * 1024
        or b"\x00" in raw
        or b"<!DOCTYPE" in raw.upper()
        or b"<!ENTITY" in raw.upper()
    ):
        raise CandidateRejected("GRADING_REPORT_UNSAFE")
    try:
        root = ET.fromstring(raw.decode("utf-8-sig"))
    except (ValueError, ET.ParseError, RecursionError):
        raise CandidateRejected("GRADING_REPORT_INVALID") from None
    if root.tag not in {"testsuite", "testsuites"}:
        raise CandidateRejected("GRADING_REPORT_INVALID")
    nodes = list(root.iter())
    if len(nodes) > 5000:
        raise CandidateRejected("GRADING_REPORT_SIZE_LIMIT")
    cases: dict[str, TestObservation] = {}
    for node in nodes:
        if node.tag == "testcase":
            module, name = node.get("classname", ""), node.get("name", "")
            node_id = module.replace(".", "/") + ".py::" + name
            if node_id not in expected or node_id in cases:
                raise CandidateRejected("GRADING_REPORT_TEST_MISMATCH")
            outcomes = [child.tag for child in node if child.tag in {"failure", "error", "skipped"}]
            if len(outcomes) > 1:
                raise CandidateRejected("GRADING_REPORT_INVALID")
            outcome = {"failure": "FAILED", "error": "ERROR", "skipped": "SKIPPED"}.get(
                outcomes[0] if outcomes else "", "PASSED"
            )
            cases[node_id] = TestObservation.model_validate(
                {"node_id": node_id, "outcome": outcome}
            )
    if len(expected) != len(set(expected)) or set(cases) != set(expected):
        raise CandidateRejected("GRADING_REPORT_TEST_MISMATCH")
    # An error outside a testcase is a collection/infrastructure error, even if counts look healthy.
    for tag, outcome in (("error", "ERROR"), ("failure", "FAILED"), ("skipped", "SKIPPED")):
        if sum(node.tag == tag for node in nodes) != sum(
            case.outcome == outcome for case in cases.values()
        ):
            raise CandidateRejected("GRADING_REPORT_COLLECTION_ERROR")
    for suite in (node for node in nodes if node.tag in {"testsuite", "testsuites"}):
        children = list(suite.iter("testcase"))
        counts = {
            "tests": len(children),
            "failures": sum(any(child.tag == "failure" for child in case) for case in children),
            "errors": sum(any(child.tag == "error" for child in case) for case in children),
            "skipped": sum(any(child.tag == "skipped" for child in case) for case in children),
        }
        for field, count in counts.items():
            recorded = suite.get(field)
            if recorded is not None and (
                not recorded.isascii()
                or not recorded.isdecimal()
                or len(recorded) > 10
                or int(recorded) != count
            ):
                raise CandidateRejected("GRADING_REPORT_COUNT_MISMATCH")
    return [cases[node_id] for node_id in expected]


def report_status(exit_code: int, tests: list[TestObservation]) -> tuple[str, str | None]:
    if not tests:
        return "INFRA_ERROR", "GRADING_REPORT_EMPTY"
    if any(test.outcome in {"ERROR", "SKIPPED"} for test in tests):
        return "INFRA_ERROR", "GRADING_TEST_UNVERIFIED"
    failed = any(test.outcome == "FAILED" for test in tests)
    if exit_code == 0 and not failed:
        return "PASSED", None
    if exit_code == 1 and failed:
        return "FAILED_TESTS", None
    return "INFRA_ERROR", "GRADING_EXIT_REPORT_MISMATCH"
