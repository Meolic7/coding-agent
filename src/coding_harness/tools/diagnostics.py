"""Parse bounded checker output into project-relative diagnostics."""

import json
import re
from pathlib import PurePosixPath

_PY = re.compile(r"^(.+?):(\d+):(\d+): (error|warning|note): (.*?)(?:\s+\[([\w-]+)\])?$")
_TS = re.compile(r"^(.+?)\((\d+),(\d+)\): (error|warning) (TS\d+): (.*)$")


def parse_issues(checker: str, text: str, allowed: set[str], root: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []

    def record(file: str, row: int, col: int, level: str, code: str, message: str) -> None:
        try:
            path = str(PurePosixPath(file).relative_to(root)) if file.startswith("/") else file
        except ValueError:
            return
        if path in allowed and len(items) < 30:
            items.append(
                dict(
                    path=path,
                    line=max(1, row),
                    column=max(1, col),
                    severity=level,
                    code=code,
                    message=message.replace(root + "/", "")[:400],
                )
            )

    if checker == "ruff":
        for item in json.loads(text):
            loc = item["location"]
            record(
                item["filename"], loc["row"], loc["column"], "error", item["code"], item["message"]
            )
    elif checker == "pyright":
        for item in json.loads(text)["generalDiagnostics"]:
            pos = item["range"]["start"]
            record(
                item["file"],
                pos["line"] + 1,
                pos["character"] + 1,
                item["severity"],
                item.get("rule", "pyright"),
                item["message"],
            )
    else:
        for line in text.splitlines():
            if m := (_TS if checker == "tsc" else _PY).match(line):
                if checker == "tsc":
                    file, row, col, level, code, msg = m.groups()
                else:
                    file, row, col, level, msg, code = m.groups()
                record(file, int(row), int(col), level, code or checker, msg)
    return items
