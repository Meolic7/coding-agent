"""Load explicitly selected development fixtures as bytes; never execute their source."""

import ast
import difflib
import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field

from coding_harness.contracts.evaluation import FixtureManifest, GradingPolicy
from coding_harness.contracts.types import Contract, content_hash
from coding_harness.contracts.workspace import ChangeSet, FileChange, FileEntry, WorkspaceLimits
from coding_harness.evaluation.candidates import (
    CandidateFile,
    CandidateRejected,
    ValidatedCandidate,
    manifest_hash,
    protected_path,
    validate_candidate,
)
from coding_harness.evaluation.files import EvaluationDirectory, _json
from coding_harness.runtime.workspaces import create_snapshot
from coding_harness.tools.schema import relative_path

_LIMITS = WorkspaceLimits(
    max_file_bytes=256 * 1024, max_total_bytes=5 * 1024 * 1024, max_entries=100
)
_IDS = [f"F{number:02d}" for number in range(1, 11)]


class SuiteManifest(Contract):
    schema_version: Literal[1] = 1
    suite_id: Literal["local10"] = "local10"
    version: str = Field(min_length=1, max_length=128)
    development_usage: Literal["DEVELOPMENT_REVIEWED"] = "DEVELOPMENT_REVIEWED"
    fixtures: list[str] = Field(min_length=10, max_length=10)


class FixtureInspection(Contract):
    fixture_id: str
    version: str
    manifest_hash: str
    baseline_manifest_hash: str
    image_ref: str
    fail_to_pass: list[str]
    pass_to_pass: list[str]
    development_usage: Literal["DEVELOPMENT_REVIEWED"] = "DEVELOPMENT_REVIEWED"
    verification_status: Literal["STRUCTURE_VALID_NOT_EXECUTED"] = "STRUCTURE_VALID_NOT_EXECUTED"


class SuiteInspection(Contract):
    status: Literal["STRUCTURE_VALID_NOT_EXECUTED"] = "STRUCTURE_VALID_NOT_EXECUTED"
    suite_id: Literal["local10"] = "local10"
    version: str
    fixtures: list[FixtureInspection]


@dataclass(frozen=True)
class FixtureBundle:
    manifest: FixtureManifest
    original: ValidatedCandidate
    reference: ValidatedCandidate
    grader_files: tuple[CandidateFile, ...]


class _Blobs:
    def __init__(self, files: tuple[CandidateFile, ...]) -> None:
        self.contents = {item.entry.content_hash: item.data for item in files}

    def read(self, digest: str, size: int) -> bytes:
        return self.contents[digest]


def _files(
    directory: EvaluationDirectory, entries: list[FileEntry], prefix: str = ""
) -> tuple[CandidateFile, ...]:
    paths: set[str] = set()
    total = 0
    result = []
    for entry in entries:
        if (
            relative_path(entry.path) != entry.path
            or entry.path in paths
            or entry.executable
            or entry.size > _LIMITS.max_file_bytes
        ):
            raise CandidateRejected("FIXTURE_FILE_INVALID")
        paths.add(entry.path)
        total += entry.size
        if total > _LIMITS.max_total_bytes:
            raise CandidateRejected("FIXTURE_SIZE_LIMIT")
        data = directory.read_relative(prefix + entry.path, entry.size)
        if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.content_hash:
            raise CandidateRejected("FIXTURE_FILE_HASH_MISMATCH")
        if entry.path.endswith(".py"):
            try:
                ast.parse(data.decode("utf-8"))
            except (ValueError, SyntaxError, RecursionError):
                raise CandidateRejected("FIXTURE_SOURCE_SYNTAX_INVALID") from None
        result.append(CandidateFile(entry, data))
    if [f.entry.path for f in result] != sorted(paths):
        raise CandidateRejected("FIXTURE_FILE_ORDER_INVALID")
    return tuple(result)


def _tests(files: tuple[CandidateFile, ...]) -> set[str]:
    tests: set[str] = set()
    for item in files:
        if not item.entry.path.startswith("grader/") or not item.entry.path.endswith(".py"):
            raise CandidateRejected("FIXTURE_GRADER_PATH_INVALID")
        try:
            tree = ast.parse(item.data.decode("utf-8"))
        except (ValueError, SyntaxError, RecursionError):
            raise CandidateRejected("FIXTURE_GRADER_SYNTAX_INVALID") from None
        names = [
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        ]
        if len(set(names)) != len(names):
            raise CandidateRejected("FIXTURE_GRADER_TEST_DUPLICATE")
        tests.update(f"{item.entry.path}::{name}" for name in names)
    return tests


def load_fixture(directory: Path, fixture_id: str) -> FixtureBundle:
    try:
        with EvaluationDirectory(directory) as source:
            metadata = FixtureManifest.model_validate(
                _json(source.read_file("manifest.json", 1024 * 1024))
            )
            if metadata.fixture_id != fixture_id:
                raise CandidateRejected("FIXTURE_ID_MISMATCH")
            original = _files(source, metadata.agent_files, "agent_visible/")
            grader = _files(source, metadata.grader_files)
            reference = _files(source, metadata.reference_files, "reference/")
            patch = source.read_relative("reference.patch", 1024 * 1024)
        if content_hash(patch.decode("utf-8")) != metadata.reference_patch_hash:
            raise CandidateRejected("FIXTURE_REFERENCE_PATCH_HASH_MISMATCH")
        if not any(item.entry.path == "task.md" for item in original):
            raise CandidateRejected("FIXTURE_INSTRUCTION_MISSING")
        if any(
            item.entry.path.split("/")[0].casefold() in {"grader", "reference"} for item in original
        ):
            raise CandidateRejected("FIXTURE_AGENT_DATA_LEAK")
        tests = metadata.fail_to_pass + metadata.pass_to_pass
        if len(tests) != len(set(tests)) or set(tests) != _tests(grader):
            raise CandidateRejected("FIXTURE_TEST_REFERENCES_INVALID")
        if metadata.editable_paths != sorted(set(metadata.editable_paths)) or any(
            protected_path(p) for p in metadata.editable_paths
        ):
            raise CandidateRejected("FIXTURE_EDIT_POLICY_INVALID")
        original_by_path = {item.entry.path: item for item in original}
        if set(metadata.editable_paths) != {item.entry.path for item in reference} or not (
            set(metadata.editable_paths) <= set(original_by_path)
        ):
            raise CandidateRejected("FIXTURE_REFERENCE_PATHS_INVALID")
        expected_patch = "".join(
            "".join(
                difflib.unified_diff(
                    original_by_path[item.entry.path].data.decode().splitlines(keepends=True),
                    item.data.decode().splitlines(keepends=True),
                    fromfile=f"a/{item.entry.path}",
                    tofile=f"b/{item.entry.path}",
                )
            )
            for item in reference
        ).encode()
        if patch != expected_patch:
            raise CandidateRejected("FIXTURE_REFERENCE_PATCH_CONTENT_MISMATCH")
        with tempfile.TemporaryDirectory(prefix="harness-fixture-inspect-") as temporary:
            snapshot = create_snapshot(
                directory / "agent_visible", Path(temporary) / "snapshot", _LIMITS
            )
        if snapshot.exclusions or snapshot.files != metadata.agent_files:
            raise CandidateRejected("FIXTURE_AGENT_INVENTORY_MISMATCH")
        policy = GradingPolicy(
            fixture_id=metadata.fixture_id,
            fixture_version=metadata.version,
            baseline_manifest_hash=metadata.baseline_manifest_hash,
            editable_paths=metadata.editable_paths,
        )
        empty = ChangeSet(
            snapshot_id=snapshot.snapshot_id,
            complete=True,
            reasons=[],
            changes=[],
            changeset_hash=manifest_hash([]),
            diff_truncated=False,
        )
        original_candidate = validate_candidate(
            snapshot, empty, policy, _Blobs(original), _Blobs(()), _LIMITS
        )
        changes = [
            FileChange(
                path=item.entry.path,
                operation="update",
                old_hash=original_by_path[item.entry.path].entry.content_hash,
                new_hash=item.entry.content_hash,
                size=item.entry.size,
                executable=False,
                newline="LF",
            )
            for item in reference
        ]
        changeset = empty.model_copy(
            update={
                "changes": changes,
                "changeset_hash": manifest_hash([c.model_dump() for c in changes]),
            }
        )
        reference_candidate = validate_candidate(
            snapshot, changeset, policy, _Blobs(original), _Blobs(reference), _LIMITS
        )
        return FixtureBundle(metadata, original_candidate, reference_candidate, grader)
    except CandidateRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise CandidateRejected("FIXTURE_INPUT_INVALID") from None


def inspect_suite(root: Path) -> SuiteInspection:
    try:
        with EvaluationDirectory(root) as source:
            suite = SuiteManifest.model_validate(_json(source.read_file("suite.json", 65536)))
        if suite.fixtures != _IDS:
            raise CandidateRejected("FIXTURE_SUITE_MEMBERS_INVALID")
        fixtures = []
        for fixture_id in suite.fixtures:
            bundle = load_fixture(root / fixture_id, fixture_id)
            metadata = bundle.manifest
            fixtures.append(
                FixtureInspection(
                    fixture_id=fixture_id,
                    version=metadata.version,
                    manifest_hash=content_hash(metadata.model_dump_json()),
                    baseline_manifest_hash=metadata.baseline_manifest_hash,
                    image_ref=metadata.image_ref,
                    fail_to_pass=metadata.fail_to_pass,
                    pass_to_pass=metadata.pass_to_pass,
                )
            )
        return SuiteInspection(version=suite.version, fixtures=fixtures)
    except CandidateRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise CandidateRejected("FIXTURE_SUITE_INPUT_INVALID") from None
