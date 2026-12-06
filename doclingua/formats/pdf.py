"""
PDF -> PDF translation in place.

The page itself is kept: images, vector graphics, backgrounds, links,
page size, columns. Only text is swapped - every paragraph's lines are
redacted (text only, no fill) and the translation is written into the
same box with the original size, colour, weight and alignment. If it does
not fit, the box grows into free space first, the font shrinks last.

Scanned pages (no text layer) are OCR'd; their lines are painted over
with the paper colour and the translation is written on top.

PyMuPDF is not thread-safe: every use goes under PDF_LOCK.
"""

from __future__ import annotations

import html
import logging
import re
import statistics
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import fitz

from .. import ocr
from ..agent import Segment
from ..markup import Atom, Piece, Run, merge_runs, plain_text

logger = logging.getLogger("doclingua.pdf")

Progress = Callable[[int, int, str], None]

PDF_LOCK = threading.RLock()

_SERIF_HINTS = (
    "times", "roman", "serif", "georgia", "cambria", "garamond", "minion",
    "palatino", "antiqua", "bookman", "cmr", "nimbusrom", "charter",
    "baskerville", "bodoni", "century", "mincho", "song", "ptserif",
)
_MONO_HINTS = ("courier", "mono", "consol", "menlo", "cmtt")
_BOLD_HINTS = ("bold", "black", "heavy", "semibold", "demi")
_ITALIC_HINTS = ("italic", "oblique")
_BULLET_RE = re.compile(
    r"^\s*([•●▪◦‣∙·*\-–—]|\(?\d{1,3}[.)]|\[\d{1,3}\]|[a-zа-я][.)])\s", re.I
)
_TERMINAL = (".", "!", "?", ":", ";", "…", "»", '"', ")")
_CTRL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f­​﻿]")

# style key of a run: (bold, italic, superscript, rgb int, size pt)
Style = Tuple[bool, bool, bool, int, float]


@dataclass
class _Span:
    text: str
    size: float
    font: str
    bold: bool
    italic: bool
    sup: bool
    color: int
    origin_y: float
    invisible: bool = False

    @property
    def style(self) -> Style:
        # superscripts are smaller by nature - <sup> handles their size
        size = 0.0 if self.sup else round(self.size * 2) / 2
        return (self.bold, self.italic, self.sup, self.color, size)


@dataclass
class _Line:
    spans: List[_Span]
    rect: fitz.Rect

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.spans)

    @property
    def size(self) -> float:
        return _dominant([(round(s.size * 2) / 2, len(s.text.strip())) for s in self.spans if not s.sup]) or (
            self.spans[0].size if self.spans else 10.0
        )

    @property
    def baseline(self) -> float:
        ys = [s.origin_y for s in self.spans if not s.sup and s.text.strip()]
        return statistics.median(ys) if ys else self.rect.y1

    @property
    def all_bold(self) -> bool:
        spans = [s for s in self.spans if s.text.strip()]
        return bool(spans) and all(s.bold for s in spans)


@dataclass
class _Para:
    lines: List[_Line]
    page: int
    scan: bool = False  # text lives in the page image (OCR / invisible text layer)
    rect: fitz.Rect = field(default_factory=fitz.Rect)
    size: float = 10.0
    family: str = "serif"
    style: Style = (False, False, False, 0, 10.0)
    align: str = "left"
    line_height: float = 1.15
    indent: float = 0.0
    segment: int = -1
    pieces: List[Piece] = field(default_factory=list)
    # superscript marks (1), [3], *) kept in place for any engine
    atoms: List[Run] = field(default_factory=list)


def _dominant(weighted: Sequence[Tuple[object, int]]):
    c: Counter = Counter()
    for k, w in weighted:
        c[k] += max(w, 1)
    return c.most_common(1)[0][0] if c else None


def _family(font: str, flags: int = 0) -> str:
    f = (font or "").lower()
    if any(h in f for h in _MONO_HINTS) or flags & 8:
        return "monospace"
    if any(h in f for h in _SERIF_HINTS) or flags & 4:
        return "serif"
    return "sans-serif"


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _native_blocks(page: fitz.Page) -> List[List[_Line]]:
    d = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP)
    blocks: List[List[_Line]] = []
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        lines: List[_Line] = []
        for ln in b.get("lines", []):
            dx, dy = ln.get("dir", (1, 0))
            if abs(dy) > 0.02 or dx < 0:
                continue  # rotated / vertical text stays as it is
            line_rect = fitz.Rect(ln["bbox"])
            # a wide gap inside one line separates columns (running head + page number)
            parts: List[List[Tuple[_Span, fitz.Rect]]] = [[]]
            last_ink: Optional[fitz.Rect] = None
            for s in ln.get("spans", []):
                t = _CTRL_RE.sub("", s.get("text") or "")
                if not t:
                    continue
                font, fl = str(s.get("font") or ""), int(s.get("flags") or 0)
                lf = font.lower()
                sp = _Span(
                    text=t,
                    size=float(s.get("size") or 10.0),
                    font=font,
                    bold=bool(fl & 16) or any(h in lf for h in _BOLD_HINTS),
                    italic=bool(fl & 2) or any(h in lf for h in _ITALIC_HINTS),
                    sup=bool(fl & 1),
                    color=int(s.get("color") or 0),
                    origin_y=float(s.get("origin", (0, 0))[1]),
                    invisible=s.get("alpha", 255) == 0,
                )
                r = fitz.Rect(s["bbox"])
                if t.strip():
                    if last_ink is not None and r.x0 - last_ink.x1 > max(2.0 * sp.size, 12.0):
                        parts.append([])
                    last_ink = r
                parts[-1].append((sp, r))
            for part in parts:
                ink = [r for sp, r in part if sp.text.strip()]
                if not ink:
                    continue
                rect = fitz.Rect(ink[0])
                for r in ink[1:]:
                    rect |= r
                rect = fitz.Rect(rect.x0, line_rect.y0, rect.x1, line_rect.y1)
                lines.append(_Line([sp for sp, _ in part], rect))
        if lines:
            blocks.append(_merge_rows(lines))
    return _merge_blocks(blocks)


def _merge_blocks(blocks: List[List[_Line]]) -> List[List[_Line]]:
    """
    PyMuPDF often puts the first line of a list item / reference and its
    hanging continuation into different blocks. Blocks that continue each
    other are glued here; _split_paragraphs decides the real paragraphs.
    """
    out: List[List[_Line]] = []
    for b in blocks:
        if out:
            la, lb = out[-1][-1], b[0]
            size = max(min(la.size, lb.size), 1.0)
            gap = lb.rect.y0 - la.rect.y1
            overlap = min(la.rect.x1, lb.rect.x1) - max(la.rect.x0, lb.rect.x0)
            if (
                -0.3 * size <= gap < 0.7 * size
                and overlap > 0.5 * min(la.rect.width, lb.rect.width)
                and abs(la.size - lb.size) <= 1.0
            ):
                out[-1] = _merge_rows(out[-1] + b)
                continue
        out.append(b)
    return out


def _same_row(a: _Line, b: _Line) -> bool:
    top, bottom = max(a.rect.y0, b.rect.y0), min(a.rect.y1, b.rect.y1)
    return bottom - top > 0.6 * min(a.rect.height, b.rect.height)


def _merge_rows(lines: List[_Line]) -> List[_Line]:
    """Pieces of one visual line (same row, touching) -> one line, left to right."""
    lines = sorted(lines, key=lambda l: (round(l.baseline), l.rect.x0))
    out: List[_Line] = []
    for ln in lines:
        prev = out[-1] if out else None
        if (
            prev is not None
            and _same_row(prev, ln)
            and -0.5 * ln.size <= ln.rect.x0 - prev.rect.x1 < 1.5 * max(ln.size, 1)
        ):
            spans = list(prev.spans)
            if ln.rect.x0 - prev.rect.x1 > 0.15 * ln.size and not prev.text.endswith(" "):
                spans.append(_Span(" ", ln.size, spans[-1].font, spans[-1].bold,
                                   spans[-1].italic, False, spans[-1].color, spans[-1].origin_y))
            out[-1] = _Line(spans + ln.spans, prev.rect | ln.rect)
        else:
            out.append(ln)
    # mark superscripts that the font flags missed (raised + smaller)
    for ln in out:
        size, base = ln.size, ln.baseline
        for s in ln.spans:
            if not s.sup and s.text.strip() and s.size < 0.8 * size and s.origin_y < base - 0.2 * size:
                s.sup = True
    return out


def _needs_ocr(page: fitz.Page, lines: List[_Line]) -> bool:
    """No usable text layer and the page is mostly a picture -> scan."""
    if sum(len(l.text.strip()) for l in lines) >= 40:
        return False
    try:
        area = sum(fitz.Rect(i["bbox"]).get_area() for i in page.get_image_info())
    except Exception:
        return False
    return area > 0.3 * page.rect.get_area()


def _ocr_blocks(page: fitz.Page, page_num: int, lang: str) -> List[List[_Line]]:
    lines = ocr.extract_lines_ocr(page, page_num, lang=lang)
    out: List[_Line] = []
    for ol in lines:
        h = ol.bbox[3] - ol.bbox[1]
        letters = [c for c in ol.text if c.isalpha()]
        caps = letters and sum(c.isupper() for c in letters) / len(letters) > 0.8
        # OCR boxes are padded: ≈ 1.1 em for ALL CAPS, ≈ 1.35 em with ascenders/descenders
        size = h * (0.9 if caps else 0.75)
        span = _Span(ol.text, size, "ocr", False, False, False, 0, ol.bbox[3] - 0.15 * h)
        out.append(_Line([span], fitz.Rect(ol.bbox)))
    # greedy: a line continues the group whose last line is right above it
    groups: List[List[_Line]] = []
    for ln in sorted(out, key=lambda l: (l.rect.y0, l.rect.x0)):
        best = None
        for g in groups:
            last = g[-1]
            overlap = min(last.rect.x1, ln.rect.x1) - max(last.rect.x0, ln.rect.x0)
            gap = ln.rect.y0 - last.rect.y1
            if overlap > 0.5 * min(last.rect.width, ln.rect.width) and -0.3 * ln.rect.height < gap < 1.6 * ln.rect.height:
                best = g
        if best is None:
            groups.append([ln])
        else:
            best.append(ln)
    return groups


def _is_centered(lines: List[_Line]) -> bool:
    if len(lines) < 2:
        return False
    cx = [(l.rect.x0 + l.rect.x1) / 2 for l in lines]
    x0 = [l.rect.x0 for l in lines]
    x1 = [l.rect.x1 for l in lines]
    size = statistics.median(l.size for l in lines)
    if max(cx) - min(cx) >= 1.2 * size:
        return False
    # indented first line / hanging list item / justified block: most lines
    # share one edge, centred text has none
    for xs in (x0, x1):
        if sum(abs(x - _mode(xs)) < 0.6 * size for x in xs) >= 0.6 * len(lines):
            return False
    return max(x0) - min(x0) > size and max(x1) - min(x1) > size


def _hard_break(prev: _Line, ln: _Line, right: float) -> bool:
    """The next line's first word would have fit -> the break was intentional."""
    words = ln.text.split()
    text = ln.text.strip()
    if not words or not text:
        return False
    avg = ln.rect.width / max(len(ln.text), 1)  # mean char width
    used = prev.rect.x1 - (len(prev.text) - len(prev.text.rstrip())) * avg
    return used + avg * (len(words[0]) + 1) < right - avg


def _fits_after(prev: _Line, ln: _Line, width: float) -> bool:
    """Centered text: the next line's first word would fit in the line above."""
    words = ln.text.split()
    if not words:
        return False
    avg = ln.rect.width / max(len(ln.text), 1)
    return prev.rect.width + avg * (len(words[0]) + 1) < width - avg


def _split_paragraphs(
    lines: List[_Line], scan: bool = False, cols: Optional[Dict[str, Tuple[float, float]]] = None
) -> List[List[_Line]]:
    if len(lines) <= 1:
        return [lines]
    base_x = Counter(round(l.rect.x0) for l in lines).most_common(1)[0][0]
    right = max(l.rect.x1 for l in lines)
    width = right - min(l.rect.x0 for l in lines)
    centered = _is_centered(lines)
    paras: List[List[_Line]] = [[lines[0]]]
    for prev, ln in zip(lines, lines[1:]):
        size = max(min(prev.size, ln.size), 1.0)
        prev_text = prev.text.rstrip()
        brk = (
            abs(ln.size - prev.size) > (0.35 * size if scan else max(1.0, 0.12 * size))
            or _same_row(prev, ln)
            or ln.rect.y0 - prev.rect.y1 > 0.7 * size
            or bool(_BULLET_RE.match(ln.text))
            or prev.all_bold != ln.all_bold
        )
        if not brk and centered and cols:
            # addresses, affiliations: short centered lines are separate items
            c0, c1 = _container(prev.rect | ln.rect, cols)
            brk = _fits_after(prev, ln, c1 - c0)
        if not brk and not centered:
            # first-line indent or hanging indent starts a paragraph
            brk = abs(ln.rect.x0 - base_x) > 0.5 * size and abs(prev.rect.x0 - base_x) <= 0.5 * size
            if brk and ln.rect.x0 > prev.rect.x0 + 0.5 * size:
                # deeper than the line above: a list item / reference continues,
                # unless the line above clearly closed a paragraph
                if _BULLET_RE.match(prev.text):
                    brk = False
                else:
                    brk = prev_text.endswith(_TERMINAL) or prev.rect.x1 < right - 2 * size
            # short last line ending a sentence
            brk = brk or (
                prev.rect.x1 < right - max(3 * size, 0.12 * width) and prev_text.endswith(_TERMINAL)
            )
            brk = brk or _hard_break(prev, ln, right)
        if brk:
            paras.append([ln])
        else:
            paras[-1].append(ln)
    return paras


def _columns(lines: List[_Line], page_rect: fitz.Rect) -> Dict[str, Tuple[float, float]]:
    """Text area bounds: full width and, for 2-column pages, each column."""
    if not lines:
        return {"full": (page_rect.x0, page_rect.x1)}
    left = min(l.rect.x0 for l in lines)
    right = max(l.rect.x1 for l in lines)
    mid = (left + right) / 2
    cols = {"full": (left, right)}
    lcol = [l for l in lines if l.rect.x1 < mid + 5]
    rcol = [l for l in lines if l.rect.x0 > mid - 5]
    if len(lcol) >= 3 and len(rcol) >= 3:
        cols["left"] = (min(l.rect.x0 for l in lcol), max(l.rect.x1 for l in lcol))
        cols["right"] = (min(l.rect.x0 for l in rcol), max(l.rect.x1 for l in rcol))
    return cols


def _container(rect: fitz.Rect, cols: Dict[str, Tuple[float, float]]) -> Tuple[float, float]:
    left, right = cols["full"]
    mid = (left + right) / 2
    if "left" in cols and rect.x1 <= mid + 5:
        return cols["left"]
    if "right" in cols and rect.x0 >= mid - 5:
        return cols["right"]
    return cols["full"]


def _finish_para(p: _Para, cols: Dict[str, Tuple[float, float]]) -> None:
    lines = p.lines
    spans = [s for l in lines for s in l.spans if s.text.strip()]
    p.rect = fitz.Rect(lines[0].rect)
    for l in lines[1:]:
        p.rect |= l.rect
    p.size = _dominant([(round(s.size * 2) / 2, len(s.text)) for s in spans if not s.sup]) or lines[0].size
    p.style = _dominant([(s.style, len(s.text)) for s in spans]) or (False, False, False, 0, p.size)
    font = _dominant([(s.font, len(s.text)) for s in spans if s.style == p.style]) or ""
    p.family = "serif" if p.scan else _family(font)
    if len(lines) >= 2:
        pitches = [b.baseline - a.baseline for a, b in zip(lines, lines[1:])]
        p.line_height = min(2.0, max(0.95, statistics.median(pitches) / max(p.size, 1)))
    if p.scan:
        heights = statistics.median(l.size for l in lines)
        if len(lines) >= 2:
            pitch = statistics.median(b.baseline - a.baseline for a, b in zip(lines, lines[1:]))
            p.size = min(1.3 * heights, max(0.6 * heights, pitch / 1.18))
            p.line_height = max(1.0, pitch / p.size)
        else:
            p.size = heights
            p.line_height = 1.15
        p.style = p.style[:4] + (round(p.size * 2) / 2,)

    x0s = [l.rect.x0 for l in lines]
    # trailing spaces are part of line boxes - measure ink only
    x1s = [l.rect.x1 - (len(l.text) - len(l.text.rstrip())) * l.rect.width / max(len(l.text), 1) for l in lines]
    tol = 0.6 * p.size
    if len(lines) >= 2:
        rest_x0 = statistics.median(x0s[1:])
        p.indent = x0s[0] - rest_x0 if abs(x0s[0] - rest_x0) > tol else 0.0
        right = max(x1s)
        c0, c1 = _container(p.rect, cols)
        edge = 0.6 * p.size if p.scan else max(1.5, 0.15 * p.size)
        mid = (c0 + c1) / 2
        if _is_centered(lines) or (
            # lines of equal width centred in the column (two-line titles)
            all(abs((l.rect.x0 + l.rect.x1) / 2 - mid) < max(3.0, 0.3 * p.size) for l in lines)
            and min(x0s) - c0 > 2 * p.size
        ):
            p.align = "center"
        elif len(lines) > 2 and _reach(lines, x1s, edge) >= 0.75 * (len(lines) - 1) or (
            len(lines) == 2 and abs(x1s[0] - c1) < edge
        ):
            p.align = "justify"
        elif all(abs(x - right) < tol for x in x1s) and max(x0s) - min(x0s) > 2 * tol:
            p.align = "right"
    else:
        c0, c1 = _container(p.rect, cols)
        cw = max(c1 - c0, 1)
        cx = (p.rect.x0 + p.rect.x1) / 2
        if abs(cx - (c0 + c1) / 2) < max(3.0, 0.02 * cw) and p.rect.x0 - c0 > 2 * p.size:
            p.align = "center"
        elif abs(p.rect.x1 - c1) < 2.0 and p.rect.x0 - c0 > 0.3 * cw:
            p.align = "right"
    if p.align in ("center", "right"):
        p.indent = 0.0  # ragged left edge is the alignment, not an indent
    if p.scan and p.align == "center" and len(lines) == 1 and len(lines[0].text.split()) <= 6:
        # OCR knows no weights; short centered lines on scans are headings
        p.style = (True,) + p.style[1:]


def _reach(lines: List[_Line], ink_x1: List[float], edge: float) -> int:
    """How many non-last lines end at the right edge (with or without a trailing space)."""
    best = 0
    for xs in ([l.rect.x1 for l in lines], ink_x1):
        # the usual right edge, not the max: a final period may stick out
        right = _mode(xs[:-1] or xs)
        best = max(best, sum(abs(x - right) < edge for x in xs[:-1]))
    return best


def _mode(values: Sequence[float]) -> float:
    return float(Counter(round(v) for v in values).most_common(1)[0][0])


def _reading_order(paras: List[_Para], cols: Dict[str, Tuple[float, float]]) -> List[_Para]:
    """Full-width bands top to bottom; inside a band left column, then right."""
    if "left" not in cols:
        return sorted(paras, key=lambda p: (p.rect.y0, p.rect.x0))
    left, right = cols["full"]
    mid = (left + right) / 2

    def col(p: _Para) -> int:
        if p.rect.x1 <= mid + 5:
            return 1
        if p.rect.x0 >= mid - 5:
            return 2
        return 0

    full = sorted((p for p in paras if col(p) == 0), key=lambda p: p.rect.y0)
    sides = [p for p in paras if col(p) != 0]
    out: List[_Para] = []
    top = -1e9
    for f in full + [None]:
        bottom = f.rect.y0 if f is not None else 1e9
        band = [p for p in sides if top <= p.rect.y0 < bottom]
        out.extend(sorted(band, key=lambda p: (col(p), p.rect.y0)))
        if f is not None:
            out.append(f)
            top = f.rect.y0
    return out


_WORD_RE = re.compile(r"[^\W\d_]{2,}")


def _pieces(p: _Para) -> List[Piece]:
    """Lines -> styled runs; line breaks become spaces, hyphenation is undone."""
    pieces: List[Piece] = []
    for i, line in enumerate(p.lines):
        # OCR has no styles - per-line box sizes are noise
        runs = [Run(s.text, p.style if p.scan else s.style) for s in line.spans]
        if i > 0 and pieces:
            last = pieces[-1]
            assert isinstance(last, Run)
            prev_text = last.text.rstrip()
            nxt = line.text.lstrip()
            if prev_text.endswith("-") and len(prev_text) > 1 and prev_text[-2].isalpha() and nxt[:1].islower():
                pieces[-1] = Run(prev_text[:-1], last.style)
            else:
                pieces[-1] = Run(prev_text + " ", last.style)
            if runs:
                runs[0] = Run(runs[0].text.lstrip(), runs[0].style)
        pieces.extend(runs)
    merged = merge_runs([Run(re.sub(r"\s{2,}", " ", r.text), r.style) for r in pieces if isinstance(r, Run)])
    if merged:
        first, last = merged[0], merged[-1]
        merged[0] = Run(first.text.lstrip(), first.style)  # type: ignore[union-attr]
        merged[-1] = Run(merged[-1].text.rstrip(), merged[-1].style)  # type: ignore[union-attr]
    out: List[Piece] = []
    p.atoms = []
    for m in merged:
        if not isinstance(m, Run) or not m.text:
            continue
        if isinstance(m.style, tuple) and m.style[2] and not _WORD_RE.search(m.text):
            out.append(Atom(len(p.atoms)))
            p.atoms.append(m)
        else:
            out.append(m)
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _hex(color: int) -> str:
    return f"#{color & 0xFFFFFF:06x}"


def _html(pieces: Sequence[Piece], base: Style, atoms: Sequence[Run] = ()) -> str:
    out: List[str] = []
    for p in pieces:
        if isinstance(p, Atom):
            p = atoms[p.key] if 0 <= p.key < len(atoms) else Run("")
        if not isinstance(p, Run) or not p.text:
            continue
        bold, italic, sup, color, size = p.style if isinstance(p.style, tuple) else base
        t = html.escape(p.text)
        if sup and not base[2]:
            t = f"<sup>{t}</sup>"
        elif size and base[4] and abs(size - base[4]) >= 0.5:
            t = f'<span style="font-size:{size:.1f}pt">{t}</span>'
        if color != base[3]:
            t = f'<span style="color:{_hex(color)}">{t}</span>'
        if italic != base[1]:
            t = f"<i>{t}</i>" if italic else f'<span style="font-style:normal">{t}</span>'
        if bold != base[0]:
            t = f"<b>{t}</b>" if bold else f'<span style="font-weight:normal">{t}</span>'
        out.append(t)
    return "".join(out)


_FLOW_CSS = "body{margin:0;padding:0;}div{margin:0;padding:0;}"


def _div(p: _Para, pieces: Sequence[Piece], margin_top: float = 0.0) -> str:
    """One paragraph as a block with its own font, size, colour, alignment."""
    bold, italic, _sup, color, _size = p.style
    indent = ""
    if p.indent > 0:
        indent = f"text-indent:{p.indent:.1f}pt;"
    elif p.indent < 0:
        indent = f"padding-left:{-p.indent:.1f}pt;text-indent:{p.indent:.1f}pt;"
    style = (
        f"font-family:{p.family};font-size:{p.size:.2f}pt;line-height:{p.line_height:.3f};"
        f"color:{_hex(color)};font-weight:{'bold' if bold else 'normal'};"
        f"font-style:{'italic' if italic else 'normal'};text-align:{p.align};{indent}"
        f"margin-top:{margin_top:.1f}pt;"
    )
    return f'<div style="{style}">{_html(pieces, p.style, p.atoms)}</div>'


def _line_gap(p: _Para) -> float:
    """Typical white space between lines of a paragraph (pt)."""
    gaps = [b.rect.y0 - a.rect.y1 for a, b in zip(p.lines, p.lines[1:])]
    return statistics.median(gaps) if gaps else 0.15 * p.size


def _flows(todo: List[_Para], obstacles: List[fitz.Rect]) -> List[List[Tuple[_Para, float]]]:
    """
    Consecutive paragraphs of one column (no gap, nothing in between) are
    laid out together: a longer translation borrows space from its
    neighbours and the whole column keeps one font size.
    Returns flows of (paragraph, margin-top).
    """
    flows: List[List[Tuple[_Para, float]]] = []
    for p in todo:
        if flows:
            a = flows[-1][-1][0]
            size = max(a.size, p.size)
            gap = p.rect.y0 - a.rect.y1
            band = fitz.Rect(min(a.rect.x0, p.rect.x0), a.rect.y1, max(a.rect.x1, p.rect.x1), p.rect.y0)
            same_column = (
                abs(a.rect.x0 - p.rect.x0) < 2 * size
                and abs(a.rect.x1 - p.rect.x1) < 2 * size
                and len(a.lines) > 1 and len(p.lines) > 1
                # body text only: a title must not push the authors down
                and abs(a.size - p.size) <= 0.5 and a.family == p.family
            )
            blocked = any(
                o.intersects(band) and o != a.rect and o != p.rect for o in obstacles
            ) if band.height > 0 else False
            if a.scan == p.scan and same_column and -1 <= gap < 2 * size and not blocked:
                flows[-1].append((p, max(0.0, gap - _line_gap(a))))
                continue
        flows.append([(p, 0.0)])
    return flows


def _paper_color(page: fitz.Page) -> Tuple[float, float, float]:
    """Colour of the paper on a scanned page: median of its brightest pixels."""
    try:
        import numpy as np

        pix = page.get_pixmap(matrix=fitz.Matrix(0.5, 0.5), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(-1, pix.n)[:, :3].astype(float)
        lum = arr @ np.array([0.299, 0.587, 0.114])
        bright = arr[lum >= np.percentile(lum, 70)]
        med = np.median(bright, axis=0) / 255.0
        return (float(med[0]), float(med[1]), float(med[2]))
    except Exception:
        return (1.0, 1.0, 1.0)


def _obstacles(page: fitz.Page, paras: List[_Para], extra: List[fitz.Rect]) -> List[fitz.Rect]:
    rects = [fitz.Rect(p.rect) for p in paras] + list(extra)
    try:
        rects += [fitz.Rect(i["bbox"]) for i in page.get_image_info()]
    except Exception:
        pass
    try:
        for d in page.get_drawings():
            r = fitz.Rect(d["rect"])
            if r.width * r.height < page.rect.width * page.rect.height * 0.5:
                rects.append(r)
    except Exception:
        pass
    return rects


def _expanded(
    r: fitz.Rect, size: float, align: str, sideways: bool,
    obstacles: List[fitz.Rect], limit: fitz.Rect,
) -> fitz.Rect:
    """Grow a text box into free space: sideways (single lines only), then down."""
    r = fitz.Rect(r)
    bottom = r.y1
    mine = [o for o in obstacles if not (o.contains(r) or r.contains(o) or o == r)]
    if sideways:
        right_lim, left_lim = limit.x1, limit.x0
        for o in mine:
            if o.y0 < r.y1 - 1 and o.y1 > r.y0 + 1:
                if o.x0 >= r.x1 - 1:
                    right_lim = min(right_lim, o.x0 - 0.6 * size)
                if o.x1 <= r.x0 + 1:
                    left_lim = max(left_lim, o.x1 + 0.6 * size)
        if align == "center":
            grow = max(0.0, min(right_lim - r.x1, r.x0 - left_lim))
            r.x0 -= grow
            r.x1 += grow
        elif align == "right":
            r.x0 = min(r.x0, max(left_lim, r.x0 - 0.25 * r.width))
        else:
            r.x1 = max(r.x1, right_lim)
    down_lim = limit.y1
    for o in mine:
        if o.x0 < r.x1 - 1 and o.x1 > r.x0 + 1 and o.y0 >= bottom - 1:
            down_lim = min(down_lim, o.y0 - 0.25 * size)
    r.y1 = max(r.y1, down_lim)
    return r


class PdfDocument:
    """open -> extract() segments -> render(translations) -> bytes."""

    def __init__(self, data: bytes, ocr_lang: str = "en"):
        self.doc = fitz.open(stream=data, filetype="pdf")
        if self.doc.needs_pass and not self.doc.authenticate(""):
            raise ValueError("PDF защищён паролем")
        self.ocr_lang = ocr_lang
        self.paras: List[_Para] = []
        self.page_cols: Dict[int, Dict[str, Tuple[float, float]]] = {}
        self.page_skipped: Dict[int, List[fitz.Rect]] = {}
        self.report: Dict[str, object] = {"pages": len(self.doc), "ocr_pages": 0}

    @property
    def page_count(self) -> int:
        return len(self.doc)

    @property
    def is_scan(self) -> bool:
        """All text comes from OCR / an invisible layer over page images."""
        return bool(self.paras) and all(p.scan for p in self.paras)

    def extract(self, progress: Optional[Progress] = None) -> List[Segment]:
        segments: List[Segment] = []
        n = len(self.doc)
        for pno, page in enumerate(self.doc):
            if progress:
                progress(pno, n, f"Разбор страницы {pno + 1}/{n}")
            blocks = _native_blocks(page)
            visible = [[l for l in b if not all(s.invisible for s in l.spans)] for b in blocks]
            visible = [b for b in visible if b]
            invisible = [[l for l in b if all(s.invisible for s in l.spans)] for b in blocks]
            invisible = [b for b in invisible if b]
            scan = False
            if invisible and not visible:
                blocks, scan = invisible, True  # OCR'd PDF: text layer over a scan
            elif _needs_ocr(page, [l for b in visible for l in b]):
                ocr_blocks = _ocr_blocks(page, pno + 1, self.ocr_lang)
                if ocr_blocks:
                    blocks, scan = ocr_blocks, True
                    self.report["ocr_pages"] = int(self.report["ocr_pages"]) + 1  # type: ignore[arg-type]
                else:
                    blocks = visible
            else:
                blocks = visible
            all_lines = [l for b in blocks for l in b]
            cols = _columns(all_lines, page.rect)
            self.page_cols[pno] = cols
            page_paras: List[_Para] = []
            for b in blocks:
                for lines in _split_paragraphs(b, scan, cols):
                    p = _Para(lines=lines, page=pno, scan=scan)
                    _finish_para(p, cols)
                    page_paras.append(p)
            for p in _reading_order(page_paras, cols):
                p.segment = len(segments)
                p.pieces = _pieces(p)
                segments.append(Segment(p.pieces))
                self.paras.append(p)
        self.report["paragraphs"] = len(self.paras)
        return segments

    def render(self, translations: Sequence[List[Piece]], progress: Optional[Progress] = None) -> bytes:
        by_page: Dict[int, List[_Para]] = {}
        for p in self.paras:
            by_page.setdefault(p.page, []).append(p)
        shrunk, min_scale = 0, 1.0
        n = len(self.doc)
        # translations are drawn on a separate layer whose fonts can be
        # subset safely, then stamped onto the pages (see the end)
        layer = fitz.open()
        stamps: List[Tuple[int, int]] = []
        for pno, page in enumerate(self.doc):
            if progress:
                progress(pno, n, f"Вёрстка страницы {pno + 1}/{n}")
            paras = by_page.get(pno, [])
            todo = [
                p for p in paras
                if plain_text(translations[p.segment]).strip()
                and translations[p.segment] != p.pieces
            ]
            if not todo:
                continue
            # 1. remove the original text (text only: images and graphics stay)
            paper = _paper_color(page) if any(p.scan for p in todo) else (1.0, 1.0, 1.0)
            for p in todo:
                for line in p.lines:
                    r = fitz.Rect(line.rect)
                    pad = 0.15 * r.height
                    page.add_redact_annot(fitz.Rect(r.x0, r.y0 + pad, r.x1, r.y1 - pad), fill=False)
            page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                text=fitz.PDF_REDACT_TEXT_REMOVE,
            )
            for p in todo:
                if p.scan:  # the text is in the image - cover it with paper
                    page.draw_rect(p.rect + (-2, -2, 2, 2), color=None, fill=paper, overlay=True)

            # 2. write translations into the same boxes
            obstacles = _obstacles(page, paras, [])
            limit = fitz.Rect(page.rect) + (18, 18, -18, -18)
            canvas = page
            if page.rotation == 0 and page.rect == page.mediabox:
                canvas = layer.new_page(width=page.rect.width, height=page.rect.height)
                stamps.append((pno, canvas.number))
            for flow in _flows(todo, obstacles):
                members = [p for p, _ in flow]
                first, last = members[0], members[-1]
                body = "".join(_div(p, translations[p.segment], mt) for p, mt in flow)
                box = fitz.Rect(first.rect)
                for p in members[1:]:
                    box |= p.rect
                box.x1 += 1.0
                # room for descenders of the last line, but not over the next element
                below = min(
                    (o.y0 for o in obstacles
                     if o.y0 >= box.y1 - 1 and o.x0 < box.x1 - 1 and o.x1 > box.x0 + 1),
                    default=limit.y1,
                )
                box.y1 = max(box.y1, min(box.y1 + 0.3 * last.size, below - 0.5))
                if first.scan:
                    extra = max(0.0, (first.line_height * first.size - first.lines[0].rect.height) / 2)
                    box.y0 -= extra
                    box.y1 += extra
                spare, scale = canvas.insert_htmlbox(box, body, css=_FLOW_CSS, scale_low=0.9)
                if spare < 0:
                    sideways = len(members) == 1 and len(first.lines) == 1
                    wide = _expanded(box, last.size, first.align, sideways, obstacles, limit | box)
                    spare, scale = canvas.insert_htmlbox(wide, body, css=_FLOW_CSS, scale_low=0.75)
                    if spare < 0:
                        spare, scale = canvas.insert_htmlbox(wide, body, css=_FLOW_CSS, scale_low=0)
                if scale < 0.85:
                    shrunk += len(members)
                min_scale = min(min_scale, scale)
        self.report["shrunk_paragraphs"] = shrunk
        self.report["min_font_scale"] = round(min_scale, 2)
        if stamps:
            # subset only our fonts: subsetting the whole document breaks its own fonts
            try:
                layer.subset_fonts()
            except Exception:
                logger.debug("font subsetting failed", exc_info=True)
            for pno, lno in stamps:
                page = self.doc[pno]
                page.show_pdf_page(page.rect, layer, lno)
        layer.close()
        return self.doc.tobytes(garbage=3, deflate=True)

    def close(self) -> None:
        self.doc.close()


def count_pages(data: bytes) -> Optional[int]:
    try:
        with PDF_LOCK, fitz.open(stream=data, filetype="pdf") as d:
            return len(d)
    except Exception:
        return None
