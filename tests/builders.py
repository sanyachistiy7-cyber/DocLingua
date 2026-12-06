"""Synthetic test documents (no binary fixtures in the repo)."""

from __future__ import annotations

import io

import fitz

LOREM = (
    "Reinforced concrete structures require careful inspection before the "
    "construction can continue. The engineers measured the deformation of "
    "columns and beams and compared the results with the design values."
)


def make_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # centered bold title
    title = "Structural Concepts of High-Rise Buildings"
    w = fitz.get_text_length(title, fontname="hebo", fontsize=18)
    page.insert_text(((595 - w) / 2, 80), title, fontname="hebo", fontsize=18)
    # rule under the title and a picture
    page.draw_line((42, 95), (553, 95), color=(0, 0, 0), width=1)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 30), 0)
    pix.set_rect(pix.irect, (200, 30, 30))
    page.insert_image(fitz.Rect(450, 110, 550, 185), pixmap=pix)
    # bold label + body in one paragraph
    page.insert_htmlbox(
        fitz.Rect(42, 110, 430, 190),
        f"<b>Abstract:</b> {LOREM}",
        css="body{font-family:serif;font-size:10pt;text-align:justify;}",
    )
    # two columns
    for x0 in (42, 303):
        page.insert_htmlbox(
            fitz.Rect(x0, 210, x0 + 250, 420),
            f"<div style='text-indent:10pt'>{LOREM} {LOREM}</div>"
            f"<div style='text-indent:10pt'>{LOREM}</div>",
            css="body{font-family:serif;font-size:10pt;text-align:justify;}div{margin:0}",
        )
    page.insert_text((290, 820), "1", fontname="tiro", fontsize=9)  # page number
    data = doc.tobytes()
    doc.close()
    return data


def make_scan_like_pdf() -> bytes:
    """An image page with an invisible text layer on top (OCR'd PDF)."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), 0)
    pix.set_rect(pix.irect, (250, 248, 240))  # "paper"
    page.insert_image(page.rect, pixmap=pix)
    y = 100
    for line in ("Reinforced concrete structures require careful",
                 "inspection before the construction can continue."):
        page.insert_text((60, y), line, fontsize=12, render_mode=3)
        y += 15
    data = doc.tobytes()
    doc.close()
    return data


def make_docx() -> bytes:
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches

    d = Document()
    d.sections[0].header.paragraphs[0].text = "Journal of Civil Engineering"
    d.sections[0].footer.paragraphs[0].text = "Page footer text"
    d.add_heading("Structural Concepts of Buildings", level=1)
    p = d.add_paragraph("The engineers measured the ")
    p.add_run("deformation").bold = True
    p.add_run(" of columns and beams.")
    # tab inside a paragraph
    p2 = d.add_paragraph()
    r = p2.add_run("Load")
    r.add_tab()
    r.add_text("Value of the force")
    # hyperlink
    p3 = d.add_paragraph("See the ")
    link = OxmlElement("w:hyperlink")
    link.set(qn("w:anchor"), "results")
    lr = OxmlElement("w:r")
    lt = OxmlElement("w:t")
    lt.text = "detailed results"
    lr.append(lt)
    link.append(lr)
    p3._p.append(link)
    p3.add_run(" for more information.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Column"
    t.cell(0, 1).text = "Beam"
    t.cell(1, 0).text = "Concrete strength"
    t.cell(1, 1).text = "Steel reinforcement"
    img = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 10), 0)
    img.set_rect(img.irect, (0, 120, 200))
    d.add_picture(io.BytesIO(img.tobytes("png")), width=Inches(1))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()
