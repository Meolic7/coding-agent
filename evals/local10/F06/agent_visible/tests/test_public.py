from io import StringIO
from cli import main

def test_success_output():
    out, err = StringIO(), StringIO()
    assert main(["Ada"], out, err) == 0
    assert out.getvalue() == "Hello Ada\n" and err.getvalue() == ""
