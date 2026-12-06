import io

from docx import Document
from docx.oxml.ns import qn

from builders import make_docx
from doclingua import translate_document


def _all_text(doc) -> str:
    return "\n".join(t.text or "" for t in doc.element.body.iter(qn("w:t")))


def test_docx_in_place_keeps_structure():
    src = Document(io.BytesIO(make_docx()))
    res = translate_document(make_docx(), "paper.docx", "ru", engine="pseudo")
    out = Document(io.BytesIO(res.data))

    assert len(out.paragraphs) == len(src.paragraphs)
    assert len(out.tables) == 1 and len(out.tables[0].rows) == 2
    assert len(out.inline_shapes) == 1  # picture kept
    assert out.paragraphs[0].style.name == src.paragraphs[0].style.name  # heading style

    body = _all_text(out)
    assert "engineers" not in body and "Concrete" not in body
    # inline bold survives on the translated word
    p = out.paragraphs[1]
    bold = [r.text for r in p.runs if r.bold]
    assert bold == ["деформатиония"]
    # tab is still between the two parts
    xml = out.paragraphs[2]._p.xml
    assert xml.index("Лоад") < xml.index("<w:tab/>") < xml.index("Валуе")
    # hyperlink kept and its text translated
    link = out.paragraphs[3]._p.find(qn("w:hyperlink"))
    assert link is not None and "детаилед" in "".join(t.text for t in link.iter(qn("w:t")))
    # header / footer translated, language set for spellcheck
    assert out.sections[0].header.paragraphs[0].text.startswith("Йоурнал")
    assert out.sections[0].footer.paragraphs[0].text.startswith("Паге")
    assert 'w:val="ru-RU"' in out.paragraphs[1]._p.xml


def test_markdown_keeps_markers_and_code():
    src = "# Title of paper\n\n- first item\n- second item\n\n```\ncode stays here\n```\n\nPlain paragraph.\n"
    res = translate_document(src.encode(), "notes.md", "ru", engine="pseudo", output_format="original")
    out = res.data.decode("utf-8").splitlines()
    assert out[0].startswith("# ") and out[0] != "# Title of paper"
    assert out[2].startswith("- ") and out[3].startswith("- ")
    assert out[6] == "code stays here"
    assert out[-1] == "Плаин параграпхия."


def test_same_language_returns_original():
    data = "Это русский текст, его переводить не нужно.".encode()
    res = translate_document(data, "a.txt", "ru", engine="pseudo", output_format="original")
    assert res.data == data and res.report["note"]
