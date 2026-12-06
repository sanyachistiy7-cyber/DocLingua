"""
Word output.

PDF: the DOCX is rebuilt from the page layout found by formats.pdf.
  - two-column text -> a Word section with two columns (text reflows)
  - blocks side by side (masthead + logo) -> borderless table
  - figures (images, vector drawings) -> cut from the original page
  - rules -> paragraph borders
  - running heads / page numbers -> Word header / footer
  - a paragraph split by a column or page break -> one paragraph
TXT / MD: paragraphs, Markdown headings and lists -> Word styles.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import fitz
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from ..langs import LOCALES, normalize_lang_code
from ..markup import Atom, Piece, Run, merge_runs, plain_text

_FONTS = {"serif": "Times New Roman", "sans-serif": "Arial", "monospace": "Courier New"}
_ALIGN = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}
_FIG_DPI = 200
_ENDS = (".", "!", "?", ":", ";", "…", "»", '"', ")")


def _set_lang(run, locale: str) -> None:
    rpr = run._r.get_or_add_rPr()
    lang = OxmlElement("w:lang")
    lang.set(qn("w:val"), locale)
    rpr.append(lang)


def _new_document() -> Document:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = _FONTS["serif"]
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(0)
    return doc


def _save(doc: Document) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Paragraph chains: a paragraph cut by a column / page break is one text
# ---------------------------------------------------------------------------

@dataclass
class Chain:
    paras: list  # formats.pdf._Para, in reading order
    pieces: List[Piece] = field(default_factory=list)
    atoms: List[Run] = field(default_factory=list)


def _side(p, cols: Dict[str, Tuple[float, float]]) -> int:
    if "left" not in cols:
        return 0
    left, right = cols["full"]
    mid = (left + right) / 2
    if p.rect.x1 <= mid + 5:
        return 1
    if p.rect.x0 >= mid - 5:
        return 2
    return 0


def _running(p, page_h: float) -> bool:
    """Running head / page number in the top or bottom margin
    (on the first page only a page number: its top is the masthead)."""
    if len(p.lines) > 2 or not (p.rect.y1 < 0.075 * page_h or p.rect.y0 > 0.94 * page_h):
        return False
    return p.page > 0 or bool(re.fullmatch(r"\s*\d{1,5}\s*", plain_text(p.pieces)))


def _continues(a, b, cols_a, cols_b) -> bool:
    from .pdf import _BULLET_RE

    if a.page == b.page and _side(a, cols_a) == _side(b, cols_b):
        return False  # same column: the layout already split them
    if a.scan != b.scan or a.family != b.family or abs(a.size - b.size) > 0.5:
        return False
    if a.style[0] != b.style[0] or b.indent > 0:
        return False
    ta, tb = plain_text(a.pieces).rstrip(), plain_text(b.pieces).lstrip()
    if not ta or not tb or ta.endswith(_ENDS) or _BULLET_RE.match(tb):
        return False
    return True


def chains(pdf) -> List[Chain]:
    """Body paragraphs of a PdfDocument grouped into Word paragraphs."""
    out: List[Chain] = []
    prev = None
    for p in pdf.paras:
        page_h = pdf.doc[p.page].rect.height
        if _running(p, page_h):
            out.append(Chain([p]))
            continue
        if prev is not None and _continues(prev, p, pdf.page_cols[prev.page], pdf.page_cols[p.page]):
            out_chain = next(c for c in reversed(out) if c.paras[-1] is prev)
            out_chain.paras.append(p)
        else:
            out.append(Chain([p]))
        prev = p
    for c in out:
        pieces: List[Piece] = []
        for p in c.paras:
            base = len(c.atoms)
            part = [Atom(x.key + base) if isinstance(x, Atom) else x for x in p.pieces]
            c.atoms.extend(p.atoms)
            if pieces and isinstance(pieces[-1], Run) and part and isinstance(part[0], Run):
                last, first = pieces[-1], part[0]
                if last.text.endswith("-") and first.text[:1].islower():
                    pieces[-1] = Run(last.text[:-1], last.style)  # word hyphenated over the break
                else:
                    pieces[-1] = Run(last.text.rstrip() + " ", last.style)
            pieces.extend(part)
        c.pieces = merge_runs(pieces)
    return out


# ---------------------------------------------------------------------------
# Page analysis: figures and rules from the original page
# ---------------------------------------------------------------------------

def _merge(rects: List[fitz.Rect], gap: float) -> List[fitz.Rect]:
    out = [fitz.Rect(r) for r in rects]
    changed = True
    while changed:
        changed = False
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                if (out[i] + (-gap, -gap, gap, gap)).intersects(out[j]):
                    out[i] = out[i] | out[j]
                    del out[j]
                    changed = True
                    break
            if changed:
                break
    return out


def _figures_and_rules(page: fitz.Page, text_rects: List[fitz.Rect], text_width: float):
    """(figure regions, [(rule rect, rgb)]) of a text page."""
    area = page.rect.get_area()
    images: List[fitz.Rect] = []
    shapes: List[fitz.Rect] = []
    rules: List[Tuple[fitz.Rect, Tuple[float, float, float]]] = []
    try:
        for info in page.get_image_info():
            r = fitz.Rect(info["bbox"]) & page.rect
            if r.width > 4 and r.height > 4:
                images.append(r)
    except Exception:
        pass
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for d in drawings:
        r = fitz.Rect(d["rect"])
        if r.get_area() > 0.5 * area:
            continue  # page background
        if r.height < 2.5:
            if r.width > 0.4 * text_width:
                rules.append((r, tuple(d.get("color") or d.get("fill") or (0, 0, 0))))
            continue  # underlines, hairlines
        if r.width < 2.5:
            continue  # vertical rules, table grid
        shapes.append(r)
    figures = []
    for g in _merge(images + shapes, gap=10):
        has_image = any(g.intersects(i) for i in images)
        if min(g.width, g.height) < (4 if has_image else 15):
            continue
        covered = sum((g & t).get_area() for t in text_rects if g.intersects(t))
        if not has_image and covered > 0.3 * g.get_area():
            continue  # shaded box / table background, its text is real text
        figures.append(g)
    rules = [(r, c) for r, c in rules if not any(f.intersects(r) for f in figures)]
    return figures, rules


@dataclass
class _El:
    kind: str  # chain | figure | rule
    rect: fitz.Rect
    chain: Optional[Chain] = None
    index: int = -1  # chain index (translation)
    png: bytes = b""
    color: Tuple[float, float, float] = (0, 0, 0)


def _bands(els: List[_El], cols: Dict[str, Tuple[float, float]]):
    """[("full", el) | ("cols", left_els, right_els)] in reading order."""
    def side(r: fitz.Rect) -> int:
        if "left" not in cols:
            return 0
        left, right = cols["full"]
        mid = (left + right) / 2
        if r.x1 <= mid + 5:
            return 1
        if r.x0 >= mid - 5:
            return 2
        return 0

    full = sorted((e for e in els if side(e.rect) == 0), key=lambda e: e.rect.y0)
    sides = [e for e in els if side(e.rect) != 0]
    out: list = []
    top = -1e9
    for f in full + [None]:
        bottom = f.rect.y0 if f is not None else 1e9
        band = [e for e in sides if top <= e.rect.y0 < bottom]
        lside = sorted((e for e in band if side(e.rect) == 1), key=lambda e: e.rect.y0)
        rside = sorted((e for e in band if side(e.rect) == 2), key=lambda e: e.rect.y0)
        if lside and rside:
            out.append(("cols", lside, rside))
        else:  # nothing next to it: an ordinary full-width block
            out.extend(("full", e) for e in lside + rside)
        if f is not None:
            out.append(("full", f))
            top = f.rect.y0
    return out


def _lines(els: List[_El]) -> int:
    return sum(len(p.lines) for e in els if e.kind == "chain" for p in e.chain.paras)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _set_columns(section, n: int, gutter: float) -> None:
    sect = section._sectPr
    cols = sect.find(qn("w:cols"))
    if cols is None:
        cols = OxmlElement("w:cols")
        sect.append(cols)
    cols.set(qn("w:num"), str(n))
    cols.set(qn("w:space"), str(int(gutter * 20)))


def _page_field(paragraph) -> None:
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = "1"
    r.append(t)
    fld.append(r)
    paragraph._p.append(fld)


class _Writer:
    def __init__(self, pdf, chain_list: List[Chain], translations, locale: str):
        self.pdf, self.chains, self.tr, self.locale = pdf, chain_list, translations, locale
        self.doc = _new_document()
        self.columns = 1
        self.gutter = 18.0

    # -- paragraphs --------------------------------------------------------

    def _paragraph(self, box):
        """box: Document or table cell; reuse a cell's empty first paragraph."""
        if hasattr(box, "_tc"):
            first = box.paragraphs[0]
            if not first.runs and not getattr(box, "_used", False):
                box._used = True
                return first
        return box.add_paragraph()

    def _gap(self, fmt, rect: fitz.Rect, prev_bottom: Optional[float], size: float) -> None:
        fmt.space_after = Pt(0)
        if prev_bottom is not None:
            fmt.space_before = Pt(max(0.0, min(rect.y0 - prev_bottom, 2.5 * size)))

    def chain(self, box, el: _El, x_left: float, prev_bottom: Optional[float]) -> None:
        p = el.chain.paras[0]
        dp = self._paragraph(box)
        fmt = dp.paragraph_format
        self._gap(fmt, el.rect, prev_bottom, p.size)
        fmt.alignment = _ALIGN.get(p.align, WD_ALIGN_PARAGRAPH.LEFT)
        fmt.line_spacing = Pt(round(p.line_height * p.size, 1))
        fmt.line_spacing_rule = WD_LINE_SPACING.AT_LEAST
        if p.align in ("left", "justify"):
            shift = max(0.0, p.rect.x0 - x_left)
            if p.indent < 0:
                fmt.left_indent = Pt(shift - p.indent)
                fmt.first_line_indent = Pt(p.indent)
            else:
                if shift > 2:
                    fmt.left_indent = Pt(shift)
                if p.indent > 0:
                    fmt.first_line_indent = Pt(p.indent)
        self.runs(dp, self.tr[el.index], el.chain, p)

    def runs(self, dp, pieces: Sequence[Piece], chain: Chain, p) -> None:
        font = _FONTS.get(p.family, _FONTS["serif"])
        for piece in pieces:
            if isinstance(piece, Atom):
                piece = chain.atoms[piece.key] if 0 <= piece.key < len(chain.atoms) else Run("")
            if not isinstance(piece, Run) or not piece.text:
                continue
            bold, italic, sup, color, size = piece.style if isinstance(piece.style, tuple) else p.style
            run = dp.add_run(piece.text)
            run.bold, run.italic = bold, italic
            run.font.name = font
            run.font.size = Pt(round((size or p.size) * 2) / 2)
            if sup:
                run.font.superscript = True
            if color & 0xFFFFFF:
                run.font.color.rgb = RGBColor.from_string(f"{color & 0xFFFFFF:06X}")
            _set_lang(run, self.locale)

    def figure(self, box, el: _El, x_left: float, width: float, prev_bottom: Optional[float]) -> None:
        dp = self._paragraph(box)
        self._gap(dp.paragraph_format, el.rect, prev_bottom, 10)
        centre = (el.rect.x0 + el.rect.x1) / 2
        if abs(centre - (x_left + width / 2)) < 0.1 * width:
            dp.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif el.rect.x0 - x_left > 2:
            dp.paragraph_format.left_indent = Pt(el.rect.x0 - x_left)
        dp.add_run().add_picture(io.BytesIO(el.png), width=Pt(min(el.rect.width, width)))

    def rule(self, box, el: _El, prev_bottom: Optional[float]) -> None:
        dp = self._paragraph(box)
        fmt = dp.paragraph_format
        self._gap(fmt, el.rect, prev_bottom, 4)
        fmt.line_spacing = Pt(1)
        fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        fmt.space_after = Pt(4)
        pbdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), str(max(2, min(24, round(el.rect.height * 8)))))
        bottom.set(qn("w:space"), "1")
        r, g, b = (int(max(0.0, min(1.0, v)) * 255) for v in el.color[:3])
        bottom.set(qn("w:color"), f"{r:02X}{g:02X}{b:02X}")
        pbdr.append(bottom)
        dp._p.get_or_add_pPr().append(pbdr)

    def element(self, box, el: _El, x_left: float, width: float, prev_bottom: Optional[float]) -> float:
        if el.kind == "chain":
            self.chain(box, el, x_left, prev_bottom)
        elif el.kind == "figure":
            self.figure(box, el, x_left, width, prev_bottom)
        else:
            self.rule(box, el, prev_bottom)
        return el.rect.y1

    # -- sections ------------------------------------------------------------

    def ensure_columns(self, n: int) -> None:
        if n == self.columns:
            return
        if len(self.doc.paragraphs) == 1 and not self.doc.paragraphs[0].runs:
            _set_columns(self.doc.sections[-1], n, self.gutter)  # nothing written yet
        else:
            _set_columns(self.doc.add_section(WD_SECTION.CONTINUOUS), n, self.gutter)
        self.columns = n

    # -- document ------------------------------------------------------------

    def build(self) -> bytes:
        pdf, doc = self.pdf, self.doc
        if not pdf.paras:
            return _save(doc)
        by_page: Dict[int, List[_El]] = {}
        heads: List[Tuple[int, Chain, int]] = []
        for i, c in enumerate(self.chains):
            p = c.paras[0]
            if _running(p, pdf.doc[p.page].rect.height):
                heads.append((p.page, c, i))
            else:
                by_page.setdefault(p.page, []).append(_El("chain", p.rect, chain=c, index=i))

        body = [e for els in by_page.values() for e in els]
        page0 = pdf.doc[0].rect
        left = max(18.0, min(e.rect.x0 for e in body) - 1) if body else 54.0
        right = max(18.0, page0.width - max(e.rect.x1 for e in body) - 1) if body else 54.0
        top = max(24.0, min(e.rect.y0 for e in body) - 4) if body else 54.0
        bottom = max(24.0, page0.height - max(e.rect.y1 for e in body) - 4) if body else 54.0
        sec = doc.sections[0]
        sec.page_width, sec.page_height = Pt(page0.width), Pt(page0.height)
        sec.left_margin, sec.right_margin = Pt(left), Pt(right)
        sec.top_margin, sec.bottom_margin = Pt(top), Pt(bottom)
        sec.header_distance = Pt(max(12.0, min(top - 12, 36.0)))
        sec.footer_distance = Pt(max(12.0, min(bottom - 12, 30.0)))
        text_w = page0.width - left - right
        for cols in pdf.page_cols.values():
            if "left" in cols:
                self.gutter = max(6.0, cols["right"][0] - cols["left"][1])
                break
        self._header_footer(heads)

        for pno, page in enumerate(pdf.doc):
            els = by_page.get(pno, [])
            scan = bool(els) and all(e.chain.paras[0].scan for e in els)
            if not scan:
                figures, rules = _figures_and_rules(page, [e.rect for e in els], text_w)
                kept = []
                for e in els:  # text drawn inside a figure belongs to the picture
                    inside = any((e.rect & f).get_area() > 0.6 * e.rect.get_area() for f in figures)
                    if not inside:
                        kept.append(e)
                els = kept
                for f in figures:
                    png = page.get_pixmap(clip=f, dpi=_FIG_DPI, alpha=False).tobytes("png")
                    els.append(_El("figure", f, png=png))
                for r, color in rules:
                    els.append(_El("rule", r, color=color))
            cols = pdf.page_cols.get(pno, {"full": (left, page0.width - right)})
            prev_bottom: Optional[float] = None
            for band in _bands(els, cols):
                if band[0] == "full":
                    self.ensure_columns(1)
                    prev_bottom = self.element(doc, band[1], left, text_w, prev_bottom)
                    continue
                _, lside, rside = band
                if _lines(lside) >= 3 and _lines(rside) >= 3:
                    # running text in two columns: Word reflows it
                    self.ensure_columns(2)
                    col_w = (text_w - self.gutter) / 2
                    for side, x in ((lside, cols["left"][0]), (rside, cols["right"][0])):
                        for e in side:
                            prev_bottom = self.element(doc, e, x, col_w, prev_bottom)
                else:
                    # blocks side by side: borderless table
                    self.ensure_columns(1)
                    table = doc.add_table(rows=1, cols=2)
                    table.autofit = False
                    split = (cols["left"][1] + cols["right"][0]) / 2
                    widths = (split - left, page0.width - right - split)
                    for cell, w, side, x in zip(table.rows[0].cells, widths, (lside, rside),
                                                (cols["left"][0], cols["right"][0])):
                        cell.width = Pt(w)
                        pb: Optional[float] = None
                        for e in side:
                            pb = self.element(cell, e, x, w - 6, pb)
                    prev_bottom = max(e.rect.y1 for e in lside + rside)
        return _save(doc)

    def _header_footer(self, heads: List[Tuple[int, Chain, int]]) -> None:
        sec = self.doc.sections[0]
        sec.different_first_page_header_footer = True
        start = None
        text_head = None
        for page, c, i in heads:
            text = plain_text(self.tr[i]).strip()
            m = re.fullmatch(r"\d{1,5}", text)
            if m and start is None:
                start = int(text) - page
            elif not m and text_head is None and page > 0:
                text_head = (c, i)
        if text_head is not None:
            c, i = text_head
            hp = sec.header.paragraphs[0]
            hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
            self.runs(hp, self.tr[i], c, c.paras[0])
        fp = sec.footer.paragraphs[0]
        fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _page_field(fp)
        if start is not None and start > 0:
            pg = OxmlElement("w:pgNumType")
            pg.set(qn("w:start"), str(start))
            sec._sectPr.append(pg)


def build_from_pdf(pdf, chain_list: List[Chain], translations: Sequence[List[Piece]], target_lang: str) -> bytes:
    """pdf: formats.pdf.PdfDocument after extract(); translations follow chain_list."""
    locale = LOCALES.get(normalize_lang_code(target_lang), target_lang)
    return _Writer(pdf, chain_list, translations, locale).build()


# ---------------------------------------------------------------------------
# TXT / Markdown -> DOCX
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def build_from_text(textdoc, translations: Sequence[List[Piece]], target_lang: str) -> bytes:
    """textdoc: formats.text.TextDocument after extract()."""
    locale = LOCALES.get(normalize_lang_code(target_lang), target_lang)
    doc = _new_document()
    fence = False
    for item in textdoc.items:
        if item[0] == "raw":
            line = item[1]
            if textdoc.markdown and _FENCE_RE.match(line):
                fence = not fence
                continue
            if fence:
                run = doc.add_paragraph().add_run(line)
                run.font.name = _FONTS["monospace"]
                run.font.size = Pt(10)
            continue
        _, prefix, idx = item
        text = plain_text(translations[idx]).strip()
        marker = prefix.strip()
        style: Optional[str] = None
        if textdoc.markdown and marker.startswith("#"):
            style = f"Heading {min(len(marker.split()[0]), 6)}"
        elif textdoc.markdown and marker and marker[0] in "-*+":
            style = "List Bullet"
        elif textdoc.markdown and marker[:1].isdigit():
            style = "List Number"
        elif textdoc.markdown and marker.startswith(">"):
            style = "Quote"
        dp = doc.add_paragraph(style=style) if style else doc.add_paragraph()
        _set_lang(dp.add_run(text), locale)
    return _save(doc)
