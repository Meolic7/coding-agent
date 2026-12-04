"""Structure-first notebook chunks with exact offsets in the reader's page text."""

import re
from dataclasses import dataclass
from statistics import median

MAX_CHARS = 1100
SENTENCE_END = re.compile(r"""(?:[。！？]+[”’」』）】]*|[.!?]+["')”’\]]*(?=\s|$))""")
WORD_END = re.compile(r"\s+")
LINE_END = re.compile(r"\r?\n")
BLANK_LINE = re.compile(r"\r?\n[ \t]*\r?\n")
NUMBERED = re.compile(r"^(\d{1,2}(?:\.\d{1,2})*|[A-Z](?:\.\d+)+)\.?\s+([A-Z\u3400-\u9fff].*)$")
CHAPTER = re.compile(r"^第[零〇一二三四五六七八九十百千万\d]+([章节篇部])")
LABELS = {
    "abstract",
    "introduction",
    "conclusion",
    "conclusions",
    "references",
    "acknowledgments",
    "acknowledgements",
    "摘要",
    "引言",
    "结论",
    "参考文献",
}


@dataclass(frozen=True)
class Chunk:
    start: int
    end: int
    section: tuple[str, ...]
    paragraph_start: int
    paragraph_end: int
    split_level: str


def heading(line, kind):
    if len(line) > 120 or kind == "csv":
        return None
    if kind in {"md", "chat"} and (match := re.fullmatch(r"(#{1,6})\s+(.+?)(?:\s+#+)?", line)):
        return len(match[1]), match[2]
    if match := CHAPTER.match(line):
        return (2 if match[1] == "节" else 1), line
    if line.casefold() in LABELS or re.match(r"^(?:Appendix|Chapter)\s+[A-Z0-9]+\b", line, re.I):
        return 1, line
    if (match := NUMBERED.match(line)) and not line.endswith((".", "?", "!", ";", "。")):
        return match[1].count(".") + 1, line
    return None


def cut(text, start, end, limit, boundaries):
    """Choose the last complete boundary at the coarsest available level."""
    stop = min(start + limit, end)
    if stop == end:
        return stop, None
    # Match against the original string so an artificial end cannot terminate a sentence.
    window = text[start : min(stop + 1, end)]
    for level, pattern in boundaries:
        last = 0
        for match in pattern.finditer(window):
            if match.end() <= limit:
                last = match.end()
        if last:
            return start + last, level
    return stop, "character"


def logical_pages(text):
    """Keep virtual reader pages near 6000 characters, preferring natural breaks."""
    start = 0
    while start < len(text):
        # Avoid creating a tiny page solely because its only newline was near the top.
        lower = min(start + 4500, len(text))
        stop, _ = cut(
            text,
            lower,
            len(text),
            1500,
            (
                ("paragraph", BLANK_LINE),
                ("line", LINE_END),
                ("sentence", SENTENCE_END),
                ("word", WORD_END),
            ),
        )
        yield text[start:stop]
        start = stop


def split_pages(pages, kind, native_headings):
    """Yield (page number, chunk). Paragraph numbering restarts on each reader page."""
    path = []
    fence = None
    for number, page in enumerate(pages, 1):
        if kind == "pptx":
            path.clear()
        hints = native_headings.get(number, {})
        lines = page.splitlines(keepends=True)
        typical_width = median([len(line.strip()) for line in lines if line.strip()] or [0])
        offset = 0
        blocks = []
        current = None
        previous = ""
        for line in lines:
            start, offset = offset, offset + len(line)
            label = line.strip()
            if not label:
                current = None
                continue
            marker = re.match(r"^(\x60{3,}|~{3,})", label) if kind in {"md", "chat"} else None
            in_code = fence is not None or marker is not None
            if marker:
                if fence is None:
                    fence = marker[1]
                elif label.startswith(fence) and not label.strip(fence[0]):
                    fence = None
            title = None if in_code else hints.get(start) or heading(label, kind)
            new_section = title is not None
            if title:
                depth, name = title
                while path and path[-1][0] >= depth:
                    path.pop()
                path.append((depth, name))
            # PDF text often has a hard newline on every visual line.
            short_pdf_line = (
                kind == "pdf"
                and len(previous) < typical_width * 0.8
                and previous.endswith((".", "?", "!", "。", "：", ":"))
            )
            if (
                current is None
                or new_section
                or kind in {"docx", "pptx", "csv"}
                or short_pdf_line
                or label.startswith(("• ", "- ", "* "))
            ):
                current = [start, offset, tuple(name for _, name in path), new_section]
                blocks.append(current)
            else:
                current[1] = offset
            previous = label
            if title:
                current = None

        pending = None
        for para, (left, right, section, new_section) in enumerate(blocks, 1):
            while left < right and page[left].isspace():
                left += 1
            while right > left and page[right - 1].isspace():
                right -= 1
            if pending:
                if (
                    not new_section
                    and pending.section == section
                    and right - pending.start <= MAX_CHARS
                ):
                    pending = Chunk(
                        pending.start,
                        right,
                        section,
                        pending.paragraph_start,
                        para,
                        pending.split_level,
                    )
                    continue
                yield number, pending
                pending = None
            last_level = "paragraph"
            while right - left > MAX_CHARS:
                stop, last_level = cut(
                    page, left, right, MAX_CHARS, (("sentence", SENTENCE_END), ("word", WORD_END))
                )
                end = stop
                while end > left and page[end - 1].isspace():
                    end -= 1
                if end > left:
                    yield number, Chunk(left, end, section, para, para, last_level)
                left = stop
                while left < right and page[left].isspace():
                    left += 1
            if left < right:
                pending = Chunk(left, right, section, para, para, last_level)
        if pending:
            yield number, pending
