from settings import resolve_settings

def test_default_fallback():
    assert resolve_settings({"port": 10}, {}, {}) == {"port": 10}
