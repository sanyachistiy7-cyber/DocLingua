"""
TXT / Markdown -> same format. Blank lines, Markdown markers (#, -, 1., >)
and code blocks are kept; hard-wrapped paragraphs are translated as one
text and written back as one line.
"""

from __future__ import annotations

import re
from typing import List, Sequence, Tuple

from ..agent import Segment
from ..markup import Piece, Run, plain_text

_MD_PREFIX_RE = re.compile(r"^(\s*(?:#{1,6}\s+|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+|>\s*)+)")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _decode(data: bytes) -> Tuple[str, str]:
    for enc in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            text = data.decode(enc)
            if enc == "utf-16" and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            return text, enc
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1"


class TextDocument:
    def __init__(self, data: bytes, markdown: bool = False):
        self.text, self.encoding = _decode(data)
        self.markdown = markdown
        # items: ("raw", line) | ("seg", prefix, index)
        self.items: List[tuple] = []
        self.report: dict = {}

    def _blocks(self) -> List[Tuple[str, List[str]]]:
        blocks: List[Tuple[str, List[str]]] = []
        fence = False
        for line in self.text.splitlines():
            if self.markdown and _FENCE_RE.match(line):
                fence = not fence
                blocks.append(("raw", [line]))
            elif fence or not line.strip():
                blocks.append(("raw", [line]))
            elif self.markdown and _MD_PREFIX_RE.match(line):
                blocks.append(("line", [line]))
            elif blocks and blocks[-1][0] == "para":
                blocks[-1][1].append(line)
            else:
                blocks.append(("para", [line]))
        return blocks

    def extract(self, progress=None) -> List[Segment]:
        segments: List[Segment] = []
        for kind, lines in self._blocks():
            if kind == "raw":
                self.items.append(("raw", lines[0]))
                continue
            wrapped = len(lines) >= 3 and sum(len(l) > 50 for l in lines[:-1]) >= 0.6 * (len(lines) - 1)
            groups = [" ".join(l.strip() for l in lines)] if wrapped else lines
            for line in groups:
                m = _MD_PREFIX_RE.match(line) if self.markdown else None
                indent = "" if m else line[: len(line) - len(line.lstrip())]
                prefix = m.group(1) if m else indent
                body = line[len(prefix):]
                self.items.append(("seg", prefix, len(segments)))
                segments.append(Segment([Run(body, None)]))
        self.report = {"paragraphs": len(segments)}
        return segments

    def render(self, translations: Sequence[List[Piece]], progress=None) -> bytes:
        out: List[str] = []
        for item in self.items:
            if item[0] == "raw":
                out.append(item[1])
            else:
                _, prefix, idx = item
                out.append(prefix + plain_text(translations[idx]).replace("\n", " "))
        return ("\n".join(out) + ("\n" if self.text.endswith("\n") else "")).encode("utf-8")
