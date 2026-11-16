from labels import parse_labels

def test_whitespace_unicode_and_empty_parts():
    assert parse_labels(" café , , 東京 ,two words, ") == ["café", "東京", "two words"]
    assert parse_labels("   ") == []

def test_empty_and_plain_input():
    assert parse_labels("") == []
    assert parse_labels("one,two") == ["one", "two"]
