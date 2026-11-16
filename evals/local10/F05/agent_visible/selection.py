def select_ids(rows):
    return [row["id"] for row in rows if not row.get("archived", False)]
