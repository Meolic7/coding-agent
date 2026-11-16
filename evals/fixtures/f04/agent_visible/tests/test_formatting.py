from app.formatting import greeting


def test_greeting_uses_normalized_name():
    assert greeting("  jane   DOE ") == "Hello, Jane Doe!"


def test_greeting_with_empty_name():
    assert greeting("   ") == "Hello, !"
