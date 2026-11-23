"""Bounded context views over the original message history."""

import json
from collections.abc import Callable
from typing import Protocol

from coding_harness.config import ContextConfig
from coding_harness.context.evidence import compact_evidence
from coding_harness.context.groups import message_groups
from coding_harness.context.structured import StructuredSummarizer
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import ErrorInfo, Message, ToolDefinition, content_hash


class ContextAugmenter(Protocol):
    async def augment(
        self,
        run_id: str,
        messages: list[Message],
        estimate: Callable[[list[Message]], int],
        limit: int,
    ) -> list[Message]: ...


class BoundedHistoryContext:
    def __init__(
        self,
        store: StateStore,
        config: ContextConfig,
        tools: list[ToolDefinition],
        trusted_prompt: str,
        *,
        context_window_tokens: int | None = None,
        max_output_tokens: int = 0,
        augmenter: ContextAugmenter | None = None,
        summarizer: StructuredSummarizer | None = None,
    ) -> None:
        self.store, self.config = store, config
        self.augmenter = augmenter
        self.summarizer = summarizer
        self.limit = config.max_input_tokens
        if context_window_tokens is not None:
            self.limit = min(
                self.limit,
                context_window_tokens - max_output_tokens - config.reserve_tool_result_tokens,
            )
        if self.limit < 1:
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_RESERVE_EXCEEDS_WINDOW",
                    layer="environment",
                    message="Context reserves leave no input capacity",
                )
            )
        self.envelope = json.dumps(
            {
                "system": trusted_prompt,
                "tools": [tool.model_dump(mode="json") for tool in tools],
                # Fixed framing margin; this byte estimate is not provider-reported usage.
                "framing_margin": " " * 256,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        self.envelope_hash = content_hash(self.envelope)

    def estimate(self, messages: list[Message]) -> int:
        payload = json.dumps(
            [message.model_dump(mode="json") for message in messages],
            sort_keys=True,
            ensure_ascii=True,
        )
        return len(self.envelope.encode()) + len(payload.encode())

    def _turn_limit(self, run_id: str) -> int:
        if (
            self.config.strategy == "none"
            or getattr(self.config, "estimate_mode", None) != "provider_usage"
        ):
            return self.limit
        total = self.store.read_run(run_id).budget.max_total_tokens
        if total is None:
            return self.limit
        records = self.store.model_requests(run_id)
        if not records:
            return self.limit
        remaining = total - sum(record.accounted_tokens for record in records)
        if remaining <= 1:
            raise HarnessError(
                ErrorInfo(
                    code="MODEL_TOKEN_BUDGET", layer="budget", message="Model budget exhausted"
                )
            )
        # Only constrain the view when its input could consume the remaining run budget.
        recent_output = next(
            (
                record.usage.output_tokens
                for record in reversed(records)
                if record.usage is not None and record.usage.output_tokens is not None
            ),
            1,
        )
        output_room = max(1, min(recent_output, remaining // 4))
        return min(self.limit, remaining - output_room)

    async def build(self, run_id: str) -> list[Message]:
        limit = self._turn_limit(run_id)
        original = self.store.messages(run_id)
        groups = message_groups(original, run_id)  # Never hide unresolved older calls by pruning.
        source_hash = content_hash(
            json.dumps(
                [message.model_dump(mode="json") for message in original],
                sort_keys=True,
                ensure_ascii=True,
            )
        )
        compression = self.config.strategy in {"evidence_summary", "structured_summary"}
        summarize = compression and self.estimate(original) > limit
        if self.config.strategy == "none" or compression and not summarize:
            selected = original
        else:
            # All user constraints are protected, together with at least the latest complete round.
            protected = {index for index, group in enumerate(groups) if group[0].role == "user"}
            rounds = [index for index, group in enumerate(groups) if group[0].role != "user"]
            keep = protected | ({rounds[-1]} if rounds else set())

            def flatten(indexes: set[int]) -> list[Message]:
                return [
                    message
                    for index, group in enumerate(groups)
                    if index in indexes
                    for message in group
                ]

            selected = flatten(keep)
            recent_limit = limit
            if summarize:
                # Reserve digest space only after the user messages and latest complete group.
                reserved = min(
                    self.config.summary_max_input_tokens or 2048,
                    max(0, limit - self.estimate(selected)),
                )
                recent_limit -= reserved
            recent_count = 1 if rounds else 0
            if self.estimate(selected) <= limit:
                for index in reversed(rounds[:-1]):
                    if recent_count >= self.config.keep_recent_rounds:
                        break
                    attempt = flatten(keep | {index})
                    if self.estimate(attempt) > recent_limit:
                        break
                    keep.add(index)
                    selected = attempt
                    recent_count += 1
        estimated = self.estimate(selected)
        if estimated > limit:
            self.store.event(
                run_id,
                "context.budget_exceeded",
                {
                    "view_version": 1,
                    "strategy": self.config.strategy,
                    "configuration": self.config.model_dump(mode="json"),
                    "envelope_hash": self.envelope_hash,
                    "source_hash": source_hash,
                    "source_messages": len(original),
                    "input_estimate": estimated,
                    "input_limit": limit,
                    "estimate_source": "utf8_json_bytes_estimated",
                },
            )
            raise HarnessError(
                ErrorInfo(
                    code="CONTEXT_BUDGET_EXCEEDED",
                    layer="budget",
                    message="Selected context cannot fit the configured input budget",
                )
            )
        if summarize and self.config.strategy == "structured_summary":
            if self.summarizer is None:
                raise HarnessError(
                    ErrorInfo(
                        code="CONTEXT_SUMMARY_MODEL_REQUIRED",
                        layer="environment",
                        message="Structured summary requires a budgeted model",
                    )
                )
            selected = await self.summarizer.compact(
                original, groups, selected, self.envelope_hash, self.estimate, limit
            )
            estimated = self.estimate(selected)
        elif summarize:
            record, selected = compact_evidence(
                original, selected, self.config, self.envelope_hash, self.estimate, limit
            )
            self.store.event(
                run_id,
                "context.compacted",
                {"record_hash": record.record_hash, "record": record.model_dump(mode="json")},
            )
            estimated = self.estimate(selected)
        if self.augmenter is not None:
            selected = await self.augmenter.augment(run_id, selected, self.estimate, limit)
            message_groups(selected, run_id)
            estimated = self.estimate(selected)
            if estimated > limit:
                raise HarnessError(
                    ErrorInfo(
                        code="CONTEXT_BUDGET_EXCEEDED",
                        layer="budget",
                        message="Augmented context exceeds its input budget",
                    )
                )
        original_ids = {message.message_id for message in original}
        self.store.event(
            run_id,
            "context.view_built",
            {
                "view_version": 1,
                "strategy": self.config.strategy,
                "configuration": self.config.model_dump(mode="json"),
                "source_hash": source_hash,
                "source_messages": len(original),
                "source_first_id": original[0].message_id if original else None,
                "source_last_id": original[-1].message_id if original else None,
                "retained_message_ids": [message.message_id for message in selected],
                "dropped_messages": len(original)
                - sum(m.message_id in original_ids for m in selected),
                "derived_message_ids": [
                    m.message_id for m in selected if m.message_id not in original_ids
                ],
                "input_estimate": estimated,
                "input_limit": limit,
                "estimate_source": "utf8_json_bytes_estimated",
                "envelope_hash": self.envelope_hash,
            },
        )
        return selected
