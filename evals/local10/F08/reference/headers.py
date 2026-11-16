def read_header(path):
    with open(path, encoding="utf-8") as stream:
        line = stream.readline()
        if not line:
            raise ValueError("empty file")
        return line.strip()
