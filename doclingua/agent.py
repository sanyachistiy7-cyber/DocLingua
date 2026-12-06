"""
Document translation agent: segments -> translated segments.

Steps:
  1. skip fragments that need no translation (numbers, URLs, formulas,
     text already in the target language);
  2. glossary of domain terms for the whole document (LLM engines);
  3. batched translation in reading order, identical fragments translated once;
  4. QA: empty / untranslated / truncated / tag-broken answers are retried
     one by one, remaining problems go to the report.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .config import get_settings
from .langs import detect_language, normalize_lang_code
from .markup import (
    Atom,
    Piece,
    Run,
    atom_keys,
    decode,
    encode,
    first_label,
    majority_style,
    merge_runs,
    plain_text,
    strip_tags,
    tag_signature,
)
from .translators.base import Translator

logger = logging.getLogger("doclingua.agent")

Progress = Callable[[int, int, str], None]

_LETTERS_RE = re.compile(r"[^\W\d_]{2,}")
_NON_TEXT_RE = re.compile(
    r"(https?://\S+|www\.\S+|\S+@\S+\.\w+|doi:\s*\S+|10\.\d{4,}/\S+)", re.I
)


@dataclass
class Segment:
    """One paragraph / cell / caption: pieces of styled text and atoms."""

    pieces: List[Piece]


@dataclass
class AgentReport:
    engine: str
    source_lang: str
    target_lang: str
    segments: int = 0
    translated: int = 0
    skipped: int = 0
    unique_requests: int = 0
    retried: int = 0
    glossary: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {
            "engine": self.engine,
            "source_lang": self.source_lang,
            "target_lang": self.target_lang,
            "segments": self.segments,
            "translated": self.translated,
            "skipped": self.skipped,
            "unique_requests": self.unique_requests,
            "retried": self.retried,
            "glossary": self.glossary,
            "warnings": self.warnings[:50],
            "seconds": round(self.seconds, 1),
        }


def needs_translation(text: str, target_lang: str) -> bool:
    t = _NON_TEXT_RE.sub(" ", text or "")
    words = _LETTERS_RE.findall(t)
    if not words:
        return False
    letters = sum(len(w) for w in words)
    if letters >= 12 and detect_language(t) == normalize_lang_code(target_lang):
        return False
    return True


def guess_source_lang(segments: Sequence[Segment]) -> str:
    sample: List[str] = []
    size = 0
    for seg in segments:
        t = plain_text(seg.pieces).strip()
        if t:
            sample.append(t)
            size += len(t)
        if size > 4000:
            break
    return detect_language("\n".join(sample))


# A unit is one string sent to the engine; a plan rebuilds the segment.
_PlanItem = Tuple[str, object]  # ("unit", (unit_text_index, style, lead, trail)) | ("atom", key)


class DocumentTranslator:
    def __init__(
        self,
        translator: Translator,
        source_lang: str,
        target_lang: str,
        progress: Optional[Progress] = None,
    ):
        self.tr = translator
        self.src = normalize_lang_code(source_lang)
        self.tgt = normalize_lang_code(target_lang)
        self.progress = progress
        self.settings = get_settings()
        self.report = AgentReport(translator.name, self.src, self.tgt)

    # -- planning ---------------------------------------------------------

    def _plan_markup(self, pieces: List[Piece], units: List[str]) -> dict:
        tagged, tags, major = encode(pieces)
        units.append(tagged)
        return {"mode": "markup", "unit": len(units) - 1, "tags": tags, "major": major,
                "atoms": atom_keys(pieces)}

    def _plan_plain(self, pieces: List[Piece], units: List[str]) -> dict:
        """
        No markup: split at atoms; a leading label («Abstract:») is sent
        separately to keep its style; the rest takes the majority style.
        """
        plan: List[_PlanItem] = []
        chunk: List[Piece] = []

        def flush() -> None:
            if not chunk:
                return
            parts: List[List[Piece]] = [chunk[:]]
            if first_label(chunk) is not None:
                parts = [chunk[:1], chunk[1:]]
            for part in parts:
                text = plain_text(part)
                core = text.strip()
                if not core:
                    if text:
                        plan.append(("text", Run(text, majority_style(part))))
                    continue
                lead = text[: len(text) - len(text.lstrip())]
                trail = text[len(text.rstrip()):]
                units.append(core)
                plan.append(("unit", (len(units) - 1, majority_style(part), lead, trail)))
            chunk.clear()

        for p in pieces:
            if isinstance(p, Atom):
                flush()
                plan.append(("atom", p.key))
            else:
                chunk.append(p)
        flush()
        return {"mode": "plain", "plan": plan}

    # -- run --------------------------------------------------------------

    def translate(self, segments: Sequence[Segment]) -> List[List[Piece]]:
        t0 = time.time()
        rep = self.report
        rep.segments = len(segments)
        units: List[str] = []
        plans: List[Optional[dict]] = []
        for seg in segments:
            pieces = merge_runs(seg.pieces)
            if not needs_translation(plain_text(pieces), self.tgt):
                plans.append(None)
                rep.skipped += 1
                continue
            if self.tr.supports_markup:
                plans.append(self._plan_markup(pieces, units))
            else:
                plans.append(self._plan_plain(pieces, units))
            rep.translated += 1

        unique = list(dict.fromkeys(units))
        rep.unique_requests = len(unique)
        done = self._translate_unique(unique)

        out: List[List[Piece]] = []
        for seg, plan in zip(segments, plans):
            if plan is None:
                out.append(list(seg.pieces))
            elif plan["mode"] == "markup":
                tagged = done.get(units[plan["unit"]], "")
                out.append(decode(tagged, plan["tags"], plan["major"], plan["atoms"]))
            else:
                pieces: List[Piece] = []
                for kind, val in plan["plan"]:
                    if kind == "atom":
                        pieces.append(Atom(val))  # type: ignore[arg-type]
                    elif kind == "text":
                        pieces.append(val)  # type: ignore[arg-type]
                    else:
                        idx, style, lead, trail = val  # type: ignore[misc]
                        pieces.append(Run(lead + done.get(units[idx], "") + trail, style))
                out.append(merge_runs(pieces))
        rep.seconds = time.time() - t0
        return out

    def _notify(self, done: int, total: int, msg: str) -> None:
        if self.progress:
            try:
                self.progress(done, total, msg)
            except Exception:
                logger.exception("progress callback failed")

    def _translate_unique(self, unique: List[str]) -> Dict[str, str]:
        rep = self.report
        total = len(unique)
        if not total:
            return {}
        glossary: Dict[str, str] = {}
        if self.tr.supports_glossary and self.settings.glossary:
            self._notify(0, total, "Глоссарий терминов")
            sample = "\n".join(strip_tags(u) for u in unique)[:6000]
            try:
                glossary = self.tr.build_glossary(sample, self.src, self.tgt)
            except Exception as e:  # glossary is optional
                rep.warnings.append(f"Глоссарий не построен: {e}")
            rep.glossary = glossary

        result: Dict[str, str] = {}
        batch: List[str] = []
        size = 0
        for i, text in enumerate(unique):
            batch.append(text)
            size += len(text)
            last = i == total - 1
            if last or size >= self.settings.batch_chars or len(batch) >= self.settings.batch_items:
                outs = self.tr.translate_batch(batch, self.src, self.tgt, glossary or None)
                result.update(zip(batch, outs))
                self._notify(len(result), total, f"Перевод {len(result)}/{total}")
                batch, size = [], 0

        # QA pass
        bad = [u for u in unique if self._suspicious(u, result.get(u, ""))]
        for u in bad:
            rep.retried += 1
            first = result.get(u, "")
            try:
                again = self.tr.translate_batch([u], self.src, self.tgt, glossary or None)[0]
            except Exception as e:
                rep.warnings.append(f"Повтор не удался: {e}")
                again = ""
            if not self._suspicious(u, again) or not first.strip():
                result[u] = again
            if not result[u].strip():
                result[u] = u  # never erase text: keep the original
            elif self._suspicious(u, result[u]):
                same = strip_tags(u).strip()
                # left as is twice - names, codes, titles the model keeps on purpose
                if strip_tags(first).strip() == strip_tags(again).strip() == same:
                    continue
                rep.warnings.append(f"Проверьте перевод: «{same[:80]}»")
        return result

    def _suspicious(self, src: str, out: str) -> bool:
        if not (out or "").strip():
            return True
        if self.tr.supports_markup and tag_signature(src) != tag_signature(out):
            return True
        s, o = strip_tags(src).strip(), strip_tags(out).strip()
        if o == s and len(_LETTERS_RE.findall(s)) >= 3:
            return True  # came back untranslated
        if len(s) >= 40 and not 0.35 <= len(o) / len(s) <= 3.5:
            return True  # truncated or rambling
        return False
