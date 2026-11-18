"""Project-scoped, explicit management; never injects memory or runs a command."""

from __future__ import annotations

import tempfile
from pathlib import Path

from coding_harness.contracts.memory import ConfirmedConstraint, ProjectMemory
from coding_harness.contracts.types import content_hash
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.memory.sources import (
    MemoryRejected,
    admit_command,
    admit_constraint,
    admit_failure,
    admit_structure,
)
from coding_harness.runtime.workspaces import WorkspaceError, create_snapshot
from coding_harness.state.sqlite import SQLiteStore


def project_identity(project: Path) -> str:
    return content_hash(str(project.resolve(strict=True)))


class ProjectMemories:
    def __init__(self, store: SQLiteStore, state_dir: Path, project: Path) -> None:
        self.store = store
        self.state_dir = state_dir
        self.project = project
        self.project_id = project_identity(project)
        source, control = project.resolve(strict=True), state_dir.resolve()
        if source.is_relative_to(control) or control.is_relative_to(source):
            raise MemoryRejected("MEMORY_CONTROL_DIRECTORY_OVERLAP")

    def record(self, run_id: str, attempt_id: str) -> ProjectMemory:
        memory = admit_command(self.store, self.state_dir, self.project_id, run_id, attempt_id)
        return self.store.create_memory(memory)

    def record_structure(self, run_id: str, attempt_id: str) -> ProjectMemory:
        memory = admit_structure(self.store, self.state_dir, self.project_id, run_id, attempt_id)
        return self.store.create_memory(memory)

    def record_failure(self, run_id: str, attempt_id: str) -> ProjectMemory:
        memory = admit_failure(self.store, self.state_dir, self.project_id, run_id, attempt_id)
        return self.store.create_memory(memory)

    def record_constraint(self, run_id: str, attempt_id: str, path: str) -> ProjectMemory:
        memory = admit_constraint(self.store, self.state_dir, self.project_id, run_id, attempt_id)
        if not isinstance(memory.content, ConfirmedConstraint) or path != memory.content.path:
            raise MemoryRejected("MEMORY_CONSTRAINT_PATH_MISMATCH")
        return self.store.create_memory(memory, confirmed_path=path)

    def memories(self) -> list[ProjectMemory]:
        return self.store.memories(self.project_id)

    def check(self) -> list[ProjectMemory]:
        memories = self.memories()
        if not memories:
            return []  # Do not read the project when no memory needs checking.
        current_hash: str | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="harness-memory-") as temporary:
                snapshot = create_snapshot(self.project, Path(temporary) / "snapshot")
                if any(item.reason != "DEFAULT_EXCLUSION" for item in snapshot.exclusions):
                    raise WorkspaceError("PROJECT_CHECK_INCOMPLETE")
                current_hash = manifest_hash([entry.model_dump() for entry in snapshot.files])
        except (OSError, ValueError):
            pass  # Unavailable/incomplete reads must revoke a previously MATCHING observation.
        return [
            self.store.check_memory(self.project_id, memory.memory_id, current_hash)
            for memory in memories
        ]

    def disable(self, memory_id: str) -> ProjectMemory:
        return self.store.disable_memory(self.project_id, memory_id)

    def delete(self, memory_id: str) -> None:
        self.store.delete_memory(self.project_id, memory_id)
