"""Append-only evaluation registration and fresh-run allocation in the control database."""

import json
import re
from typing import Literal

from coding_harness.contracts.registry import RegisteredPlan, TrialBinding, TrialReference
from coding_harness.contracts.reporting import TrialSlot
from coding_harness.contracts.types import (
    Budget,
    Message,
    Run,
    Session,
    content_hash,
    new_id,
    utc_now,
)
from coding_harness.state.sqlite import SQLiteStore


class RegistryRejected(ValueError):
    """Fixed codes only, without source bytes, credentials or arbitrary SQL errors."""


class TrialRegistry:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        if store._schema_versions() not in [list(range(1, last + 1)) for last in (5, 6, 7)]:
            raise RegistryRejected("TRIAL_REGISTRY_SCHEMA_REQUIRED")

    def _event(self, plan_id: str, kind: str, data: dict[str, str]) -> None:
        seq = self.store.db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM evaluation_events WHERE plan_id=?", (plan_id,)
        ).fetchone()[0]
        self.store.db.execute(
            "INSERT INTO evaluation_events VALUES(?, ?, ?, ?)",
            (plan_id, seq, kind, json.dumps(data, sort_keys=True)),
        )

    def record(self, plan_id: str) -> RegisteredPlan:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", plan_id):
            raise RegistryRejected("TRIAL_PLAN_ID_INVALID")
        row = self.store.db.execute(
            "SELECT data FROM evaluation_plans WHERE plan_id=?", (plan_id,)
        ).fetchone()
        if row is None:
            raise RegistryRejected("TRIAL_PLAN_NOT_FOUND")
        record = RegisteredPlan.model_validate_json(row[0])
        first = self.store.db.execute(
            "SELECT kind, data FROM evaluation_events WHERE plan_id=? AND seq=1", (plan_id,)
        ).fetchone()
        if record.plan.plan_id != plan_id or first != (
            "plan.registered",
            json.dumps({"record_hash": record.record_hash}, sort_keys=True),
        ):
            raise RegistryRejected("TRIAL_PLAN_AUDIT_MISMATCH")
        return record

    def register(self, record: RegisteredPlan) -> RegisteredPlan:
        record = RegisteredPlan.model_validate_json(record.model_dump_json())
        with self.store.transaction():
            exists = self.store.db.execute(
                "SELECT 1 FROM evaluation_plans WHERE plan_id=?", (record.plan.plan_id,)
            ).fetchone()
            if exists:
                current = self.record(record.plan.plan_id)
                if current.plan != record.plan or current.baseline_hashes != record.baseline_hashes:
                    raise RegistryRejected("TRIAL_PLAN_IMMUTABLE")
                return current
            # The storage adapter assigns its own wall clock inside the registration transaction.
            record = record.model_copy(update={"registered_at": utc_now()})
            self.store.db.execute(
                "INSERT INTO evaluation_plans VALUES(?, ?)",
                (record.plan.plan_id, record.model_dump_json()),
            )
            self._event(record.plan.plan_id, "plan.registered", {"record_hash": record.record_hash})
            return record

    def bindings(self, plan_id: str) -> list[TrialBinding]:
        record = self.record(plan_id)
        slots = {slot.trial_id: slot for slot in record.plan.trials}
        rows = self.store.db.execute(
            "SELECT trial_id, role, run_id, session_id, data FROM evaluation_bindings "
            "WHERE plan_id=? ORDER BY trial_id, role",
            (plan_id,),
        ).fetchall()
        result = []
        for trial_id, role, run_id, session_id, raw in rows:
            binding = TrialBinding.model_validate_json(raw)
            run = self.store.read_run(run_id)
            events = self.store.events(run_id)
            anchor = {
                "plan_id": plan_id,
                "trial_id": trial_id,
                "binding_hash": binding.binding_hash,
            }
            if (
                binding.reference != TrialReference(plan_id=plan_id, trial_id=trial_id)
                or binding.role != role
                or binding.run_id != run_id
                or binding.session_id != session_id
                or run.session_id != session_id
                or run.run_id != run_id
                or run.purpose != role
                or run.execution_mode != "docker"
                or trial_id not in slots
                or binding.registered_record_hash != record.record_hash
                or not record.registered_at <= run.created_at <= binding.allocated_at
                or self.store.read_session(session_id).session_id != session_id
                or len(events) < 2
                or events[0].kind != "run.created"
                or events[0].seq != 1
                or events[1].kind != "run.registered_trial"
                or events[1].seq != 2
                or events[1].payload != anchor
                or events[0].timestamp < binding.allocated_at
                or sum(e.kind == "run.registered_trial" for e in events) != 1
            ):
                raise RegistryRejected("TRIAL_BINDING_AUDIT_MISMATCH")
            if role == "agent":
                self._agent_matches(slots[trial_id], run)
                if binding.config_revision != slots[trial_id].expected_config_revision:
                    raise RegistryRejected("TRIAL_CONFIGURATION_PIN_MISMATCH")
            result.append(binding)
        expected = [
            ("plan.registered", json.dumps({"record_hash": record.record_hash}, sort_keys=True))
        ]
        expected.extend(
            (f"{b.role}.allocated", json.dumps({"binding_hash": b.binding_hash}, sort_keys=True))
            for b in result
        )
        history = self.store.db.execute(
            "SELECT seq, kind, data FROM evaluation_events WHERE plan_id=? ORDER BY seq", (plan_id,)
        ).fetchall()
        if (
            [row[0] for row in history] != list(range(1, len(expected) + 1))
            or history[0][1:] != expected[0]
            or sorted(row[1:] for row in history[1:]) != sorted(expected[1:])
        ):
            raise RegistryRejected("TRIAL_REGISTRY_HISTORY_MISMATCH")
        agent_trials = {b.reference.trial_id for b in result if b.role == "agent"}
        if any(b.role == "grader" and b.reference.trial_id not in agent_trials for b in result):
            raise RegistryRejected("TRIAL_SOURCE_BINDING_MISSING")
        positions = {json.loads(data).get("binding_hash"): seq for seq, _, data in history[1:]}
        agents = {b.reference.trial_id: b for b in result if b.role == "agent"}
        if any(
            b.role == "grader"
            and (
                b.allocated_at < agents[b.reference.trial_id].allocated_at
                or positions[b.binding_hash] <= positions[agents[b.reference.trial_id].binding_hash]
            )
            for b in result
        ):
            raise RegistryRejected("TRIAL_ALLOCATION_ORDER_MISMATCH")
        return result

    @staticmethod
    def _agent_matches(slot: TrialSlot, run: Run) -> None:
        if (
            run.model_config_hash != slot.expected_model_config_hash
            or content_hash(run.budget.model_dump_json()) != slot.expected_budget_hash
            or content_hash(run.task_text) != slot.expected_task_hash
            or run.policy_revision != slot.expected_policy_revision
        ):
            raise RegistryRejected("TRIAL_AGENT_CONFIGURATION_MISMATCH")

    def allocate_agent(
        self,
        reference: TrialReference,
        *,
        task: str,
        budget: Budget,
        model_hash: str,
        project_id: str,
        policy_revision: str,
        image_id: str,
        config_revision: str,
    ) -> Run:
        with self.store.transaction():
            record, slot, _ = self._available(reference, "agent")
            run = Run(
                run_id=new_id("run"),
                session_id=new_id("session"),
                task_text=task,
                budget=budget,
                model_config_hash=model_hash,
                policy_revision=policy_revision,
                execution_mode="docker",
            )
            self._agent_matches(slot, run)
            if image_id != slot.expected_agent_image_id:
                raise RegistryRejected("TRIAL_AGENT_IMAGE_MISMATCH")
            if config_revision != slot.expected_config_revision:
                raise RegistryRejected("TRIAL_CONFIGURATION_PIN_MISMATCH")
            return self._create(reference, record, run, project_id, config_revision)

    def allocate_grader(
        self,
        reference: TrialReference,
        *,
        agent_run_id: str,
        task: str,
        budget: Budget,
        model_hash: str,
        project_id: str,
    ) -> Run:
        with self.store.transaction():
            record, _, bindings = self._available(reference, "grader")
            agents = [b for b in bindings if b.reference == reference and b.role == "agent"]
            if len(agents) != 1 or agents[0].run_id != agent_run_id:
                raise RegistryRejected("TRIAL_SOURCE_BINDING_MISSING")
            run = Run(
                run_id=new_id("run"),
                session_id=new_id("session"),
                task_text=task,
                budget=budget,
                model_config_hash=model_hash,
                execution_mode="docker",
                purpose="grader",
            )
            return self._create(reference, record, run, project_id)

    def _available(
        self, reference: TrialReference, role: str
    ) -> tuple[RegisteredPlan, TrialSlot, list[TrialBinding]]:
        record = self.record(reference.plan_id)
        slots = [slot for slot in record.plan.trials if slot.trial_id == reference.trial_id]
        if len(slots) != 1:
            raise RegistryRejected("TRIAL_SLOT_NOT_FOUND")
        bindings = self.bindings(reference.plan_id)
        if any(b.reference == reference and b.role == role for b in bindings):
            raise RegistryRejected("TRIAL_SLOT_ALREADY_ALLOCATED")
        if utc_now() < record.registered_at:
            raise RegistryRejected("TRIAL_CLOCK_BEFORE_REGISTRATION")
        return record, slots[0], bindings

    def check_available(
        self, reference: TrialReference, role: Literal["agent", "grader"]
    ) -> TrialSlot:
        return self._available(reference, role)[1]

    def baseline_hash(self, reference: TrialReference) -> str:
        record = self.record(reference.plan_id)
        for slot in record.plan.trials:
            if slot.trial_id == reference.trial_id:
                return record.baseline_hashes[slot.fixture_id]
        raise RegistryRejected("TRIAL_SLOT_NOT_FOUND")

    def _create(
        self,
        reference: TrialReference,
        record: RegisteredPlan,
        run: Run,
        project_id: str,
        config_revision: str | None = None,
    ) -> Run:
        session = Session(session_id=run.session_id, project_id=project_id)
        binding = TrialBinding(
            reference=reference,
            role=run.purpose,
            run_id=run.run_id,
            session_id=run.session_id,
            registered_record_hash=record.record_hash,
            config_revision=config_revision,
        )
        if not record.registered_at <= run.created_at <= binding.allocated_at:
            raise RegistryRejected("TRIAL_CLOCK_BEFORE_RUN")
        # Fixed SQL shares the run store's transaction: no retroactive adoption of existing runs.
        self.store.db.execute(
            "INSERT INTO sessions VALUES(?, ?)", (session.session_id, session.model_dump_json())
        )
        self.store.db.execute(
            "INSERT INTO runs VALUES(?, ?, ?)", (run.run_id, run.session_id, run.model_dump_json())
        )
        self.store._message(Message(run_id=run.run_id, role="user", content=run.task_text))
        self.store.db.execute(
            "INSERT INTO evaluation_bindings VALUES(?, ?, ?, ?, ?, ?)",
            (
                reference.plan_id,
                reference.trial_id,
                run.purpose,
                run.run_id,
                run.session_id,
                binding.model_dump_json(),
            ),
        )
        self._event(
            reference.plan_id, f"{run.purpose}.allocated", {"binding_hash": binding.binding_hash}
        )
        self.store._event(run.run_id, "run.created", {"execution_mode": "docker"})
        self.store._event(
            run.run_id,
            "run.registered_trial",
            {
                "plan_id": reference.plan_id,
                "trial_id": reference.trial_id,
                "binding_hash": binding.binding_hash,
            },
        )
        return run
