import hashlib
import json
import re
from pathlib import Path

from coding_harness.contracts.types import new_id
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json
from coding_harness.tools.file_pages import MAX_FILE_BYTES


class LocalArtifacts:
    """Generated names and a per-run budget that survives reopening."""

    def __init__(self, root: Path, run_id: str, *, max_bytes: int = 100 * 1024 * 1024) -> None:
        if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
            raise ValueError("Invalid run identity")
        self.root, self.run_id, self.max_bytes = root / run_id / "artifacts", run_id, max_bytes
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.used = 0
        self._read_refs: dict[tuple[str, str], str] = {}
        for count, entry in enumerate(self.root.iterdir(), 1):
            if count > 10000 or entry.is_symlink() or not entry.is_file():
                raise ValueError("Invalid artifact directory")
            self.used += entry.stat().st_size
        if self.used > max_bytes:
            raise ValueError("Artifact budget exceeded")

    def save(self, kind: str, data: bytes) -> str:
        if re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", kind) is None:
            raise ValueError("Invalid artifact kind")

        reference = new_id("artifact")
        metadata = {
            "artifact_id": reference,
            "run_id": self.run_id,
            "kind": kind,
            "size": len(data),
            "content_hash": hashlib.sha256(data).hexdigest(),
        }
        # Reserve metadata space conservatively before writing any artifact body.
        if self.used + len(data) + 1024 > self.max_bytes:
            raise ValueError("Artifact budget exceeded")
        path = self.root / reference
        try:
            with path.open("xb") as stream:
                path.chmod(0o600)
                stream.write(data)
            metadata_path = self.root / f"{reference}.json"
            with metadata_path.open("x", encoding="utf-8") as stream:
                json.dump(metadata, stream, ensure_ascii=True)
                stream.write("\n")
            metadata_path.chmod(0o600)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self.used += len(data) + metadata_path.stat().st_size
        return reference

    def save_read(self, path: str, raw: bytes) -> str:
        key = (path, hashlib.sha256(raw).hexdigest())
        if key not in self._read_refs:
            self._read_refs[key] = self.save("file_snapshot", path.encode() + b"\0" + raw)
        return self._read_refs[key]

    def load_read(self, path: str, reference: str) -> bytes:
        if not re.fullmatch(r"artifact_[a-f0-9]{32}", reference):
            raise ValueError("READ_REFERENCE_UNAVAILABLE")
        with EvaluationDirectory(self.root) as directory:
            meta = parse_control_json(directory.read_relative(reference + ".json", 1024))
            if not isinstance(meta, dict) or (
                meta.get("kind"),
                meta.get("run_id"),
                meta.get("artifact_id"),
            ) != ("file_snapshot", self.run_id, reference):
                raise ValueError("READ_REFERENCE_UNAVAILABLE")
            blob = directory.read_relative(reference, MAX_FILE_BYTES + 4097)
        name, sep, raw = blob.partition(b"\0")
        if (
            not sep
            or name != path.encode()
            or hashlib.sha256(blob).hexdigest() != meta.get("content_hash")
        ):
            raise ValueError("READ_REFERENCE_UNAVAILABLE")
        return raw
