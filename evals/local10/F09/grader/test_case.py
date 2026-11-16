from format_cache import Formatter

def test_configuration_change_recomputes():
    formatter = Formatter()
    assert formatter.render(3, "#") == "#3"
    assert formatter.render(3, "@") == "@3"
    assert formatter.calls == 2
    assert formatter.render(3, "#") == "#3"
    assert formatter.calls == 2

def test_unchanged_pair_and_new_value():
    formatter = Formatter()
    assert formatter.render(3, "#") == "#3"
    assert formatter.render(3, "#") == "#3"
    assert formatter.calls == 1
    assert formatter.render(4, "#") == "#4"
