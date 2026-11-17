"""Persist revocation before trying the writer lock; never replays files or claims rollback."""

from pathlib import Path

from filelock import Timeout

from coding_harness.applying.execute import operation_lock
from coding_harness.contracts.apply_operation import ApplyCancellation, ApplyOperationView
from coding_harness.state.apply import ApplyOperationRejected, ApplyOperations
from coding_harness.state.sqlite import SQLiteStore


def result_for(view: ApplyOperationView, *, pending: bool = False) -> ApplyCancellation:
    if view.status == "CANCELLED":
        status = "CANCELLED"
    elif view.status in {"APPLY_INCOMPLETE", "CONSUMED_REQUIRES_ATTENTION"}:
        status = "RECOVERY_REQUIRED"
    elif pending or view.status == "CANCEL_PENDING":
        status = "CANCEL_PENDING"
    else:
        status = "ALREADY_FINISHED"
    return ApplyCancellation.model_validate(
        {
            "status": status,
            "operation": view,
            "cancellation_confirmed": status == "CANCELLED",
        }
    )


def cancel_apply(state: Path, operation_id: str) -> ApplyCancellation:
    """Only metadata is changed. A free operation lock proves no live product file dispatcher."""
    database = state / "state.sqlite3"
    if not database.is_file():
        raise ApplyOperationRejected("APPLY_OPERATION_NOT_FOUND")
    reader = SQLiteStore.read_only(database)
    try:
        try:
            ApplyOperations(reader).record(operation_id)
        except KeyError:
            raise ApplyOperationRejected("APPLY_OPERATION_NOT_FOUND") from None
    finally:
        reader.close()
    store = SQLiteStore(database)
    operations = ApplyOperations(store)
    try:
        requested = operations.request_cancel(operation_id)
        if requested.status not in {"WAITING_APPROVAL", "APPLYING"}:
            return result_for(operations.view(operation_id))
        try:
            with operation_lock(state, operation_id):
                current = operations.record(operation_id)
                if (
                    current.status == "WAITING_APPROVAL"
                    and operations.approval(current).consumed_at is None
                ):
                    return result_for(
                        operations.finish(operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED")
                    )
                if current.status == "APPLYING":
                    if not any(f.state == "INTENT" for f in operations.journal(current)):
                        return result_for(
                            operations.finish(operation_id, "CANCELLED", "APPLY_CANCEL_CONFIRMED")
                        )
                    return result_for(
                        operations.finish(
                            operation_id, "APPLY_INCOMPLETE", "APPLY_CONTROLLER_EXITED"
                        )
                    )
                return result_for(operations.view(operation_id))
        except Timeout:
            return result_for(operations.view(operation_id), pending=True)
    finally:
        store.close()
