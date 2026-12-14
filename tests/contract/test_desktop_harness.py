"""Exercise the desktop JSON bridge against the unchanged harness contracts."""

import importlib
import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_desktop_controls import desktop as desktop_fixture

from coding_harness.config import load_config

desktop = desktop_fixture
pytestmark = pytest.mark.contract


def test_visual_preferences_and_separate_credential_dispatch(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, app = desktop
    monkeypatch.setenv("SystemRoot", app.project)
    monkeypatch.setenv("HARNESS_VISION_API_KEY", "unrelated")
    options = app.state()["harness"]
    assert not options["browser"] and not options["view_image"] and options["vision_mode"] == "off"
    base = "http://127.0.0.1:8081/v1"
    saved = app.action("save_connection", dict(name="Images", base_url=base, api_key=""))
    assert saved["ok"], saved
    options.update(
        browser=True, view_image=True, vision_mode="separate", vision_model="vision-test"
    )
    assert not app.action("settings", dict(app.settings, harness=options))["ok"]
    options["vision_connection"] = saved["connection"]["id"]
    assert app.action("settings", dict(app.settings, harness=options))["ok"]
    launches = []

    def capture(
        shell: Path, request: dict[str, Any], env: dict[str, str], announce: Any
    ) -> tuple[None, str]:
        path = Path(request["desktop_config"])
        assert "visual_connection" not in request and base not in path.read_text(encoding="utf-8")
        assert "HARNESS_VISION_API_KEY" not in env
        launches.append((load_config(path, path), env))
        return None, "fixture completed"

    monkeypatch.setattr(ui, "_launch_request", capture)
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["harness"] == options
        reopened.project = app.project
        for mode in ["execute", "readonly", "off"]:
            if mode == "readonly":
                assert reopened.action(
                    "settings", dict(reopened.settings, harness=dict(options, plan_mode="readonly"))
                )["ok"]
            if mode == "off":
                assert reopened.action(
                    "settings", dict(reopened.settings, harness=dict(options, vision_mode="off"))
                )["ok"]
            assert reopened.action("send", {"text": "check"})["ok"]
            reopened._job.result(timeout=10)
    (config, env), (readonly, safe), (local, local_env) = launches
    assert config.visual and config.visual.reviewer and local.visual
    assert config.visual.tools == ("browser", "view_image") and config.visual.review == "separate"
    assert env["HARNESS_VISION_ID"] == "vision-test" and env["HARNESS_VISION_BASE_URL"] == base
    assert config.visual.reviewer.api_key_env is None
    assert readonly.visual is None and "HARNESS_VISION_ID" not in safe
    assert local.visual.reviewer is None and "HARNESS_VISION_ID" not in local_env
    assert os.environ["HARNESS_VISION_API_KEY"] == "unrelated"


def test_panel_preferences_persist_independently_of_profiles_and_other_windows(desktop):
    ui, first = desktop
    before = first.state()
    assert before["layout"] == {"compactSidebar": False, "hideTrace": False}
    assert first.action("settings", first.settings.copy())["ok"]
    profile = first.limits_path.read_bytes()
    with closing(ui.DesktopController()) as second:
        revision = first.state()["revision"]
        assert first.action("set_panel", {"key": "hideTrace", "value": True})["ok"]
        assert first.state(revision)["layout"]["hideTrace"]
        assert second.action("set_panel", {"key": "compactSidebar", "value": True})["ok"]
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["layout"] == {"compactSidebar": True, "hideTrace": True}
        assert reopened.action("set_panel", {"key": "hideTrace", "value": False})["ok"]
        assert reopened.state()["layout"] == {"compactSidebar": True, "hideTrace": False}
    assert first.limits_path.read_bytes() == profile


def test_panel_preferences_reject_invalid_values_and_recover_from_corrupt_data(desktop):
    ui, app = desktop
    for key, value in [("model", True), ("hideTrace", 1), ("compactSidebar", "false")]:
        assert not app.action("set_panel", {"key": key, "value": value})["ok"]
    assert not app.layout_path.exists()
    app.layout_path.parent.mkdir(parents=True, exist_ok=True)
    app.layout_path.write_text("{", encoding="utf-8")
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["layout"] == {"compactSidebar": False, "hideTrace": False}
        assert reopened.action("set_panel", {"key": "compactSidebar", "value": True})["ok"]
        assert json.loads(app.layout_path.read_text()) == {
            "compactSidebar": True,
            "hideTrace": False,
        }


def test_old_profile_enables_dependency_requests_only_in_child(
    desktop: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ui, app = desktop
    monkeypatch.setenv("SystemRoot", app.project)
    monkeypatch.setenv("HARNESS_DESKTOP_REQUEST_DEPENDENCY", "0")
    assert app.action("settings", app.settings.copy())["ok"]
    saved = json.loads(app.limits_path.read_text(encoding="utf-8"))
    del saved["harness"]["request_dependency"]
    app.limits_path.write_text(json.dumps(saved), encoding="utf-8")

    def capture(
        shell: Path, request: dict[str, Any], env: dict[str, str], announce: Any
    ) -> tuple[None, str]:
        assert env["HARNESS_DESKTOP_REQUEST_DEPENDENCY"] == "1"
        assert "request_dependency" not in json.loads(Path(request["desktop_config"]).read_bytes())
        return None, "fixture completed"

    monkeypatch.setattr(ui, "_launch_request", capture)
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["harness"]["request_dependency"] is True
        reopened.project = app.project
        assert reopened.action("send", {"text": "验证页面"})["ok"]
        reopened._job.result(timeout=10)
    assert os.environ["HARNESS_DESKTOP_REQUEST_DEPENDENCY"] == "0"


@pytest.mark.parametrize(
    "prompt_version,result_format", [(7, "balanced"), (8, "lean"), (6, "compact")]
)
def test_desktop_persists_and_dispatches_builtin_profile(
    desktop, monkeypatch, prompt_version, result_format
):
    ui, app = desktop
    # The mock intercepts before PowerShell starts, including on non-Windows CI.
    monkeypatch.setenv("SystemRoot", app.project)
    defaults = app.state()["harness"]
    assert defaults["prompt_version"] == 7 and defaults["result_format"] == "balanced"
    assert defaults["code_intelligence"] and defaults["investigation"] and not defaults["subagents"]
    assert defaults["read_only_ptc"] is False
    assert defaults["request_dependency"] is True
    options = defaults | dict(
        prompt_version=prompt_version,
        result_format=result_format,
        read_only_ptc=True,
        plan_mode="readonly",
        command_timeout_seconds=130,
        persistent_shell=True,
        background_processes=True,
        request_dependency=False,
        subagents=True,
        observation_masking=True,
        max_delegations=2,
        max_parallel_reads=3,
        ruff_diagnostics=True,
        unresolved_syntax_stop=True,
        max_active_seconds=720,
    )
    assert app.action("settings", dict(app.settings, harness=options))["ok"]
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["harness"] == options
        reopened.project = app.project
        actual = {}

        def capture(shell, request, env, announce):
            path = Path(request["desktop_config"])
            assert env["HARNESS_DESKTOP_REQUEST_DEPENDENCY"] == "0"
            assert env["HARNESS_DESKTOP_VERIFICATION"] == env["HARNESS_DESKTOP_ENVIRONMENT"] == "1"
            actual.update(path=path, config=load_config(path, path), model=request["model"])
            assert "compatible_config" not in request
            return None, "fixture completed"

        monkeypatch.setattr(ui, "_launch_request", capture)
        assert reopened.action("send", {"text": "调查代码，列出计划"})["ok"]
        reopened._job.result(timeout=10)
    c = actual["config"]
    assert actual["model"] == ui.MODELS["Flash"] and not actual["path"].exists()
    assert c.model.system_prompt_version == prompt_version
    assert c.model.tool_result_format == result_format
    assert c.read_only_ptc
    assert c.policy.profile == "plan_only" and c.planning_enabled
    assert c.run.max_parallel_reads == 3 and c.run.max_active_seconds == 720
    assert c.sandbox.command_timeout_seconds == 130 and c.sandbox.persistent_shell
    assert c.sandbox.background_processes and c.context.observation_masking
    assert c.hooks.ruff_diagnostics and c.hooks.unresolved_syntax_stop
    assert c.subagents.max_delegations == 2 and c.sandbox.network == "none"


@pytest.mark.parametrize(
    "changes",
    [
        {"extra_toml": '[sandbox]\nnetwork = "host"'},
        {"prompt_version": 9},
        {"result_format": "unknown"},
        {"read_only_ptc": "true"},
        {"request_dependency": "false"},
        {"max_cost_usd": "1"},
        {"max_parallel_reads": 17},
        {
            "extra_toml": (
                '[mcp_servers.demo]\ntransport="streamable_http"\n'
                'url_env="DOC_URL"\nbearer_token_env="deepseek_api_key"'
            )
        },
    ],
)
def test_invalid_settings_leave_previous_profile_intact(desktop, changes):
    _, app = desktop
    before = app.state()["harness"]
    assert app.action("settings", dict(app.settings, harness=before))["ok"]
    saved = app.limits_path.read_bytes()
    assert not app.action("settings", dict(app.settings, harness=before | changes))["ok"]
    assert app.state()["harness"] == before and app.limits_path.read_bytes() == saved


def test_stale_window_does_not_drop_plan_or_new_tool_settings(desktop):
    ui, first = desktop
    with closing(ui.DesktopController()) as second:
        opts = first.state()["harness"] | {"plan_mode": "readonly"}
        assert first.action("settings", dict(first.settings, harness=opts))["ok"]
        stale = second.state()["harness"]
        assert not second.action(
            "settings", dict(second.settings, harness=stale | {"subagents": True})
        )["ok"]
        assert second.action("settings", dict(second.settings, model="V4 Pro", harness=stale))["ok"]
        assert second.state()["harness"]["plan_mode"] == "readonly"


def test_inline_mcp_url_is_persisted_and_scoped_to_launched_task(desktop, monkeypatch):
    ui, app = desktop
    monkeypatch.setenv("SystemRoot", app.project)
    monkeypatch.setenv("OLD_MCP_URL", "http://localhost:8000/mcp")
    public = "https://learn.microsoft.com/api/mcp"
    extra = f"""[mcp_servers.learn]
transport="streamable_http"
url="{public}"
read_only=true
[mcp_servers.legacy]
transport="streamable_http"
url_env="OLD_MCP_URL"
"""
    assert app.action("settings", dict(app.settings, harness={"extra_toml": extra}))["ok"]
    with closing(ui.DesktopController()) as reopened:
        assert reopened.state()["harness"]["extra_toml"] == extra
        reopened.project = app.project

        def capture(shell, request, env, announce):
            path = Path(request["desktop_config"])
            servers = load_config(path, path).mcp_servers
            ref = servers["learn"].url_env
            assert env[ref] == public and servers["learn"].read_only
            assert ref not in os.environ and public not in path.read_text()
            assert servers["legacy"].url_env == "OLD_MCP_URL"
            assert env["OLD_MCP_URL"] == "http://localhost:8000/mcp"
            return None, "fixture completed"

        monkeypatch.setattr(ui, "_launch_request", capture)
        assert reopened.action("send", {"text": "Search the docs"})["ok"]
        reopened._job.result(timeout=10)


@pytest.mark.parametrize(
    "transport,endpoint",
    [
        ("streamable_http", 'url="https://example.com/mcp"\nurl_env="LEGACY"'),
        ("streamable_http", 'url="http://example.com/mcp"'),
        ("streamable_http", 'url="https://user:pass@example.com/mcp"'),
        ("streamable_http", 'url="https://example.com:99999/mcp"'),
        ("streamable_http", "url=42"),
        ("stdio", 'url="https://example.com/mcp"\ncommand=["python"]'),
    ],
)
def test_invalid_inline_endpoint_fails_before_saving(desktop, transport, endpoint):
    _, app = desktop
    extra = f'[mcp_servers.learn]\ntransport="{transport}"\n{endpoint}'
    reply = app.action("settings", dict(app.settings, harness={"extra_toml": extra}))
    assert not reply["ok"] and "pass@example" not in reply["error"]
    assert app.state()["harness"]["extra_toml"] == ""


def test_price_and_mcp_are_loaded_through_core_config(desktop):
    ui, app = desktop
    extra = """mcp_eager_tool_limit=0
[pricing]
model="deepseek-flash"
input_per_million="0.12"
output_per_million="0.75"
source="test fixture"
valid_from="2020-01-01"
valid_until="2099-12-31"
[mcp_servers.docs]
transport="streamable_http"
url_env="DESKTOP_DOCS_URL"
read_only=true
"""
    opts = app.state()["harness"] | {"extra_toml": extra, "max_cost_usd": "0.50"}
    assert app.action("settings", dict(app.settings, harness=opts))["ok"]
    cfg = app.harness.profile(ui.ROOT / "model.deepseek.toml", None, ui.MODELS["Flash"])
    assert cfg.pricing.input_per_million == "0.12" and cfg.run.max_cost_usd == "0.50"
    assert cfg.mcp_servers["docs"].read_only and cfg.mcp_eager_tool_limit == 0


def test_native_messages_auxiliary_client(desktop, monkeypatch):
    import coding_harness.runtime.desktop_models as encrypted

    _, app = desktop
    study = importlib.import_module("study_services")
    monkeypatch.setattr(
        encrypted, "_protect", lambda s, decrypt=False: "test-only" if decrypt else "encrypted"
    )
    profile = dict(
        name="Native",
        base_url="https://messages.test",
        api_key="test-only",
        model_id="fixture",
        protocol="anthropic",
        window=32768,
        output_field="max_tokens",
        stream_usage=True,
    )
    assert app.action(
        "settings", dict(app.settings, model="__new__", input=16000, output=3000, custom=profile)
    )["ok"]
    native = app._selected_model()
    assert native.resolve().config.provider == "anthropic"
    assert native.public()["protocol"] == "anthropic" and "test-only" not in json.dumps(
        native.public()
    )
    events = [
        (
            "message_start",
            {"message": {"role": "assistant", "content": [], "usage": {"input_tokens": 3}}},
        ),
        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "answer"}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}),
        ("message_stop", {}),
    ]

    def handler(req):
        assert str(req.url) == "https://messages.test/v1/messages"
        assert req.headers["x-api-key"] == "test-only" and "Authorization" not in req.headers
        body = json.loads(req.content)
        assert body["system"] == "sys" and body["messages"] == [
            {"role": "user", "content": "question"}
        ]
        assert body["max_tokens"] == 30 and body["stream"]
        return httpx.Response(
            200,
            text="".join(
                f"event: {kind}\ndata: {json.dumps(dict(data, type=kind))}\n\n"
                for kind, data in events
            ),
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        study.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    deltas = []
    assert (
        study.complete(
            native,
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "question"}],
            30,
            deltas.append,
        )
        == "answer"
    )
    assert deltas == ["answer"]


def test_readonly_plan_does_not_auto_apply_parent_patch(desktop, monkeypatch):
    ui, app = desktop
    monkeypatch.setattr(ui, "launch_task", lambda *args, **kw: ("rid", ""))
    monkeypatch.setattr(
        ui, "apply_to_project", lambda *args: pytest.fail("read-only task attempted host writeback")
    )
    rid, err, notice = ui.run_desktop_task(
        app.project, "plan", 500, lambda _: None, ui.AUTO, {"harness": {"plan_mode": "readonly"}}
    )
    assert rid == "rid" and not err and "写回" not in notice
    assert not app.action("run_report", {"id": "other"})["ok"]


def test_export_uses_native_dialog_path_and_validates_current_run(desktop, monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    _, app = desktop
    view = importlib.import_module("desktop_webview")
    monkeypatch.setitem(
        sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(SAVE="save"))
    )
    bridge = view._ConsoleBridge(app)
    bridge._secured = True
    selected = []
    bridge._window = SimpleNamespace(
        get_current_url=lambda: view.APP_URL, create_file_dialog=lambda *args, **kw: selected
    )
    assert not bridge.action("save_run_trace", {"id": "stale"})["ok"]
    monkeypatch.setattr(
        app, "action", lambda name, data: {"ok": True, "trace": {"resourceSpans": []}}
    )
    payload = {"id": "rid", "path": str(tmp_path / "untrusted.json")}
    assert not bridge.action("save_run_trace", payload)["saved"]
    selected.append(str(tmp_path / "export.json"))
    assert bridge.action("save_run_trace", payload)["saved"]
    assert json.loads(Path(selected[0]).read_text()) == {"resourceSpans": []}
    assert not Path(payload["path"]).exists()
