from io import StringIO
import pytest
import headers

def test_exception_paths_close_resources(monkeypatch):
    empty = StringIO("")
    monkeypatch.setattr(headers, "open", lambda *a, **k: empty, raising=False)
    with pytest.raises(ValueError, match="^empty file$"):
        headers.read_header("unused")
    assert empty.closed

    class Broken(StringIO):
        def readline(self):
            raise OSError("synthetic read error")
    broken = Broken()
    monkeypatch.setattr(headers, "open", lambda *a, **k: broken)
    with pytest.raises(OSError):
        headers.read_header("unused")
    assert broken.closed

def test_normal_header_and_close(monkeypatch):
    stream = StringIO(" title \nsecond\n")
    monkeypatch.setattr(headers, "open", lambda *a, **k: stream, raising=False)
    assert headers.read_header("unused") == "title"
    assert stream.closed
