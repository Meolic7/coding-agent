"""Persist stop intent; confirm only at a known boundary or with an idle controller."""

from pathlib import Path

from filelock import Timeout

from coding_harness.applying.rollback_execute import rollback_lock
from coding_harness.contracts.rollback import RollbackCancellation, RollbackOperationView
from coding_harness.state.rollback import RollbackOperations, RollbackRejected
from coding_harness.state.sqlite import SQLiteStore


def result_for(view: RollbackOperationView) -> RollbackCancellation:
    status = (
        "CANCELLED"
        if view.status == "ROLLBACK_CANCELLED"
        else "RECOVERY_REQUIRED"
        if view.status in {"ROLLBACK_INCOMPLETE", "CONSUMED_REQUIRES_ATTENTION"}
        else "ALREADY_FINISHED"
        if view.status in {"ROLLED_BACK", "ROLLBACK_CONFLICT"}
        else "CANCEL_PENDING"
    )
    return RollbackCancellation.model_validate(
        {
            "status": status,
            "operation": view,
            "cancellation_confirmed": status == "CANCELLED",
        }
    )


def cancel_rollback(state: Path, rollback_id: str) -> RollbackCancellation:
    database = state / "state.sqlite3"
    if not database.is_file():
        raise RollbackRejected("ROLLBACK_OPERATION_NOT_FOUND")
    reader = SQLiteStore.read_only(database)
    try:
        try:
            RollbackOperations(reader).record(rollback_id)
        except KeyError:
            raise RollbackRejected("ROLLBACK_OPERATION_NOT_FOUND") from None
    finally:
        reader.close()
    store = SQLiteStore(database)
    operations = RollbackOperations(store)
    try:
        requested = operations.request_cancel(rollback_id)
        if requested.status not in {"WAITING_APPROVAL", "ROLLING_BACK"}:
            return result_for(operations.view(rollback_id))
        try:
            with rollback_lock(state, rollback_id):
                current = operations.record(rollback_id)
                if (
                    current.status == "WAITING_APPROVAL"
                    and operations._approval(current).consumed_at is None
                ):
                    return result_for(
                        operations.finish(
                            rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                        )
                    )
                if current.status == "ROLLING_BACK":
                    if not any(f.state == "INTENT" for f in operations.journal(current)):
                        return result_for(
                            operations.finish(
                                rollback_id, "ROLLBACK_CANCELLED", "ROLLBACK_CANCEL_CONFIRMED"
                            )
                        )
                    return result_for(
                        operations.finish(
                            rollback_id, "ROLLBACK_INCOMPLETE", "ROLLBACK_CONTROLLER_EXITED"
                        )
                    )
                return result_for(operations.view(rollback_id))
        except Timeout:
            return result_for(operations.view(rollback_id))
    finally:
        store.close()
