"""Pack intact paragraphs and sentences within one source page."""

import re
from dataclasses import dataclass

MAX_CHARS = 1100
OVERLAP = 150
BLANK_LINE = re.compile(r"(?:\r?\n[ \t]*){2,}")
HARD_LINE = re.compile(r"\r?\n")
SENTENCE_END = re.compile(r"""[。！？]+[”’」』】）]*|[.!?]+["'”’)\]]*(?=\s|$)""")
ABBREVIATION = re.compile(
    r"\b(?:e\.g|i\.e|et al|figs?|eqs?|dr|mr|mrs|ms|vs|ref|no|[A-Z])$", re.IGNORECASE
)


@dataclass(frozen=True)
class Chunk:
    start: int
    end: int
    paragraph_start: int
    paragraph_end: int
    split_level: str


def trimmed(text, start, end):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def paragraphs(text, kind):
    # Office extraction emits one line per paragraph or slide bullet. For PDFs, a
    # single newline commonly means a visual line wrap in the middle of a sentence.
    boundary = HARD_LINE if kind in {"docx", "pptx", "csv"} else BLANK_LINE
    start = 0
    for gap in boundary.finditer(text):
        left, right = trimmed(text, start, gap.start())
        if left < right:
            yield left, right
        start = gap.end()
    left, right = trimmed(text, start, len(text))
    if left < right:
        yield left, right


def units(text, left, right, para):
    if right - left <= MAX_CHARS:
        yield Chunk(left, right, para, para, "paragraph")
        return
    start = left
    for mark in SENTENCE_END.finditer(text, left, right):
        if mark[0] == "." and ABBREVIATION.search(text, max(start, mark.start() - 8), mark.start()):
            continue
        begin, end = trimmed(text, start, mark.end())
        if begin < end:
            yield Chunk(begin, end, para, para, "sentence")
        start = mark.end()
    begin, end = trimmed(text, start, right)
    if begin < end:
        yield Chunk(begin, end, para, para, "sentence")


def page_chunks(text, kind):
    pending = None
    for para, (left, right) in enumerate(paragraphs(text, kind), 1):
        for unit in units(text, left, right, para):
            if pending and unit.end - pending.start <= MAX_CHARS:
                level = (
                    "sentence"
                    if "sentence" in (pending.split_level, unit.split_level)
                    else "paragraph"
                )
                pending = Chunk(pending.start, unit.end, pending.paragraph_start, para, level)
                continue
            if pending:
                yield pending
                pending = None
            if unit.end - unit.start <= MAX_CHARS:
                pending = unit
                continue

            start = unit.start
            while True:
                stop = min(start + MAX_CHARS, unit.end)
                begin, end = trimmed(text, start, stop)
                if begin < end:
                    yield Chunk(begin, end, para, para, "window")
                if stop == unit.end:
                    break
                start = stop - OVERLAP
    if pending:
        yield pending
