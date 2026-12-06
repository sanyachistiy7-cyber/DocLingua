"""
Inline formatting <-> tagged text for translators.

A segment (paragraph) is a list of pieces:
  Run(text, style)  - text with an opaque, hashable style key
  Atom(key)         - something that is not text but must keep its place
                      (image, formula, tab, footnote mark, hyperlink …)

For an LLM the segment is encoded as one string: the majority style is
plain text, other styles become <s1>…</s1>, atoms become <x1/>.
The model keeps the tags around the translated words; decode() turns the
answer back into pieces and never loses an atom.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Hashable, List, Optional, Sequence, Tuple, Union


@dataclass(frozen=True)
class Run:
    text: str
    style: Hashable = None


@dataclass(frozen=True)
class Atom:
    key: int


Piece = Union[Run, Atom]

_TAG_RE = re.compile(r"<(/?)(s\d+)\s*>|<x(\d+)\s*/?>")
_ANY_TAG_RE = re.compile(r"</?s\d+\s*>|<x\d+\s*/?>")


def merge_runs(pieces: Sequence[Piece]) -> List[Piece]:
    """Join neighbouring runs of the same style; drop empty runs."""
    out: List[Piece] = []
    for p in pieces:
        if isinstance(p, Run):
            if not p.text:
                continue
            if out and isinstance(out[-1], Run) and out[-1].style == p.style:
                out[-1] = Run(out[-1].text + p.text, p.style)
                continue
        out.append(p)
    return out


def plain_text(pieces: Sequence[Piece]) -> str:
    return "".join(p.text for p in pieces if isinstance(p, Run))


def majority_style(pieces: Sequence[Piece]) -> Hashable:
    weight: Dict[Hashable, int] = {}
    order: List[Hashable] = []
    for p in pieces:
        if isinstance(p, Run):
            if p.style not in weight:
                order.append(p.style)
                weight[p.style] = 0
            weight[p.style] += len(p.text.strip()) or 1
    if not order:
        return None
    return max(order, key=lambda s: weight[s])


def encode(pieces: Sequence[Piece]) -> Tuple[str, Dict[str, Hashable], Hashable]:
    """pieces -> (tagged text, {tag: style}, majority style)."""
    pieces = merge_runs(pieces)
    major = majority_style(pieces)
    tag_of: Dict[Hashable, str] = {}
    tags: Dict[str, Hashable] = {}
    out: List[str] = []
    for p in pieces:
        if isinstance(p, Atom):
            out.append(f"<x{p.key}/>")
        elif p.style == major:
            out.append(p.text)
        else:
            tag = tag_of.get(p.style)
            if tag is None:
                tag = f"s{len(tag_of) + 1}"
                tag_of[p.style] = tag
                tags[tag] = p.style
            # keep surrounding spaces outside the tag - models drop them inside
            lead = p.text[: len(p.text) - len(p.text.lstrip())]
            trail = p.text[len(p.text.rstrip()):]
            core = p.text.strip()
            out.append(f"{lead}<{tag}>{core}</{tag}>{trail}" if core else p.text)
    return "".join(out), tags, major


def decode(
    tagged: str,
    tags: Dict[str, Hashable],
    major: Hashable,
    atom_keys: Sequence[int] = (),
) -> List[Piece]:
    """
    Tagged translation -> pieces. Unknown/unbalanced tags are tolerated;
    atoms the model dropped are appended at the end so nothing is lost.
    """
    pieces: List[Piece] = []
    stack: List[str] = []
    used: set = set()
    wanted = list(atom_keys)
    pos = 0

    def _style() -> Hashable:
        for t in reversed(stack):
            if t in tags:
                return tags[t]
        return major

    for m in _TAG_RE.finditer(tagged or ""):
        if m.start() > pos:
            pieces.append(Run(tagged[pos : m.start()], _style()))
        pos = m.end()
        if m.group(3) is not None:
            key = int(m.group(3))
            if key in wanted and key not in used:
                used.add(key)
                pieces.append(Atom(key))
            continue
        closing, tag = m.group(1) == "/", m.group(2)
        if not closing:
            stack.append(tag)
        elif tag in stack:
            # close the innermost matching tag (tolerates crossed tags)
            idx = len(stack) - 1 - stack[::-1].index(tag)
            del stack[idx]
    if pos < len(tagged or ""):
        pieces.append(Run(tagged[pos:], _style()))
    for key in wanted:
        if key not in used:
            pieces.append(Atom(key))
    return merge_runs(pieces)


def strip_tags(tagged: str) -> str:
    return _ANY_TAG_RE.sub("", tagged or "")


def tag_signature(tagged: str) -> Tuple[List[str], List[str]]:
    """(style tags opened, atom tags) - to check a translation kept the markup."""
    opened, atoms = [], []
    for m in _TAG_RE.finditer(tagged or ""):
        if m.group(3) is not None:
            atoms.append(m.group(3))
        elif m.group(1) != "/":
            opened.append(m.group(2))
    return sorted(opened), sorted(atoms)


def atom_keys(pieces: Sequence[Piece]) -> List[int]:
    return [p.key for p in pieces if isinstance(p, Atom)]


def first_label(pieces: Sequence[Piece]) -> Optional[int]:
    """
    Index of a leading label run («Abstract:», «Keywords:») styled differently
    from the rest - engines without markup translate it separately to keep
    its formatting.
    """
    runs = [p for p in pieces if isinstance(p, Run)]
    if len(runs) < 2:
        return None
    first = pieces[0]
    if not isinstance(first, Run):
        return None
    major = majority_style(pieces)
    words = first.text.split()
    if first.style != major and 0 < len(words) <= 6:
        return 0
    return None
