from difflib import unified_diff

from coding_harness.tools.schema import Replacement


class ReplacementError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def diff_preview(before: bytes, after: bytes) -> dict[str, str | bool]:
    if before == after:
        return {}
    lines = unified_diff(
        before.decode(errors="replace").splitlines(keepends=True),
        after.decode(errors="replace").splitlines(keepends=True),
        fromfile="before",
        tofile="after",
        n=3,
    )
    preview = bytearray()
    for line in lines:
        raw = (line.rstrip("\r\n") + "\n").encode()
        remaining = 2048 - len(preview)
        preview.extend(raw[:remaining])
        if len(raw) > remaining:
            return {"diff_preview": preview.decode(errors="ignore"), "diff_truncated": True}
    return {"diff_preview": preview.decode()}


def _fallback(original: bytes, old: bytes, new: bytes, index: int) -> tuple[int, int, bytes, str]:
    source = original.splitlines(keepends=True)
    needle = old.splitlines(keepends=True)

    # Match complete source lines. A final line without a requested terminator keeps its EOL.
    def parts(line: bytes) -> tuple[bytes, bytes]:
        body = line.removesuffix(b"\n")
        if body != line:
            body = body.removesuffix(b"\r")
        return body.rstrip(b" \t"), line[len(body) :]

    wanted = [parts(line) for line in needle]
    rows = [parts(line) for line in source]
    offsets = [0]
    for line in source:
        offsets.append(offsets[-1] + len(line))
    for mode in ("whitespace_normalized", "indent_adjusted"):
        if mode == "indent_adjusted" and len(needle) < 2:
            break
        hit = None
        for pos in range(len(source) - len(needle) + 1):
            delta = None
            for j, (expected, eol) in enumerate(wanted):
                actual, ending = rows[pos + j]
                if eol and eol != ending:
                    break
                if mode == "whitespace_normalized":
                    if actual != expected:
                        break
                elif actual or expected:
                    left, right = actual.lstrip(b" "), expected.lstrip(b" ")
                    shift = (len(actual) - len(left)) - (len(expected) - len(right))
                    if left != right or b"\t" in left[:1] or delta not in (None, shift):
                        break
                    delta = shift
            else:
                adjusted = new
                if mode == "indent_adjusted":
                    if not delta:
                        continue
                    new_lines = new.splitlines(keepends=True)
                    if (
                        delta > 0
                        and len(new) + delta * sum(bool(s.strip()) for s in new_lines) > 2 * 1024**2
                    ):
                        raise ReplacementError(
                            "FILE_SIZE_LIMIT", "Indented replacement exceeds file limit"
                        )
                    moved = []
                    for line in new_lines:
                        if not line.strip():
                            moved.append(line)
                        elif line.lstrip(b" ").startswith(b"\t") or (
                            delta < 0 and not line.startswith(b" " * -delta)
                        ):
                            raise ReplacementError(
                                "EDIT_TEXT_NOT_FOUND", "Incompatible indentation"
                            )
                        else:
                            moved.append(b" " * delta + line if delta > 0 else line[-delta:])
                    adjusted = b"".join(moved)
                if hit is not None:
                    raise ReplacementError(
                        "EDIT_TEXT_AMBIGUOUS", f"Edit {index}: multiple matching locations"
                    )
                stop = offsets[pos + len(needle)]
                if not wanted[-1][1]:
                    stop -= len(rows[pos + len(needle) - 1][1])
                hit = (offsets[pos], stop, adjusted, mode)
        if hit is not None:
            return hit
    raise ReplacementError(
        "EDIT_TEXT_NOT_FOUND", f"Edit {index}: old_text was not found. Read the target again."
    )


def replace_text(
    original: bytes, edits: list[Replacement], modes: list[str] | None = None
) -> bytes:
    # Uniform CRLF files can match LF text from the model. Mixed endings match literally.
    crlf = b"\r\n" in original and original.count(b"\n") == original.count(b"\r\n")
    spans = []
    for index, edit in enumerate(edits, 1):
        old = edit.old_text.encode()
        new = edit.new_text.encode()
        if crlf:
            old = old.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            new = new.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        start = original.find(old)
        if start < 0:
            start, stop, adjusted, mode = _fallback(original, old, new, index)
            spans.append((start, stop, adjusted, index))
            if modes is not None:
                modes.append(mode)
            continue
        if original.find(old, start + 1) >= 0:
            raise ReplacementError(
                "EDIT_TEXT_AMBIGUOUS",
                f"Edit {index}: old_text matches multiple locations. Include surrounding lines.",
            )
        spans.append((start, start + len(old), new, index))

    chunks: list[bytes] = []
    end = 0
    for start, stop, new, index in sorted(spans):
        if start < end:
            raise ReplacementError(
                "EDIT_TEXT_OVERLAP", f"Edit {index} overlaps another edit. Merge the two edits."
            )
        chunks.extend((original[end:start], new))
        end = stop
    chunks.append(original[end:])
    return b"".join(chunks)
