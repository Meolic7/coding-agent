"""Per-run MCP catalog. Discovery never reads configuration from the target project."""

import asyncio
import json
import os
from collections.abc import Callable
from typing import Protocol

from pydantic import Field, JsonValue

from coding_harness.contracts.errors import CancellationRequested, ExecutionUncertain
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import (
    Contract,
    ProposedAction,
    ToolDefinition,
    ToolResult,
    action_hash,
    content_hash,
)
from coding_harness.mcp.client import MCPClient, MCPError
from coding_harness.mcp.contracts import ToolSpec, namespace


class SearchTools(Contract):
    query: str = Field(min_length=1, max_length=256)
    limit: int = Field(default=5, ge=1, le=20)


class Validator(Protocol):
    def __call__(self, schema: dict[str, JsonValue], args: dict[str, JsonValue]) -> None: ...


class MCPRegistry:
    def __init__(
        self,
        clients: dict[str, MCPClient],
        run_id: str,
        store: StateStore,
        save_read: Callable[[str, bytes], str],
        limit: int,
        validate: Validator,
    ) -> None:
        self.clients = clients
        self.run_id = run_id
        self.store = store
        self.save_read = save_read
        self.limit = limit
        self.validate = validate
        self.catalog: dict[str, tuple[str, ToolSpec, str]] = {}
        self.active: list[str] = []
        self.deferred = False
        self.secrets = {
            s
            for c in clients.values()
            for k in [c.config.url_env, c.config.bearer_token_env, *c.config.env_allowlist]
            if k and (s := os.environ.get(k))
        }

    def sanitized(self, value: JsonValue) -> JsonValue:
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[redacted]")
            return value
        if isinstance(value, list):
            return [self.sanitized(v) for v in value]
        if isinstance(value, dict):
            return {str(self.sanitized(k)): self.sanitized(v) for k, v in value.items()}
        return value

    async def open(self) -> None:
        self.catalog.clear()
        self.active.clear()
        for server, client in self.clients.items():
            for raw in await client.discover():
                spec = ToolSpec.model_validate(self.sanitized(raw.model_dump(mode="json")))
                name = namespace(server, spec.name)
                if name in self.catalog:
                    raise MCPError("Duplicate MCP tool")
                binding = content_hash(
                    json.dumps(
                        [
                            spec.model_dump(mode="json"),
                            client.config.model_dump(mode="json"),
                            os.environ.get(client.config.url_env or "", ""),
                        ],
                        sort_keys=True,
                    )
                )
                self.catalog[name] = (server, spec, binding)
        self.deferred = len(self.catalog) > self.limit
        if self.deferred:
            for event in self.store.events(self.run_id):
                if event.kind == "mcp.tools_activated" and isinstance(
                    names := event.payload.get("names"), list
                ):
                    self.active.extend(
                        n
                        for n in names
                        if isinstance(n, str) and n in self.catalog and n not in self.active
                    )
        else:
            self.active = list(self.catalog)

    async def close(self) -> None:
        outcomes = await asyncio.gather(
            *(c.close() for c in self.clients.values()), return_exceptions=True
        )
        if any(isinstance(o, BaseException) for o in outcomes):
            raise MCPError("MCP cleanup unconfirmed")

    def definitions(self) -> list[ToolDefinition]:
        tools = (
            [
                ToolDefinition(
                    name="search_tools",
                    description="Find tools on configured MCP servers: " + ", ".join(self.clients),
                    parameters={
                        **SearchTools.model_json_schema(),
                        "x-mcp-servers": list(self.clients),
                    },
                )
            ]
            if self.deferred
            else []
        )
        for name in self.active:
            spec = self.catalog[name][1]
            tools.append(
                ToolDefinition(
                    name=name,
                    description="External MCP tool (server-provided description): "
                    + spec.description,
                    parameters=spec.inputSchema,
                )
            )
        return tools

    def read_only(self, name: str) -> bool:
        return (
            name == "search_tools"
            and self.deferred
            or name in self.active
            and self.clients[self.catalog[name][0]].config.read_only
        )

    def normalize(self, name: str, args: dict[str, JsonValue]) -> ProposedAction:
        if self.deferred and name == "search_tools":
            data = SearchTools.model_validate(args).model_dump(mode="json", exclude_defaults=True)
        elif name in self.active:
            _, spec, binding = self.catalog[name]
            self.validate(spec.inputSchema, args)
            data = {"parameters": args, "binding": binding}
        else:
            raise LookupError("MCP tool is not active")
        return ProposedAction(
            tool_name=name, arguments=data, arguments_hash=action_hash(name, data)
        )

    async def invoke(self, action: ProposedAction, call_id: str) -> ToolResult:
        name = action.tool_name
        if name == "search_tools":
            search = SearchTools.model_validate(action.arguments)
            terms = search.query.casefold().split()
            ranked = sorted(
                (
                    (sum(t in (n + " " + s.description).casefold() for t in terms), n)
                    for n, (_, s, _) in self.catalog.items()
                ),
                key=lambda p: (-p[0], p[1]),
            )
            names = [n for score, n in ranked if score][: search.limit]
            new = [n for n in names if n not in self.active]
            if new:
                self.store.event(self.run_id, "mcp.tools_activated", {"names": new})
                self.active.extend(new)
            return ToolResult(tool_call_id=call_id, status="succeeded", data={"tools": list(names)})
        server, spec, _ = self.catalog[name]
        if self.store.read_run(self.run_id).cancel_requested:
            raise CancellationRequested()
        request = asyncio.create_task(
            self.clients[server].request(
                "tools/call", {"name": spec.name, "arguments": action.arguments["parameters"]}
            )
        )
        try:
            while not request.done():
                await asyncio.wait({request}, timeout=0.1)
                if not request.done() and self.store.read_run(self.run_id).cancel_requested:
                    if not self.read_only(name):
                        raise ExecutionUncertain("Cancelled MCP write outcome unconfirmed")
                    raise CancellationRequested()
            result = request.result()
        except (OSError, ValueError, TimeoutError):
            if not self.read_only(name):
                raise ExecutionUncertain("MCP write outcome unconfirmed") from None
            raise MCPError("MCP tool request failed") from None
        finally:
            if not request.done():
                request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        payload = self.sanitized(result.get("content", []))
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        data: dict[str, JsonValue] = {"untrusted": True}
        clipped = len(raw) > 28 * 1024
        if clipped:
            path = "tool-output/mcp-" + call_id + ".json"
            data.update(
                path=path,
                read_ref=self.save_read(path, raw),
                preview=raw[:8192].decode(errors="ignore"),
            )
        else:
            data["content"] = payload
        return ToolResult(
            tool_call_id=call_id,
            status="failed" if result.get("isError") else "succeeded",
            data=data,
            truncated=clipped,
        )
