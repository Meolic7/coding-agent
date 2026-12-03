"""Bounded parallel investigation within a running task's workspace and accounting ledger."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Protocol

from pydantic import JsonValue

from coding_harness.contracts.errors import (
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
    model_failure_usage,
)
from coding_harness.contracts.interfaces import ModelProvider, StateStore
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelRequest,
    ModelReservation,
    PolicyContext,
    StopReason,
    ToolCall,
    ToolResult,
    new_id,
)
from coding_harness.core.stream import collect_turn
from coding_harness.tools.schema import definitions

READ_TOOLS = frozenset({"list_files", "search", "read_file"})
MAX_HELPERS = 2
MAX_TURNS = 6
MAX_READS = 8
REPORT_CHARS = 2400


class InvestigationBudget(Protocol):
    def plan_helper_turn(
        self, request: ModelRequest, store: StateStore
    ) -> tuple[ModelRequest, ModelReservation]: ...


type WorkspaceRead = Callable[[str, ToolCall], Awaitable[ToolResult]]


def _result_error(call: ToolCall, code: str, detail: str) -> ToolResult:
    return ToolResult(
        tool_call_id=call.tool_call_id,
        status="failed",
        error=ErrorInfo(code=code, layer="tool", message=detail),
    )


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _preview(result: ToolResult) -> str:
    if result.error:
        return result.error.message
    value = result.data.get("content", result.data.get("matches", result.data.get("paths")))
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


class Investigations:
    def __init__(
        self,
        model: ModelProvider,
        store: StateStore,
        budget: InvestigationBudget,
        read: WorkspaceRead,
    ) -> None:
        self.model, self.store, self.budget, self.read = model, store, budget, read
        self.tools = [t for t in definitions() if t.name in READ_TOOLS]

    async def execute(self, call: ToolCall, context: PolicyContext) -> ToolResult:
        questions = call.arguments.get("questions")
        if (
            not isinstance(questions, list)
            or not 1 <= len(questions) <= MAX_HELPERS
            or any(not isinstance(q, str) or not 1 <= len(q.strip()) <= 1000 for q in questions)
        ):
            return _result_error(
                call, "INVALID_HELPER_QUESTIONS", "Provide 1–2 focused research questions."
            )
        run_id = context.run_id
        if self.store.read_run(run_id).cancel_requested:
            raise CancellationRequested()
        used = sum(e.kind == "investigation.started" for e in self.store.events(run_id))
        if used + len(questions) > MAX_HELPERS:
            return _result_error(
                call,
                "HELPER_LIMIT",
                f"{max(0, MAX_HELPERS - used)} investigators remain. Use the evidence available.",
            )
        jobs: list[asyncio.Task[dict[str, JsonValue]]] = []
        try:
            for question in questions:
                assert isinstance(question, str)
                helper_id = new_id("helper")
                self.store.event(
                    run_id,
                    "investigation.started",
                    {
                        "helper_id": helper_id,
                        "parent_call_id": call.tool_call_id,
                        "question": question,
                    },
                )
                jobs.append(
                    asyncio.create_task(self._investigate(run_id, helper_id, call, question))
                )
            pending = set(jobs)
            while pending:
                if self.store.read_run(run_id).cancel_requested:
                    raise CancellationRequested()
                done, pending = await asyncio.wait(
                    pending, timeout=0.25, return_when=asyncio.FIRST_COMPLETED
                )
                for job in done:
                    job.result()  # Propagate cancellation or uncertain Docker state promptly.
            return ToolResult(
                tool_call_id=call.tool_call_id,
                status="succeeded",
                data={"investigations": [job.result() for job in jobs]},
            )
        finally:
            for job in jobs:
                if not job.done():
                    job.cancel()
            joined = await asyncio.gather(*jobs, return_exceptions=True)
            # An interrupted parent may report cancellation only after every read was stopped.
            for outcome in joined:
                if isinstance(outcome, ExecutionUncertain):
                    raise outcome

    async def _investigate(
        self,
        run_id: str,
        helper_id: str,
        parent: ToolCall,
        question: str,
    ) -> dict[str, JsonValue]:
        report = ""
        status = "incomplete"
        error_code = ""
        evidence: list[str] = []
        try:
            report = await self._research(run_id, helper_id, question, evidence)
            if report.strip():
                status = "completed"
            else:
                error_code = "HELPER_BOUNDS"
        except (asyncio.CancelledError, CancellationRequested):
            status, error_code = "cancelled", "CANCEL_REQUESTED"
            raise
        except HarnessError as exc:
            error_code = exc.error.code
        except ExecutionUncertain:
            error_code = "EXECUTION_UNCERTAIN"
            raise
        finally:
            outcome: dict[str, JsonValue] = {
                "helper_id": helper_id,
                "question": question,
                "status": status,
                "report": _excerpt(report.strip() or "\n".join(evidence[-4:]), REPORT_CHARS),
            }
            if error_code:
                outcome["error_code"] = error_code
            self.store.event(
                run_id,
                "investigation.completed",
                dict(parent_call_id=parent.tool_call_id, **outcome),
            )
        return outcome

    async def _research(
        self,
        run_id: str,
        helper_id: str,
        question: str,
        evidence: list[str],
    ) -> str:
        messages = [Message(run_id=run_id, role="user", content=question)]
        reads = 0
        for index in range(MAX_TURNS):
            if self.store.read_run(run_id).cancel_requested:
                raise CancellationRequested()
            final = index == MAX_TURNS - 1 or reads >= MAX_READS
            if final:
                messages.append(
                    Message(
                        run_id=run_id,
                        role="user",
                        content="Report the evidence gathered and any unresolved questions now.",
                    )
                )
            request = ModelRequest(
                run_id=run_id,
                model_turn_id=new_id("turn"),
                purpose="investigation",
                messages=messages,
                tools=[] if final else self.tools,
            )
            request, reservation = self.budget.plan_helper_turn(request, self.store)
            turn = request.model_turn_id
            self.store.start_helper_model(run_id, helper_id, turn, reservation)
            try:
                message, usage, reason = await collect_turn(
                    self.model, request, lambda _: None, max_output_tokens=reservation.outputs
                )
            except BaseException as exc:
                code = exc.error.code if isinstance(exc, HarnessError) else "MODEL_INTERRUPTED"
                received = exc.usage if isinstance(exc, HarnessError) else model_failure_usage(exc)
                self.store.finish_helper_model(run_id, helper_id, turn, received, error_code=code)
                raise
            self.store.finish_helper_model(run_id, helper_id, turn, usage)
            if reason == StopReason.END:
                return message.content
            if final:
                break
            messages.append(message)
            for call in message.tool_calls:
                if self.store.read_run(run_id).cancel_requested:
                    raise CancellationRequested()
                if reads >= MAX_READS:
                    result = _result_error(call, "HELPER_READ_LIMIT", "Read allowance exhausted.")
                else:
                    self.store.start_helper_tool(run_id, helper_id, call)
                    reads += 1
                    try:
                        result = await self._read(run_id, call)
                    except (
                        asyncio.CancelledError,
                        CancellationRequested,
                        ExecutionUncertain,
                    ) as exc:
                        uncertain = isinstance(exc, ExecutionUncertain)
                        self.store.event(
                            run_id,
                            "investigation.tool",
                            {
                                "helper_id": helper_id,
                                "tool_call_id": call.tool_call_id,
                                "tool_name": call.tool_name,
                                "arguments": call.arguments,
                                "status": "uncertain" if uncertain else "cancelled",
                                "preview": "Execution requires reconciliation."
                                if uncertain
                                else "Investigation interrupted.",
                            },
                        )
                        raise
                    preview = _preview(result)
                    self.store.event(
                        run_id,
                        "investigation.tool",
                        {
                            "helper_id": helper_id,
                            "tool_call_id": call.tool_call_id,
                            "tool_name": call.tool_name,
                            "arguments": call.arguments,
                            "status": result.status,
                            "preview": _excerpt(preview, 1000),
                        },
                    )
                    evidence.append(
                        f"{call.tool_name} {str(call.arguments)[:200]}: {_excerpt(preview, 280)}"
                    )
                    # Preserve native JSON output when it fits. Oversized tool results
                    # stay in the runner's artifacts and can be narrowed with another read.
                    # File pages already have an exact continuation cursor.
                    if call.tool_name != "read_file" and len(result.model_dump_json()) > 7000:
                        result = result.model_copy(
                            update={
                                "data": {"excerpt": _excerpt(preview, 6000)},
                                "truncated": True,
                                "artifact_refs": [],
                                "stdout_preview": "",
                                "stderr_preview": "",
                            }
                        )
                messages.append(Message(run_id=run_id, role="tool", tool_result=result))
        return ""

    async def _read(self, run_id: str, call: ToolCall) -> ToolResult:
        if call.tool_name not in READ_TOOLS:
            return _result_error(
                call, "READ_ONLY_HELPER", "Only list_files, search and read_file are available."
            )
        try:
            return await self.read(run_id, call)
        except (CancellationRequested, ExecutionUncertain):
            raise
        except HarnessError as exc:
            return _result_error(call, exc.error.code, exc.error.message)
        except (OSError, ValueError, RuntimeError):
            return _result_error(call, "INVESTIGATION_READ_FAILED", "Workspace read failed.")
