"""Immutable public assembly metadata; credentials and endpoint plaintext are never persisted."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from coding_harness import __version__
from coding_harness.config import Config
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import Contract, ModelBudgetProfile, Run, content_hash, new_id
from coding_harness.contracts.workspace import WorkspaceLimits, WorkspaceSnapshot
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json
from coding_harness.models.openai_compatible import SYSTEM_PROMPT
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.workspaces import PathInventory, excluded
from coding_harness.tools.schema import definitions, relative_path


class SetupRejected(ValueError):
    """Fixed codes only; never return file contents or exception strings."""


def tool_schema_hash() -> str:
    return content_hash(
        json.dumps([tool.model_dump(mode="json") for tool in definitions()], sort_keys=True)
    )


class RunSetup(Contract):
    schema_version: Literal["run-setup-v1"] = "run-setup-v1"
    controller_contract: Literal["approval-continuation-v1"] = "approval-continuation-v1"
    sandbox_contract: Literal["docker-tools-v2"] = "docker-tools-v2"
    run_id: str = Field(pattern=r"^run_[a-f0-9]{32}$")
    session_id: str
    project_id: str
    task_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    config: Config
    provider: Literal["scripted", "openai_compatible"]
    model_config_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    script_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    model_profile: ModelBudgetProfile | None = None
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    policy_revision: str
    system_prompt_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    tool_schema_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    package_version: str

    @model_validator(mode="after")
    def valid_provider(self) -> RunSetup:
        if self.provider == "scripted":
            if self.script_hash is None or self.model_profile is not None:
                raise ValueError("Scripted setup requires only its script identity")
        elif (
            self.model_profile is None or self.script_hash is not None or self.config.model is None
        ):
            raise ValueError("Live setup requires only its public model profile")
        return self


def save_setup(
    store: StateStore,
    state_dir: Path,
    run: Run,
    config: Config,
    image_id: str,
    provider: Literal["scripted", "openai_compatible"],
    *,
    script_hash: str | None = None,
    model_profile: ModelBudgetProfile | None = None,
) -> RunSetup:
    setup = RunSetup(
        run_id=run.run_id,
        session_id=run.session_id,
        project_id=store.read_session(run.session_id).project_id,
        task_hash=content_hash(run.task_text),
        config=config,
        provider=provider,
        model_config_hash=run.model_config_hash,
        script_hash=script_hash,
        model_profile=model_profile,
        image_id=image_id,
        policy_revision=run.policy_revision,
        system_prompt_hash=content_hash(SYSTEM_PROMPT),
        tool_schema_hash=tool_schema_hash(),
        package_version=__version__,
    )
    raw = setup.model_dump_json().encode()
    if len(raw) > 2 * 1024 * 1024:
        raise SetupRejected("RUN_SETUP_SIZE_LIMIT")
    path = state_dir / run.run_id / "run-setup.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    store.event(
        run.run_id,
        "run.setup_saved",
        {
            "setup_hash": hashlib.sha256(raw).hexdigest(),
            "provider": provider,
            "image_id": image_id,
            "config_revision": config.revision,
        },
    )
    return setup


def load_setup(store: StateStore, state_dir: Path, run_id: str) -> RunSetup:
    if not re.fullmatch(r"run_[a-f0-9]{32}", run_id):
        raise SetupRejected("RUN_ID_INVALID")
    try:
        run = store.read_run(run_id)
        with EvaluationDirectory(state_dir / run_id) as control:
            raw = control.read_file("run-setup.json", 2 * 1024 * 1024)
        setup = RunSetup.model_validate(parse_control_json(raw))
        events = store.events(run_id)
        saved = [event for event in events if event.kind == "run.setup_saved"]
        configured = [event for event in events if event.kind == "model.configured"]
        if (
            run.run_id != run_id
            or run.purpose != "agent"
            or run.execution_mode != "docker"
            or setup.run_id != run_id
            or setup.session_id != run.session_id
            or setup.project_id != store.read_session(run.session_id).project_id
            or setup.task_hash != content_hash(run.task_text)
            or setup.config.run != run.budget
            or setup.model_config_hash != run.model_config_hash
            or setup.policy_revision != run.policy_revision
            or setup.config.policy_revision != run.policy_revision
            or setup.package_version != __version__
            or setup.system_prompt_hash != content_hash(SYSTEM_PROMPT)
            or setup.tool_schema_hash != tool_schema_hash()
            or len(saved) != 1
            or saved[0].payload.get("setup_hash") != hashlib.sha256(raw).hexdigest()
            or saved[0].payload.get("config_revision") != setup.config.revision
            or saved[0].payload.get("image_id") != setup.image_id
            or saved[0].payload.get("provider") != setup.provider
            or len(configured) != 1
            or configured[0].payload.get("provider") != setup.provider
            or configured[0].payload.get("config_revision") != setup.config.revision
        ):
            raise SetupRejected("RUN_SETUP_BINDING_MISMATCH")
        if setup.provider == "scripted":
            if (
                configured[0].payload.get("script_hash") != setup.script_hash
                or content_hash(f"scripted:{setup.script_hash}:{setup.config.revision}")
                != run.model_config_hash
            ):
                raise SetupRejected("RUN_SETUP_MODEL_MISMATCH")
        elif (
            setup.model_profile is None
            or setup.model_profile.identity_hash != run.model_config_hash
            or configured[0].payload.get("profile_hash") != run.model_config_hash
            or setup.model_profile.price != setup.config.pricing
        ):
            raise SetupRejected("RUN_SETUP_MODEL_MISMATCH")
        return setup
    except SetupRejected:
        raise
    except (OSError, ValueError, KeyError, RecursionError):
        raise SetupRejected("RUN_SETUP_UNAVAILABLE") from None


def load_saved_script(state_dir: Path, setup: RunSetup, turns: int) -> ScriptDefinition:
    try:
        with EvaluationDirectory(state_dir / setup.run_id) as control:
            raw = control.read_file("run-script.json", 1024 * 1024)
        parse_control_json(raw)
        script = ScriptDefinition.model_validate_json(raw)
        if script.digest != setup.script_hash or not 0 <= turns <= len(script.turns):
            raise SetupRejected("RUN_SCRIPT_BINDING_MISMATCH")
        return script
    except SetupRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise SetupRejected("RUN_SCRIPT_UNAVAILABLE") from None


def validate_snapshot(
    root: Path,
    project_id: str,
    snapshot_id: object,
    expected_manifest: object,
    *,
    destination: Path | None = None,
    expected_snapshot_hash: str | None = None,
) -> WorkspaceSnapshot:
    """Verify bounded control bytes and optionally copy them into a new private snapshot."""
    try:
        limits = WorkspaceLimits()
        with (
            EvaluationDirectory(root) as control,
            EvaluationDirectory(root / "blobs") as blobs,
        ):
            snapshot = WorkspaceSnapshot.model_validate(control.read_json("manifest.json", 8 << 20))
            if (
                snapshot.schema_version != 1
                or snapshot.snapshot_id != snapshot_id
                or snapshot.manifest_hash != expected_manifest
                or content_hash(snapshot.source_root_ref) != project_id
                or snapshot.manifest_hash != manifest_hash([f.model_dump() for f in snapshot.files])
            ):
                raise SetupRejected("WORKSPACE_SNAPSHOT_BINDING_MISMATCH")
            if destination is not None and expected_snapshot_hash != content_hash(
                snapshot.model_dump_json()
            ):
                raise SetupRejected("WORKSPACE_CHECKPOINT_CHANGED")
            if (
                len(snapshot.files) + len(snapshot.exclusions) > limits.max_entries
                or sum(f.size for f in snapshot.files) > limits.max_total_bytes
            ):
                raise SetupRejected("WORKSPACE_SNAPSHOT_SIZE_LIMIT")
            inventory = PathInventory()
            seen: set[str] = set()
            copied: set[str] = set()
            if destination is not None:
                destination.mkdir(mode=0o700)
                (destination / "blobs").mkdir(mode=0o700)
            for entry in snapshot.files:
                if (
                    relative_path(entry.path) != entry.path
                    or excluded(entry.path)
                    or entry.path in seen
                    or entry.size > limits.max_file_bytes
                ):
                    raise SetupRejected("WORKSPACE_SNAPSHOT_ENTRY_INVALID")
                inventory.register(entry.path, False)
                seen.add(entry.path)
                data = blobs.read(entry.content_hash, entry.size)
                if (
                    len(data) != entry.size
                    or hashlib.sha256(data).hexdigest() != entry.content_hash
                ):
                    raise SetupRejected("WORKSPACE_SNAPSHOT_BLOB_MISMATCH")
                if destination is not None and entry.content_hash not in copied:
                    _write_snapshot_copy(destination / "blobs" / entry.content_hash, data)
                    copied.add(entry.content_hash)
            if destination is not None:
                snapshot = snapshot.model_copy(update={"snapshot_id": new_id("snapshot")})
                _write_snapshot_copy(
                    destination / "manifest.json", snapshot.model_dump_json().encode()
                )
            return snapshot
    except SetupRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise SetupRejected("WORKSPACE_SNAPSHOT_UNAVAILABLE") from None


def _write_snapshot_copy(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
