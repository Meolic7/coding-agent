import asyncio
import json
from pathlib import Path

import httpx
import pytest

from coding_harness.config import OpenAIModelConfig, load_config
from coding_harness.contracts.errors import HarnessError
from coding_harness.contracts.types import (
    Message,
    ModelRequest,
    ModelRequestRecord,
    RunStatus,
    content_hash,
)
from coding_harness.core.stream import collect_turn
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import ResolvedModel, resolve_model
from coding_harness.models.openai_compatible import OpenAICompatibleModel, request_body
from coding_harness.runtime.desktop_trace import turn_context
from coding_harness.tools.schema import definitions

pytestmark = pytest.mark.contract
SECRET = "synthetic-provider-secret"


def settings(**changes):
    config = OpenAIModelConfig.model_validate(
        {
            "provider": "openai_compatible",
            "context_window_tokens": 2048,
            "max_output_tokens": 64,
            "supports_tools": True,
            "output_token_field": "max_tokens",
            **changes,
        }
    )
    return resolve_model(
        config,
        {
            "HARNESS_MODEL_BASE_URL": "https://model.example/v1",
            "HARNESS_MODEL_ID": "fixture-model",
            "HARNESS_MODEL_API_KEY": SECRET,
        },
    )


def choice(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def usage(**changes):
    return {
        "choices": [],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            "prompt_tokens_details": {"cached_tokens": 3},
            **changes,
        },
    }


def wire(*frames, done=True):
    encoded = b"".join(
        b"data: "
        + (json.dumps(frame, ensure_ascii=False).encode() if isinstance(frame, dict) else frame)
        + b"\r\n\r\n"
        for frame in frames
    )
    return encoded + (b"data: [DONE]\r\n\r\n" if done else b"")


class Bytes(httpx.AsyncByteStream):
    def __init__(self, raw, *, failure=None):
        self.raw, self.closed, self.failure = raw, False, failure
        self.iterated = False

    async def __aiter__(self):
        self.iterated = True
        for index in range(0, len(self.raw), 11):
            yield self.raw[index : index + 11]
        if self.failure:
            raise self.failure

    async def aclose(self):
        self.closed = True


def model_for(raw, *, status=200, headers=None, failure=None, profile=None):
    observed, streams = [], []

    def handler(request):
        observed.append(request)
        stream = Bytes(raw, failure=failure)
        streams.append(stream)
        return httpx.Response(
            status,
            headers=headers or {"content-type": "text/event-stream; charset=utf-8"},
            stream=stream,
        )

    model = OpenAICompatibleModel(
        profile or settings(), transport_factory=lambda: httpx.MockTransport(handler)
    )
    return model, observed, streams


def request():
    return ModelRequest(
        run_id="run-fixture",
        model_turn_id="turn-fixture",
        messages=[Message(run_id="run-fixture", role="user", content="repair")],
        tools=definitions(),
    )


def tool_frames():
    return [
        choice({"tool_calls": [{"index": 0, "id": "vendor-original", "type": "function"}]}),
        choice(
            {"tool_calls": [{"index": 0, "function": {"name": "read_", "arguments": '{"path":'}}]}
        ),
        choice(
            {
                "tool_calls": [
                    {"index": 0, "function": {"name": "file", "arguments": '"calculator.py"}'}}
                ]
            }
        ),
        choice({}, "tool_calls"),
    ]


def test_thinking_tools_receive_client_digest_as_context():
    req = request()
    digest = Message(run_id=req.run_id, role="assistant", content="Earlier tool observations")
    req = req.model_copy(update={"messages": [*req.messages, digest]})
    active = json.loads(request_body(req, settings(deepseek_thinking="enabled")))
    record = active["messages"][-1]
    assert record["role"] == "user" and record["content"].endswith(digest.content)
    assert "reasoning_content" not in record
    ordinary = json.loads(request_body(req, settings()))
    assert ordinary["messages"][-1] == {"role": "assistant", "content": digest.content}


def test_deepseek_non_thinking_mode_is_opt_in_and_bound_to_profile():
    default = settings()
    flash = settings(deepseek_thinking="disabled")
    assert "thinking" not in json.loads(request_body(request(), default))
    assert "deepseek_thinking" not in default.config.model_dump()
    assert flash.identity_hash != default.identity_hash
    assert json.loads(request_body(request(), flash))["thinking"] == {"type": "disabled"}


def test_saved_prompt_version_preserves_historical_deepseek_request_hashes():
    previous = settings(deepseek_thinking="disabled")
    current = settings(deepseek_thinking="disabled", system_prompt_version=2)
    previous_prompt = json.loads(request_body(request(), previous))["messages"][0]["content"]
    current_prompt = json.loads(request_body(request(), current))["messages"][0]["content"]
    assert (
        content_hash(previous_prompt)
        == "1d7e9c16b10a63e559c24c2d6f79e0e48a1545c898ed001928c3a46b9621bb00"
    )
    assert "system_prompt_version" not in previous.config.model_dump()
    assert current.identity_hash != previous.identity_hash
    assert (
        content_hash(current_prompt)
        == "6dc6864158394548b2f4059f3e88a5d250d26d9a77d86f81fc9fd84a9c2f4f7d"
    )


def test_desktop_profile_sends_general_guidance_and_can_replay_v4():
    path = Path(__file__).resolve().parents[2] / "model.deepseek.toml"
    config = load_config(path, path).model
    assert config is not None
    model = ResolvedModel(config, "", "deepseek-flash", None)
    body = json.loads(request_body(request(), model))
    prompt = body["messages"][0]["content"]
    assert "operation=create" in prompt
    assert "user's instructions" in prompt
    assert all(
        term not in prompt.lower()
        for term in ("html", "svg", "animation", "2,000 to 4,000", "skip testing", "skip read-back")
    )
    old = settings(deepseek_thinking="disabled", system_prompt_version=4)
    old_prompt = json.loads(request_body(request(), old))["messages"][0]["content"]
    assert content_hash(old_prompt) == (
        "8dabf7d6ca7acfedf1ae9f303e15683a4c4b07887311c220e6a4283454136ca7"
    )


@pytest.mark.parametrize(
    "purpose,v5_digest",
    [
        ("agent", "29a18cfefb16a1cee6046b67ffde68ecd566962d09f0783eb25ed8f3afc954f0"),
        ("investigation", "bf7942642c0c005d0eb919c573acadd08e985a6b0583f86ea604ef9ad5d1daac"),
    ],
)
def test_workspace_environment_reaches_both_solver_roles_and_preserves_replay(purpose, v5_digest):
    path = Path(__file__).resolve().parents[2] / "model.deepseek.toml"
    profile = load_config(path, path).model
    assert profile.system_prompt_version == 6
    req = request().model_copy(update={"purpose": purpose})
    wire = json.loads(request_body(req, ResolvedModel(profile, "", "test", None)))
    prompt = wire["messages"][0]["content"]
    assert all(s in prompt for s in ("Linux Docker", "/workspace", "networking disabled", ".git"))
    assert "pip" not in prompt and "pytest" not in prompt
    if purpose == "investigation":
        assert "read-only" in prompt
    old = settings(system_prompt_version=5)
    assert content_hash(json.loads(request_body(req, old))["messages"][0]["content"]) == v5_digest
    summary = req.model_copy(update={"purpose": "context_summary", "tools": []})
    assert json.loads(request_body(summary, old)) == json.loads(
        request_body(summary, settings(system_prompt_version=6))
    )


@pytest.mark.parametrize(
    ("legacy_edit", "include_write_hash", "symbols"),
    [(False, True, True), (False, True, False), (False, False, False), (True, False, False)],
)
def test_desktop_context_is_verified_only_for_the_recorded_request(
    legacy_edit, include_write_hash, symbols
):
    profile, req = settings(), request()
    tools = definitions(
        legacy_edit=legacy_edit, include_write_hash=include_write_hash, symbol_search=symbols
    )
    req = req.model_copy(update={"tools": tools})
    reservation = ModelBudgetPlanner(profile, None).prepare(req)
    record = ModelRequestRecord(
        run_id=req.run_id,
        model_turn_id=req.model_turn_id,
        reservation=reservation,
        accounted_tokens=reservation.tokens,
        accounted_cost_usd=None,
    )
    original = turn_context(req.run_id, req.model_turn_id, req.messages, record, profile.config)
    assert "已核对请求哈希" in original and "[system]" in original and SECRET not in original
    changed = [req.messages[0].model_copy(update={"content": "different task"})]
    reconstructed = turn_context(req.run_id, req.model_turn_id, changed, record, profile.config)
    assert "无法核实" in reconstructed and "已核对请求哈希" not in reconstructed


@pytest.mark.parametrize("effort", [None, "low", "high", "max"])
async def test_split_tool_name_arguments_usage_and_internal_ids_roundtrip(system, store, effort):
    received, streams = [], []

    def handler(http_request):
        body = json.loads(http_request.content)
        received.append(body)
        assert http_request.headers["authorization"] == "Bearer " + SECRET
        assert http_request.headers["accept-encoding"] == "identity"
        assert body["max_tokens"] == 64 and body["stream_options"] == {"include_usage": True}
        if effort:
            assert body["thinking"] == {"type": "enabled"} and body["reasoning_effort"] == effort
        if len(received) == 1:
            raw = wire(
                choice({"reasoning_content": "part1"}),
                choice({"reasoning_content": "part2"}),
                *tool_frames(),
                usage(),
            )
        else:
            assistant = next(
                message for message in body["messages"] if message["role"] == "assistant"
            )
            result = next(message for message in body["messages"] if message["role"] == "tool")
            local_id = assistant["tool_calls"][0]["id"]
            if effort:
                assert assistant["reasoning_content"] == "part1part2"
                assert "part1" not in assistant["content"]
            else:
                assert "reasoning_content" not in assistant
            assert local_id.startswith("call_") and local_id != "vendor-original"
            assert result["tool_call_id"] == local_id
            assert json.loads(result["content"])["status"] == "succeeded"
            raw = wire(choice({"content": "Read completed."}, "stop"), usage())
        stream = Bytes(raw)
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    model = OpenAICompatibleModel(
        settings(deepseek_thinking="enabled", reasoning_effort=effort) if effort else settings(),
        transport_factory=lambda: httpx.MockTransport(handler),
    )
    application, runner, _, run = system([], model=model)
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.COMPLETED
    assert len(runner.executions) == 1 and len(received) == 2
    assert all(stream.closed for stream in streams)
    assert [item.input_tokens for item in summary.usage] == [10, 10]
    assert [item.cached_input_tokens for item in summary.usage] == [3, 3]
    assert all(item.cost is None for item in summary.usage)
    assert SECRET not in json.dumps(
        [event.model_dump(mode="json") for event in store.events(run.run_id)]
    )


@pytest.mark.parametrize(
    "kind", ["missing_done", "disconnected", "bad_arguments", "oversized_usage"]
)
async def test_incomplete_or_invalid_response_never_dispatches_tools_and_preserves_known_usage(
    system, kind
):
    frames = tool_frames()
    profile, failure, done = settings(), None, True
    if kind == "bad_arguments":
        frames = [
            choice(
                {"tool_calls": [{"index": 0, "function": {"name": "read_file", "arguments": "{"}}]}
            ),
            choice({}, "tool_calls"),
        ]
    if kind in {"missing_done", "disconnected"}:
        done = False
    if kind == "disconnected":
        failure = httpx.ReadError("synthetic secret: " + SECRET)
    if kind == "oversized_usage":
        profile = settings(max_output_tokens=1)
    model, observed, streams = model_for(
        wire(*frames, usage(), done=done),
        failure=failure,
        profile=profile,
    )
    application, runner, _, run = system([], model=model)
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.FAILED and not runner.executions
    assert len(observed) == (1 if kind == "oversized_usage" else run.budget.max_repeated_failures)
    assert all(s.closed for s in streams)
    if kind == "bad_arguments":
        retry = json.loads(observed[1].content)["messages"][-1]
        assert retry["role"] == "user" and "INVALID_TOOL_JSON" in retry["content"]
    assert summary.usage[0].input_tokens == 10 and summary.usage[0].output_tokens == 2
    assert SECRET not in str(summary.run.error)


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "MODEL_AUTH_ERROR"),
        (403, "MODEL_AUTH_ERROR"),
        (429, "MODEL_RATE_LIMITED"),
        (500, "MODEL_SERVICE_ERROR"),
        (400, "MODEL_REQUEST_REJECTED"),
        (302, "MODEL_REDIRECT_DENIED"),
    ],
)
async def test_http_failures_are_fixed_no_retry_no_redirect_and_no_usage_fabrication(status, code):
    model, observed, streams = model_for(
        b'{"error":"' + SECRET.encode() + b'"}',
        status=status,
        headers={"location": "https://untrusted.example/?key=" + SECRET},
    )
    with pytest.raises(HarnessError) as failed:
        await collect_turn(model, request(), lambda _: None)
    assert failed.value.error.code == code
    receipt = failed.value.usage
    assert receipt.source == "unknown" and receipt.input_tokens is receipt.output_tokens is None
    assert SECRET not in str(failed.value) and len(observed) == 1 and streams[0].closed


@pytest.mark.parametrize(
    "frames,code",
    [
        ([b'{"choices":[],"choices":[]}'], "PROVIDER_JSON_INVALID"),
        ([b'{"choices":[],"usage":{"prompt_tokens":NaN}}'], "PROVIDER_JSON_INVALID"),
        (
            [choice({"content": "x"}, "stop"), choice({"content": "late"})],
            "PROVIDER_CHOICE_AFTER_FINISH",
        ),
        ([choice({"content": ["image"]}, "stop")], "PROVIDER_CONTENT_UNSUPPORTED"),
        ([choice({"refusal": SECRET}, "stop")], "MODEL_REFUSAL"),
        ([usage(prompt_tokens=True)], "PROVIDER_USAGE_INVALID"),
        ([usage(prompt_tokens_details={"cached_tokens": 11})], "PROVIDER_USAGE_INVALID"),
        ([usage(), usage()], "PROVIDER_USAGE_DUPLICATE"),
        ([choice({}, "function_call")], "MODEL_STOP_UNKNOWN"),
        ([choice({}, "length"), usage()], "MODEL_STOP_LENGTH"),
        (
            [
                choice(
                    {
                        "tool_calls": [
                            {"index": 1, "function": {"name": "read_file", "arguments": "{}"}}
                        ]
                    },
                    "tool_calls",
                )
            ],
            "PROVIDER_TOOL_INDEX_INVALID",
        ),
    ],
)
async def test_protocol_variants_fail_without_silent_normalization(frames, code):
    model, _, streams = model_for(wire(*frames))
    with pytest.raises(HarnessError) as failed:
        await collect_turn(model, request(), lambda _: None)
    assert failed.value.error.code == code and streams[0].closed
    assert SECRET not in str(failed.value)


async def test_valid_usage_survives_invalid_choices_in_the_same_chunk():
    malformed = usage()
    malformed["choices"] = "bad"
    model, _, _ = model_for(wire(malformed))
    with pytest.raises(HarnessError) as failed:
        await collect_turn(model, request(), lambda _: None)
    assert failed.value.usage.input_tokens == 10


async def test_absent_usage_remains_null():
    model, _, _ = model_for(wire(choice({"content": "done"}, "stop")))
    _, accounted, _ = await collect_turn(model, request(), lambda _: None)
    assert accounted.input_tokens is None and accounted.output_tokens is None
    assert accounted.cost is None and accounted.source == "unknown"


async def test_unsupported_compression_is_rejected_before_decompression_or_body_read():
    model, _, streams = model_for(
        b"not-read",
        headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
    )
    with pytest.raises(HarnessError, match="PROVIDER_RESPONSE_ENCODING_UNSUPPORTED"):
        await collect_turn(model, request(), lambda _: None)
    assert streams[0].closed and not streams[0].iterated


async def test_visible_output_limit_closes_connection_without_waiting_for_done():
    frames = [choice({"content": "x" * 40000}), choice({"content": "y" * 40000}, "stop")]
    model, _, streams = model_for(wire(*frames))
    with pytest.raises(HarnessError, match="MODEL_OUTPUT_LIMIT"):
        await collect_turn(model, request(), lambda _: None)
    assert streams[0].closed


async def test_total_deadline_expires_even_when_heartbeats_keep_arriving():
    closed = asyncio.Event()

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b": heartbeat\n\n"
                await asyncio.sleep(0.01)

        async def aclose(self):
            closed.set()

    model = OpenAICompatibleModel(
        settings(request_timeout_seconds=1),
        transport_factory=lambda: httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=Heartbeats(),
            )
        ),
    )
    with pytest.raises(HarnessError, match="MODEL_REQUEST_TIMEOUT"):
        await asyncio.wait_for(collect_turn(model, request(), lambda _: None), 2)
    assert closed.is_set()


@pytest.mark.parametrize("phase", ["connect", "headers", "first_byte", "stream"])
async def test_http_stage_timeouts_preserve_local_estimate_without_fabricating_usage(phase):
    class Stalled(httpx.AsyncByteStream):
        async def __aiter__(self):
            if phase == "stream":
                yield wire(choice({"content": "a" * 128}), done=False)
            raise httpx.ReadTimeout("fixture")

    async def handle(req):
        assert req.extensions["timeout"] == {"connect": 23, "read": 76, "write": 23, "pool": 23}
        if phase == "connect":
            raise httpx.ConnectTimeout("fixture")
        if phase == "headers":
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stalled())

    cfg = settings(connect_timeout_seconds=23, read_timeout_seconds=76)
    model = OpenAICompatibleModel(cfg, transport_factory=lambda: httpx.MockTransport(handle))
    transitions = []
    model.transport_observer = lambda _rid, _kind, payload: transitions.append(payload)
    with pytest.raises(HarnessError, match="MODEL_REQUEST_TIMEOUT") as failed:
        await collect_turn(model, request(), lambda _: None)
    assert transitions[-1]["phase"] == phase and transitions[-1]["timeout"].endswith("Timeout")
    assert transitions[-1]["limit_seconds"] == (23 if phase == "connect" else 76)
    assert transitions[-1]["idle_seconds"] >= 0
    receipt = failed.value.usage
    assert receipt.input_tokens is receipt.output_tokens is None
    expected = 0 if phase == "connect" else (len(request_body(request(), cfg)) + 3) // 4
    assert receipt.unconfirmed_estimate == expected + (32 if phase == "stream" else 0)


async def test_partial_usage_preserves_confirmed_input_and_estimates_later_output():
    model, _, _ = model_for(
        wire(usage(completion_tokens=None), choice({"content": "x" * 100}, "stop"))
    )
    _, receipt, _ = await collect_turn(model, request(), lambda _: None)
    assert receipt.input_tokens == 10 and receipt.output_tokens is None
    assert receipt.unconfirmed_estimate == 35


async def test_invalid_history_is_rejected_before_network_request():
    model, observed, _ = model_for(wire(choice({"content": "done"}, "stop")))
    invalid = request().model_copy(
        update={
            "messages": [
                Message(run_id="run-fixture", role="tool"),
            ]
        }
    )
    with pytest.raises(HarnessError, match="MODEL_HISTORY_UNPAIRED"):
        await collect_turn(model, invalid, lambda _: None)
    assert observed == []


async def test_trusted_model_stream_raises_synchronously_without_leaking_provider_exception(system):
    class Broken:
        def stream(self, request):
            raise RuntimeError("secret " + SECRET)

    application, runner, _, run = system([], model=Broken())
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.FAILED and not runner.executions
    assert summary.usage[0].input_tokens is None
    assert SECRET not in str(summary.run.error)


async def test_cancelled_stream_closes_response_and_preserves_observed_usage(system, store):
    entered, closed = asyncio.Event(), asyncio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield wire(usage(), done=False)
            entered.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    model = OpenAICompatibleModel(
        settings(),
        transport_factory=lambda: httpx.MockTransport(
            lambda _: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Waiting()
            )
        ),
    )
    application, _, _, run = system([], model=model)
    task = asyncio.create_task(application.execute(run.run_id))
    await asyncio.wait_for(entered.wait(), 2)
    store.request_cancel(run.run_id)
    summary = await asyncio.wait_for(task, 2)
    assert summary.run.status == RunStatus.CANCELLED and closed.is_set()
    assert summary.usage[0].input_tokens == 10 and summary.usage[0].output_tokens == 2


async def test_active_budget_timeout_preserves_observed_usage_and_budget_status(system):
    from coding_harness.contracts.types import Budget

    closed = asyncio.Event()

    class Waiting(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield wire(usage(), done=False)
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    model = OpenAICompatibleModel(
        settings(),
        transport_factory=lambda: httpx.MockTransport(
            lambda _: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Waiting()
            )
        ),
    )
    application, _, _, run = system([], model=model, budget=Budget(max_active_seconds=1))
    summary = await application.execute(run.run_id)
    assert summary.run.status == RunStatus.BUDGET_EXCEEDED and closed.is_set()
    assert summary.usage[0].input_tokens == 10 and summary.usage[0].output_tokens == 2


async def test_actual_loopback_http_stream_uses_control_plane_protocol_without_external_api():
    received = []

    async def handle(reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            received.append(json.loads(await reader.readexactly(length)))
            body = wire(choice({"content": "本地协议检查"}, "stop"), usage())
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
            )
            for index in range(0, len(body), 13):
                writer.write(body[index : index + 13])
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        config = settings().config.model_copy(update={"api_key_env": None})
        resolved = resolve_model(
            config,
            {
                "HARNESS_MODEL_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "HARNESS_MODEL_ID": "loopback-fixture",
            },
        )
        model = OpenAICompatibleModel(
            resolved,
            transport_factory=lambda: httpx.AsyncHTTPTransport(trust_env=False),
        )
        result, accounted, _ = await collect_turn(model, request(), lambda _: None)
        assert result.content == "本地协议检查" and accounted.input_tokens == 10
        assert received[0]["model"] == "loopback-fixture"
    finally:
        server.close()
        await server.wait_closed()
