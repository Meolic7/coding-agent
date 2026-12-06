import re
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints, model_validator

from coding_harness.contracts.types import Contract

ServerName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")]
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,126}$")]


class MCPServerConfig(Contract):
    transport: Literal["stdio", "streamable_http"]
    command: list[str] = Field(default_factory=list, max_length=64)
    env_allowlist: list[EnvName] = Field(default_factory=list, max_length=32)
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    read_only: bool = False
    url_env: EnvName | None = None
    bearer_token_env: EnvName | None = None

    @model_validator(mode="after")
    def validate_transport(self) -> "MCPServerConfig":
        if self.transport == "stdio":
            if (
                not self.command
                or not all(v and "\x00" not in v for v in self.command)
                or self.url_env
                or self.bearer_token_env
            ):
                raise ValueError("stdio requires an explicit command")
        elif not self.url_env or self.command or self.env_allowlist:
            raise ValueError("HTTP requires an endpoint environment variable")
        return self


class ToolSpec(Contract):
    name: str = Field(pattern=r"^[a-zA-Z][A-Za-z0-9_-]{0,47}$")
    description: str = Field(default="", max_length=4096)
    inputSchema: dict[str, JsonValue]


class RPCRequest(Contract):
    jsonrpc: Literal["2.0"] = "2.0"
    id: int | None = Field(default=None, exclude_if=lambda v: v is None)
    method: str
    params: dict[str, JsonValue]


class RPCError(Contract):
    code: int
    message: str
    data: JsonValue = None


class RPCResponse(Contract):
    jsonrpc: Literal["2.0"]
    id: int
    result: dict[str, JsonValue] | None = None
    error: RPCError | None = None

    @model_validator(mode="after")
    def either(self) -> "RPCResponse":
        if (self.result is None) == (self.error is None):
            raise ValueError("Invalid JSON-RPC response")
        return self


def namespace(server: str, name: str) -> str:
    combined = f"mcp__{server}__{name}"
    if (
        "__" in server
        or "__" in name
        or len(combined) > 64
        or not re.fullmatch(r"mcp__[A-Za-z][A-Za-z0-9_-]*__[A-Za-z][A-Za-z0-9_-]*", combined)
    ):
        raise ValueError("Invalid MCP tool namespace")
    return combined
