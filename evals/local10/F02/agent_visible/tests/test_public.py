from labels import parse_labels

def test_simple_labels():
    assert parse_labels("one,two") == ["one", "two"]
