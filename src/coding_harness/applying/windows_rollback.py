"""Restore confirmed Windows writes using anchored moves and native transactions."""

from contextlib import ExitStack
from dataclasses import replace

from coding_harness.applying.rollback_recovery import observe_windows_ancestors
from coding_harness.applying.windows_project import (
    WindowsProjectReader,
    windows_identity,
    windows_observed_file,
    windows_version_observation,
)
from coding_harness.contracts.apply_recovery import WindowsObservedFile
from coding_harness.contracts.rollback import RollbackChange, RollbackOperation, RollbackScope
from coding_harness.runtime.windows_atomic import (
    WindowsAtomicReplace,
    WindowsReplaceConflict,
    WindowsReplaceSource,
    WindowsReplaceUnsupported,
)
from coding_harness.state.rollback import RollbackOperations, RollbackRejected

_ABSENT = windows_version_observation(None, None)
type WindowsVersions = tuple[
    WindowsObservedFile, WindowsObservedFile | None, WindowsObservedFile | None
]


def _versions(
    reader: WindowsProjectReader,
    path: str,
    parent_identity: str,
    original_path: str | None,
    counter_path: str | None,
) -> WindowsVersions:
    parent, current, original, counter = reader.observe_versions(path, original_path, counter_path)
    if parent != parent_identity:
        raise RollbackRejected("ROLLBACK_PARENT_IDENTITY_CHANGED")
    return current, original, counter


def _move_one(
    operation: RollbackOperation,
    operations: RollbackOperations,
    project: WindowsProjectReader,
    change: RollbackChange,
    scope: RollbackScope,
    index: int,
    slots: ExitStack,
    private_directories: dict[str, int],
    atomic: WindowsAtomicReplace | None,
) -> WindowsVersions:
    files, key = project.files, operation.rollback_id
    update = change.operation == "update"
    undo_create = change.operation == "delete"
    reader = WindowsProjectReader(files, project.root)
    exchanged = None
    moved_observation = None
    with (
        reader.observe(change.path, move=undo_create, pin_file=not update) as current,
        reader.observe(
            change.retained_path, move=not undo_create and not update, pin_file=not update
        ) as original,
    ):
        if current.parent is None or current.parent_version is None:
            raise RollbackRejected("ROLLBACK_PARENT_IDENTITY_CHANGED")
        parent = windows_identity(current.parent_version)
        if parent != change.parent_identity_hash or (
            windows_observed_file(current),
            windows_observed_file(original),
        ) != (change.expected, change.retained):
            raise RollbackRejected("ROLLBACK_PRECONDITION_CHANGED")
        source = current if undo_create else original
        if (
            source.parent is None
            or source.version is None
            or (not update and source.handle is None)
        ):
            raise RollbackRejected("ROLLBACK_MOVE_SOURCE_UNAVAILABLE")
        _check_ancestors(reader, scope)
        operations.file_intent(key, index)
        if undo_create or update:
            destination = private_directories.get(parent)
            if destination is None:
                namespace = slots.enter_context(
                    files.directory(current.parent, ".harness", create=True, exist_ok=True)
                )
                destination = slots.enter_context(files.directory(namespace, key, create=True))
                private_directories[parent] = destination
            destination_name = f"{index:04d}.original"
        else:
            destination, destination_name = current.parent, current.name
        _check_ancestors(WindowsProjectReader(files, project.root), scope)
        if update:
            assert atomic is not None and current.version is not None
            assert current.digest is not None and source.digest is not None
            try:
                exchanged = atomic.exchange(
                    WindowsReplaceSource(
                        current.parent, current.name, current.version, current.digest
                    ),
                    WindowsReplaceSource(source.parent, source.name, source.version, source.digest),
                    destination,
                    destination_name,
                )
            except (WindowsReplaceConflict, WindowsReplaceUnsupported) as exc:
                raise RollbackRejected(str(exc)) from None
        else:
            assert source.handle is not None
            try:
                files.move_file(
                    source.parent, source.handle, source.version, destination, destination_name
                )
            except FileExistsError:
                raise RollbackRejected("ROLLBACK_DESTINATION_NAME_COLLISION") from None
            moved = files.version(source.handle)
            if replace(moved, changed=source.version.changed) != source.version:
                raise RollbackRejected("ROLLBACK_MOVED_FILE_CHANGED")
            moved_observation = windows_version_observation(source.digest, moved)
    after = WindowsProjectReader(files, project.root)
    displaced_observation = None
    if exchanged is not None:
        installed, displaced = exchanged
        with (
            after.observe(change.path, verify_on_exit=True) as restored,
            after.observe(operation.slot_path(index), verify_on_exit=True) as candidate,
        ):
            if (
                restored.version is None
                or candidate.version is None
                or replace(restored.version, changed=installed.changed) != installed
                or replace(candidate.version, changed=displaced.changed) != displaced
                or restored.digest != change.restore_hash
                or candidate.digest != change.expected.content_hash
            ):
                raise RollbackRejected("ROLLBACK_POSTCONDITION_CHANGED")
            moved_observation = windows_observed_file(restored)
            displaced_observation = windows_observed_file(candidate)
        expected = (moved_observation, _ABSENT, displaced_observation)
    elif undo_create:
        assert moved_observation is not None
        expected = (_ABSENT, _ABSENT, moved_observation)
    else:
        assert moved_observation is not None
        expected = (moved_observation, _ABSENT, _ABSENT)
    if (
        _versions(
            after,
            change.path,
            change.parent_identity_hash,
            change.retained_path,
            operation.slot_path(index),
        )
        != expected
    ):
        raise RollbackRejected("ROLLBACK_POSTCONDITION_CHANGED")
    _check_ancestors(after, scope)
    if displaced_observation is None:
        operations.file_restored(key, moved=moved_observation)
    else:
        operations.file_restored(key, moved=moved_observation, displaced=displaced_observation)
    return expected


def _check_ancestors(reader: WindowsProjectReader, scope: RollbackScope) -> None:
    if any(
        not item.matches_plan for item in observe_windows_ancestors(reader, scope.ancestor_counters)
    ):
        raise RollbackRejected("ROLLBACK_ANCESTOR_COUNTER_CHANGED")


def perform_windows_rollback(
    operation: RollbackOperation, operations: RollbackOperations, project: WindowsProjectReader
) -> None:
    plan, key = operation.plan, operation.rollback_id
    scope = plan.scope
    atomic = None
    if any(change.operation == "update" for change in plan.changes):
        try:
            atomic = WindowsAtomicReplace(project.files)
            atomic.require(project.root)
        except WindowsReplaceUnsupported:
            raise RollbackRejected("ROLLBACK_WINDOWS_REPLACEMENT_UNSUPPORTED") from None
    results: dict[int, tuple[str, WindowsVersions]] = {}
    private_directories: dict[str, int] = {}
    for index in range(len(plan.changes)):
        with project.observe(operation.slot_path(index), verify_on_exit=True) as slot:
            if slot.parent_version is not None:
                raise RollbackRejected("ROLLBACK_SLOT_ALREADY_EXISTS")
    operations.begin(key)
    with ExitStack() as slots:
        for index, change in enumerate(plan.changes):
            if operations.cancel_at_boundary(key):
                return
            versions = _move_one(
                operation,
                operations,
                project,
                change,
                scope[change.source_index],
                index,
                slots,
                private_directories,
                atomic,
            )
            results[change.source_index] = (operation.slot_path(index), versions)
        if operations.cancel_at_boundary(key):
            return
        final = WindowsProjectReader(project.files, project.root)
        for entry in scope:
            result = results.get(entry.source_index)
            counter, expected = (
                result if result is not None else (None, (entry.current, entry.original, None))
            )
            if (
                _versions(
                    final, entry.path, entry.parent_identity_hash, entry.original_path, counter
                )
                != expected
            ):
                raise RollbackRejected("ROLLBACK_FINAL_STATE_CHANGED")
            _check_ancestors(final, entry)
        if final.identity_hash() != plan.source.plan.project_identity_hash:
            raise RollbackRejected("ROLLBACK_FINAL_STATE_CHANGED")
        operations.finish(key, "ROLLED_BACK")
