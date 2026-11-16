from format_cache import Formatter

def test_same_pair_reuses_result():
    formatter = Formatter()
    assert formatter.render(3, "#") == "#3"
    assert formatter.render(3, "#") == "#3"
    assert formatter.calls == 1
