"""Compose trusted HTTP endpoints and isolated Docker stdio services."""

import asyncio
import os

from pydantic import JsonValue

from coding_harness.config import Config
from coding_harness.contracts.interfaces import StateStore
from coding_harness.contracts.types import new_id
from coding_harness.mcp.client import HTTPMCPClient, MCPClient, MCPError, StdioMCPClient
from coding_harness.mcp.registry import MCPRegistry
from coding_harness.state.artifacts import LocalArtifacts


def validate(schema: dict[str, JsonValue], args: dict[str, JsonValue]) -> None:
    from jsonschema.validators import Draft202012Validator
    from referencing import Registry

    try:
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, registry=Registry()).validate(args)
    except Exception:
        raise MCPError("Arguments do not match the MCP input schema") from None


class ContainerStdio(StdioMCPClient):
    container_name: str

    async def close(self) -> None:
        if self.proc is None:
            return
        try:
            await super().close()
        finally:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "rm",
                "--force",
                self.container_name,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await asyncio.wait_for(proc.wait(), 15):
                raise MCPError("MCP container cleanup unconfirmed")


def mcp_registry(
    config: Config, run_id: str, image: str, store: StateStore, artifacts: LocalArtifacts
) -> MCPRegistry:
    clients: dict[str, MCPClient] = {}
    for name, server in config.mcp_servers.items():
        if server.transport == "streamable_http":
            clients[name] = HTTPMCPClient(server)
        else:
            container_name = new_id("mcp")
            cmd = [
                "docker",
                "run",
                "-i",
                "--pull=never",
                "--name",
                container_name,
                "--network=none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=32m",
                "--user",
                "10001:10001",
                "--memory",
                "256m",
                "--pids-limit",
                "64",
                "--cpus",
                "1",
            ]
            for key in server.env_allowlist:
                cmd.extend(["--env", key])
            cmd.extend(["--entrypoint", server.command[0], image, *server.command[1:]])
            client = ContainerStdio(server, cmd, dict(os.environ))
            client.container_name = container_name
            clients[name] = client
    return MCPRegistry(
        clients, run_id, store, artifacts.save_read, config.mcp_eager_tool_limit, validate
    )
