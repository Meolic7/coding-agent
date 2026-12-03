"""Render the completed Docker report from authoritative run state."""

import json

from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import DeliveryCheck, Run


def completed_summary(
    store: StateStore,
    run: Run,
    final_output: str,
    image_id: str | None,
    changeset_hash: object,
) -> bytes:
    delivery = DeliveryCheck.from_events(store.events(run.run_id))
    return json.dumps(
        {
            "schema_version": 1,
            "run_id": run.run_id,
            "status": "COMPLETED",
            "state_authority": "SQLite; this artifact is valid after the run commits COMPLETED",
            "execution_mode": "docker",
            "verification": "NOT_GRADED",
            **({"delivery_check": delivery.model_dump(mode="json")} if delivery else {}),
            "final_output": final_output,
            "image_id": image_id,
            "changeset_hash": changeset_hash,
            "model_turns": run.model_turns,
            "tool_calls": run.tool_calls,
            "usage": [usage.model_dump(mode="json") for usage in store.usages(run.run_id)],
            "tool_results": [
                attempt.result.model_dump(mode="json")
                for attempt in store.attempts(run.run_id)
                if attempt.result
            ],
        }
    ).encode()
