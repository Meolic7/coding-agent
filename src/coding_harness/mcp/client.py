"""Bounded client for explicitly configured MCP services."""

import asyncio
import json
import os
from abc import ABC, abstractmethod
from urllib.parse import urlsplit

import httpx
from pydantic import JsonValue

from coding_harness.mcp.contracts import MCPServerConfig, RPCRequest, RPCResponse, ToolSpec

VERSION = "2025-11-25"
MAX_REPLY = 2 * 1024 * 1024


class MCPError(ValueError):
    pass


class MCPClient(ABC):
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.sequence = 0
        self.lock = asyncio.Lock()

    @abstractmethod
    async def exchange(self, request: RPCRequest) -> bytes: ...
    @abstractmethod
    async def close(self) -> None: ...

    async def request(self, method: str, params: dict[str, JsonValue]) -> dict[str, JsonValue]:
        async with self.lock, asyncio.timeout(self.config.timeout_seconds):
            self.sequence += 1
            try:
                raw = await self.exchange(
                    RPCRequest(id=self.sequence, method=method, params=params)
                )
            except (httpx.HTTPError, OSError, ValueError):
                raise MCPError("MCP exchange failed") from None
            try:
                reply = RPCResponse.model_validate_json(raw)
            except ValueError:
                raise MCPError("Invalid MCP response") from None
            if reply.id != self.sequence or reply.error or reply.result is None:
                raise MCPError("MCP request failed")
            return reply.result

    async def discover(self) -> list[ToolSpec]:
        info = await self.request(
            "initialize",
            {
                "protocolVersion": VERSION,
                "capabilities": {},
                "clientInfo": {"name": "coding-harness", "version": "1"},
            },
        )
        if info.get("protocolVersion") != VERSION:
            raise MCPError("Unsupported MCP protocol")
        async with asyncio.timeout(self.config.timeout_seconds):
            await self.exchange(RPCRequest(method="notifications/initialized", params={}))
        tools: list[ToolSpec] = []
        cursor: JsonValue = None
        seen: set[str] = set()
        while True:
            page = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            entries = page.get("tools")
            if not isinstance(entries, list) or len(entries) + len(tools) > 256:
                raise MCPError("Invalid MCP catalog")
            for item in entries:
                if not isinstance(item, dict):
                    raise MCPError("Invalid MCP tool")
                tools.append(
                    ToolSpec.model_validate(
                        {k: item[k] for k in ("name", "description", "inputSchema") if k in item}
                    )
                )
            cursor = page.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen or len(seen) >= 32:
                raise MCPError("Invalid MCP pagination")
            seen.add(cursor)


class HTTPMCPClient(MCPClient):
    def __init__(
        self, config: MCPServerConfig, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        super().__init__(config)
        self.url = os.environ.get(config.url_env or "", "")
        dest = urlsplit(self.url)
        if (
            not dest.hostname
            or dest.username
            or dest.password
            or dest.fragment
            or (
                dest.scheme != "https"
                and not (
                    dest.scheme == "http" and dest.hostname in ("127.0.0.1", "::1", "localhost")
                )
            )
        ):
            raise MCPError("Invalid MCP endpoint")
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if config.bearer_token_env:
            secret = os.environ.get(config.bearer_token_env)
            if not secret:
                raise MCPError("Missing MCP credentials")
            headers["Authorization"] = "Bearer " + secret
        self.http = httpx.AsyncClient(
            headers=headers,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=config.timeout_seconds,
        )
        self.session = ""

    async def exchange(self, request: RPCRequest) -> bytes:
        headers = {"MCP-Protocol-Version": VERSION}
        if self.session:
            headers["MCP-Session-Id"] = self.session
        async with self.http.stream(
            "POST", self.url, content=request.model_dump_json().encode(), headers=headers
        ) as response:
            if not response.is_success:
                raise MCPError("MCP HTTP request failed")
            if request.method == "initialize":
                self.session = response.headers.get("mcp-session-id", "")
            if request.id is None:
                return b""
            event_stream = (
                response.headers.get("content-type", "").split(";")[0].strip()
                == "text/event-stream"
            )
            data = bytearray()
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_REPLY:
                    raise MCPError("MCP response exceeds limit")
                data.extend(chunk)
                if event_stream:
                    while True:
                        frame, sep, tail = bytes(data).replace(b"\r\n", b"\n").partition(b"\n\n")
                        if not sep:
                            break
                        data = bytearray(tail)
                        payload = b"\n".join(
                            line[5:].lstrip()
                            for line in frame.splitlines()
                            if line.startswith(b"data:")
                        )
                        if payload and json.loads(payload).get("id") == request.id:
                            return payload
            if event_stream:
                raise MCPError("Incomplete MCP event stream")
            return bytes(data)

    async def close(self) -> None:
        try:
            if self.session:
                async with self.http.stream(
                    "DELETE",
                    self.url,
                    headers={"MCP-Session-Id": self.session, "MCP-Protocol-Version": VERSION},
                ):
                    pass
        finally:
            await self.http.aclose()


class StdioMCPClient(MCPClient):
    def __init__(
        self, config: MCPServerConfig, argv: list[str], environment: dict[str, str]
    ) -> None:
        super().__init__(config)
        self.argv = argv
        self.environment = environment
        self.proc: asyncio.subprocess.Process | None = None

    async def exchange(self, request: RPCRequest) -> bytes:
        if self.proc is None:
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv,
                env=self.environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=MAX_REPLY,
            )
        writer, reader = self.proc.stdin, self.proc.stdout
        assert writer and reader
        writer.write(request.model_dump_json().encode() + b"\n")
        await writer.drain()
        if request.id is None:
            return b""
        received = 0
        while received <= MAX_REPLY:
            line = await reader.readline()
            if not line:
                raise MCPError("MCP server disconnected")
            received += len(line)
            if json.loads(line).get("id") == request.id:
                return line
        raise MCPError("MCP response exceeds limit")

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.stdin:
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except TimeoutError:
            proc.kill()
            await proc.wait()
