"""Selectable PDF text in the same crop, reading order and rotation as the preview."""

from contextlib import closing
from math import degrees, isfinite
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as raw

# Limit both native work and the number of HTML elements on pathological pages.
_MAX_CHARS = 32_000
_MAX_RUNS = 2_000
type Box = tuple[float, float, float, float]
type Span = dict[str, str | float]


def _adjacent(previous: Box, current: Box, vertical: bool) -> bool:
    # PDFium can put adjacent columns on a single line, with a generated space.
    x, y, r, t = previous
    a, b, c, d = current
    if vertical:
        x, y, r, t = y, x, t, r
        a, b, c, d = b, a, d, c
    overlap = min(t, d) - max(y, b)
    gap = max(a - r, x - c)
    return overlap >= min(t - y, d - b) * 0.5 and gap <= max(t - y, d - b)


def _span(text: str, rect: Box, crop: Box, rotation: int, angle: int) -> Span:
    # PDF canvas is bottom-left, y up. CSS is top-left, y down. Transform in
    # normalized coordinates to avoid accumulating errors at different DPI/zoom.
    left, bottom, right, top = crop
    x, y, r, t = rect
    x0, x1 = max(0.0, (x - left) / (right - left)), min(1.0, (r - left) / (right - left))
    y0, y1 = max(0.0, (top - t) / (top - bottom)), min(1.0, (top - y) / (top - bottom))
    for _ in range(rotation // 90):
        x0, y0, x1, y1 = 1 - y1, x0, 1 - y0, x1
    span: Span = dict(text=text, x=x0, y=y0, w=x1 - x0, h=y1 - y0)
    if direction := (rotation + angle) % 360:
        span["rotation"] = direction
    return span


def _runs(chars: Any, text: str, crop: Box, rotation: int) -> list[Span]:
    count = chars.count_chars()
    if not 0 < count <= _MAX_CHARS:
        return []
    left, bottom, right, top = crop
    runs: list[Span] = []
    bounds: Box | None = None
    previous: Box | None = None
    start = end = angle = 0
    for index in range(count):
        code = raw.FPDFText_GetUnicode(chars, index)
        if not code or chr(code).isspace():
            continue
        box: Box = chars.get_charbox(index, loose=True)
        if not all(map(isfinite, box)):
            return []
        x, y, r, t = box
        if not (left <= x < r <= right and bottom <= y < t <= top):
            # get_text_bounded() indexes by actual glyph ink, not font metrics.
            box = chars.get_charbox(index)
            x, y, r, t = box
            if not all(map(isfinite, box)):
                return []
            if r <= left or x >= right or t <= bottom or y >= top:
                continue
        if r <= x or t <= y:
            return []
        # Native character indices include generated newlines and off-page glyphs.
        # Slice the indexed page itself so that a selection is always verifiable.
        pos = end
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text) or ord(text[pos]) != code:
            return []
        direction = round(degrees(raw.FPDFText_GetCharAngle(chars, index)) / 90) * 90 % 360
        if (
            bounds is None
            or previous is None
            or direction != angle
            or "\n" in text[end:pos]
            or not _adjacent(previous, box, angle % 180 == 90)
        ):
            if bounds is not None:
                runs.append(_span(text[start:end], bounds, crop, rotation, angle))
                if len(runs) >= _MAX_RUNS:
                    return []
            start, angle, bounds = pos, direction, box
        else:
            a, b, c, d = bounds
            bounds = min(a, x), min(b, y), max(c, r), max(d, t)
        previous, end = box, pos + 1
    if bounds is None or text[end:].strip():
        return []
    runs.append(_span(text[start:end], bounds, crop, rotation, angle))
    return runs


def text_layer(page: Any, text: str) -> list[Span]:
    """Use inside the existing PDFium lock. Geometry is optional, never the page itself."""
    if len(text) > _MAX_CHARS or not text.strip():
        return []
    try:
        with closing(page.get_textpage()) as chars:
            return _runs(chars, text, page.get_bbox(), page.get_rotation())
    except (pdfium.PdfiumError, ValueError, ArithmeticError):
        return []
