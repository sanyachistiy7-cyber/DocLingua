"""
Pseudo-translation for tests and layout checks without a model:
Latin -> Cyrillic look-alikes, ~15% longer, markup tags kept.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence

from .base import Translator

_MAP = dict(
    zip(
        "abcdefghijklmnopqrstuvwxyz",
        "абцдефгхийклмнопкрстувшкыз",
    )
)
_MAP["x"] = "кс"
_TAG_RE = re.compile(r"(</?s\d+\s*>|<x\d+\s*/?>)")
_WORD_RE = re.compile(r"[A-Za-z]+")


def _word(m: re.Match) -> str:
    w = m.group(0)
    out = "".join(
        (_MAP.get(c.lower(), c).upper() if c.isupper() else _MAP.get(c, c)) for c in w
    )
    # Russian is usually longer than English
    return out + "ия" if len(w) >= 6 else out


class PseudoTranslator(Translator):
    name = "pseudo"
    supports_markup = True

    def translate_batch(
        self,
        texts: Sequence[str],
        source_lang: str,
        target_lang: str,
        glossary: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        out = []
        for text in texts:
            parts = _TAG_RE.split(text or "")
            out.append(
                "".join(p if _TAG_RE.fullmatch(p) else _WORD_RE.sub(_word, p) for p in parts)
            )
        return out
