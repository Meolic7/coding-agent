from coding_harness.tools.schema import Replacement


class ReplacementError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def replace_text(original: bytes, edits: list[Replacement]) -> bytes:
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
            raise ReplacementError(
                "EDIT_TEXT_NOT_FOUND",
                f"Edit {index}: old_text was not found. Read the target again.",
            )
        if original.find(old, start + 1) >= 0:
            raise ReplacementError(
                "EDIT_TEXT_AMBIGUOUS",
                f"Edit {index}: old_text matches multiple locations. Include surrounding lines.",
            )
        spans.append((start, start + len(old), new, index))

    chunks = []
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
