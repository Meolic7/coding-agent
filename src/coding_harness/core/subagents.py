"""Scoped role delegation under the parent's SQLite reservations and deadline."""

import asyncio
from collections.abc import Awaitable
from typing import Protocol

from pydantic import JsonValue, ValidationError

from coding_harness.contracts.errors import (
    CancellationRequested,
    ExecutionUncertain,
    HarnessError,
    model_failure_usage,
)
from coding_harness.contracts.interfaces import ModelProvider, PolicyEngine, StateStore
from coding_harness.contracts.types import (
    ErrorInfo,
    Message,
    ModelRequest,
    PolicyContext,
    ProposedAction,
    StopReason,
    ToolCall,
    ToolResult,
    new_id,
)
from coding_harness.core.investigations import InvestigationBudget
from coding_harness.core.stream import collect_turn
from coding_harness.tools.roles import ROLE_TOOLS, ApplyCandidate, DelegateTask, Role
from coding_harness.tools.schema import definitions, normalize


class RoleWorkspace(Protocol):
    async def open(self, helper: str, role: Role) -> None: ...
    async def execute(self, helper: str, call: ToolCall, action: ProposedAction) -> ToolResult: ...
    async def freeze(self, helper: str) -> dict[str, JsonValue]: ...
    async def close(self, helper: str) -> None: ...
    async def apply(self, helper: str, call_id: str) -> ToolResult: ...


class Subagents:
    def __init__(
        self,
        model: ModelProvider,
        store: StateStore,
        budget: InvestigationBudget,
        workspace: RoleWorkspace,
        policy: PolicyEngine,
        limit: int,
    ) -> None:
        self.model, self.store, self.budget = model, store, budget
        self.workspace, self.policy, self.limit = workspace, policy, limit

    async def watched[T](self, run_id: str, work: Awaitable[T]) -> T:
        task = asyncio.ensure_future(work)
        try:
            while not task.done():
                if self.store.read_run(run_id).cancel_requested:
                    raise CancellationRequested()
                await asyncio.wait({task}, timeout=0.1)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                (outcome,) = await asyncio.gather(task, return_exceptions=True)
                if isinstance(outcome, ExecutionUncertain):
                    raise outcome

    async def execute(self, call: ToolCall, ctx: PolicyContext) -> ToolResult:
        if call.tool_name == "apply_subagent_patch":
            helper = ApplyCandidate.model_validate(call.arguments).subagent_id
            if self.store.read_run(ctx.run_id).cancel_requested:
                raise CancellationRequested()
            return await self.workspace.apply(helper, call.tool_call_id)
        args = DelegateTask.model_validate(call.arguments)
        rid = ctx.run_id
        if sum(e.kind == "subagent.started" for e in self.store.events(rid)) >= self.limit:
            return self.failed(call, "SUBAGENT_LIMIT", "Delegation limit reached.")
        helper = new_id("helper")
        self.store.event(
            rid,
            "subagent.started",
            {"helper_id": helper, "role": args.role, "parent_tool_call_id": call.tool_call_id},
        )
        try:
            await self.watched(rid, self.workspace.open(helper, args.role))
            report = await self.watched(rid, self.research(rid, helper, args, ctx))
            data: dict[str, JsonValue] = {
                "subagent_id": helper,
                "role": args.role,
                "report": report[:4000],
            }
            if args.role == "implementer":
                data.update(await self.watched(rid, self.workspace.freeze(helper)))
            return ToolResult(tool_call_id=call.tool_call_id, status="succeeded", data=data)
        finally:
            await self.workspace.close(helper)
            self.store.event(rid, "subagent.closed", {"helper_id": helper, "role": args.role})

    @staticmethod
    def failed(call: ToolCall, code: str, text: str) -> ToolResult:
        return ToolResult(
            tool_call_id=call.tool_call_id,
            status="failed",
            error=ErrorInfo(code=code, layer="tool", message=text),
        )

    async def research(self, rid: str, helper: str, args: DelegateTask, ctx: PolicyContext) -> str:
        allowed = ROLE_TOOLS[args.role]
        tools = [
            t for t in definitions(code_intelligence=True, legacy_edit=True) if t.name in allowed
        ]
        messages = [
            Message(
                run_id=rid,
                role="user",
                content=(
                    f"Role: {args.role}. Objective: {args.objective}\n"
                    f"Requested output: {args.expected_output}"
                ),
            )
        ]
        count = 0
        for index in range(args.max_turns):
            last = index == args.max_turns - 1 or count >= args.max_tool_calls
            req = ModelRequest(
                run_id=rid,
                model_turn_id=new_id("turn"),
                purpose="delegation",
                messages=list(messages),
                tools=[] if last else tools,
            )
            req, res = self.budget.plan_helper_turn(req, self.store)
            self.store.start_helper_model(rid, helper, req.model_turn_id, res)
            try:
                msg, usage, reason = await collect_turn(
                    self.model, req, lambda _: None, max_output_tokens=res.outputs
                )
            except BaseException as exc:
                used = exc.usage if isinstance(exc, HarnessError) else model_failure_usage(exc)
                code = exc.error.code if isinstance(exc, HarnessError) else "MODEL_INTERRUPTED"
                self.store.finish_helper_model(
                    rid, helper, req.model_turn_id, used, error_code=code
                )
                raise
            self.store.finish_helper_model(rid, helper, req.model_turn_id, usage)
            if reason == StopReason.END:
                return msg.content
            messages.append(msg)
            for call in msg.tool_calls:
                if count >= args.max_tool_calls or last:
                    result = self.failed(call, "SUBAGENT_TOOL_LIMIT", "Tool allowance exhausted.")
                else:
                    self.store.start_helper_tool(rid, helper, call)
                    count += 1
                    try:
                        if call.tool_name not in allowed:
                            raise ValueError("Role does not allow this tool")
                        action = normalize(call.tool_name, call.arguments, code_intelligence=True)
                        decision = self.policy.evaluate(action, ctx)
                        if decision.effect != "ALLOW":
                            result = self.failed(
                                call,
                                decision.reason_code,
                                "Subagent action requires a parent decision.",
                            )
                        else:
                            result = await self.workspace.execute(helper, call, action)
                    except (ValidationError, ValueError, LookupError):
                        result = self.failed(
                            call, "SUBAGENT_ACTION_DENIED", "Invalid arguments or role permission."
                        )
                    self.store.event(
                        rid,
                        "investigation.tool",
                        {
                            "helper_id": helper,
                            "model_turn_id": req.model_turn_id,
                            "tool_call_id": call.tool_call_id,
                            "tool_name": call.tool_name,
                            "status": result.status,
                        },
                    )
                if len(result.model_dump_json()) > 24000:
                    result = result.model_copy(
                        update={
                            "data": {"excerpt": result.model_dump_json()[:12000]},
                            "artifact_refs": [],
                            "stdout_preview": "",
                            "stderr_preview": "",
                            "truncated": True,
                        }
                    )
                messages.append(Message(run_id=rid, role="tool", tool_result=result))
        raise HarnessError(
            ErrorInfo(
                code="SUBAGENT_TURN_LIMIT",
                layer="tool",
                message="Subagent turn allowance exhausted.",
            )
        )
