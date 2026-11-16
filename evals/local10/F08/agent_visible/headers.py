def read_header(path):
    stream = open(path, encoding="utf-8")
    line = stream.readline()
    if not line:
        raise ValueError("empty file")
    stream.close()
    return line.strip()
