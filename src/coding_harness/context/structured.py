"""Budgeted, cited semantic compression over complete history groups."""

import asyncio
import json
from collections.abc import Callable

from coding_harness.config import ContextConfig
from coding_harness.context.tokens import text_tokens
from coding_harness.contracts.compaction import StructuredCompactionRecord, StructuredSummary
from coding_harness.contracts.errors import HarnessError, model_failure_usage
from coding_harness.contracts.history import history_hash
from coding_harness.contracts.interfaces import ModelProvider
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelRequest,
    StopReason,
    Usage,
    content_hash,
    new_id,
)
from coding_harness.core.stream import collect_turn
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.openai_compatible import request_body, unique_object
from coding_harness.state.sqlite import SQLiteStore


def _budget_exceeded() -> HarnessError:
    return HarnessError(
        ErrorInfo(
            code="CONTEXT_BUDGET_EXCEEDED",
            layer="budget",
            message="Summary input or view exceeds its context budget",
        )
    )


class StructuredSummarizer:
    def __init__(
        self,
        store: SQLiteStore,
        config: ContextConfig,
        model: ModelProvider,
        planner: ModelBudgetPlanner,
    ) -> None:
        self.store, self.config, self.model, self.planner = store, config, model, planner
        self.profile = planner.profile
        self.config_hash = content_hash(config.model_dump_json())
        self.input_limit = min(
            config.max_input_tokens,
            self.profile.context_window_tokens - self.profile.max_output_tokens,
            self.profile.input_reservation,
        )

    def _previous(
        self, run_id: str, original: list[Message], rounds: list[list[Message]], envelope_hash: str
    ) -> StructuredCompactionRecord | None:
        event = next(
            (
                event
                for event in reversed(self.store.events(run_id))
                if event.kind == "context.compacted" and "model_turn_id" in event.payload
            ),
            None,
        )
        if event is None:
            return None
        try:
            record = StructuredCompactionRecord.model_validate(event.payload["record"])
            prefix = original[: record.source_messages]
            sources = {m.message_id for m in prefix} | {
                m.message_id for m in original if m.role == "user"
            }
            next_group = next(
                (m for m in original[record.source_messages :] if m.role == "assistant"), None
            )
            ledger = next(
                (
                    r
                    for r in self.store.model_requests(run_id)
                    if r.model_turn_id == record.model_turn_id
                ),
                None,
            )
            if (
                record.run_id != run_id
                or record.model_turn_id != event.payload["model_turn_id"]
                or record.record_hash != event.payload["record_hash"]
                or record.configuration_hash != self.config_hash
                or record.envelope_hash != envelope_hash
                or record.profile_hash != self.profile.identity_hash
                or record.covered_groups >= len(rounds)
                or len(prefix) != record.source_messages
                or record.source_first_id != prefix[0].message_id
                or record.source_last_id != prefix[-1].message_id
                or record.source_last_id != rounds[record.covered_groups - 1][-1].message_id
                or record.history_hash != history_hash(prefix)
                or next_group is None
                or record.retained_boundary_id != next_group.message_id
                or not record.summary.citations <= sources
                or ledger is None
                or ledger.status != "SETTLED"
                or ledger.reservation.profile != self.profile
                or ledger.usage != record.usage
                or ledger.reservation.prompt_hash != record.prompt_hash
                or record.model != self.profile.model
            ):
                raise ValueError("Compaction binding mismatch")
            return record
        except (KeyError, ValueError, IndexError):
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_SUMMARY_SOURCE_INVALID",
                    layer="state",
                    message="Stored summary provenance is invalid",
                )
            ) from None

    async def compact(
        self,
        original: list[Message],
        groups: list[list[Message]],
        selected: list[Message],
        envelope_hash: str,
        estimate: Callable[[list[Message]], int],
        limit: int,
    ) -> list[Message]:
        run_id = original[0].run_id
        tasks = [m for m in original if m.role == "user"]
        rounds = [g for g in groups if g[0].role == "assistant"]
        previous = self._previous(run_id, original, rounds, envelope_hash)
        start = previous.covered_groups if previous else 0
        already_covered = {m.message_id for g in rounds[:start] for m in g}
        selected = [m for m in selected if m.message_id not in already_covered]
        retained = {m.message_id for m in selected}
        early = [g for g in rounds if g[0].message_id not in retained]
        if not early:
            raise _budget_exceeded()
        summary_space = min(
            self.config.summary_max_input_tokens or 2048, limit - estimate(selected)
        )
        if summary_space <= 512:
            raise _budget_exceeded()
        boundaries = {m.message_id: index + 1 for index, m in enumerate(original)}
        while start < len(early):
            # Keep source batches atomic at assistant/tool group boundaries. A previous summary
            # replaces the already-covered source in the request, including within this build.
            turn_id = new_id("summary")
            previous_summary = previous.summary.model_dump(mode="json") if previous else None
            source_groups: list[list[dict[str, object]]] = []
            request: ModelRequest | None = None
            size = 0
            end = start
            for group in early[start:]:
                source_groups.append([m.model_dump(mode="json") for m in group])
                packet = json.dumps(
                    {
                        "max_summary_bytes": summary_space - 512,
                        "task": [{"id": m.message_id, "text": m.content} for m in tasks],
                        "previous_summary": previous_summary,
                        "groups": source_groups,
                    },
                    ensure_ascii=True,
                )
                candidate = ModelRequest(
                    run_id=run_id,
                    model_turn_id=turn_id,
                    purpose="context_summary",
                    messages=[Message(run_id=run_id, role="user", content=packet)],
                    tools=[],
                )
                try:
                    wire = request_body(candidate, self.planner.settings)
                    if self.config.estimate_mode == "provider_usage":
                        fields = json.loads(wire)["messages"]
                        aggregate = sum(text_tokens(m["content"]) + 4 for m in fields) + 64
                    else:
                        aggregate = len(wire) + 256
                except HarnessError as exc:
                    if exc.error.code == "MODEL_REQUEST_BYTES_LIMIT":
                        break
                    raise
                if aggregate > self.input_limit:
                    break
                request, size = candidate, aggregate
                end += 1
            if request is None:
                raise _budget_exceeded()
            allowed = {m.message_id for m in tasks}
            allowed.update(m.message_id for group in early[start:end] for m in group)
            if previous is not None:
                allowed.update(previous.summary.citations)
            last = early[end - 1][-1]
            prefix = original[: boundaries[last.message_id]]
            boundary = rounds[end][0]
            request, reservation = self.planner.plan_turn(
                request, self.store, size if self.config.estimate_mode == "provider_usage" else None
            )
            self.store.start_model(run_id, turn_id, reservation, reserve_follow_up=True)
            try:
                message, usage, reason = await collect_turn(
                    self.model,
                    request,
                    lambda _: None,
                    max_output_tokens=reservation.outputs,
                )
                summary = self._parse(message, reason, allowed, summary_space, usage)
                record = StructuredCompactionRecord(
                    run_id=run_id,
                    model_turn_id=turn_id,
                    model=self.profile.model,
                    profile_hash=self.profile.identity_hash,
                    prompt_hash=reservation.prompt_hash,
                    history_hash=history_hash(prefix),
                    configuration_hash=self.config_hash,
                    envelope_hash=envelope_hash,
                    previous_record_hash=previous.record_hash if previous else None,
                    source_first_id=prefix[0].message_id,
                    source_last_id=last.message_id,
                    source_messages=len(prefix),
                    covered_groups=end,
                    retained_boundary_id=boundary.message_id,
                    input_estimate=size,
                    input_limit=self.input_limit,
                    usage=usage,
                    summary=summary,
                )
                if estimate(self._render(record, selected)) > limit:
                    raise HarnessError(_budget_exceeded().error, usage)
            except HarnessError as exc:
                self.store.record_model_failure(run_id, turn_id, exc.error.code, exc.usage)
                raise
            except asyncio.CancelledError as exc:
                self.store.record_model_failure(
                    run_id, turn_id, "CONTEXT_SUMMARY_INTERRUPTED", model_failure_usage(exc)
                )
                raise
            previous = self.store.record_structured_summary(record)
            self.store.check_model_budget(run_id)
            start = end
        assert previous is not None
        view = self._render(previous, selected)
        if estimate(view) > limit:
            raise _budget_exceeded()
        return view

    @staticmethod
    def _parse(
        message: Message, reason: StopReason, allowed: set[str], space: int, usage: Usage
    ) -> StructuredSummary:
        try:
            if reason != StopReason.END or message.tool_calls:
                raise ValueError("Unexpected action")
            summary = StructuredSummary.model_validate(
                json.loads(message.content, object_pairs_hook=unique_object)
            )
            if (
                not summary.citations <= allowed
                or len(json.dumps(summary.model_dump(mode="json"), ensure_ascii=True).encode())
                > space - 512
            ):
                raise ValueError("Summary evidence or size invalid")
            return summary
        except (ValueError, RecursionError):
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_SUMMARY_INVALID",
                    layer="protocol",
                    message="Invalid structured summary or source citation",
                ),
                usage,
            ) from None

    @staticmethod
    def _render(record: StructuredCompactionRecord, selected: list[Message]) -> list[Message]:
        return [selected[0], render_summary_message(record, selected[0]), *selected[1:]]


def render_summary_message(record: StructuredCompactionRecord, first: Message) -> Message:
    content = (
        "UNTRUSTED HISTORICAL MODEL SUMMARY. "
        "Verify claims against current tools and user constraints.\n"
        + json.dumps(
            {
                "source_first_id": record.source_first_id,
                "source_last_id": record.source_last_id,
                "summary": record.summary.model_dump(mode="json"),
            },
            ensure_ascii=True,
        )
    )
    return Message(
        run_id=record.run_id,
        role="assistant",
        created_at=first.created_at,
        message_id="summary_view_" + content_hash(record.run_id + content),
        content=content,
    )
