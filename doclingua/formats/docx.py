"""
DOCX -> DOCX translation in place.

The output is the same document - styles, numbering, tables, images,
text boxes, headers/footers, footnotes, page setup - with paragraph text
replaced. Inline formatting is kept as styled runs; things that are not
text (images, formulas, tabs, breaks, footnote marks, fields, hyperlinks)
stay where they were as atoms. Hyperlink text is translated separately.
"""

from __future__ import annotations

import copy
import io
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from docx import Document
from docx.oxml.ns import qn
from lxml import etree

from ..agent import Segment
from ..langs import LOCALES, normalize_lang_code
from ..markup import Atom, Piece, Run

Progress = Callable[[int, int, str], None]

_PART_RE = re.compile(r"^/word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_MARKERS = {
    qn(t)
    for t in (
        "w:bookmarkStart", "w:bookmarkEnd", "w:proofErr", "w:permStart", "w:permEnd",
        "w:commentRangeStart", "w:commentRangeEnd", "w:moveFromRangeStart",
        "w:moveFromRangeEnd", "w:moveToRangeStart", "w:moveToRangeEnd",
    )
}
_UNWRAP = {qn("w:smartTag"), qn("w:customXml")}
_STYLE_NOISE = {qn("w:lang"), qn("w:noProof")}
_XML_BAD_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

R, T, RPR, P, HYPERLINK = qn("w:r"), qn("w:t"), qn("w:rPr"), qn("w:p"), qn("w:hyperlink")
FLD_CHAR, FLD_TYPE = qn("w:fldChar"), qn("w:fldCharType")


@dataclass
class _Container:
    """A w:p or w:hyperlink whose text runs are translated."""

    el: etree._Element
    texts: List[etree._Element] = field(default_factory=list)  # text runs (removed on write)
    atoms: List[List[etree._Element]] = field(default_factory=list)
    templates: Dict[str, Optional[etree._Element]] = field(default_factory=dict)
    pieces: List[Piece] = field(default_factory=list)


def _style_key(rpr: Optional[etree._Element]) -> str:
    if rpr is None:
        return ""
    r = copy.deepcopy(rpr)
    for child in list(r):
        if child.tag in _STYLE_NOISE:
            r.remove(child)
    return etree.tostring(r, encoding="unicode")


def _unwrap(el: etree._Element) -> None:
    for child in list(el):
        if child.tag in _UNWRAP:
            content = child.find(qn("w:customXmlPr")) if child.tag == qn("w:customXml") else None
            if content is not None:
                child.remove(content)
            pr = child.find(qn("w:smartTagPr"))
            if pr is not None:
                child.remove(pr)
            idx = el.index(child)
            for i, sub in enumerate(list(child)):
                el.insert(idx + i, sub)
            el.remove(child)
            _unwrap(el)
            return


def _split_runs(el: etree._Element) -> None:
    """One content element per run (w:t / w:tab / w:br / w:drawing …)."""
    for r in [c for c in el if c.tag == R]:
        rpr = r.find(RPR)
        content = [c for c in r if c.tag != RPR and c.tag != qn("w:lastRenderedPageBreak")]
        for c in r:
            if c.tag == qn("w:lastRenderedPageBreak"):
                r.remove(c)
        if len(content) <= 1:
            continue
        idx = el.index(r)
        for i, c in enumerate(content):
            nr = etree.Element(R)
            if rpr is not None:
                nr.append(copy.deepcopy(rpr))
            nr.append(c)
            el.insert(idx + i, nr)
        el.remove(r)


def _is_text_run(el: etree._Element) -> bool:
    if el.tag != R:
        return False
    content = [c for c in el if c.tag != RPR]
    return len(content) == 1 and content[0].tag == T


def _fld(el: etree._Element) -> Optional[str]:
    if el.tag != R:
        return None
    fc = el.find(FLD_CHAR)
    return fc.get(FLD_TYPE) if fc is not None else None


def _collect(el: etree._Element) -> Optional[_Container]:
    _unwrap(el)
    _split_runs(el)
    box = _Container(el)
    depth = 0
    field_group: List[etree._Element] = []
    for child in list(el):
        if child.tag == qn("w:pPr") or child.tag in _MARKERS:
            continue
        kind = _fld(child)
        if depth or kind == "begin":
            # a complex field (page number, REF, TOC entry) moves as one atom
            field_group.append(child)
            if kind == "begin":
                depth += 1
            elif kind == "end":
                depth -= 1
                if depth == 0:
                    box.pieces.append(Atom(len(box.atoms)))
                    box.atoms.append(field_group)
                    field_group = []
            continue
        if _is_text_run(child):
            rpr = child.find(RPR)
            key = _style_key(rpr)
            box.templates.setdefault(key, rpr)
            text = child.find(T).text or ""
            box.texts.append(child)
            box.pieces.append(Run(text, key))
        else:
            box.pieces.append(Atom(len(box.atoms)))
            box.atoms.append([child])
    if field_group:  # unterminated field - keep as is
        box.pieces.append(Atom(len(box.atoms)))
        box.atoms.append(field_group)
    if not box.texts:
        return None
    return box


def _new_run(text: str, rpr: Optional[etree._Element], locale: str) -> etree._Element:
    r = etree.Element(R)
    rpr = copy.deepcopy(rpr) if rpr is not None else etree.Element(RPR)
    lang = rpr.find(qn("w:lang"))
    if lang is None:
        lang = etree.SubElement(rpr, qn("w:lang"))
    lang.set(qn("w:val"), locale)
    r.append(rpr)
    t = etree.SubElement(r, T)
    t.text = text
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    return r


def _write(box: _Container, pieces: Sequence[Piece], locale: str) -> None:
    el = box.el
    content = set(box.texts) | {a for group in box.atoms for a in group}
    positions = [el.index(c) for c in el if c in content]
    if not positions:
        return
    anchor = min(positions)
    for c in list(el):
        if c in content:
            el.remove(c)
    nodes: List[etree._Element] = []
    used = set()
    for p in pieces:
        if isinstance(p, Atom):
            if 0 <= p.key < len(box.atoms) and p.key not in used:
                used.add(p.key)
                nodes.extend(box.atoms[p.key])
        elif p.text:
            text = _XML_BAD_RE.sub("", re.sub(r"[\t\r\n]+", " ", p.text))
            template = box.templates.get(p.style) if isinstance(p.style, str) else None
            if template is None and box.templates:
                template = next(iter(box.templates.values()))
            nodes.append(_new_run(text, template, locale))
    for i, group in enumerate(box.atoms):  # never lose an image / formula
        if i not in used:
            nodes.extend(group)
    for i, node in enumerate(nodes):
        el.insert(anchor + i, node)


class DocxDocument:
    """open -> extract() segments -> render(translations) -> bytes."""

    def __init__(self, data: bytes):
        self.doc = Document(io.BytesIO(data))
        self.boxes: List[_Container] = []
        self._blob_parts: List[tuple] = []  # (part, root) for parts python-docx keeps as raw XML
        self.report: Dict[str, object] = {}

    def _roots(self):
        for part in self.doc.part.package.iter_parts():
            if not _PART_RE.match(str(part.partname)):
                continue
            if hasattr(part, "element"):
                yield part.element
            else:
                root = etree.fromstring(part.blob)
                self._blob_parts.append((part, root))
                yield root

    def extract(self, progress: Optional[Progress] = None) -> List[Segment]:
        segments: List[Segment] = []
        for root in self._roots():
            for p in list(root.iter(P)):
                box = _collect(p)
                if box is not None:
                    self.boxes.append(box)
                    segments.append(Segment(box.pieces))
                for link in p.findall(HYPERLINK):
                    lbox = _collect(link)
                    if lbox is not None:
                        self.boxes.append(lbox)
                        segments.append(Segment(lbox.pieces))
        self.report = {"paragraphs": len(self.boxes)}
        if progress:
            progress(1, 1, f"Абзацев: {len(self.boxes)}")
        return segments

    def render(
        self,
        translations: Sequence[List[Piece]],
        target_lang: str,
        progress: Optional[Progress] = None,
    ) -> bytes:
        locale = LOCALES.get(normalize_lang_code(target_lang), target_lang)
        for box, pieces in zip(self.boxes, translations):
            if pieces != box.pieces:
                _write(box, pieces, locale)
        for part, root in self._blob_parts:
            part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        out = io.BytesIO()
        self.doc.save(out)
        return out.getvalue()
