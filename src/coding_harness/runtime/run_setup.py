"""Immutable public assembly metadata; credentials and endpoint plaintext are never persisted."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from coding_harness import __version__
from coding_harness.config import Config
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    Contract,
    ModelBudgetProfile,
    Run,
    ToolDefinition,
    content_hash,
    new_id,
)
from coding_harness.contracts.workspace import WorkspaceLimits, WorkspaceSnapshot
from coding_harness.evaluation.candidates import manifest_hash
from coding_harness.evaluation.files import (
    EvaluationDirectory,
    parse_control_json,
    write_new_control_file,
)
from coding_harness.models.openai_compatible import system_prompt
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.dependency_images import desktop_enabled
from coding_harness.runtime.workspaces import PathInventory, excluded
from coding_harness.tools.schema import definitions, relative_path


class SetupRejected(ValueError):
    """Fixed codes only; never return file contents or exception strings."""


def setup_tools(
    *,
    desktop_checks: bool,
    request_dependency: bool,
    investigations: bool,
    planning: bool,
    config: Config | None,
    include_write_hash: bool = True,
    symbol_search: bool = True,
) -> list[ToolDefinition]:
    return definitions(
        visual_tools=config.visual.tools if config and config.visual else (),
        vision=bool(config and config.visual and config.visual.review != "off"),
        desktop_checks=desktop_checks,
        request_dependency=request_dependency,
        investigations=investigations,
        include_write_hash=include_write_hash,
        symbol_search=symbol_search,
        planning=planning,
        code_intelligence=bool(config and config.code_intelligence),
        read_only_ptc=bool(config and config.read_only_ptc),
        subagents=bool(config and config.subagents and config.model),
        persistent_shell=bool(config and config.sandbox.persistent_shell),
        background_processes=bool(config and config.sandbox.background_processes),
        command_timeout_limit=config.sandbox.command_timeout_seconds if config else 60,
    )


def _prompt_hash(config: Config, request_dependency: bool) -> str:
    # Existing setups pinned the base prompt without optional tool notes.
    if not request_dependency and not config.visual:
        return content_hash(system_prompt(config.model))
    tools = setup_tools(
        desktop_checks=request_dependency,
        request_dependency=request_dependency,
        investigations=config.parallel_investigation,
        planning=config.planning_enabled,
        config=config,
    )
    return content_hash(system_prompt(config.model, tools))


def tool_schema_hash(
    *,
    desktop_checks: bool = False,
    request_dependency: bool = False,
    investigations: bool = False,
    include_write_hash: bool = True,
    symbol_search: bool = True,
    planning: bool = False,
    config: Config | None = None,
) -> str:
    return content_hash(
        json.dumps(
            [
                tool.model_dump(mode="json")
                for tool in setup_tools(
                    desktop_checks=desktop_checks,
                    request_dependency=request_dependency,
                    investigations=investigations,
                    include_write_hash=include_write_hash,
                    symbol_search=symbol_search,
                    planning=planning,
                    config=config,
                )
            ],
            sort_keys=True,
        )
    )


def matches_tool_schema(
    digest: str,
    *,
    desktop_checks: bool,
    request_dependency: bool = False,
    investigations: bool,
    planning: bool = False,
    config: Config | None = None,
) -> bool:
    # Older setups pinned the same schemas with the read-only version binding description.
    return any(
        digest
        == tool_schema_hash(
            desktop_checks=desktop_checks,
            request_dependency=request_dependency,
            investigations=investigations,
            include_write_hash=include_writes,
            symbol_search=symbols,
            planning=planning,
            config=profile,
        )
        for profile in (
            (config, None)
            if config
            and not config.subagents
            and not config.code_intelligence
            and not config.read_only_ptc
            and not config.sandbox.persistent_shell
            and not config.sandbox.background_processes
            and config.sandbox.command_timeout_seconds != 60
            else (config,)
        )
        for include_writes, symbols in ((True, True), (True, False), (False, False))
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
    provider: Literal["scripted", "anthropic", "openai_compatible"]
    model_config_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    script_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    model_profile: ModelBudgetProfile | None = None
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    policy_revision: str
    system_prompt_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    tool_schema_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_dependency: bool = Field(default=False, exclude_if=lambda v: not v)
    package_version: str

    @model_validator(mode="after")
    def valid_provider(self) -> RunSetup:
        if self.request_dependency and (
            self.provider == "scripted" or self.config.policy.profile == "plan_only"
        ):
            raise ValueError("Dependency requests require a writable live desktop run")
        if self.provider == "scripted":
            if self.script_hash is None or self.model_profile is not None:
                raise ValueError("Scripted setup requires only its script identity")
        elif (
            self.model_profile is None
            or self.script_hash is not None
            or self.config.model is None
            or self.provider != self.config.model.provider
            or self.provider != self.model_profile.provider
        ):
            raise ValueError("Live setup requires only its public model profile")
        return self


def save_setup(
    store: StateStore,
    state_dir: Path,
    run: Run,
    config: Config,
    image_id: str,
    provider: Literal["scripted", "anthropic", "openai_compatible"],
    *,
    script_hash: str | None = None,
    model_profile: ModelBudgetProfile | None = None,
    request_dependency: bool = False,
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
        system_prompt_hash=_prompt_hash(config, request_dependency),
        request_dependency=request_dependency,
        tool_schema_hash=tool_schema_hash(
            request_dependency=request_dependency,
            planning=config.planning_enabled,
            config=config,
            desktop_checks=desktop_enabled() and provider in {"openai_compatible", "anthropic"},
            investigations=config.parallel_investigation
            and provider in {"openai_compatible", "anthropic"},
        ),
        package_version=__version__,
    )
    raw = setup.model_dump_json().encode()
    if len(raw) > 2 * 1024 * 1024:
        raise SetupRejected("RUN_SETUP_SIZE_LIMIT")
    write_new_control_file(state_dir / run.run_id / "run-setup.json", raw)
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
            or setup.system_prompt_hash != _prompt_hash(setup.config, setup.request_dependency)
            or not any(
                matches_tool_schema(
                    setup.tool_schema_hash,
                    desktop_checks=checks,
                    request_dependency=setup.request_dependency,
                    planning=setup.config.planning_enabled,
                    config=setup.config,
                    investigations=setup.config.parallel_investigation
                    and setup.provider in {"openai_compatible", "anthropic"},
                )
                for checks in ((True,) if setup.request_dependency else (False, True))
            )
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
            ExitStack() as copying,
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
            copy_target = None
            if destination is not None:
                destination.mkdir(mode=0o700)
                blob_dir = destination / "blobs"
                blob_dir.mkdir(mode=0o700)
                copy_target = copying.enter_context(EvaluationDirectory(blob_dir))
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
                if copy_target is not None and entry.content_hash not in copied:
                    copy_target.write_new(entry.content_hash, data, durable=False)
                    copied.add(entry.content_hash)
            if destination is not None:
                snapshot = snapshot.model_copy(update={"snapshot_id": new_id("snapshot")})
                write_new_control_file(
                    destination / "manifest.json",
                    snapshot.model_dump_json().encode(),
                    durable=False,
                )
            return snapshot
    except SetupRejected:
        raise
    except (OSError, ValueError, RecursionError):
        raise SetupRejected("WORKSPACE_SNAPSHOT_UNAVAILABLE") from None
