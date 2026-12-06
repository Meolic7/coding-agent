import json

import httpx
import pytest
from pydantic import SecretStr

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.types import (
    Message,
    ModelRequest,
    ModelRequestRecord,
    ToolDefinition,
    ToolResult,
)
from coding_harness.core.stream import collect_turn
from coding_harness.models.anthropic import AnthropicMessagesModel, messages_body
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import ResolvedModel
from coding_harness.state.accounting import settle

pytestmark = pytest.mark.contract


def fixture():
    cfg = OpenAIModelConfig(
        provider="anthropic",
        base_url_env="URL",
        api_key_env="KEY",
        model_env="MODEL",
        context_window_tokens=8000,
        max_output_tokens=500,
        supports_tools=True,
        output_token_field="max_tokens",
    )
    settings = ResolvedModel(cfg, "https://api.invalid", "fixture", SecretStr("mock-key"))
    req = ModelRequest(
        run_id="r",
        model_turn_id="turn",
        messages=[Message(run_id="r", role="user", content="find")],
        tools=[ToolDefinition(name="read_file", description="Read", parameters={"type": "object"})],
    )
    return settings, req


def stream(*, cut=False, reason="tool_use"):
    events = [
        (
            "message_start",
            dict(
                message=dict(
                    role="assistant",
                    content=[],
                    usage=dict(
                        input_tokens=7, cache_read_input_tokens=11, cache_creation_input_tokens=3
                    ),
                )
            ),
        ),
        (
            "content_block_start",
            dict(index=0, content_block=dict(type="thinking", thinking="", signature="")),
        ),
        (
            "content_block_delta",
            dict(index=0, delta=dict(type="thinking_delta", thinking="reason")),
        ),
        ("content_block_delta", dict(index=0, delta=dict(type="signature_delta", signature="sig"))),
        ("content_block_stop", dict(index=0)),
        ("content_block_start", dict(index=1, content_block=dict(type="text", text=""))),
        ("content_block_delta", dict(index=1, delta=dict(type="text_delta", text="Looking"))),
        ("content_block_stop", dict(index=1)),
        (
            "content_block_start",
            dict(
                index=2,
                content_block=dict(type="tool_use", id="toolu_fixture", name="read_file", input={}),
            ),
        ),
        (
            "content_block_delta",
            dict(index=2, delta=dict(type="input_json_delta", partial_json='{"path":')),
        ),
        (
            "content_block_delta",
            dict(index=2, delta=dict(type="input_json_delta", partial_json='"x"}')),
        ),
        ("content_block_stop", dict(index=2)),
        ("message_delta", dict(delta={"stop_reason": reason}, usage={"output_tokens": 9})),
        ("message_stop", {}),
    ]
    if cut:
        events = events[:7]
    return "".join(
        f"event: {name}\ndata: {json.dumps(dict(type=name, **data))}\n\n" for name, data in events
    )


async def test_messages_wire_signature_cache_usage_and_followup():
    settings, req = fixture()

    def reply(r):
        assert r.url.path == "/v1/messages" and r.headers["x-api-key"] == "mock-key"
        assert "authorization" not in r.headers and "anthropic-version" in r.headers
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(stream().encode()),
        )

    model = AnthropicMessagesModel(settings, transport_factory=lambda: httpx.MockTransport(reply))
    message, usage, reason = await collect_turn(model, req, lambda _: None)
    assert (message.content, message.reasoning_content, str(reason)) == (
        "Looking",
        "reason",
        "tool_calls",
    )
    assert (
        usage.input_tokens,
        usage.cached_input_tokens,
        usage.cache_creation_input_tokens,
        usage.output_tokens,
    ) == (21, 11, 3, 9)
    (call,) = message.tool_calls
    assert call.arguments == {"path": "x"}
    req.messages.extend(
        [
            message,
            Message(
                run_id="r",
                role="tool",
                tool_result=ToolResult(tool_call_id=call.tool_call_id, status="succeeded"),
            ),
        ]
    )
    body = messages_body(req, settings)
    data = json.loads(body)
    assert body.count(b"cache_control") == 3
    assert data["messages"][-2]["content"][0]["signature"] == "sig"
    assert data["messages"][-1]["content"][0]["tool_use_id"] == "toolu_fixture"
    import hashlib

    assert (
        ModelBudgetPlanner(settings, None).prepare(req).prompt_hash
        == hashlib.sha256(body).hexdigest()
    )


async def test_interruption_preserves_received_usage_and_releases_transport():
    from coding_harness.contracts.errors import HarnessError

    settings, req = fixture()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=httpx.ByteStream(stream(cut=True).encode()),
    )
    model = AnthropicMessagesModel(
        settings, transport_factory=lambda: httpx.MockTransport(lambda _: response)
    )
    with pytest.raises(HarnessError) as raised:
        await collect_turn(model, req, lambda _: None)
    assert raised.value.usage.input_tokens == 21 and raised.value.usage.output_tokens is None
    reserved = ModelBudgetPlanner(settings, None).prepare(req)
    record = ModelRequestRecord(
        run_id=req.run_id,
        model_turn_id=req.model_turn_id,
        reservation=reserved,
        accounted_tokens=reserved.tokens,
        accounted_cost_usd=None,
    )
    closed = settle(record, raised.value.usage, completed=False, error_code=raised.value.error.code)
    assert closed.status == "FAILED" and closed.usage.input_tokens == 21
    assert closed.usage.output_tokens is None and closed.usage.cost_usd is None
    assert response.is_closed
