"""Real offline browser, scripted models, and the desktop trace after export."""

import asyncio
import os
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image

from coding_harness.bootstrap import _tool, build_live_run, prepare_live_model
from coding_harness.config import Config
from coding_harness.contracts.types import StopReason, TextDelta, TurnCompleted, Usage, UsageEvent
from coding_harness.models.scripted import ScriptedModel
from coding_harness.runtime.desktop_trace import read_trace
from coding_harness.runtime.doctor import docker_report
from coding_harness.runtime.visual_tools import read_image
from coding_harness.state.sqlite import SQLiteStore

pytestmark = pytest.mark.docker


@pytest.mark.skipif(
    not os.environ.get("HARNESS_VISUAL_TEST_IMAGE"), reason="Needs local Chromium image"
)
async def test_real_offline_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("HARNESS_MODEL_ID", "offline")
    monkeypatch.setenv("HARNESS_MODEL_API_KEY", "synthetic")
    monkeypatch.setenv("HARNESS_DESKTOP_VERIFICATION", "1")
    monkeypatch.setenv("HARNESS_DESKTOP_ENVIRONMENT", "1")
    config = Config.model_validate(
        {
            "sandbox": {"image": os.environ["HARNESS_VISUAL_TEST_IMAGE"]},
            "model": {
                "provider": "openai_compatible",
                "context_window_tokens": 32000,
                "max_input_tokens": 28000,
                "max_output_tokens": 2048,
                "output_token_field": "max_tokens",
                "supports_tools": True,
                "system_prompt_version": 8,
                "tool_result_format": "balanced",
            },
            "visual": {"browser": True, "view_image": True, "review": "main", "max_reviews": 1},
            "run": {"max_total_tokens": 100000},
        }
    )
    report = await asyncio.to_thread(docker_report, config.sandbox)
    assert report.status == "PREFLIGHT_READY_NOT_VERIFIED", report.blockers
    state = tmp_path / "state"
    project = tmp_path / "scene"
    project.mkdir()
    (project / "scene.html").write_text(
        """<!doctype html><title>Illustration</title>
        <style>#box { background:red;width:60px;height:50px;animation:move 2s linear infinite }
        @keyframes move { to {transform:translateX(300px)} }</style>
        <input id="label">
        <button id="go" onclick="document.title=document.querySelector('input').value">OK</button>
        <div id="box"></div><script>console.error('demo')</script>""",
        encoding="utf-8",
    )
    Image.new("RGB", (40, 30), "red").save(project / "ref.png")
    primary = ScriptedModel(
        [
            _tool(
                "browser",
                {
                    "url": "scene.html",
                    "steps": [
                        {"action": "fill", "selector": "#label", "value": "Ready"},
                        {"action": "click", "selector": "#go"},
                        {"action": "evaluate", "value": "document.title"},
                    ],
                    "timestamps_ms": [0, 500, 1000],
                    "question": "What moves?",
                },
            ),
            _tool("view_image", {"path": "ref.png", "question": "Check this."}),
            [TextDelta(text="complete"), TurnCompleted(stop_reason=StopReason.END)],
        ]
    )
    reviewer = ScriptedModel(
        [
            [
                TextDelta(text="fixture verification"),
                UsageEvent(usage=Usage(input_tokens=1200, output_tokens=12, source="provider")),
                TurnCompleted(stop_reason=StopReason.END),
            ]
        ]
    )
    providers = iter([primary, reviewer])
    monkeypatch.setattr("coding_harness.bootstrap._traced_model", lambda *args: next(providers))
    with closing(SQLiteStore(state / "state.sqlite3")) as store:
        app, run, _ = build_live_run(
            state,
            config,
            prepare_live_model(config),
            project,
            "verify",
            lambda _: None,
            store,
            report,
        )
        result = await app.execute(run.run_id)
        assert result.run.status == "COMPLETED", result.run.error
        attempts = store.attempts(run.run_id)
        assert len(attempts) == 2
        for a in attempts:
            assert a.result and a.result.status == "succeeded", a.result
        first, last = attempts[0].result, attempts[1].result
        assert first and last
        assert first.data["vision"] == "reviewed" and last.data["vision"] == "limit"
        assert first.data["title"] == "Ready" and first.data["errors"] == ["demo"]
        assert first.data["results"] == ['"Ready"']
        assert len(reviewer.requests[0].images) == 3
        assert "fixture verification" in primary.requests[1].model_dump_json()
        assert all(not m.images and "iVBOR" not in m.model_dump_json() for m in primary.requests)
        assert "iVBOR" not in first.model_dump_json()
    trace = read_trace(state, run.run_id)
    assert trace and len(trace.visuals) == 4
    assert any(s.title == "视觉模型请求" and "1200" in s.detail for s in trace.steps)
    assert any(s.parent == trace.visuals[0]["call"] and s.status == "已分析" for s in trace.steps)
    assert [f["ms"] for f in trace.visuals] == [0, 500, 1000, None]
    frames = [read_image(state, run.run_id, str(f["ref"]))[1] for f in trace.visuals]
    assert len(set(frames[:3])) == 3
    assert frames[3] == (project / "ref.png").read_bytes()
