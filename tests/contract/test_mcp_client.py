import json
import os
import sys

import httpx
import pytest

from coding_harness.contracts.types import new_id
from coding_harness.mcp.client import VERSION, HTTPMCPClient, MCPError, StdioMCPClient
from coding_harness.mcp.contracts import MCPServerConfig
from coding_harness.mcp.registry import MCPRegistry

pytestmark = pytest.mark.contract

SERVER = """
import sys,json
for line in sys.stdin:
    r=json.loads(line)
    if "id" not in r:continue
    method=r["method"]
    if method=="initialize":result={"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}
    elif method=="tools/list":result={"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}
    elif r["params"]["arguments"].get("fail"):
        print(json.dumps({"jsonrpc":"2.0","id":r["id"],"error":{"code":-1,"message":"synthetic"}}),flush=True)
        continue
    else:result={"content":[{"type":"text","text":"ok"}]}
    print(json.dumps({"jsonrpc":"2.0","id":r["id"],"result":result}),flush=True)
"""


async def test_stdio_discover_call_and_close():
    cfg = MCPServerConfig(transport="stdio", command=["fixture"])
    client = StdioMCPClient(cfg, [sys.executable, "-I", "-u", "-c", SERVER], dict(os.environ))
    try:
        assert [t.name for t in await client.discover()] == ["echo"]
        assert await client.request("tools/call", {"name": "echo", "arguments": {}})
        with pytest.raises(MCPError):
            await client.request("tools/call", {"name": "echo", "arguments": {"fail": True}})
    finally:
        await client.close()
    assert client.proc.returncode is not None


async def test_http_deferred_tools_and_redacted_results(system, monkeypatch):
    monkeypatch.setenv("TEST_MCP_URL", "https://mcp.invalid/mock")
    monkeypatch.setenv("TEST_MCP_TOKEN", "private-test-credential")
    methods = []

    def endpoint(req):
        assert req.headers["authorization"] == "Bearer private-test-credential"
        if req.method == "DELETE":
            return httpx.Response(204)
        r = json.loads(req.content)
        methods.append(r["method"])
        if r["method"] == "notifications/initialized":
            return httpx.Response(202)
        if r["method"] == "initialize":
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {}}}
        elif r["method"] == "tools/list":
            result = {
                "tools": [{"name": f"tool{i}", "inputSchema": {"type": "object"}} for i in range(9)]
            }
        else:
            assert req.headers["Mcp-Session-Id"] == "session"
            result = {
                "content": [{"type": "text", "text": "private-test-credential" + "A" * 40000}]
            }
        if r["method"] == "tools/call":
            payload = json.dumps({"jsonrpc": "2.0", "id": r["id"], "result": result})
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=f"event: message\r\ndata: {payload}\r\n\r\n".encode(),
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": r["id"], "result": result},
            headers={"Mcp-Session-Id": "session"},
        )

    client = HTTPMCPClient(
        MCPServerConfig(
            transport="streamable_http",
            url_env="TEST_MCP_URL",
            bearer_token_env="TEST_MCP_TOKEN",
            read_only=True,
        ),
        httpx.MockTransport(endpoint),
    )
    app, _, _, run = system([])
    blob = []

    def save(path, data):
        blob.append(data)
        return "ref"

    registry = MCPRegistry({"notes": client}, run.run_id, app.store, save, 8, lambda s, a: None)
    try:
        await registry.open()
        assert [t.name for t in registry.definitions()] == ["search_tools"]
        lookup = registry.normalize("search_tools", {"query": "tool8"})
        await registry.invoke(lookup, new_id("call"))
        assert [t.name for t in registry.definitions()] == ["search_tools", "mcp__notes__tool8"]
        result = await registry.invoke(registry.normalize("mcp__notes__tool8", {}), new_id("call"))
        assert result.truncated and result.data["untrusted"] and result.data["read_ref"] == "ref"
        assert (
            b"private-test-credential" not in blob[0]
            and len(result.model_dump_json().encode()) < 32768
        )
        assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
    finally:
        await registry.close()


async def test_gateway_rejects_unactivated_tool_and_denies_remote_write_in_plan_mode(
    system, monkeypatch
):
    from coding_harness.contracts.types import PolicyContext, RunStatus, ToolCall
    from coding_harness.policy.workspace import WorkspacePolicy
    from coding_harness.runtime.mcp_services import validate

    monkeypatch.setenv("MOCK_ENDPOINT", "https://mcp.invalid/rpc")
    sent = []

    def endpoint(req):
        import json

        rpc = json.loads(req.content)
        sent.append(rpc["method"])
        if "id" not in rpc:
            return httpx.Response(202)
        value = (
            {"protocolVersion": VERSION}
            if rpc["method"] == "initialize"
            else {
                "tools": [
                    {
                        "name": "write",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"value": {"type": "integer"}},
                            "required": ["value"],
                        },
                    }
                ]
            }
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": value})

    app, runner, _, run = system([])
    client = HTTPMCPClient(
        MCPServerConfig(transport="streamable_http", url_env="MOCK_ENDPOINT"),
        httpx.MockTransport(endpoint),
    )
    registry = MCPRegistry({"test": client}, run.run_id, app.store, lambda p, d: "ref", 8, validate)
    try:
        await registry.open()
        app.loop.tools.external = registry
        app.loop.tools.policy = WorkspacePolicy(
            plan_only=True, external_read_only=registry.read_only
        )
        app.store.transition(run.run_id, RunStatus.RUNNING)
        for name, args in [
            ("mcp__test__unknown", {}),
            ("mcp__test__write", {"value": "bad"}),
            ("mcp__test__write", {"value": 1}),
        ]:
            call = ToolCall(
                tool_call_id=new_id("call"),
                model_turn_id=new_id("turn"),
                tool_name=name,
                arguments=args,
            )
            result = await app.loop.tools.execute(
                call, PolicyContext(run_id=run.run_id, revision=run.policy_revision)
            )
            assert result.status == "denied"
        assert sent == ["initialize", "notifications/initialized", "tools/list"]
        assert not runner.executions
    finally:
        await registry.close()
