import importlib
import json
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from test_desktop_controls import desktop as desktop_fixture

from coding_harness.config import load_config
from coding_harness.models.configuration import resolve_model

desktop = desktop_fixture


def custom(app, name, url, key="", **overrides):
    profile = (
        dict(
            name=name,
            base_url=url,
            model_id="vendor/demo",
            api_key=key,
            window=32768,
            output_field="max_completion_tokens",
            stream_usage=False,
        )
        | overrides
    )
    selected = name if name in app.profiles else "__new__"
    return app.action(
        "settings", dict(app.settings, model=selected, input=16384, output=4096, custom=profile)
    )


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI")
def test_save_switch_and_isolate_credentials(desktop, monkeypatch):
    ui, app = desktop
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-built-in")
    assert custom(app, "Remote", "https://one.example/v1", "fixture-custom")["ok"]
    assert custom(app, "Local", "http://127.0.0.1:2345/v1")["ok"]
    assert "fixture-custom" not in app.limits_path.read_text()
    assert "encrypted_key" not in json.dumps(app.state())
    with closing(ui.DesktopController()) as restored:
        assert restored.settings["model"] == "Local"
        assert restored._selected_model().resolve().api_key is None
        assert not custom(restored, "Remote", "https://two.example/v1")["ok"]
        assert custom(restored, "Remote", "https://one.example/v1")["ok"]

        def capture(_, request, env, announce):
            path = Path(request["compatible_config"])
            profile = load_config(path, path).model
            model = resolve_model(profile, env)
            assert model.base_url == "https://one.example/v1"
            assert model.api_key.get_secret_value() == "fixture-custom"
            assert model.model == "vendor/demo" and profile.deepseek_thinking is None
            assert profile.system_prompt_version == 6
            assert (
                profile.output_token_field == "max_completion_tokens" and not profile.stream_usage
            )
            assert "DEEPSEEK_API_KEY" not in env
            assert "fixture-custom" not in path.read_text() + json.dumps(request)
            return "rid", ""

        monkeypatch.setattr(ui, "_launch_request", capture)
        assert ui.launch_task(
            ".", "task", 10000, None, model_options={"connection": restored._selected_model()}
        ) == ("rid", "")
        assert restored.action("settings", dict(restored.settings, model="Flash"))["ok"]
        assert restored._selected_model() == "deepseek-flash"


@pytest.mark.contract
def test_two_windows_preserve_other_connections(desktop):
    ui, first = desktop
    with closing(ui.DesktopController()) as second:
        assert custom(first, "One", "http://localhost:1234/v1")["ok"]
        assert custom(second, "Two", "http://localhost:2345/v1")["ok"]
        assert set(second.profiles) == {"One", "Two"}
        assert custom(second, "One", "http://localhost:3456/v1")["ok"]
        assert not custom(first, "One", "http://localhost:4567/v1")["ok"]
    with closing(ui.DesktopController()) as restored:
        assert restored.profiles["One"].base_url == "http://localhost:3456/v1"


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI")
def test_save_credentials_without_model_and_reuse_after_restart(desktop):
    ui, app = desktop
    base = "https://shared.example/v1"
    first = app.action("save_connection", dict(base_url=base + "/", api_key="fixture-first"))
    assert first["ok"] and first["connection"]["has_key"]
    assert not app.profiles and app.settings["model"] == "Flash"
    assert not app.action("save_connection", dict(base_url=base, api_key=""))["ok"]
    second = app.action("save_connection", dict(name="Work", base_url=base, api_key="fixture-work"))
    assert second["ok"] and first["connection"]["id"] != second["connection"]["id"]
    with closing(ui.DesktopController()) as reopened:
        assert len(reopened.state()["savedConnections"]) == 2
        for result, model, key in [(first, "A", "fixture-first"), (second, "B", "fixture-work")]:
            ref = result["connection"]["id"]
            assert not custom(reopened, model, "https://other.example/v1", connection_id=ref)["ok"]
            assert custom(reopened, model, base, connection_id=ref)["ok"]
            assert reopened._selected_model().resolve().api_key.get_secret_value() == key
        assert len(reopened.state()["savedConnections"]) == 2
        assert custom(reopened, "B", "http://localhost:2345/v1", connection_id="")["ok"]
    with closing(ui.DesktopController()) as reopened:
        assert reopened._selected_model().resolve().api_key is None
        assert custom(reopened, "C", base, connection_id=second["connection"]["id"])["ok"]
        assert reopened._selected_model().resolve().api_key.get_secret_value() == "fixture-work"
        public = json.dumps(reopened.state())
        assert "encrypted_key" not in public
        for secret in ("fixture-work", "fixture-first"):
            assert secret not in public and secret not in app.limits_path.read_text()


@pytest.mark.contract
def test_existing_profiles_are_reusable_without_migration(desktop):
    ui, app = desktop
    base = "http://127.0.0.1:1234/v1"
    assert custom(app, "Existing", base)["ok"]
    assert "connections" not in json.loads(app.limits_path.read_text())
    with closing(ui.DesktopController()) as other:
        (source,) = other.state()["savedConnections"]
        assert source["base_url"] == base and not source["has_key"]
        assert other.action("save_connection", dict(base_url=base, connection_id=source["id"]))[
            "ok"
        ]
        assert custom(app, "Second", base, connection_id=source["id"])["ok"]
        assert len(json.loads(app.limits_path.read_text())["connections"]) == 1


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI")
def test_changing_profile_address_remembers_previously_entered_pair(desktop):
    ui, app = desktop
    base = "https://original.example/v1"
    assert custom(app, "Chat", base, "fixture-old")["ok"]
    assert custom(app, "Chat", "https://new.example/v1", "fixture-new")["ok"]
    with closing(ui.DesktopController()) as reopened:
        old = next(c for c in reopened.state()["savedConnections"] if c["base_url"] == base)
        assert custom(reopened, "Chat 2", base, connection_id=old["id"])["ok"]
        assert reopened._selected_model().resolve().api_key.get_secret_value() == "fixture-old"


@pytest.mark.docker
@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop launcher")
def test_desktop_chat_completions_loopback(desktop, tmp_path, monkeypatch):
    """Exercise the normal launcher, a real HTTP tool-call stream and the Docker edit tool."""
    ui, app = desktop
    key = "offline-fixture-token"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "different-fixture-key")
    received = []

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/custom/v1/chat/completions"
            assert self.headers.get("Authorization") == "Bearer " + key
            assert body["model"] == "vendor/demo" and "max_completion_tokens" in body
            assert not {"thinking", "max_tokens", "stream_options"} & body.keys()
            received.append(body)
            stop = "stop"
            delta = {"content": "done"}
            if "tools" in body and not any(m["role"] == "tool" for m in body["messages"]):
                stop = "tool_calls"
                args = {"operation": "create", "path": "hello.txt", "content": "hello\n"}
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "fixture_call",
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": json.dumps(args)},
                        }
                    ]
                }
            frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": stop}]}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Service) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/custom/v1"
            saved = app.action("save_connection", dict(base_url=base, api_key=key))
            assert saved["ok"]
            assert custom(app, "Fixture", base, connection_id=saved["connection"]["id"])["ok"]
            connection = app._selected_model()
            study = importlib.import_module("study_services")
            assert study.complete(connection, [{"role": "user", "content": "intro"}]) == "done"
            project = tmp_path / "project"
            project.mkdir()
            (project / "README.txt").write_text("Local test")
            rid, error = ui.launch_task(
                str(project),
                "Create hello.txt",
                100000,
                lambda _: None,
                model_options={
                    "connection": connection,
                    "input_limit": 16384,
                    "output_limit": 4096,
                },
            )
            assert rid and not error, error
            patch = ui.verified_patch(rid)
            assert patch.available and "hello.txt" in patch.diff and "+hello" in patch.diff
            assert len(received) == 3 and received[-1]["messages"][-1]["role"] == "tool"
        finally:
            server.shutdown()
            thread.join()
