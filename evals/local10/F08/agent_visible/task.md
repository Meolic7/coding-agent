Fix read_header(path) so the opened file is closed on empty input and read errors as well as success. Empty input still raises ValueError('empty file'); success strips the first line.
