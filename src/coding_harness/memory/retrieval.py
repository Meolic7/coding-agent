"""Read-only, bounded historical references; never reads the original project or executes it."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from coding_harness.config import MemoryConfig
from coding_harness.contracts.memory import (
    MemorySelection,
    ProjectMemory,
    ProjectReference,
    reference_for,
    revalidate_constraint_confirmation,
)
from coding_harness.contracts.types import RunStatus, content_hash
from coding_harness.memory.sources import (
    admit_command,
    admit_constraint,
    admit_failure,
    admit_structure,
)
from coding_harness.runtime.run_setup import validate_snapshot
from coding_harness.state.sqlite import SQLiteStore

_OBSERVATIONS = {
    "memory_id",
    "created_at",
    "validity",
    "disabled",
    "checked_at",
    "checked_manifest_hash",
    "check_reason",
}
_SPECIAL_MEMORY = {
    "observed_project_structure": (admit_structure, "DUPLICATE_STRUCTURE"),
    "observed_command_failure": (admit_failure, "DUPLICATE_FAILURE"),
    "confirmed_project_constraint": (admit_constraint, "DUPLICATE_CONSTRAINT"),
}


def select_memories(state_dir: Path, run_id: str, config: MemoryConfig) -> MemorySelection:
    store = SQLiteStore.read_only(state_dir / "state.sqlite3")
    try:
        run = store.read_run(run_id)
        project_id = store.read_session(run.session_id).project_id
        selection = MemorySelection(
            run_id=run_id, project_id=project_id, status="SKIPPED", reason_code="RUN_NOT_ELIGIBLE"
        )
        if (
            run.run_id != run_id
            or run.purpose != "agent"
            or run.execution_mode != "docker"
            or run.status != RunStatus.RUNNING
            or run.cancel_requested
        ):
            return selection
        events = store.events(run_id)
        if any(e.kind == "run.registered_trial" for e in events):
            return selection.model_copy(update={"reason_code": "EVALUATION_MEMORY_DISABLED"})
        if any(
            a.action.tool_name in {"edit_file", "run_command"}
            and a.status not in {"DENIED", "NOT_EXECUTED"}
            for a in store.attempts(run_id)
        ):
            return selection.model_copy(update={"reason_code": "WORKSPACE_MUTATION_OBSERVED"})
        prepared = [e for e in events if e.kind == "workspace.prepared"]
        if len(prepared) != 1 or any(
            e.kind in {"workspace.exported", "workspace.cleaned"} for e in events
        ):
            return selection.model_copy(update={"reason_code": "WORKSPACE_BASELINE_UNAVAILABLE"})
        snapshot = validate_snapshot(
            state_dir / "runs" / run_id / "snapshot",
            project_id,
            prepared[0].payload.get("snapshot_id"),
            prepared[0].payload.get("manifest_hash"),
        )
        if any(e.reason != "DEFAULT_EXCLUSION" for e in snapshot.exclusions):
            return selection.model_copy(update={"reason_code": "WORKSPACE_BASELINE_INCOMPLETE"})
        rows = store.db.execute(
            "SELECT data FROM memories WHERE project_id=? ORDER BY memory_id LIMIT ?",
            (project_id, config.max_candidates + 1),
        ).fetchall()
        skipped: Counter[str] = Counter()
        references: list[ProjectReference] = []
        seen: set[tuple[str, str]] = set()
        for (raw,) in rows[: config.max_candidates]:
            try:
                memory = ProjectMemory.model_validate_json(raw)
                if memory.project_id != project_id:
                    skipped["PROJECT_MISMATCH"] += 1
                    continue
                if memory.disabled:
                    skipped["DISABLED"] += 1
                    continue
                if not config.allows(memory.kind):
                    skipped["MEMORY_KIND_DISABLED"] += 1
                    continue
                if memory.source_manifest_hash != snapshot.manifest_hash:
                    skipped["BASELINE_MISMATCH"] += 1
                    continue
                if (
                    memory.image_id != prepared[0].payload.get("image_id")
                    or memory.policy_revision != run.policy_revision
                ):
                    skipped["EXECUTION_SCOPE_MISMATCH"] += 1
                    continue
                admit, duplicate = _SPECIAL_MEMORY.get(
                    memory.kind, (admit_command, "DUPLICATE_COMMAND")
                )
                observed = admit(
                    store, state_dir, project_id, memory.source_run_id, memory.source_attempt_id
                )
                if memory.kind == "confirmed_project_constraint":
                    observed = revalidate_constraint_confirmation(
                        observed, memory, store.events(memory.source_run_id)
                    )
                if observed.model_dump(exclude=_OBSERVATIONS) != memory.model_dump(
                    exclude=_OBSERVATIONS
                ):
                    skipped["SOURCE_CHANGED"] += 1
                    continue
                content_key = memory.kind, content_hash(memory.content.model_dump_json())
                if content_key in seen:
                    skipped[duplicate] += 1
                    continue
                reference = reference_for(memory)
                if (
                    len(
                        json.dumps(
                            [r.model_dump(mode="json") for r in [*references, reference]],
                            ensure_ascii=True,
                        ).encode()
                    )
                    > config.max_input_tokens
                ):
                    skipped["REFERENCE_BUDGET"] += 1
                    continue
                if len(references) >= config.max_entries:
                    skipped["ENTRY_LIMIT"] += 1
                    continue
                references.append(reference)
                seen.add(content_key)
            except (OSError, ValueError, KeyError, RecursionError):
                skipped["SOURCE_UNAVAILABLE"] += 1
        return MemorySelection(
            run_id=run_id,
            project_id=project_id,
            baseline_hash=snapshot.manifest_hash,
            status="SELECTED" if references else "SKIPPED",
            reason_code="VERIFIED_IMPORTED_BASELINE" if references else "NO_ELIGIBLE_MEMORY",
            references=references,
            scanned=min(len(rows), config.max_candidates),
            limit_reached=len(rows) > config.max_candidates,
            skipped=dict(sorted(skipped.items())),
        )
    finally:
        store.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("state_dir", type=Path)
    parser.add_argument("run_id")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise ValueError("Invalid retrieval configuration")
        config = MemoryConfig.model_validate_json(raw)
        # Validate the generated identity before constructing any run artifact path.
        import re

        if not re.fullmatch(r"run_[a-f0-9]{32}", args.run_id):
            raise ValueError("Invalid run identity")
        print(select_memories(args.state_dir, args.run_id, config).model_dump_json())
        return 0
    except Exception:
        print('{"status":"unavailable","code":"MEMORY_RETRIEVAL_UNAVAILABLE"}')
        return 7


if __name__ == "__main__":
    raise SystemExit(main())
