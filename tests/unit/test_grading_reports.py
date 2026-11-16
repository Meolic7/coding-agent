import pytest

from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.reports import parse_junit, report_status

pytestmark = pytest.mark.unit
EXPECTED = ["grader/test_case.py::test_goal", "grader/test_case.py::test_regression"]


def xml(outcome="", extra=""):
    return (
        '<testsuites><testsuite><testcase classname="grader.test_case" name="test_goal">'
        + outcome
        + '</testcase><testcase classname="grader.test_case" name="test_regression"/>'
        + extra
        + "</testsuite></testsuites>"
    ).encode()


@pytest.mark.parametrize(
    "exit_code,outcome,status",
    [
        (0, "", "PASSED"),
        (1, "<failure>assertion</failure>", "FAILED_TESTS"),
        (2, "<error>import failure</error>", "INFRA_ERROR"),
        (0, "<skipped/>", "INFRA_ERROR"),
        (0, "<failure/>", "INFRA_ERROR"),
        (1, "", "INFRA_ERROR"),
        (5, "", "INFRA_ERROR"),
    ],
)
def test_actual_exit_and_each_test_outcome_must_agree(exit_code, outcome, status):
    observations = parse_junit(xml(outcome), EXPECTED)
    assert [test.node_id for test in observations] == EXPECTED
    assert report_status(exit_code, observations)[0] == status


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"", "GRADING_REPORT_INVALID"),
        (b"<not_junit/>", "GRADING_REPORT_INVALID"),
        (b"<testsuite/>", "GRADING_REPORT_TEST_MISMATCH"),
        (
            xml(extra='<testcase classname="grader.test_case" name="test_goal"/>'),
            "GRADING_REPORT_TEST_MISMATCH",
        ),
        (xml().replace(b"test_goal", b"test_unknown"), "GRADING_REPORT_TEST_MISMATCH"),
        (xml("<failure/><error/>"), "GRADING_REPORT_INVALID"),
        (xml(extra="<error/>"), "GRADING_REPORT_COLLECTION_ERROR"),
        (xml(extra="<failure/>"), "GRADING_REPORT_COLLECTION_ERROR"),
        (
            xml().replace(b"<testsuite>", b'<testsuite tests="999">'),
            "GRADING_REPORT_COUNT_MISMATCH",
        ),
        (b'<!DOCTYPE a [<!ENTITY b "payload">]>' + xml(), "GRADING_REPORT_UNSAFE"),
        (b"\x00" + xml(), "GRADING_REPORT_UNSAFE"),
        (b"x" * (1024 * 1024 + 1), "GRADING_REPORT_UNSAFE"),
    ],
)
def test_missing_duplicate_unknown_unsafe_or_conflicting_evidence_never_passes(raw, code):
    with pytest.raises(CandidateRejected, match=code):
        parse_junit(raw, EXPECTED)


def test_empty_expected_suite_or_observations_cannot_claim_success():
    with pytest.raises(CandidateRejected):
        parse_junit(b"<testsuite/>", [])
    assert report_status(0, [])[0] == "INFRA_ERROR"


def test_utf8_bom_declaration_and_consistent_pytest_counts_are_accepted():
    raw = b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>' + xml()
    raw = raw.replace(b"<testsuite>", b'<testsuite tests="2" failures="0" errors="0" skipped="0">')
    assert report_status(0, parse_junit(raw, EXPECTED))[0] == "PASSED"
