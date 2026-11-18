"""A bounded controller-side handoff between Docker attach and SQLite result commit."""

import hashlib
import os
import re
from pathlib import Path

from coding_harness.contracts.recovery import CapturedResult
from coding_harness.contracts.types import ExecutionIdentity
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json

_MAX_RECEIPT = 128 * 1024


class DockerResultCapture:
    def __init__(self, runs: Path, *, artifact_root: Path | None = None) -> None:
        self.runs = runs
        self.artifact_root = artifact_root if artifact_root is not None else runs

    def _location(self, identity: ExecutionIdentity) -> tuple[EvaluationDirectory, str]:
        if (
            identity.backend != "docker"
            or re.fullmatch(r"run_[a-f0-9]{32}", identity.run_id) is None
            or re.fullmatch(r"attempt_[a-f0-9]{32}", identity.attempt_id) is None
        ):
            raise ValueError("Invalid Docker result capture identity")
        return (
            EvaluationDirectory(self.runs / identity.run_id),
            f"result-{identity.attempt_id}.json",
        )

    def save(self, receipt: CapturedResult) -> bool:
        raw = receipt.digest.encode() + b"\n" + receipt.model_dump_json().encode()
        if len(raw) > _MAX_RECEIPT:
            return False
        try:
            directory, name = self._location(receipt.identity)
            with directory:
                descriptor = directory.descriptor
                if descriptor is None:
                    return False
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=descriptor,
                )
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(descriptor)
            return True
        except (OSError, ValueError):
            return False

    def read(self, identity: ExecutionIdentity) -> CapturedResult | None:
        try:
            directory, name = self._location(identity)
            with directory:
                checksum, _, data = directory.read_relative(name, _MAX_RECEIPT).partition(b"\n")
                if checksum != hashlib.sha256(data).hexdigest().encode():
                    return None
                receipt = CapturedResult.model_validate(parse_control_json(data))
                if receipt.identity != identity or data != receipt.model_dump_json().encode():
                    return None
            refs = receipt.result.artifact_refs
            if len(refs) > 2 or len(refs) != len(set(refs)):
                return None
            if not refs:
                return receipt
            with EvaluationDirectory(
                self.artifact_root / identity.run_id / "artifacts"
            ) as artifacts:
                for ref in refs:
                    if re.fullmatch(r"artifact_[a-f0-9]{32}", ref) is None:
                        return None
                    metadata = parse_control_json(artifacts.read_relative(f"{ref}.json", 1024))
                    artifact = artifacts.read_relative(ref, 1024 * 1024)
                    if not isinstance(metadata, dict) or (
                        metadata.get("run_id") != identity.run_id
                        or metadata.get("artifact_id") != ref
                        or metadata.get("kind") not in ("stdout", "stderr")
                        or metadata.get("size") != len(artifact)
                        or metadata.get("content_hash") != hashlib.sha256(artifact).hexdigest()
                    ):
                        return None
            return receipt
        except (OSError, ValueError, RecursionError):
            return None

    def discard(self, identity: ExecutionIdentity) -> None:
        try:
            directory, name = self._location(identity)
            with directory:
                if directory.descriptor is not None:
                    os.unlink(name, dir_fd=directory.descriptor)
        except (OSError, ValueError):
            # Once SQLite has the result, a leftover capture cannot be consumed again.
            pass
