import pytest

from coding_harness.tools.replacements import ReplacementError, diff_preview, replace_text
from coding_harness.tools.schema import Replacement

pytestmark = pytest.mark.unit


def replace(source, old, new):
    modes = []
    result = replace_text(source.encode(), [Replacement(old_text=old, new_text=new)], modes)
    return result.decode(), modes


def test_whitespace_and_ambiguous():
    assert replace("a  \nb\n", "a\nb", "x") == ("x\n", ["whitespace_normalized"])
    with pytest.raises(ReplacementError, match="multiple"):
        replace("a  \nb\na   \nb\n", "a\nb", "x")


def test_indent_adjusted_and_tabs_rejected():
    assert replace("    a\n        b\n", "a\n    b", "c\n    d") == (
        "    c\n        d\n",
        ["indent_adjusted"],
    )
    with pytest.raises(ReplacementError):
        replace("    a\n\t    b\n", "a\n    b", "c")


def test_preview_is_bounded_and_skips_no_op():
    assert diff_preview(b"a", b"a") == {}
    preview = diff_preview(b"", ("界" * 1000).encode())
    assert len(preview["diff_preview"].encode()) <= 2048
    assert preview["diff_truncated"]
