"""Explicit scripted batches over a complete immutable local registration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from filelock import FileLock
from pydantic import Field, field_validator, model_validator

from coding_harness.bootstrap import build_docker_run, validate_run_preflight
from coding_harness.config import Config, SandboxConfig
from coding_harness.contracts.registry import RegisteredPlan, TrialReference
from coding_harness.contracts.reporting import Digest, EvaluationReport
from coding_harness.contracts.types import Contract, Run, RunStatus, content_hash, new_id
from coding_harness.evaluation.candidates import CandidateRejected
from coding_harness.evaluation.catalog import FixtureBundle
from coding_harness.evaluation.docker_grader import DockerGrader
from coding_harness.evaluation.files import EvaluationDirectory, parse_control_json
from coding_harness.evaluation.reporting import summarize_registered_plan, validate_plan_fixtures
from coding_harness.evaluation.sources import load_agent_candidate
from coding_harness.models.scripts import ScriptDefinition
from coding_harness.runtime.docker_client import DockerCLI, DockerTransport
from coding_harness.runtime.docker_plan import SandboxUnavailable, create_plan
from coding_harness.runtime.docker_workspace import DockerWorkspace
from coding_harness.runtime.doctor import DockerReport, docker_report
from coding_harness.state.locks import run_lock
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.state.trials import RegistryRejected, TrialRegistry


class BatchRejected(ValueError):
    """Fixed input error codes; no arbitrary exception or file contents."""


type Role = Literal["agent", "grader"]


class ScriptedTrialInput(Contract):
    trial_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    task: str = Field(min_length=1, max_length=65536)
    config: Config
    script: ScriptDefinition

    @field_validator("script", mode="before")
    @classmethod
    def strict_script_version(cls, value: object) -> object:
        if (
            isinstance(value, dict)
            and "schema_version" in value
            and type(value["schema_version"]) is not int
        ):
            raise ValueError("Script version must be an integer")
        return value

    @model_validator(mode="after")
    def bounded_data(self) -> ScriptedTrialInput:
        if type(self.script.schema_version) is not int:
            raise ValueError("Script version must be an integer")
        if not self.task.strip() or len(self.task.encode()) > 65536:
            raise ValueError("Task byte limit exceeded")
        if len(self.script.model_dump_json().encode()) > 1024 * 1024:
            raise ValueError("Script byte limit exceeded")
        return self


class ScriptedBatch(Contract):
    schema_version: Literal[1] = 1
    provider: Literal["scripted"] = "scripted"
    plan_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    registered_plan_hash: Digest
    inputs: list[ScriptedTrialInput] = Field(min_length=1, max_length=1000)

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Batch version must be an integer")
        return value

    @model_validator(mode="after")
    def unique_inputs(self) -> ScriptedBatch:
        if len({item.trial_id for item in self.inputs}) != len(self.inputs):
            raise ValueError("Input trial IDs must be unique")
        return self

    @property
    def manifest_hash(self) -> str:
        return content_hash(self.model_dump_json())


class BatchBlocker(Contract):
    role: Literal["agent", "grader"]
    trial_ids: list[str]
    sandbox_hash: Digest
    error_code: str
    capabilities: list[str] = Field(default_factory=list)


class BatchItem(Contract):
    trial_id: str
    disposition: Literal[
        "NOT_STARTED", "EXISTING", "EXECUTED", "SOURCE_UNAVAILABLE", "ATTENTION", "WAITING_APPROVAL"
    ] = "NOT_STARTED"
    agent_run_id: str | None = None
    grading_run_id: str | None = None
    error_code: str | None = None


class BatchResult(Contract):
    status: Literal["FINISHED", "BLOCKED_ENVIRONMENT", "ATTENTION", "WAITING_APPROVAL"]
    provider: Literal["scripted"] = "scripted"
    manifest_hash: Digest
    items: list[BatchItem]
    allocated_agent_run_ids: list[str]
    allocated_grading_run_ids: list[str]
    blockers: list[BatchBlocker] = Field(default_factory=list)
    report: EvaluationReport
    live_model_requests: Literal[0] = 0


@dataclass(frozen=True)
class PreparedBatch:
    definition: ScriptedBatch
    record: RegisteredPlan
    fixtures: Path
    state_dir: Path
    bundles: dict[str, FixtureBundle]


def load_batch(directory: Path) -> ScriptedBatch:
    try:
        with EvaluationDirectory(directory) as control:
            raw = control.read_relative("inputs.json", 8 << 20)
        parse_control_json(raw)
        # JSON-mode strict validation preserves enum parsing without permitting Python coercion.
        return ScriptedBatch.model_validate_json(raw)
    except (OSError, ValueError, RecursionError):
        raise BatchRejected("BATCH_INPUT_INVALID") from None


def prepare_batch(definition: ScriptedBatch, fixtures: Path, state_dir: Path) -> PreparedBatch:
    definition = ScriptedBatch.model_validate_json(definition.model_dump_json())
    record, root, bundles = validate_batch_registration(
        definition.plan_id,
        definition.registered_plan_hash,
        {
            item.trial_id: (
                item.config,
                item.task,
                content_hash(f"scripted:{item.script.digest}:{item.config.revision}"),
            )
            for item in definition.inputs
        },
        fixtures,
        state_dir,
    )
    return PreparedBatch(definition, record, root, state_dir, bundles)


def validate_batch_registration(
    plan_id: str,
    registered_plan_hash: str,
    inputs: Mapping[str, tuple[Config, str, str]],
    fixtures: Path,
    state_dir: Path,
) -> tuple[RegisteredPlan, Path, dict[str, FixtureBundle]]:
    """Check the entire fixed denominator with read-only control state for either provider."""
    root, control = fixtures.resolve(strict=True), state_dir.resolve()
    if root.is_relative_to(control) or control.is_relative_to(root):
        raise BatchRejected("BATCH_CONTROL_DIRECTORY_OVERLAP")
    store = SQLiteStore.read_only(state_dir / "state.sqlite3")
    try:
        registry = TrialRegistry(store)
        record = registry.record(plan_id)
        registry.bindings(plan_id)
        if registered_plan_hash != record.plan_hash:
            raise BatchRejected("BATCH_REGISTRATION_MISMATCH")
        if set(inputs) != {slot.trial_id for slot in record.plan.trials}:
            raise BatchRejected("BATCH_REQUIRES_ALL_REGISTERED_TRIALS")
        for slot in record.plan.trials:
            config, task, model_hash = inputs[slot.trial_id]
            if config.memory is not None:
                raise BatchRejected("EVALUATION_MEMORY_DISABLED")
            if (
                config.revision != slot.expected_config_revision
                or model_hash != slot.expected_model_config_hash
                or content_hash(task) != slot.expected_task_hash
                or content_hash(config.run.model_dump_json()) != slot.expected_budget_hash
                or config.policy_revision != slot.expected_policy_revision
            ):
                raise BatchRejected("BATCH_TRIAL_CONFIGURATION_MISMATCH")
        bundles = validate_plan_fixtures(record.plan, root)
        if record.baseline_hashes != {
            key: b.manifest.baseline_manifest_hash for key, b in bundles.items()
        }:
            raise BatchRejected("BATCH_BASELINE_MISMATCH")
        return record, root, bundles
    finally:
        store.close()


def inspect_batch(prepared: PreparedBatch) -> dict[str, object]:
    return {
        "status": "BATCH_VALIDATED_NOT_EXECUTED",
        "plan_id": prepared.definition.plan_id,
        "registered_plan_hash": prepared.record.plan_hash,
        "manifest_hash": prepared.definition.manifest_hash,
        "trials": [
            {
                "trial_id": slot.trial_id,
                "fixture_id": slot.fixture_id,
                "config_revision": slot.expected_config_revision,
                "model_config_hash": slot.expected_model_config_hash,
            }
            for slot in prepared.record.plan.trials
        ],
        "runs_allocated": 0,
        "live_model_requests": 0,
    }


class ScriptedBatchRunner:
    def __init__(
        self,
        prepared: PreparedBatch,
        *,
        probe: Callable[[SandboxConfig], DockerReport] = docker_report,
        client_factory: Callable[[TrialReference, Literal["agent", "grader"]], DockerTransport]
        | None = None,
    ) -> None:
        self.prepared, self.probe, self.client_factory = prepared, probe, client_factory
        self.agent_ids: list[str] = []
        self.grading_ids: list[str] = []
        self.active_run_id: str | None = None
        self.started = False
        self.items = [BatchItem(trial_id=slot.trial_id) for slot in prepared.record.plan.trials]

    def _client(
        self, reference: TrialReference, role: Literal["agent", "grader"]
    ) -> DockerTransport:
        return self.client_factory(reference, role) if self.client_factory else DockerCLI()

    def _result(
        self,
        status: Literal["FINISHED", "BLOCKED_ENVIRONMENT", "ATTENTION", "WAITING_APPROVAL"],
        blockers: list[BatchBlocker] | None = None,
    ) -> BatchResult:
        return BatchResult(
            status=status,
            manifest_hash=self.prepared.definition.manifest_hash,
            items=self.items,
            allocated_agent_run_ids=self.agent_ids,
            allocated_grading_run_ids=self.grading_ids,
            blockers=blockers or [],
            report=summarize_registered_plan(
                self.prepared.definition.plan_id, self.prepared.fixtures, self.prepared.state_dir
            ),
        )

    @staticmethod
    def _attention(run: Run) -> str | None:
        if run.status == RunStatus.WAITING_APPROVAL:
            return "WAITING_APPROVAL"
        if run.cancel_requested or run.status == RunStatus.CANCELLED:
            return "CANCELLATION_REQUIRES_ATTENTION"
        if (
            run.status in {RunStatus.CREATED, RunStatus.RUNNING, RunStatus.RECOVERY_REQUIRED}
            or run.cleanup_status == "INCOMPLETE"
        ):
            return "EXISTING_EXECUTION_REQUIRES_ATTENTION"
        return None

    def _existing_attention(self, store: SQLiteStore) -> bool:
        bindings = TrialRegistry(store).bindings(self.prepared.definition.plan_id)
        for binding in bindings:
            reason = self._attention(store.read_run(binding.run_id))
            if reason is not None:
                index = next(
                    i
                    for i, item in enumerate(self.items)
                    if item.trial_id == binding.reference.trial_id
                )
                self.items[index] = self.items[index].model_copy(
                    update={
                        "agent_run_id"
                        if binding.role == "agent"
                        else "grading_run_id": binding.run_id,
                        "disposition": "WAITING_APPROVAL"
                        if reason == "WAITING_APPROVAL"
                        else "ATTENTION",
                        "error_code": reason,
                    }
                )
                self.active_run_id = binding.run_id
                return True
        return False

    async def _preflight(self) -> tuple[dict[tuple[str, str], DockerReport], list[BatchBlocker]]:
        grouped: dict[tuple[Role, str, str], tuple[SandboxConfig, list[str]]] = {}
        inputs = {item.trial_id: item for item in self.prepared.definition.inputs}
        for slot in self.prepared.record.plan.trials:
            item = inputs[slot.trial_id]
            grading_image = self.prepared.bundles[slot.fixture_id].manifest.image_ref
            profiles: list[tuple[Role, SandboxConfig, str]] = [
                ("agent", item.config.sandbox, slot.expected_agent_image_id),
                (
                    "grader",
                    item.config.sandbox.model_copy(update={"image": grading_image}),
                    grading_image,
                ),
            ]
            for role, sandbox, image in profiles:
                key = (role, sandbox.model_dump_json(), image)
                if key not in grouped:
                    grouped[key] = (sandbox, [])
                grouped[key][1].append(slot.trial_id)
        reports: dict[tuple[str, str], DockerReport] = {}
        blockers = []
        for (role, raw, image), (sandbox, ids) in grouped.items():
            report: DockerReport | None = None
            code: str | None = None
            try:
                async with asyncio.timeout(30):
                    report = await asyncio.to_thread(self.probe, sandbox)
                if report.image_id != image:
                    raise SandboxUnavailable("BATCH_IMAGE_BINDING_MISMATCH")
                for trial_id in ids:
                    if role == "agent":
                        validate_run_preflight(inputs[trial_id].config, report)
                    else:
                        create_plan(sandbox, report, new_id("run"), new_id("attempt"), ["true"])
                    reports[(trial_id, role)] = report
            except SandboxUnavailable as exc:
                code = str(exc)
            except (Exception, asyncio.CancelledError) as exc:
                if isinstance(exc, asyncio.CancelledError):
                    raise
                code = "BATCH_PREFLIGHT_UNAVAILABLE"
            if code is not None:
                blockers.append(
                    BatchBlocker(
                        role=role,
                        trial_ids=ids,
                        sandbox_hash=content_hash(raw),
                        error_code=code,
                        capabilities=report.blockers if report else [],
                    )
                )
        return reports, blockers

    async def _quiescent(
        self,
        store: SQLiteStore,
        run_id: str,
        client: DockerTransport,
        workspace: DockerWorkspace | None = None,
    ) -> None:
        if workspace is not None and (
            workspace.control_uncertain
            or any(
                manager.uncertain_launches or manager.active or manager.identities
                for manager in (workspace.runner, workspace.exporter)
            )
        ):
            raise BatchRejected("BATCH_EXECUTION_UNSETTLED")
        if any(e.kind == "artifact.export_failed" for e in store.events(run_id)):
            raise BatchRejected("BATCH_EXPORT_REQUIRES_ATTENTION")
        result = await client.call(
            [
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"label=com.coding-harness.run={run_id}",
                "--format",
                "{{.ID}}",
            ],
            limit=16384,
        )
        if result.returncode or result.truncated or result.stdout.strip():
            raise BatchRejected("BATCH_EXECUTION_INVENTORY_NOT_EMPTY")

    async def run(self) -> BatchResult:
        if self.started:
            raise BatchRejected("BATCH_RUNNER_ALREADY_USED")
        self.started = True
        p = self.prepared
        reader = SQLiteStore.read_only(p.state_dir / "state.sqlite3")
        try:
            if self._existing_attention(reader):
                return self._result(
                    "WAITING_APPROVAL"
                    if any(i.disposition == "WAITING_APPROVAL" for i in self.items)
                    else "ATTENTION"
                )
        finally:
            reader.close()
        reports, blockers = await self._preflight()
        if blockers:
            return self._result("BLOCKED_ENVIRONMENT", blockers)
        lock_dir = p.state_dir / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(
            lock_dir / f"evaluation-{content_hash(p.definition.plan_id)}.lock", timeout=0
        ):
            store = SQLiteStore(p.state_dir / "state.sqlite3")
            try:
                if TrialRegistry(store).record(p.definition.plan_id) != p.record:
                    raise BatchRejected("BATCH_REGISTRATION_CHANGED")
                if self._existing_attention(store):
                    return self._result(
                        "WAITING_APPROVAL"
                        if any(i.disposition == "WAITING_APPROVAL" for i in self.items)
                        else "ATTENTION"
                    )
                inputs = {item.trial_id: item for item in p.definition.inputs}
                for index, slot in enumerate(p.record.plan.trials):
                    reference = TrialReference(plan_id=p.definition.plan_id, trial_id=slot.trial_id)
                    bindings = {
                        b.role: b.run_id
                        for b in TrialRegistry(store).bindings(p.definition.plan_id)
                        if b.reference == reference
                    }
                    item = inputs[slot.trial_id]
                    self.items[index] = BatchItem(
                        trial_id=slot.trial_id,
                        agent_run_id=bindings.get("agent"),
                        grading_run_id=bindings.get("grader"),
                    )
                    workspace: DockerWorkspace | None = None
                    client = self._client(reference, "agent")
                    try:
                        if "agent" not in bindings:

                            def remember_agent(run_id: str, item_index: int = index) -> None:
                                self.agent_ids.append(run_id)
                                self.active_run_id = run_id
                                self.items[item_index] = self.items[item_index].model_copy(
                                    update={"agent_run_id": run_id}
                                )

                            application, run, workspace = build_docker_run(
                                p.state_dir,
                                item.config,
                                item.script,
                                p.fixtures / slot.fixture_id / "agent_visible",
                                item.task,
                                lambda _: None,
                                store,
                                reports[(slot.trial_id, "agent")],
                                client=client,
                                trial=reference,
                                on_created=remember_agent,
                            )
                            store.event(
                                run.run_id,
                                "evaluation.batch_input",
                                {
                                    "manifest_hash": p.definition.manifest_hash,
                                    "registered_record_hash": p.record.record_hash,
                                },
                            )
                            await application.execute(run.run_id)
                            bindings["agent"] = run.run_id
                        run_id = bindings["agent"]
                        self.active_run_id = run_id
                        reason = self._attention(store.read_run(run_id))
                        if reason is not None:
                            self.items[index] = self.items[index].model_copy(
                                update={
                                    "disposition": "WAITING_APPROVAL"
                                    if reason == "WAITING_APPROVAL"
                                    else "ATTENTION",
                                    "error_code": reason,
                                }
                            )
                            return self._result(
                                "WAITING_APPROVAL" if reason == "WAITING_APPROVAL" else "ATTENTION"
                            )
                        if "grader" in bindings:
                            self.items[index] = self.items[index].model_copy(
                                update={"disposition": "EXISTING"}
                            )
                            continue
                        with run_lock(p.state_dir / "locks", run_id):
                            await self._quiescent(store, run_id, client, workspace)
                            try:
                                candidate, source = load_agent_candidate(
                                    p.bundles[slot.fixture_id], p.state_dir, store, run_id
                                )
                            except CandidateRejected as exc:
                                self.items[index] = self.items[index].model_copy(
                                    update={
                                        "disposition": "SOURCE_UNAVAILABLE",
                                        "error_code": str(exc),
                                    }
                                )
                                continue

                            def remember_grader(created: str, item_index: int = index) -> None:
                                self.grading_ids.append(created)
                                self.active_run_id = created
                                self.items[item_index] = self.items[item_index].model_copy(
                                    update={"grading_run_id": created}
                                )

                            grader_client = self._client(reference, "grader")
                            sandbox = item.config.sandbox.model_copy(
                                update={"image": p.bundles[slot.fixture_id].manifest.image_ref}
                            )
                            grade = await DockerGrader(
                                p.state_dir,
                                sandbox,
                                reports[(slot.trial_id, "grader")],
                                store,
                                client=grader_client,
                                on_created=remember_grader,
                                trial=reference,
                            ).evaluate(
                                p.bundles[slot.fixture_id], candidate, "candidate", source=source
                            )
                            if self._attention(store.read_run(grade.run_id)) is not None:
                                raise BatchRejected("BATCH_GRADING_REQUIRES_ATTENTION")
                            await self._quiescent(store, grade.run_id, grader_client)
                        self.items[index] = self.items[index].model_copy(
                            update={"disposition": "EXECUTED"}
                        )
                    except Exception as exc:
                        code = (
                            str(exc)
                            if isinstance(exc, (BatchRejected, RegistryRejected))
                            else "BATCH_EXECUTION_UNCONFIRMED"
                        )
                        self.items[index] = self.items[index].model_copy(
                            update={"disposition": "ATTENTION", "error_code": code}
                        )
                        return self._result("ATTENTION")
                self.active_run_id = None
                return self._result("FINISHED")
            finally:
                store.close()
