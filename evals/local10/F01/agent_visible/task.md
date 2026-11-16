Fix page_count(items, page_size): empty input needs zero pages, exact multiples must not add an empty page, partial final pages count, and nonpositive sizes still raise ValueError.
