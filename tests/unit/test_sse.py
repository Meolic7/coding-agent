import pytest

from coding_harness.contracts.errors import HarnessError
from coding_harness.models.sse import sse_data

pytestmark = pytest.mark.unit


async def chunks(raw, size):
    for index in range(0, len(raw), size):
        yield raw[index : index + size]


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("size", [1, 7, 4096])
async def test_utf8_bom_comments_multiline_data_and_arbitrary_boundaries(ending, size):
    raw = ending.join(
        [
            b"\xef\xbb\xbf: heartbeat",
            b"event: message",
            "data: 中文".encode(),
            b"data: second",
            b"",
            b"data: [DONE]",
            b"",
            b"",
        ]
    )
    assert [data async for data in sse_data(chunks(raw, size))] == ["中文\nsecond", "[DONE]"]


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"data: unfinished", "PROVIDER_STREAM_INTERRUPTED"),
        (b"data: finished-line\n", "PROVIDER_STREAM_INTERRUPTED"),
        (b"data: \xff\n\n", "PROVIDER_UTF8_INVALID"),
        (b"event: error\ndata: secret\n\n", "PROVIDER_EVENT_UNSUPPORTED"),
        (b"data: " + b"x" * 65537 + b"\n\n", "PROVIDER_LINE_LIMIT"),
        (b"data: " + b"x" * 40000 + b"\ndata: " + b"y" * 40000 + b"\n\n", "PROVIDER_FRAME_LIMIT"),
        (b"data: x\n\n" * 10001, "PROVIDER_EVENT_LIMIT"),
        (b":" * (2 * 1024 * 1024 + 1), "PROVIDER_WIRE_LIMIT"),
    ],
)
async def test_invalid_or_unbounded_frames_stop_with_fixed_errors(raw, code):
    with pytest.raises(HarnessError, match=code) as failed:
        _ = [data async for data in sse_data(chunks(raw, len(raw)))]
    assert "secret" not in failed.value.error.message


async def test_long_stream_with_small_frames_respects_configured_wire_limit():
    frame = b"data: " + b"x" * 4096 + b"\n\n"
    raw = frame * 550
    with pytest.raises(HarnessError, match="PROVIDER_WIRE_LIMIT"):
        _ = [data async for data in sse_data(chunks(raw, 16384))]
    assert len([data async for data in sse_data(chunks(raw, 16384), max_mib=8)]) == 550


async def test_long_generation_can_cross_the_default_frame_limit():
    raw = b"data: x\n\n" * 10002
    assert len([v async for v in sse_data(chunks(raw, 4096), max_frames=10002)]) == 10002
    with pytest.raises(HarnessError, match="PROVIDER_EVENT_LIMIT"):
        _ = [v async for v in sse_data(chunks(raw, 4096), max_frames=10001)]
