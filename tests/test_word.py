import io
import re

from docx import Document
from docx.oxml.ns import qn

from builders import make_pdf, make_scan_like_pdf
from doclingua import translate_document

CYR = re.compile(r"[А-Яа-я]{3}")


def _text(doc) -> str:
    return "\n".join(t.text or "" for t in doc.element.body.iter(qn("w:t")))


def test_text_pdf_to_word():
    res = translate_document(make_pdf(), "paper.pdf", "ru", engine="pseudo")
    assert res.filename == "paper_ru.docx" and "wordprocessingml" in res.media_type
    doc = Document(io.BytesIO(res.data))
    text = _text(doc)
    assert "Reinforced" not in text and "Structural" not in text
    assert "Струцтурал" in text and CYR.search(text)
    assert doc.element.body.findall(".//" + qn("w:drawing"))  # the picture is there
    assert res.report["output"] == "docx"


def test_scan_pdf_to_word_built_from_paragraphs():
    res = translate_document(make_scan_like_pdf(), "scan.pdf", "ru", engine="pseudo")
    doc = Document(io.BytesIO(res.data))
    paras = [p for p in doc.paragraphs if p.text.strip()]
    assert len(paras) == 1 and "Реинфорцед" in paras[0].text
    assert 'w:val="ru-RU"' in paras[0]._p.xml


def test_markdown_to_word_styles():
    src = "# Title of paper\n\n- first item\n- second item\n\n```\ncode stays here\n```\n\nPlain paragraph.\n"
    res = translate_document(src.encode(), "notes.md", "ru", engine="pseudo")
    doc = Document(io.BytesIO(res.data))
    styled = [(p.style.name, p.text) for p in doc.paragraphs if p.text.strip()]
    assert styled[0][0] == "Heading 1" and styled[0][1] != "Title of paper"
    assert [s for s, _ in styled[1:3]] == ["List Bullet", "List Bullet"]
    assert ("Normal", "code stays here") in styled
    assert styled[-1] == ("Normal", "Плаин параграпхия.")


def test_docx_stays_docx_by_default():
    from builders import make_docx

    res = translate_document(make_docx(), "a.docx", "ru", engine="pseudo")
    assert res.filename == "a_ru.docx"
    assert len(Document(io.BytesIO(res.data)).tables) == 1
