import pytest
from test_context_views import initialize, persist, round_messages
from test_structured_summary import populate, setup

from coding_harness.config import ContextConfig
from coding_harness.context.views import BoundedHistoryContext
from coding_harness.contracts.types import Message

pytestmark = pytest.mark.contract


async def test_structured_prefix_survives_a_small_append(store, monkeypatch):
    rid, ctx, requests = setup(store, monkeypatch)
    populate(store, rid)
    before = await ctx.build(rid)
    count = len(requests)
    msg = Message(run_id=rid, role="user", content="Also explain the result.")
    store.append_message(msg)
    current = await ctx.build(rid)
    assert current == [*before, msg] and len(requests) == count


async def test_observations_mask_only_on_overflow_and_keep_wire_prefix(store):
    rid = initialize(store).run_id
    saved = []

    def save(run, path, raw):
        saved.append((run, path, raw))
        return "artifact_" + "1" * 32

    ctx = BoundedHistoryContext(
        store,
        ContextConfig(
            strategy="evidence_summary",
            estimate_mode="provider_usage",
            max_input_tokens=8000,
            summary_max_input_tokens=256,
            keep_recent_rounds=1,
            observation_masking=True,
        ),
        [],
        "",
        save_observation=save,
    )
    first = round_messages(rid, "A" * 4500)
    persist(store, first)
    assert (await ctx.build(rid))[-2:] == first and not saved
    for _ in range(4):
        persist(store, round_messages(rid, "a" * 30000))
    old = round_messages(rid, "B" * 5000)
    persist(store, old)
    persist(store, round_messages(rid))
    before = await ctx.build(rid)
    assert len(saved) == 1 and b"BBBB" in saved[0][2]
    assert any(m.tool_result and m.tool_result.data.get("read_ref") for m in before)
    tail = round_messages(rid)
    persist(store, tail)
    assert await ctx.build(rid) == [*before, *tail] and len(saved) == 1
    assert old[-1] in store.messages(rid)
