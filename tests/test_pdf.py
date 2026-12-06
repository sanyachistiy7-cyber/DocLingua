import re

import fitz

from builders import make_pdf, make_scan_like_pdf
from doclingua import translate_document

CYR = re.compile(r"[А-Яа-я]")


def _words(page) -> str:
    return page.get_text()


def test_pdf_in_place_keeps_layout():
    src_bytes = make_pdf()
    res = translate_document(src_bytes, "paper.pdf", "ru", engine="pseudo", output_format="original")
    assert res.filename == "paper_ru.pdf"
    src, out = fitz.open(stream=src_bytes), fitz.open(stream=res.data)
    assert len(src) == len(out)
    for a, b in zip(src, out):
        assert a.rect == b.rect
        # pictures stay where they were
        assert [fitz.Rect(i["bbox"]) for i in a.get_image_info()] == [
            fitz.Rect(i["bbox"]) for i in b.get_image_info()
        ]
        # vector graphics (the rule) untouched
        assert len(a.get_drawings()) == len(b.get_drawings())
    text = _words(out[0])
    assert "Reinforced" not in text and "Structural" not in text
    assert CYR.search(text)
    assert res.report["paragraphs"] >= 6
    assert res.report["min_font_scale"] >= 0.75


def test_pdf_text_stays_in_its_region():
    src_bytes = make_pdf()
    res = translate_document(src_bytes, "paper.pdf", "ru", engine="pseudo", output_format="original")
    page = fitz.open(stream=res.data)[0]
    # right column is still the right column, title still on top
    right = page.get_text(clip=fitz.Rect(300, 205, 560, 430))
    left = page.get_text(clip=fitz.Rect(38, 205, 296, 430))
    top = page.get_text(clip=fitz.Rect(0, 55, 595, 92))
    assert CYR.search(right) and CYR.search(left)
    assert "Струцтурал" in top  # pseudo-translation of the title
    # bold label kept bold
    spans = [s for b in page.get_text("dict")["blocks"] if b["type"] == 0
             for l in b["lines"] for s in l["spans"] if "Абстрацт" in s["text"]]
    assert spans and all(s["flags"] & 16 or "Bold" in s["font"] for s in spans)
    # untranslatable page number stays as is
    assert page.get_text(clip=fitz.Rect(280, 805, 310, 825)).strip() == "1"


def test_invisible_text_layer_over_scan():
    res = translate_document(make_scan_like_pdf(), "scan.pdf", "ru", engine="pseudo", output_format="original")
    page = fitz.open(stream=res.data)[0]
    spans = [s for b in page.get_text("dict")["blocks"] if b["type"] == 0
             for l in b["lines"] for s in l["spans"] if s["text"].strip()]
    assert spans
    assert all(s["alpha"] == 255 for s in spans)  # translation is visible
    assert "Reinforced" not in page.get_text()  # hidden original removed
    assert res.report["paragraphs"] == 1
