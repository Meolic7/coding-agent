"""Static fixture checks. No original/reference/grader source is executed."""

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.catalog import inspect_suite, load_fixture

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(
        os.open not in os.supports_dir_fd, reason="Fixture snapshot adapter needs POSIX"
    ),
]
ROOT = Path(__file__).resolve().parents[2] / "evals" / "local10"


@pytest.fixture
def fixture_root(tmp_path):
    destination = tmp_path / "F01"
    shutil.copytree(ROOT / "F01", destination)
    return destination


def rewrite_metadata(root, change):
    path = root / "manifest.json"
    metadata = json.loads(path.read_text())
    change(metadata)
    path.write_text(json.dumps(metadata))


def test_all_ten_development_fixtures_have_bound_source_reference_and_test_selectors():
    inspected = inspect_suite(ROOT)
    assert inspected.status == "STRUCTURE_VALID_NOT_EXECUTED"
    assert [fixture.fixture_id for fixture in inspected.fixtures] == [
        f"F{number:02d}" for number in range(1, 11)
    ]
    assert all(
        fixture.development_usage == "DEVELOPMENT_REVIEWED" for fixture in inspected.fixtures
    )
    assert all(fixture.fail_to_pass and fixture.pass_to_pass for fixture in inspected.fixtures)
    # This assertion is about the proposed reference's bytes, never its coding score.
    for fixture in inspected.fixtures:
        bundle = load_fixture(ROOT / fixture.fixture_id, fixture.fixture_id)
        assert bundle.reference.review.changed_paths == bundle.manifest.editable_paths
        assert (
            bundle.original.review.status
            == bundle.reference.review.status
            == "VALIDATED_NOT_GRADED"
        )
        visible = {item.entry.path for item in bundle.original.files}
        assert "task.md" in visible and "tests/test_public.py" in visible
        assert all(not path.startswith(("grader/", "reference/")) for path in visible)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"fixture_id": "F02"}, "FIXTURE_ID_MISMATCH"),
        ({"image_ref": "REQUIRED_PINNED_IMAGE"}, "FIXTURE_INPUT_INVALID"),
        ({"baseline_manifest_hash": "0" * 64}, "FIXTURE_BASELINE_MISMATCH"),
        (
            {"fail_to_pass": ["grader/test_case.py::test_missing"]},
            "FIXTURE_TEST_REFERENCES_INVALID",
        ),
        ({"editable_paths": ["tests/test_public.py"]}, "FIXTURE_EDIT_POLICY_INVALID"),
        ({"reference_patch_hash": "0" * 64}, "FIXTURE_REFERENCE_PATCH_HASH_MISMATCH"),
    ],
)
def test_invalid_or_unresolved_manifest_is_rejected(fixture_root, changes, code):
    rewrite_metadata(fixture_root, lambda metadata: metadata.update(changes))
    with pytest.raises(CandidateRejected, match=code):
        load_fixture(fixture_root, "F01")


@pytest.mark.parametrize(
    "relative",
    [
        "agent_visible/pagination.py",
        "grader/test_case.py",
        "reference/pagination.py",
    ],
)
def test_all_source_domains_have_content_hash_verification(fixture_root, relative):
    (fixture_root / relative).write_text("raise RuntimeError('never execute this')\n")
    with pytest.raises(CandidateRejected):
        load_fixture(fixture_root, "F01")


def test_unlisted_agent_file_cannot_silently_enter_a_trial(fixture_root):
    (fixture_root / "agent_visible" / "answer.py").write_text(
        "raise RuntimeError('do not import')\n"
    )
    with pytest.raises(CandidateRejected, match="FIXTURE_AGENT_INVENTORY_MISMATCH"):
        load_fixture(fixture_root, "F01")


def test_extra_or_duplicate_test_selectors_cannot_hide_regressions(fixture_root):
    def change(metadata):
        metadata["pass_to_pass"] = metadata["fail_to_pass"]

    rewrite_metadata(fixture_root, change)
    with pytest.raises(CandidateRejected, match="FIXTURE_TEST_REFERENCES_INVALID"):
        load_fixture(fixture_root, "F01")


def test_reference_patch_must_equal_declared_reference_bytes(fixture_root):
    patch = fixture_root / "reference.patch"
    patch.write_text("diff containing a synthetic wrong target\n")
    rewrite_metadata(
        fixture_root,
        lambda metadata: metadata.update(
            reference_patch_hash=hashlib.sha256(patch.read_bytes()).hexdigest()
        ),
    )
    with pytest.raises(CandidateRejected, match="FIXTURE_REFERENCE_PATCH_CONTENT_MISMATCH"):
        load_fixture(fixture_root, "F01")


def test_top_level_raises_are_parsed_as_data_without_importing_grader(fixture_root):
    path = fixture_root / "grader/test_case.py"
    path.write_text("raise RuntimeError('NEVER_IMPORT_GRADER')\n" + path.read_text())

    def change(metadata):
        data = path.read_bytes()
        metadata["grader_files"][0].update(
            content_hash=hashlib.sha256(data).hexdigest(), size=len(data)
        )

    rewrite_metadata(fixture_root, change)
    bundle = load_fixture(fixture_root, "F01")
    assert b"NEVER_IMPORT_GRADER" in bundle.grader_files[0].data


def test_symlinked_reference_source_is_rejected(fixture_root, tmp_path):
    path = fixture_root / "reference/pagination.py"
    canary = tmp_path / "canary.py"
    canary.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(canary)
    with pytest.raises(CandidateRejected, match="FIXTURE_INPUT_INVALID"):
        load_fixture(fixture_root, "F01")


def test_suite_members_cannot_select_paths_outside_the_catalog(tmp_path):
    (tmp_path / "suite.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "suite_id": "local10",
                "version": "bad",
                "development_usage": "DEVELOPMENT_REVIEWED",
                "fixtures": ["../outside"] + [f"F{number:02d}" for number in range(2, 11)],
            }
        )
    )
    with pytest.raises(CandidateRejected, match="FIXTURE_SUITE_MEMBERS_INVALID"):
        inspect_suite(tmp_path)


def test_catalog_cli_reports_static_structure_without_a_grade_or_docker(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Static fixture inspection cannot probe or execute Docker")

    monkeypatch.setattr("coding_harness.cli.main.doctor", forbidden)
    result = CliRunner().invoke(
        app,
        [
            "eval",
            "inspect-fixtures",
            "--fixtures",
            str(ROOT),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["status"] == "STRUCTURE_VALID_NOT_EXECUTED"
    assert len(report["fixtures"]) == 10
    assert all(
        item["verification_status"] == "STRUCTURE_VALID_NOT_EXECUTED" for item in report["fixtures"]
    )
