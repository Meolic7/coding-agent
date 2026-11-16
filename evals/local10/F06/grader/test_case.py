from io import StringIO
from cli import main

def test_invalid_exit_and_channels():
    for args in ([], ["one", "two"]):
        out, err = StringIO(), StringIO()
        assert main(args, out, err) == 2
        assert out.getvalue() == ""
        assert err.getvalue() == "usage: greet NAME\n"

def test_success_exit_and_channels():
    out, err = StringIO(), StringIO()
    assert main(["東京"], out, err) == 0
    assert out.getvalue() == "Hello 東京\n" and err.getvalue() == ""
