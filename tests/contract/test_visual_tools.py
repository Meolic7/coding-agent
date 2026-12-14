"""Visual tool boundaries, one-shot multimodal requests and independent model accounting."""

import base64
import io
import json
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from pydantic import JsonValue, ValidationError
from test_desktop_controls import desktop as desktop_fixture

from coding_harness.config import OpenAIModelConfig
from coding_harness.contracts.types import (
    Budget,
    ExecutionRequest,
    ModelReservation,
    PolicyContext,
    RunStatus,
    StopReason,
    TextDelta,
    TurnCompleted,
    Usage,
    UsageEvent,
    content_hash,
    new_id,
)
from coding_harness.core.application import Application
from coding_harness.models.budget import ModelBudgetPlanner
from coding_harness.models.configuration import ResolvedModel
from coding_harness.models.openai_compatible import request_body
from coding_harness.models.scripted import ScriptedModel
from coding_harness.models.transport_trace import RequestProgress
from coding_harness.policy.workspace import WorkspacePolicy
from coding_harness.runtime.vision import VisualReviewer
from coding_harness.runtime.visual_tools import read_image, visual_result
from coding_harness.state.artifacts import LocalArtifacts
from coding_harness.state.sqlite import SQLiteStore
from coding_harness.tools.schema import definitions, normalize

pytestmark = pytest.mark.contract
desktop = desktop_fixture
TOOLS = ("browser", "view_image")


@pytest.fixture
def image_root() -> Iterator[Path]:
    # Keep generated artifact paths within the Windows path limit.
    with TemporaryDirectory() as directory:
        yield Path(directory)


def picture() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (30, 20), "blue").save(out, "PNG")
    return out.getvalue()


def capture(rid: str, root: Path) -> Any:
    action = normalize(
        "browser", {"url": "index.html", "timestamps_ms": [0, 300]}, visual_tools=TOOLS
    )
    request = ExecutionRequest(
        run_id=rid, attempt_id=new_id("attempt"), tool_call_id="shot", action=action
    )
    raw = base64.b64encode(picture()).decode()
    return visual_result(
        request,
        json.dumps({"images": [raw, raw], "title": "test"}).encode(),
        LocalArtifacts(root, rid),
    )


def test_visual_tools_are_opt_in_serialized_and_scoped() -> None:
    assert not set(TOOLS) & {t.name for t in definitions()}
    assert {t.name for t in definitions(visual_tools=("browser",))} - {
        t.name for t in definitions()
    } == {"browser"}
    cases: list[tuple[str, dict[str, JsonValue]]] = [
        ("browser", {"url": "ui.html"}),
        ("view_image", {"path": "x.jpg"}),
    ]
    for tool, args in cases:
        with pytest.raises(LookupError):
            normalize(tool, args)
        action = normalize(tool, args, visual_tools=TOOLS)
        ctx = PolicyContext(run_id="run", revision="workspace-v1")
        assert WorkspacePolicy().evaluate(action, ctx).effect == "ALLOW"
        assert WorkspacePolicy(ask_writes=True).evaluate(action, ctx).effect == "ASK"
        assert WorkspacePolicy(plan_only=True).evaluate(action, ctx).effect == "DENY"
        assert (
            WorkspacePolicy()
            .evaluate(action, ctx.model_copy(update={"profile": "readonly"}))
            .effect
            == "DENY"
        )
    for url in [
        "https://example.org",
        "file:///etc/hosts",
        "../index.html",
        "http://localhost:80@elsewhere/",
        "http://127.0.0.1:65536/",
    ]:
        with pytest.raises(ValidationError):
            normalize("browser", {"url": url}, visual_tools=TOOLS)
    for times in [[2, 1], [0, 0], [0, 1, 2, 3, 4], [10001]]:
        with pytest.raises(ValidationError):
            normalize("browser", {"url": "test.svg", "timestamps_ms": [*times]}, visual_tools=TOOLS)
    normalize("browser", {"url": "http://localhost:3000/page"}, visual_tools=TOOLS)
    with pytest.raises(ValidationError):
        normalize("view_image", {"path": "../../image.jpg"}, visual_tools=TOOLS)


def test_images_are_bound_to_run_and_verified_without_base64_in_history(image_root: Path) -> None:
    tmp_path = image_root
    rid = new_id("run")
    result = capture(rid, tmp_path)
    assert len(result.artifact_refs) == 2 and result.data["vision"] == "local_only"
    ref = result.artifact_refs[0]
    assert read_image(tmp_path, rid, ref) == ("image/png", picture())
    assert "iVBOR" not in result.model_dump_json()
    (tmp_path / rid / "artifacts" / ref).write_bytes(b"tampered")
    with pytest.raises(ValueError):
        read_image(tmp_path, rid, ref)
    with pytest.raises(ValueError):
        read_image(tmp_path, rid, "../" + ref)
    artifacts = LocalArtifacts(tmp_path, rid)
    with pytest.raises(ValueError):
        read_image(tmp_path, rid, artifacts.save("stdout", picture()))
    action = normalize("view_image", {"path": "image.png"}, visual_tools=TOOLS)
    request = ExecutionRequest(
        run_id=rid, attempt_id=new_id("attempt"), tool_call_id="shot", action=action
    )
    for bad in (b'{"images":["YmFk"]}', b'{"images":[]}', b'{"error":"playwright"}'):
        assert visual_result(request, bad, artifacts).status == "failed"


def test_preview_requires_current_run_and_visible_frame(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, image_root: Path
) -> None:
    ui, controller = desktop
    monkeypatch.setattr(ui, "STATE", image_root)
    controller.rid = rid = new_id("run")
    ref, other = capture(rid, ui.STATE).artifact_refs
    controller.trace = SimpleNamespace(
        run=SimpleNamespace(status="COMPLETED"), visuals=[{"ref": ref}]
    )
    response = controller.action("visual_frame", {"id": rid, "ref": ref})
    assert (
        response["ok"]
        and response["image"] == "data:image/png;base64," + base64.b64encode(picture()).decode()
    )
    assert not controller.action("visual_frame", {"id": new_id("run"), "ref": ref})["ok"]
    assert not controller.action("visual_frame", {"id": rid, "ref": other})["ok"]


def planner(name: str, anthropic: bool = False) -> ModelBudgetPlanner:
    config = OpenAIModelConfig(
        provider="anthropic" if anthropic else "openai_compatible",
        context_window_tokens=16384,
        max_input_tokens=12000,
        max_output_tokens=1024,
        output_token_field="max_tokens",
        supports_tools=True,
    )
    return ModelBudgetPlanner(ResolvedModel(config, "https://example.invalid/v1", name, None), None)


@pytest.mark.parametrize("mode", ["main", "separate", "anthropic", "limit", "offline"])
async def test_review_and_shared_budget(image_root: Path, store: SQLiteStore, mode: str) -> None:
    tmp_path = image_root
    primary = planner("main")
    visual = primary if mode == "main" else planner("eye", mode == "anthropic")
    run = Application.initialize_run(
        store,
        "secret task text",
        Budget(max_total_tokens=1000 if mode == "limit" else 100000),
        primary.profile.identity_hash,
        content_hash("test"),
        "docker",
        vision_profile_hash=visual.profile.identity_hash,
    )
    rid = run.run_id
    store.transition(rid, RunStatus.RUNNING)
    turn = new_id("turn")
    reservation = ModelReservation(
        profile=primary.profile,
        prompt_hash=content_hash("test"),
        estimated_input=200,
        output_limit=300,
    )
    store.start_model(rid, turn, reservation)
    with pytest.raises(ValueError, match="configuration mismatch"):
        store.start_helper_model(
            rid,
            new_id("vision"),
            new_id("turn"),
            reservation.model_copy(update={"profile": planner("other").profile}),
        )
    result = capture(rid, tmp_path)
    model = ScriptedModel(
        []
        if mode == "offline"
        else [
            [
                TextDelta(text="Check the alignment"),
                UsageEvent(usage=Usage(input_tokens=318, output_tokens=12, source="provider")),
                TurnCompleted(stop_reason=StopReason.END),
            ]
        ]
    )
    reviewer = VisualReviewer(store, tmp_path, model, visual, 1)
    reply = await reviewer.review(rid, "What moved?", result)
    if mode == "limit":
        assert reply.data["vision"] == "skipped" and not model.requests
        return
    record = store.model_requests(rid)[-1]
    assert record.helper_id and record.helper_id.startswith("vision_")
    assert record.reservation.profile == visual.profile
    assert reply.artifact_refs == result.artifact_refs
    if mode == "offline":
        assert record.status == "FAILED" and reply.data["vision"] == "failed"
        return
    assert record.accounted_tokens == 330 and record.status == "SETTLED"
    assert reply.data["review"] == "Check the alignment"
    request = model.requests[0]
    progress = RequestProgress(request, None)
    progress.input_bytes = 8 * 1024 * 1024
    assert progress.usage(Usage()).unconfirmed_estimate == 0
    progress.possibly_sent = True
    assert progress.usage(Usage()).unconfirmed_estimate == record.reservation.estimated_input
    assert progress.usage(Usage(input_tokens=318, output_tokens=12)).unconfirmed_estimate is None
    encoded = request_body(request, visual.settings)
    assert b"secret task text" not in encoded and b"iVBOR" in encoded
    assert (
        "iVBOR"
        not in record.model_dump_json() + request.model_dump_json() + reply.model_dump_json()
    )
    body = json.loads(encoded)
    assert not body.get("tools")
    parts = body["messages"][-1]["content"]
    assert len(parts) == 3 and "What moved?" in parts[0]["text"]
    assert parts[1]["type"] == ("image" if mode == "anthropic" else "image_url")
    assert (await reviewer.review(rid, "again", result)).data["vision"] == "limit"
    assert len(model.requests) == 1
    store.check_model_budget(rid, next_profile=primary.profile)
