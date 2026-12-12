"""Render real PDFs inline without external files, fonts, or model requests."""

import base64
import importlib
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageOps

pytestmark = pytest.mark.contract


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    module = importlib.import_module("study_library")
    return module.Library(tmp_path / "library.sqlite3", retrieval="bm25")


def make_pdf(stream: bytes, rotation: int = 0) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 500] /CropBox [30 40 570 460] "
        b"/Rotate %d /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>" % rotation,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % num + obj + b"\nendobj\n")
    pos = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for off in offsets:
        pdf.extend(b"%010d 00000 n \n" % off)
    pdf.extend(b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % pos)
    return bytes(pdf)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_selectable_boxes_match_rendered_ink_at_any_zoom(library: Any, rotation: int) -> None:
    book = library.create("PDF")
    source = library.add(
        book,
        "paper",
        "pdf",
        make_pdf(
            b"BT /F1 14 Tf 50 400 Td (Hello reader) Tj ET\n"
            b"BT /F1 14 Tf 50 480 Td (Beyond visible crop) Tj ET",
            rotation,
        ),
    )
    before = library.read(book, source, 1, 500)
    after = library.read(book, source, 1, 1000)
    assert after["text"] == "Hello reader"
    assert before["textLayer"] == after["textLayer"]
    assert before["imageWidth"] < after["imageWidth"]
    (run,) = after["textLayer"]
    assert run["text"] == after["text"] and run.get("rotation", 0) == rotation
    for preview in [before, after]:
        with Image.open(BytesIO(base64.b64decode(preview["image"]))) as image:
            assert image.size == (preview["imageWidth"], preview["imageHeight"])
            ink = ImageOps.invert(image.convert("L")).getbbox()
            assert ink is not None
            left, top, right, bottom = ink
            assert 0 <= run["x"] * image.width <= left + 2
            assert 0 <= run["y"] * image.height <= top + 2
            assert right - 2 <= (run["x"] + run["w"]) * image.width <= image.width
            assert bottom - 2 <= (run["y"] + run["h"]) * image.height <= image.height
            assert run["w"] * run["h"] < 0.02


def test_columns_separate_while_keeping_indexed_text_order(library: Any) -> None:
    book = library.create("PDF")
    source = library.add(
        book,
        "paper",
        "pdf",
        make_pdf(
            b"BT /F1 14 Tf 50 400 Td (Left column) Tj 240 0 Td (Right column) Tj ET\n"
            b"BT /F1 14 Tf 50 380 Td (More text) Tj ET"
        ),
    )
    page = library.read(book, source, 1)
    left, right, more = page["textLayer"]
    assert left["text"] == "Left column" and right["text"] == "Right column"
    assert left["x"] + left["w"] < right["x"] and more["y"] > left["y"]
    selection = "".join(run["text"] for run in page["textLayer"])
    assert "".join(selection.split()) == "".join(page["text"].split())


def test_rotated_text_inside_rotated_page(library: Any) -> None:
    book = library.create("PDF")
    source = library.add(
        book, "figure", "pdf", make_pdf(b"BT /F1 14 Tf 0 1 -1 0 70 100 Tm (Figure label) Tj ET", 90)
    )
    (run,) = library.read(book, source, 1)["textLayer"]
    assert run["text"] == "Figure label" and run.get("rotation", 0) == 0
    assert run["w"] > run["h"]


def test_line_end_hyphens_and_superscripts_preserve_the_source_text(library: Any) -> None:
    book = library.create("PDF")
    source = library.add(
        book,
        "paper",
        "pdf",
        make_pdf(
            b"BT /F1 14 Tf 50 400 Td (representa-) Tj 0 -15 Td (tions) Tj ET\n"
            b"BT /F1 14 Tf 50 370 Td (Area = x) Tj /F1 8 Tf 8 Ts (2) Tj ET"
        ),
    )
    page = library.read(book, source, 1)
    # PDFium can encode an end-of-line hyphen as U+0002. A reader may hide it,
    # but the geometry must still be anchored to the exact indexed characters.
    selection = "".join(run["text"] for run in page["textLayer"])
    assert "representa" in selection and "tions" in selection and "2" in selection
    assert "".join(selection.split()) == "".join(page["text"].split())


def test_unavailable_layer_keeps_image_text_and_note(library: Any) -> None:
    book = library.create("PDF")
    scan = library.add(book, "scan", "pdf", make_pdf(b"10 10 100 100 re f"))
    preview = library.read(book, scan, 1)
    assert preview["image"] and not preview["text"] and preview["textLayer"] == []
    text = library.add(book, "text", "pdf", make_pdf(b"BT /F1 14 Tf 50 400 Td (Body) Tj ET"))
    library.annotate(book, text, 1, "note")
    # An older extraction may differ from the installed PDFium version. Never
    # highlight an unverifiable selection or lose the original text and note.
    with library.db() as db:
        db.execute("UPDATE pages SET text='Original' WHERE source=?", (text,))
    preview = library.read(book, text, 1)
    assert preview["image"] and preview["textLayer"] == []
    assert preview["text"] == "Original" and preview["note"] == "note"


def test_geometry_failure_does_not_break_page_or_later_reads(
    library: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdfium = importlib.import_module("pypdfium2")
    book = library.create("PDF")
    source = library.add(book, "paper", "pdf", make_pdf(b"BT /F1 14 Tf 50 400 Td (Body) Tj ET"))

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise pdfium.PdfiumError("no character boxes")

    with monkeypatch.context() as patch:
        patch.setattr(pdfium.PdfTextPage, "get_charbox", unavailable)
        page = library.read(book, source, 1, 300)
        assert page["image"] and page["textLayer"] == [] and page["text"] == "Body"
    assert library.read(book, source, 1, 300)["textLayer"][0]["text"] == "Body"
