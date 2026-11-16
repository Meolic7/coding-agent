def select_ids(rows, include_archived=False):
    return [row["id"] for row in rows
            if include_archived or not row.get("archived", False)]
