"""Bounded context views over the original message history."""

import json
from collections.abc import Callable
from typing import Protocol

from coding_harness.config import ContextConfig
from coding_harness.context.evidence import compact_evidence
from coding_harness.context.groups import message_groups
from coding_harness.context.history import session_prefix
from coding_harness.context.structured import StructuredSummarizer
from coding_harness.context.tokens import message_tokens, metered_prefix, text_tokens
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
        save_observation: Callable[[str, str, bytes], str] | None = None,
        dynamic_tools: Callable[[], list[ToolDefinition]] | None = None,
        context_window_tokens: int | None = None,
        max_output_tokens: int = 0,
        max_input_tokens: int | None = None,
        augmenter: ContextAugmenter | None = None,
        augmenter_provider: Callable[[str], ContextAugmenter | None] | None = None,
        summarizer: StructuredSummarizer | None = None,
    ) -> None:
        self.store, self.config = store, config
        self.augmenter = augmenter
        self.augmenter_provider = augmenter_provider
        self.summarizer = summarizer
        self.limit = min(config.max_input_tokens, max_input_tokens or config.max_input_tokens)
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
        self.trusted_prompt = trusted_prompt
        self.save_observation = save_observation
        self.dynamic_tools = dynamic_tools
        self.bound_tools = tools
        self._set_envelope(tools)
        self._pinned: dict[str, tuple[list[str], list[Message]]] = {}

    def _set_envelope(self, tools: list[ToolDefinition]) -> None:
        from coding_harness.tools.schema import mcp_system_note

        trusted_prompt = self.trusted_prompt + mcp_system_note(tools)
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
        self.envelope_tokens = (
            text_tokens(
                trusted_prompt
                + json.dumps([tool.model_dump(mode="json") for tool in tools], ensure_ascii=False)
            )
            + 64
        )

    def estimate(self, messages: list[Message]) -> int:
        if self.config.estimate_mode == "provider_usage":
            return self.envelope_tokens + sum(map(message_tokens, messages))
        payload = json.dumps(
            [message.context_record() for message in messages],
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
                if record.helper_id is None
                and record.usage is not None
                and record.usage.output_tokens is not None
            ),
            1,
        )
        output_room = max(1, min(recent_output, remaining // 4))
        return min(self.limit, remaining - output_room)

    async def build(self, run_id: str) -> list[Message]:
        if self.dynamic_tools and (tools := self.dynamic_tools()) != self.bound_tools:
            self._set_envelope(tools)
            self.bound_tools = tools
            self._pinned.clear()
        augmenter = self.augmenter_provider(run_id) if self.augmenter_provider else self.augmenter
        limit = self._turn_limit(run_id)
        original = session_prefix(self.store, self.store.read_run(run_id)) + self.store.messages(
            run_id
        )
        groups = message_groups(original, run_id)  # Never hide unresolved older calls by pruning.
        source_hash = content_hash(
            json.dumps(
                [message.model_dump(mode="json") for message in original],
                sort_keys=True,
                ensure_ascii=True,
            )
        )
        compression = self.config.strategy in {"evidence_summary", "structured_summary"}
        source_estimate = self.estimate(original)
        estimate_source = "utf8_json_bytes_estimated"
        if self.config.estimate_mode == "provider_usage":
            estimate_source = "token_heuristic"
            anchor = metered_prefix(self.store, run_id, original, self.envelope_hash)
            if anchor is not None:
                boundary, tokens = anchor
                source_estimate = tokens + sum(map(message_tokens, original[boundary:]))
                estimate_source = "provider_usage_plus_tail"

        def estimate_view(messages: list[Message]) -> int:
            return source_estimate if messages == original else self.estimate(messages)

        # Reuse a previously compacted evidence prefix while appending new turns keeps the KV cache
        # prefix stable instead of re-summarizing and invalidating the cache on every turn.
        if compression and augmenter is None and run_id in self._pinned:
            pinned_source_ids, pinned_view = self._pinned[run_id]
            prefix_len = len(pinned_source_ids)
            if (
                len(original) >= prefix_len
                and [m.message_id for m in original[:prefix_len]] == pinned_source_ids
            ):
                candidate = [*pinned_view, *original[prefix_len:]]
                cand_estimate = self.estimate(candidate)
                cand_source = (
                    "token_heuristic"
                    if self.config.estimate_mode == "provider_usage"
                    else "utf8_json_bytes_estimated"
                )
                if self.config.estimate_mode == "provider_usage":
                    cand_anchor = metered_prefix(self.store, run_id, candidate, self.envelope_hash)
                    if cand_anchor is not None:
                        cand_boundary, cand_tokens = cand_anchor
                        cand_estimate = cand_tokens + sum(
                            map(message_tokens, candidate[cand_boundary:])
                        )
                        cand_source = "provider_usage_plus_tail"
                if cand_estimate <= limit:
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
                            "retained_message_ids": [message.message_id for message in candidate],
                            "dropped_messages": len(original)
                            - sum(m.message_id in original_ids for m in candidate),
                            "derived_message_ids": [
                                m.message_id for m in candidate if m.message_id not in original_ids
                            ],
                            "input_estimate": cand_estimate,
                            "input_limit": limit,
                            "estimate_source": cand_source,
                            "envelope_hash": self.envelope_hash,
                        },
                    )
                    self.last_input_tokens = (
                        cand_estimate if self.config.estimate_mode == "provider_usage" else None
                    )
                    return candidate
            self._pinned.pop(run_id, None)

        summarize = compression and source_estimate > limit
        if summarize:
            self.store.event(
                run_id,
                "context.compression_triggered",
                {
                    "strategy": self.config.strategy,
                    "input_estimate": source_estimate,
                    "estimate_source": estimate_source,
                    "input_limit": limit,
                    "source_messages": len(original),
                },
            )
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
                    max(0, limit - estimate_view(selected)),
                )
                recent_limit -= reserved
                if (
                    self.config.strategy == "structured_summary"
                    or self.config.estimate_mode == "provider_usage"
                ):
                    # Target ~65% of the input limit on compaction so the pinned prefix has room
                    # to append many turns before another cache-breaking compaction is needed.
                    recent_limit = min(
                        recent_limit,
                        max(estimate_view(selected), int(limit * 0.65) - reserved),
                    )
            recent_count = 1 if rounds else 0
            if estimate_view(selected) <= limit:
                for index in reversed(rounds[:-1]):
                    if (not summarize or self.config.estimate_mode != "provider_usage") and (
                        recent_count >= self.config.keep_recent_rounds
                    ):
                        break
                    attempt = flatten(keep | {index})
                    if estimate_view(attempt) > recent_limit:
                        break
                    keep.add(index)
                    selected = attempt
                    recent_count += 1
        estimated = estimate_view(selected)
        fallback_source = (
            "token_heuristic"
            if self.config.estimate_mode == "provider_usage"
            else "utf8_json_bytes_estimated"
        )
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
                    "estimate_source": estimate_source if selected == original else fallback_source,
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
            estimated = estimate_view(selected)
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
        if summarize:
            if self.config.observation_masking and self.save_observation is not None:
                from coding_harness.context.masking import mask_observations

                selected, bindings = mask_observations(
                    run_id, selected, groups, self.config.keep_recent_rounds, self.save_observation
                )
                if bindings:
                    self.store.event(
                        run_id, "context.observations_masked", {"messages": dict(bindings)}
                    )
                    estimated = self.estimate(selected)
            if augmenter is None:
                self._pinned[run_id] = ([m.message_id for m in original], list(selected))
        if augmenter is not None:
            selected = await augmenter.augment(run_id, selected, self.estimate, limit)
            message_groups(selected, run_id)
            estimated = estimate_view(selected)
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
                "estimate_source": estimate_source if selected == original else fallback_source,
                "envelope_hash": self.envelope_hash,
            },
        )
        self.last_input_tokens = (
            estimated if self.config.estimate_mode == "provider_usage" else None
        )
        return selected
