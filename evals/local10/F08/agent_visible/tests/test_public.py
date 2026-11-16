from headers import read_header

def test_read_header(tmp_path):
    file = tmp_path / "header.txt"
    file.write_text(" title \nbody\n", encoding="utf-8")
    assert read_header(file) == "title"
