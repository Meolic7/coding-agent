"""Preview desktop-owned runs and use the runtime's export checks for manual retries."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from coding_harness.runtime.docker_client import DockerCLI, DockerOutput, DockerRPCError
from coding_harness.runtime.export_cleanup import (
    UNVERIFIED,
    Retention,
    export_policy,
    retire_exported_volume,
    verify_export,
)
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore


def retention(state: Path, run_ids: set[str]) -> dict[str, Retention]:
    """Only absent records may fall through to a separate benchmark ownership check."""
    path = state / "state.sqlite3"
    result: dict[str, Retention] = {}
    try:
        path.lstat()
    except FileNotFoundError:
        return result
    with closing(SQLiteStore.read_only(path)) as store:
        for rid in run_ids:
            try:
                run = store.read_run(rid)
            except KeyError:
                continue
            except (ValueError, TypeError):
                result[rid] = UNVERIFIED
                continue
            result[rid] = UNVERIFIED
            if rid == run.run_id and re.fullmatch(r"run_[a-f0-9]{32}", rid):
                try:
                    events = store.events(rid)
                    policy = export_policy(store, run, events)
                    if policy.volume:
                        try:
                            verify_export(
                                state / "runs" / rid,
                                events,
                                store.read_session(run.session_id).project_id,
                            )
                        except (OSError, ValueError, KeyError, TypeError):
                            policy = Retention(
                                True, False, "补丁或快照不完整，保留工作卷", policy.attempt
                            )
                    result[rid] = policy
                except (OSError, ValueError, KeyError, TypeError):
                    pass
    return result


class _LocalCLI(DockerCLI):
    """Pin the engine selected during inventory, even if the active context changes."""

    def __init__(self, endpoint: str) -> None:
        super().__init__()
        self.endpoint = endpoint

    async def call(
        self,
        arguments: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 10,
        limit: int = 1 << 20,
    ) -> DockerOutput:
        return await super().call(
            ["--host", self.endpoint, *arguments],
            input_bytes=input_bytes,
            timeout_seconds=timeout_seconds,
            limit=limit,
        )


async def retire_volume(state: Path, run_id: str, endpoint: str) -> bool:
    """An explicit retry uses the exact same lock, checks and receipts as new executions."""
    db = state / "state.sqlite3"
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id) or not db.is_file():
        return False
    try:
        with run_lock(state / "locks", run_id), closing(SQLiteStore(db)) as store:
            return await retire_exported_volume(
                store, _LocalCLI(endpoint), state / "runs" / run_id, run_id
            )
    except (OSError, TypeError, KeyError, ValueError, sqlite3.Error, DockerRPCError):
        return False
