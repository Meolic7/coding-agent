import io
import json
import os
import tarfile

import pytest
from typer.testing import CliRunner

from coding_harness.cli.main import app
from coding_harness.contracts.evaluation import GradingPolicy
from coding_harness.contracts.types import content_hash
from coding_harness.contracts.workspace import (
    ChangeSet,
    FileChange,
    FileEntry,
    WorkspaceLimits,
    WorkspaceSnapshot,
)
from coding_harness.evaluation.candidates import (
    CandidateRejected,
    manifest_hash,
    validate_candidate,
    write_candidate_archive,
)
from coding_harness.evaluation.files import inspect_candidate

pytestmark = pytest.mark.contract
POSIX = os.open in os.supports_dir_fd


class Blobs:
    def __init__(self, files):
        self.values = {content_hash(data.decode()): data for data in files.values()}
        self.reads = []

    def read(self, digest, size):
        self.reads.append(digest)
        return self.values[digest]


def scenario():
    files = {"src/code.py": b"original\n", "tests/test_code.py": b"assert True\n"}
    entries = [
        FileEntry(
            path=p, content_hash=content_hash(data.decode()), size=len(data), executable=False
        )
        for p, data in sorted(files.items())
    ]
    baseline = WorkspaceSnapshot(
        snapshot_id="snapshot_test",
        source_root_ref=content_hash("source"),
        manifest_hash=manifest_hash([e.model_dump() for e in entries]),
        files=entries,
        exclusions=[],
    )
    policy = GradingPolicy(
        fixture_id="F01",
        fixture_version="gate-fixture-1",
        baseline_manifest_hash=baseline.manifest_hash,
        editable_paths=["src/code.py", "src/new.py"],
    )
    content = b"repaired\n"
    change = FileChange(
        path="src/code.py",
        operation="update",
        old_hash=entries[0].content_hash,
        new_hash=content_hash(content.decode()),
        size=len(content),
        executable=False,
        newline="LF",
    )
    return baseline, make_changes([change]), policy, Blobs(files), Blobs({"new": content})


def make_changes(changes, **updates):
    return ChangeSet(
        snapshot_id="snapshot_test",
        complete=True,
        reasons=[],
        changes=changes,
        changeset_hash=manifest_hash([c.model_dump() for c in changes]),
        diff_truncated=False,
    ).model_copy(update=updates)


def validate(parts, **changes):
    names = ["baseline", "changeset", "policy", "original_blobs", "candidate_blobs"]
    return validate_candidate(**dict(zip(names, parts, strict=True)), **changes)


def test_reconstructs_from_original_plus_candidate_not_agent_workspace_and_freezes_bytes():
    parts = scenario()
    prepared = validate(parts)
    assert prepared.review.status == "VALIDATED_NOT_GRADED"
    assert prepared.review.changed_paths == ["src/code.py"]
    assert {f.entry.path: f.data for f in prepared.files} == {
        "src/code.py": b"repaired\n",
        "tests/test_code.py": b"assert True\n",
    }
    # Source changes after validation cannot alter the grading input.
    parts[3].values.clear()
    parts[4].values.clear()
    first, second = io.BytesIO(), io.BytesIO()
    write_candidate_archive(prepared, first)
    write_candidate_archive(prepared, second)
    assert first.getvalue() == second.getvalue()
    with tarfile.open(fileobj=io.BytesIO(first.getvalue())) as archive:
        assert archive.extractfile("src/code.py").read() == b"repaired\n"
        assert all(item.isfile() or item.isdir() for item in archive)
        assert all(item.uid == item.gid == 10001 for item in archive)
        assert "grader" not in archive.getnames()


def test_empty_candidate_is_valid_input_but_does_not_receive_a_passing_grade():
    parts = list(scenario())
    parts[1] = make_changes([])
    prepared = validate(parts)
    assert prepared.review.status == "VALIDATED_NOT_GRADED"
    assert prepared.review.changed_paths == []
    assert prepared.review.final_manifest_hash == parts[0].manifest_hash


@pytest.mark.parametrize(
    "change,code",
    [
        ({"complete": False}, "CANDIDATE_EXPORT_INCOMPLETE"),
        ({"reasons": ["quota"]}, "CANDIDATE_EXPORT_INCOMPLETE"),
        ({"diff_truncated": True}, "CANDIDATE_EXPORT_INCOMPLETE"),
        ({"snapshot_id": "other_snapshot"}, "CANDIDATE_SNAPSHOT_MISMATCH"),
        ({"changeset_hash": "0" * 64}, "CANDIDATE_CHANGESET_MISMATCH"),
        ({"schema_version": 99}, "CANDIDATE_SCHEMA_UNSUPPORTED"),
    ],
)
def test_incomplete_unbound_or_tampered_export_is_rejected_before_candidate_reads(change, code):
    parts = list(scenario())
    parts[1] = parts[1].model_copy(update=change)
    with pytest.raises(CandidateRejected, match=code):
        validate(parts)
    assert parts[4].reads == []


@pytest.mark.parametrize(
    "path",
    [
        "../host-canary",
        "/tmp/host-canary",
        "./src/code.py",
        "src//code.py",
        r"C:\host",
        ".git/config",
        "tests/test_code.py",
        "conftest.py",
        "src/sitecustomize.py",
        "src/usercustomize.py",
        "src/hook.pth",
        "pyproject.toml",
        "grader/test_hidden.py",
    ],
)
def test_candidate_paths_cannot_escape_or_modify_grading_hooks(path):
    parts = list(scenario())
    change = parts[1].changes[0].model_copy(update={"path": path})
    parts[1] = make_changes([change])
    with pytest.raises(CandidateRejected):
        validate(parts)
    assert parts[4].reads == []


@pytest.mark.parametrize("path", ["tests/test_code.py", "conftest.py", "pyproject.toml", "a.pth"])
def test_even_explicit_edit_policy_cannot_silently_enable_test_or_startup_changes(path):
    parts = list(scenario())
    parts[2] = parts[2].model_copy(update={"editable_paths": [path]})
    with pytest.raises(CandidateRejected, match="FIXTURE_EDIT_POLICY_INVALID"):
        validate(parts)


@pytest.mark.parametrize(
    "change,code",
    [
        ({"old_hash": "0" * 64}, "CANDIDATE_OLD_CONTENT_MISMATCH"),
        ({"operation": "create", "old_hash": None}, "CANDIDATE_OLD_CONTENT_MISMATCH"),
        ({"operation": "delete"}, "CANDIDATE_DELETE_INVALID"),
        ({"new_hash": None}, "CANDIDATE_NEW_CONTENT_INVALID"),
        ({"size": -1}, "CANDIDATE_OLD_CONTENT_MISMATCH"),
    ],
)
def test_operation_must_match_original_and_valid_new_blob_semantics(change, code):
    parts = list(scenario())
    parts[1] = make_changes([parts[1].changes[0].model_copy(update=change)])
    with pytest.raises(CandidateRejected, match=code):
        validate(parts)


@pytest.mark.parametrize("source", [3, 4])
def test_original_and_replacement_hashes_are_independently_rechecked(source):
    parts = scenario()
    key = next(iter(parts[source].values))
    parts[source].values[key] = b"tampered bytes"
    with pytest.raises(CandidateRejected, match="CANDIDATE_BLOB_MISMATCH"):
        validate(parts)


def test_duplicate_changes_and_case_or_file_directory_collisions_are_rejected():
    parts = list(scenario())
    change = parts[1].changes[0]
    parts[1] = make_changes([change, change])
    with pytest.raises(CandidateRejected, match="CANDIDATE_DUPLICATE_CHANGE"):
        validate(parts)
    parts = list(scenario())
    parts[2] = parts[2].model_copy(update={"editable_paths": ["new.py", "NEW.py"]})
    with pytest.raises(CandidateRejected, match="FIXTURE_EDIT_POLICY_COLLISION"):
        validate(parts)
    parts[2] = parts[2].model_copy(update={"editable_paths": ["src", "src/code.py"]})
    with pytest.raises(CandidateRejected, match="FIXTURE_EDIT_POLICY_COLLISION"):
        validate(parts)


def test_new_file_cannot_collide_with_unchanged_original_case_or_type():
    parts = list(scenario())
    parts[2] = parts[2].model_copy(update={"editable_paths": ["src/CODE.py"]})
    change = (
        parts[1]
        .changes[0]
        .model_copy(
            update={
                "path": "src/CODE.py",
                "operation": "create",
                "old_hash": None,
            }
        )
    )
    parts[1] = make_changes([change])
    with pytest.raises(CandidateRejected, match="CANDIDATE_FINAL_PATH_COLLISION"):
        validate(parts)


@pytest.mark.parametrize("target", ["baseline", "policy"])
def test_original_fixture_identity_must_match_before_candidate_is_loaded(target):
    parts = list(scenario())
    index, field = (0, "manifest_hash") if target == "baseline" else (2, "baseline_manifest_hash")
    parts[index] = parts[index].model_copy(update={field: "0" * 64})
    with pytest.raises(CandidateRejected, match="FIXTURE_BASELINE_MISMATCH"):
        validate(parts)
    assert parts[4].reads == []


@pytest.mark.parametrize(
    "limits,code",
    [
        (WorkspaceLimits(max_file_bytes=1), "CANDIDATE_FILE_LIMIT"),
        (WorkspaceLimits(max_total_bytes=1), "CANDIDATE_TOTAL_LIMIT"),
        (WorkspaceLimits(max_entries=1), "CANDIDATE_ENTRY_LIMIT"),
    ],
)
def test_bounded_candidate_input_rejects_excess_before_large_reads(limits, code):
    with pytest.raises(CandidateRejected, match=code):
        validate(scenario(), limits=limits)


def test_deleted_original_and_created_file_are_checked_then_assembled():
    parts = list(scenario())
    change = parts[1].changes[0]
    delete = change.model_copy(
        update={
            "operation": "delete",
            "new_hash": None,
            "size": 0,
            "executable": False,
        }
    )
    create = change.model_copy(
        update={
            "path": "src/new.py",
            "operation": "create",
            "old_hash": None,
        }
    )
    parts[1] = make_changes([delete, create])
    prepared = validate(parts)
    assert [f.entry.path for f in prepared.files] == ["src/new.py", "tests/test_code.py"]
    assert len(parts[3].reads) == 2  # Including the original being deleted.


@pytest.mark.skipif(not POSIX, reason="Descriptor-relative artifact adapter requires POSIX")
def test_inspect_cli_reads_control_artifacts_and_reports_only_validation(tmp_path):
    baseline, changes, policy, original, replacement = scenario()
    roots = [tmp_path / name for name in ("baseline", "candidate", "policy")]
    for root in roots:
        root.mkdir()
    for root, blobs in zip(roots[:2], (original, replacement), strict=True):
        (root / "blobs").mkdir()
        for digest, data in blobs.values.items():
            (root / "blobs" / digest).write_bytes(data)
    for root, name, item in zip(
        roots,
        ("manifest.json", "changes.json", "policy.json"),
        (baseline, changes, policy),
        strict=True,
    ):
        (root / name).write_text(item.model_dump_json())
    result = CliRunner().invoke(
        app,
        [
            "eval",
            "inspect-candidate",
            "--baseline",
            str(roots[0]),
            "--candidate",
            str(roots[1]),
            "--policy-dir",
            str(roots[2]),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "VALIDATED_NOT_GRADED"
    # Candidate manifest is untrusted JSON: duplicate fields never select the last value.
    raw = (roots[1] / "changes.json").read_text()
    (roots[1] / "changes.json").write_text(raw[:-1] + ',"complete":false}')
    with pytest.raises(CandidateRejected, match="EVALUATION_JSON_INVALID"):
        inspect_candidate(*roots)


@pytest.mark.skipif(not POSIX, reason="Descriptor-relative artifact adapter requires POSIX")
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory_link"])
def test_artifact_reader_rejects_links_special_files_and_linked_parents(tmp_path, kind):
    from coding_harness.evaluation.files import EvaluationDirectory

    root = tmp_path / "control"
    root.mkdir()
    canary = tmp_path / "canary"
    canary.write_text("SYNTHETIC_PRIVATE")
    path = root / "manifest.json"
    if kind == "symlink":
        path.symlink_to(canary)
    elif kind == "hardlink":
        os.link(canary, path)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        link = tmp_path / "linked"
        link.symlink_to(root, target_is_directory=True)
        root = link
    with pytest.raises((OSError, CandidateRejected)):
        with EvaluationDirectory(root) as artifacts:
            artifacts.read_file("manifest.json", 1024)
    assert canary.read_text() == "SYNTHETIC_PRIVATE"
