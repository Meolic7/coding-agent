from settings import resolve_settings

def test_priority_and_unspecified_cli():
    defaults = {"port": 10, "color": "blue", "keep": True}
    values = {"port": 20, "color": "red"}
    cli = {"port": 30, "color": None}
    assert resolve_settings(defaults, values, cli) == {
        "port": 30, "color": "red", "keep": True}
    assert defaults["port"] == 10 and values["port"] == 20 and cli["color"] is None

def test_default_fallback():
    assert resolve_settings({"port": 10}, {}, {}) == {"port": 10}
