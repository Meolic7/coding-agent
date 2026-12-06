"""Project durable events into a sanitized, local OTLP/JSON trace request."""

import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from coding_harness import __version__
from coding_harness.contracts.types import (
    Event,
    Message,
    ModelRequestRecord,
    Run,
    RunStatus,
    ToolAttempt,
    Usage,
    content_hash,
)
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import SCHEMAS

_MODEL_EVENTS = {
    "model.reserved",
    "model.started",
    "model.accounted",
    "model.completed",
    "model.failed",
    "investigation.model_started",
    "investigation.model_settled",
}
_TOOL_TERMINALS = {
    "tool.completed",
    "tool.failed",
    "tool.denied",
    "tool.not_executed",
    "tool.cancelled",
    "tool.unknown",
}
_TOOL_EVENTS = _TOOL_TERMINALS | {
    "tool.proposed",
    "tool.started",
    "tool.approval_authorized",
    "tool.result_recovered",
}
_RUN_TERMINALS = {
    RunStatus.COMPLETED: "run.completed",
    RunStatus.FAILED: "run.failed",
    RunStatus.BUDGET_EXCEEDED: "run.budget_exceeded",
    RunStatus.CANCELLED: "run.cancelled",
}
_RUN_EVENTS = set(_RUN_TERMINALS.values()) | {
    "run.created",
    "run.started",
    "run.cancel_requested",
    "run.recovery_required",
    "run.recovery_continuing",
    "run.waiting_approval",
    "run.approval_continuing",
}
_KNOWN_ERRORS = {
    "MODEL_REQUEST_TIMEOUT",
    "MODEL_TRANSPORT_ERROR",
    "MODEL_TOKEN_BUDGET",
    "MODEL_COST_BUDGET",
    "PROVIDER_STREAM_INTERRUPTED",
    "COMMAND_TIMEOUT",
    "WORKSPACE_SIZE_LIMIT",
    "EXPORT_FAILED",
    "EXECUTION_UNCERTAIN",
    "REPEATED_TOOL_FAILURES",
    "CONTEXT_BUDGET_EXCEEDED",
    "CANCEL_REQUESTED",
    "ACTIVE_TIME_BUDGET",
    "MODEL_TURN_BUDGET",
    "TOOL_CALL_BUDGET",
    "CANCEL_CONFIRMED",
    "CANCEL_UNCONFIRMED",
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_HASH = r"[a-f0-9]{64}"
type Attributes = dict[str, str | int | float | bool | None]


def _match(value: object, pattern: str) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _unix_nanos(timestamp: datetime) -> int:
    if timestamp.utcoffset() is None or timestamp < _EPOCH:
        raise ValueError("Invalid trace timestamp")
    delta = timestamp - _EPOCH
    return ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000


def _attributes(fields: Attributes) -> list[dict[str, object]]:
    attributes: list[dict[str, object]] = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            datum: dict[str, object] = {"boolValue": value}
        elif isinstance(value, int):
            datum = {"intValue": str(value)}
        elif isinstance(value, float):
            datum = {"doubleValue": value}
        else:
            datum = {"stringValue": value}
        attributes.append({"key": key, "value": datum})
    return attributes


def _error(fields: Attributes, code: str | None) -> None:
    if code in _KNOWN_ERRORS:
        fields["error.type"] = code
    elif code is not None:
        fields["harness.error.code_hash"] = content_hash(code)


def _usage(fields: Attributes, usage: Usage | None) -> None:
    if usage is not None:
        fields.update(
            {
                "gen_ai.usage.input_tokens": usage.input_tokens,
                "gen_ai.usage.output_tokens": usage.output_tokens,
                "harness.usage.cached_input_tokens": usage.cached_input_tokens,
                "harness.usage.request_count": usage.request_count,
                "harness.usage.source": usage.source,
                "harness.usage.cost_usd": usage.cost_usd,
            }
        )


@dataclass(frozen=True)
class Span:
    name: str
    key: str
    events: list[Event]
    attributes: Attributes
    outcome: int = 0
    parent: str = "run"
    link: str | None = None
    open: bool = False

    def payload(self, trace_id: str, observed_until: int) -> dict[str, object]:
        timestamps = [_unix_nanos(event.timestamp) for event in self.events]
        start, end = min(timestamps), max(timestamps)
        if self.open:
            end = max(end, observed_until)
        data: dict[str, object] = {
            "traceId": trace_id,
            "spanId": _span_id(trace_id, self.key),
            "name": self.name,
            "kind": 1,
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end),
            "attributes": _attributes(
                {**self.attributes, "harness.observation.incomplete": self.open}
            ),
            "status": {"code": self.outcome},
            "events": [
                {
                    "name": event.kind,
                    "timeUnixNano": str(at),
                    "attributes": _attributes(
                        {
                            "harness.event.id": _match(event.event_id, r"evt_[a-f0-9]{32}"),
                            "harness.event.sequence": event.seq,
                        }
                    ),
                }
                for event, at in zip(self.events, timestamps, strict=True)
            ],
        }
        if self.key != "run":
            data["parentSpanId"] = _span_id(trace_id, self.parent)
        if self.link is not None:
            data["links"] = [{"traceId": trace_id, "spanId": _span_id(trace_id, self.link)}]
        return data


def _span_id(trace_id: str, key: str) -> str:
    return content_hash(f"{trace_id}:{key}")[:16]


def _enclose(parent: dict[str, object], child: dict[str, object]) -> None:
    start, end = "startTimeUnixNano", "endTimeUnixNano"
    parent[start] = str(min(int(str(parent[start])), int(str(child[start]))))
    parent[end] = str(max(int(str(parent[end])), int(str(child[end]))))


def _model_span(
    turn_id: str, events: list[Event], ledger: ModelRequestRecord | None, provider: str
) -> Span:
    terminal = next(
        (
            e
            for e in reversed(events)
            if e.kind
            in {
                "model.completed",
                "model.failed",
                "context.compacted",
                "investigation.model_settled",
            }
        ),
        None,
    )
    fields: Attributes = {"harness.model.turn_id": turn_id, "gen_ai.provider.name": provider}
    if turn_id.startswith("summary_"):
        fields["harness.model.purpose"] = "context_summary"
    if ledger is not None and ledger.helper_id is not None:
        fields["harness.model.purpose"] = "investigation"
        fields["harness.helper.id"] = _match(ledger.helper_id, r"helper_[a-f0-9]{32}")
    usage = (
        Usage.model_validate(terminal.payload["usage"])
        if terminal and "usage" in terminal.payload
        else None
    )
    if ledger is not None:
        profile = ledger.reservation.profile
        fields.update(
            {
                "gen_ai.provider.name": profile.provider,
                "harness.model.name_hash": content_hash(profile.model),
                "harness.model.accounting_status": ledger.status,
                "harness.model.accounted_tokens": ledger.accounted_tokens,
                "harness.model.accounted_cost_usd": ledger.accounted_cost_usd,
            }
        )
        usage = ledger.usage or usage
    _usage(fields, usage)
    failed = terminal is not None and (
        terminal.kind == "model.failed"
        or terminal.kind == "investigation.model_settled"
        and terminal.payload.get("error_code") is not None
    )
    if failed and terminal is not None:
        code = terminal.payload.get("error_code")
        _error(fields, code if isinstance(code, str) else None)
    outcome = 0 if terminal is None else 2 if failed else 1
    started = any(
        event.kind in {"model.started", "investigation.model_started"} for event in events
    )
    return Span(
        "model.request", turn_id, events, fields, outcome, open=not started or terminal is None
    )


def _tool_span(attempt: ToolAttempt, events: list[Event], origin: str | None) -> Span:
    result, identity = attempt.result, attempt.execution_identity
    fields: Attributes = {
        "harness.tool.attempt_id": attempt.attempt_id,
        "harness.tool.call_id": _match(attempt.tool_call_id, r"call_[a-f0-9]{32}"),
        "harness.tool.name": attempt.action.tool_name
        if attempt.action.tool_name in SCHEMAS
        else None,
        "harness.tool.arguments_hash": _match(attempt.action.arguments_hash, _HASH),
        "harness.tool.status": attempt.status,
        "harness.tool.exit_code": result.exit_code if result is not None else None,
        "harness.tool.truncated": result.truncated if result is not None else None,
        "harness.execution.backend": identity.backend if identity is not None else None,
        "harness.execution.id": _match(identity.execution_id, _HASH)
        if identity is not None
        else None,
    }
    if result is not None and result.error is not None:
        fields["harness.error.layer"] = result.error.layer
        _error(fields, result.error.code)
    outcome = (
        1 if attempt.status == "SUCCEEDED" else 2 if attempt.status in {"FAILED", "DENIED"} else 0
    )
    return Span(
        "tool.attempt",
        attempt.attempt_id,
        events,
        fields,
        outcome,
        link=origin,
        open=result is None,
    )


def _operation_spans(
    run: Run,
    events: list[Event],
    messages: list[Message],
    attempts: list[ToolAttempt],
    ledger: list[ModelRequestRecord],
) -> list[Span]:
    message_turns = {m.message_id: m.model_turn_id for m in messages if m.role == "assistant"}
    tool_turns = {call.tool_call_id: m.model_turn_id for m in messages for call in m.tool_calls}
    batches: dict[str, tuple[str, int]] = {}
    model_events: dict[str, list[Event]] = defaultdict(list)
    tool_events: dict[str, list[Event]] = defaultdict(list)
    helper_reads: dict[tuple[str, str], list[Event]] = defaultdict(list)
    started_workspace: Event | None = None
    prepared_workspace: Event | None = None
    policy: list[tuple[Event, Event | None]] = []
    compacted: list[Event] = []
    previous: Event | None = None
    provider = "scripted" if run.execution_mode == "simulated" else "unknown"
    for event in events:
        if event.kind in _MODEL_EVENTS:
            turn = event.payload.get("model_turn_id")
            if event.kind == "model.completed":
                message_id = event.payload.get("message_id")
                turn = message_turns.get(message_id) if isinstance(message_id, str) else None
            if (identifier := _match(turn, r"(?:turn|summary)_[a-f0-9]{32}")) is not None:
                model_events[identifier].append(event)
        elif event.kind == "tool.parallel_batch":
            batch_id = _match(event.payload.get("batch_id"), r"batch_[a-f0-9]{32}")
            calls = event.payload.get("tool_call_ids")
            if batch_id and isinstance(calls, list) and 2 <= len(calls) <= 16:
                for item in calls:
                    if (call_id := _match(item, r"call_[a-f0-9]{32}")) is not None:
                        batches[call_id] = (batch_id, len(calls))
        elif event.kind in _TOOL_EVENTS:
            if (
                identifier := _match(event.payload.get("attempt_id"), r"attempt_[a-f0-9]{32}")
            ) is not None:
                tool_events[identifier].append(event)
        elif event.kind in {"investigation.tool_started", "investigation.tool"}:
            helper = _match(event.payload.get("helper_id"), r"helper_[a-f0-9]{32}")
            call = _match(event.payload.get("tool_call_id"), r"call_[a-f0-9]{32}")
            if helper is not None and call is not None:
                helper_reads[(helper, call)].append(event)
        elif event.kind in {"policy.decided", "policy.revalidated"}:
            policy.append((event, previous))
        elif event.kind == "model.configured" and event.payload.get("provider") in (
            "scripted",
            "openai_compatible",
            "anthropic",
        ):
            provider = str(event.payload["provider"])
        elif event.kind == "workspace.prepare_intent":
            started_workspace = event
        elif event.kind == "workspace.prepared":
            prepared_workspace = event
        elif event.kind == "context.compacted":
            compacted.append(event)
            if (
                identifier := _match(event.payload.get("model_turn_id"), r"summary_[a-f0-9]{32}")
            ) is not None:
                model_events[identifier].append(event)
        previous = event

    by_turn = {entry.model_turn_id: entry for entry in ledger}
    spans = [
        _model_span(key, group, by_turn.get(key), provider) for key, group in model_events.items()
    ]
    for (helper, call), group in helper_reads.items():
        first, last = group[0], group[-1]
        if first.kind != "investigation.tool_started":
            continue
        origin = _match(first.payload.get("model_turn_id"), r"turn_[a-f0-9]{32}")
        name = first.payload.get("tool_name")
        finished = last.kind == "investigation.tool"
        spans.append(
            Span(
                "investigation.read",
                f"{helper}:{call}",
                group,
                {
                    "harness.helper.id": helper,
                    "harness.tool.call_id": call,
                    "harness.tool.name": name
                    if isinstance(name, str) and name in SCHEMAS
                    else None,
                },
                0 if not finished else 1 if last.payload.get("status") == "succeeded" else 2,
                link=origin if origin in model_events else None,
                open=not finished,
            )
        )
    for attempt in attempts:
        if attempt.attempt_id not in tool_events or attempt.run_id != run.run_id:
            continue
        origin = tool_turns.get(attempt.tool_call_id)
        span = _tool_span(
            attempt, tool_events[attempt.attempt_id], origin if origin in model_events else None
        )
        if batch := batches.get(attempt.tool_call_id):
            span.attributes["harness.tool.parallel_batch_id"] = batch[0]
            span.attributes["harness.tool.parallel_batch_size"] = batch[1]
        spans.append(span)
    known_tools = {span.key for span in spans if span.name == "tool.attempt"}
    owners = {a.tool_call_id: a.attempt_id for a in attempts if a.attempt_id in known_tools}
    children: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        if event.kind in {"subagent.started", "subagent.closed"}:
            helper = _match(event.payload.get("helper_id"), r"helper_[a-f0-9]{32}")
            if helper:
                children[helper].append(event)
    for helper_id, lifecycle_events in children.items():
        first = lifecycle_events[0]
        parent_key = owners.get(str(first.payload.get("parent_tool_call_id")))
        if not parent_key or first.kind != "subagent.started":
            continue
        child_turns = {entry.model_turn_id for entry in ledger if entry.helper_id == helper_id}
        for idx, span in enumerate(spans):
            if span.key in child_turns:
                spans[idx] = replace(
                    span,
                    parent=helper_id,
                    attributes={**span.attributes, "harness.model.purpose": "delegation"},
                )
            elif span.key.startswith(helper_id + ":"):
                spans[idx] = replace(span, name="subagent.tool", parent=helper_id)
        spans.append(
            Span(
                "subagent",
                helper_id,
                lifecycle_events,
                {"harness.helper.role": str(first.payload.get("role"))},
                parent=parent_key,
                open=lifecycle_events[-1].kind != "subagent.closed",
            )
        )
    for event, preceding in policy:
        effect = event.payload.get("effect")
        action = _match(event.payload.get("action_hash"), _HASH)
        parent = "run"
        if (
            event.kind == "policy.decided"
            and preceding is not None
            and preceding.kind == "tool.proposed"
            and action is not None
            and preceding.payload.get("arguments_hash") == action
        ):
            candidate = preceding.payload.get("attempt_id")
            if isinstance(candidate, str) and candidate in known_tools:
                parent = candidate
        spans.append(
            Span(
                "policy.decision",
                f"event:{event.seq}",
                [event],
                {
                    "harness.policy.effect": effect
                    if isinstance(effect, str) and effect in {"ALLOW", "DENY", "ASK"}
                    else None,
                    "harness.policy.action_hash": action,
                },
                parent=parent,
            )
        )
    if started_workspace is not None:
        workspace_events = [started_workspace]
        if prepared_workspace is not None and prepared_workspace.seq > started_workspace.seq:
            workspace_events.append(prepared_workspace)
        spans.append(
            Span(
                "workspace.prepare",
                "workspace.prepare",
                workspace_events,
                {
                    "harness.image.id": _match(
                        started_workspace.payload.get("image_id"), r"sha256:[a-f0-9]{64}"
                    )
                },
                1 if len(workspace_events) == 2 else 0,
                open=len(workspace_events) != 2,
            )
        )
    spans.extend(
        Span(
            "context.compaction",
            f"event:{event.seq}",
            [event],
            {"harness.context.record_hash": _match(event.payload.get("record_hash"), _HASH)},
            1,
        )
        for event in compacted
    )
    return spans


def read_otlp_trace(state_dir: Path, run_id: str) -> dict[str, object]:
    if re.fullmatch(r"run_[a-f0-9]{32}", run_id) is None:
        raise KeyError(run_id)
    database = state_dir / "state.sqlite3"
    if not database.is_file():
        raise KeyError(run_id)
    with closing(SQLiteStore.read_only(database)) as store:
        run = store.read_run(run_id)
        events = store.events(run_id)
        if run.run_id != run_id or not events or any(event.run_id != run_id for event in events):
            raise ValueError("Invalid trace history")
        spans = _operation_spans(
            run,
            events,
            store.messages(run_id),
            store.attempts(run_id),
            store.model_requests(run_id),
        )
    trace_id = content_hash(f"coding-harness:{run_id}")[:32]
    terminal = next((e for e in reversed(events) if e.kind == _RUN_TERMINALS.get(run.status)), None)
    observed_until = _unix_nanos((terminal or events[-1]).timestamp)
    rendered = [
        span.payload(trace_id, observed_until)
        for span in sorted(spans, key=lambda span: (span.events[0].seq, span.key))
    ]
    root_fields: Attributes = {
        "harness.run.id": run_id,
        "harness.run.status": run.status.value,
        "harness.run.execution_mode": run.execution_mode,
        "harness.run.purpose": run.purpose,
        "harness.run.active_seconds": run.active_seconds_elapsed,
        "harness.model.config_hash": _match(run.model_config_hash, _HASH),
        "harness.run.model_turns": run.model_turns,
        "harness.run.tool_calls": run.tool_calls,
    }
    if run.error is not None:
        root_fields["harness.error.layer"] = run.error.layer
        _error(root_fields, run.error.code)
    lifecycle = [
        e for e in events if e.kind in _RUN_EVENTS and (terminal is None or e.seq <= terminal.seq)
    ]
    root = Span(
        "run",
        "run",
        lifecycle,
        root_fields,
        0
        if terminal is None
        else 1
        if run.status == RunStatus.COMPLETED
        else 2
        if run.status in {RunStatus.FAILED, RunStatus.BUDGET_EXCEEDED}
        else 0,
        open=terminal is None,
    ).payload(trace_id, observed_until)
    by_id = {str(span["spanId"]): span for span in [root, *rendered]}
    for span in reversed(rendered):
        _enclose(by_id[str(span["parentSpanId"])], span)
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": _attributes(
                        {"service.name": "coding-harness", "service.version": __version__}
                    )
                },
                "scopeSpans": [
                    {"scope": {"name": "coding_harness.audit"}, "spans": [root, *rendered]}
                ],
            }
        ]
    }
