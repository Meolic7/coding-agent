from selection import select_ids

def visible_ids(rows, include_archived=False):
    return select_ids(rows, include_archived=include_archived)
