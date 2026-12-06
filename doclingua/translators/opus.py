"""
Helsinki-NLP Opus-MT via CTranslate2 - light local engine for testing.

One model folder = one language pair (models/opus_en_ru, models/opus_ru_en).
No markup support: inline formatting inside a sentence is not kept.
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..config import get_settings
from ..langs import LANG_NAMES, detect_language, normalize_lang_code
from .base import Translator, TranslatorError

_SRC_EOS = "</s>"
# Opus is best on short pieces
_MAX_TOKENS = 90
_MAX_CHARS = 280

# Whole-fragment section titles (case-insensitive) -> fixed Russian
_EXACT_TITLE_RU = {
    "disclaimer": "Отказ от ответственности",
    "notice": "Уведомление",
    "abstract": "Аннотация",
    "keywords": "Ключевые слова",
    "introduction": "Введение",
    "conclusion": "Заключение",
    "references": "Литература",
    "acknowledgements": "Благодарности",
    "acknowledgments": "Благодарности",
    "appendix": "Приложение",
}

_POST_RU: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\bДИКСЛАЙМЕР\b", re.I), "Отказ от ответственности"),
    (re.compile(r"::+"), ":"),
    # Opus emits <<keyword>> for quotes
    (re.compile(r"<\s*<\s*"), "«"),
    (re.compile(r"\s*>\s*>"), "»"),
]


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _is_ct2_model(path: Path) -> bool:
    return (path / "model.bin").is_file() and (path / "source.spm").is_file()


def _parse_pair(path: Path) -> Tuple[str, str]:
    """(source, target) from manifest / folder name; legacy default en->ru."""
    man = _read_json(path / "manifest.json")
    for raw in (man.get("sourceModel"), man.get("id"), man.get("title"), path.name):
        s = str(raw or "").lower().replace("_", "-")
        m = re.search(r"(?:opus-mt-|opus-)?([a-z]{2})-([a-z]{2})\b", s)
        if m and m.group(1) in LANG_NAMES and m.group(2) in LANG_NAMES:
            return m.group(1), m.group(2)
    return ("en", "ru")


def _is_mostly_upper(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4:
        return False
    return sum(1 for c in letters if c.isupper()) / len(letters) >= 0.82


def _sentence_case(text: str) -> str:
    """ALL-CAPS -> sentence case (Opus fails hard on caps); keep acronyms."""
    out: List[str] = []
    start = True
    for part in re.split(r"([.!?…]\s+|\n+)", text):
        if re.fullmatch(r"[.!?…]\s+|\n+", part or ""):
            out.append(part)
            start = True
            continue
        words = []
        for w in part.split(" "):
            core = w.strip(".,;:!?\"'()[]{}")
            acronym = 2 <= len(core) <= 6 and core.isupper() and not any(
                c in "AEIOUY" for c in core
            )
            lw = w if acronym or not any(c.isalpha() for c in w) else w.lower()
            if start and any(c.isalpha() for c in lw):
                i = next(i for i, c in enumerate(lw) if c.isalpha())
                lw = lw[:i] + lw[i].upper() + lw[i + 1 :]
                start = False
            words.append(lw)
        out.append(" ".join(words))
    return "".join(out)


def _postprocess(text: str, target_lang: str) -> str:
    t = html.unescape(text or "").strip()
    if target_lang == "ru":
        for pat, repl in _POST_RU:
            t = pat.sub(repl, t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r",(\s*,)+", ",", t)
    return t.strip()


class _OpusModel:
    """One CT2 checkpoint (one language pair)."""

    def __init__(self, path: Path):
        try:
            import ctranslate2
            import sentencepiece as spm
        except ImportError as e:  # pragma: no cover
            raise TranslatorError("Opus needs: pip install ctranslate2 sentencepiece") from e

        self.path = path
        self.pair = _parse_pair(path)
        # int8 - ~1.6× faster on CPU, wording differs slightly
        compute = os.environ.get("DOCLINGUA_OPUS_COMPUTE", "").strip() or "float32"
        try:
            self.translator = ctranslate2.Translator(str(path), device="cpu", compute_type=compute)
        except Exception:
            self.translator = ctranslate2.Translator(str(path), device="cpu", compute_type="default")
        self.sp_src = spm.SentencePieceProcessor()
        self.sp_tgt = spm.SentencePieceProcessor()
        tgt = path / "target.spm"
        if not self.sp_src.Load(str(path / "source.spm")) or not self.sp_tgt.Load(
            str(tgt if tgt.is_file() else path / "source.spm")
        ):
            raise TranslatorError(f"Cannot load SentencePiece models in {path}")

    def _encode(self, text: str) -> List[str]:
        toks = self.sp_src.encode(text.strip(), out_type=str)
        return toks + [_SRC_EOS] if toks and toks[-1] != _SRC_EOS else toks

    def _tok_len(self, text: str) -> int:
        return len(self.sp_src.encode(text.strip(), out_type=str))

    def _too_long(self, text: str) -> bool:
        return self._tok_len(text) > _MAX_TOKENS or len(text) > _MAX_CHARS

    def _decode(self, tokens: Sequence[str]) -> str:
        clean = [t for t in tokens if t not in (_SRC_EOS, "<s>", "<pad>", "<unk>")]
        return self.sp_tgt.decode(clean).strip()

    def _run(self, pieces: List[str]) -> List[str]:
        batch = [self._encode(p) for p in pieces]
        # generous decode budget: RU is often longer than EN
        max_len = min(512, max(48, max(int(len(t) * 2.0) + 24 for t in batch)))
        res = self.translator.translate_batch(
            batch,
            beam_size=5,
            max_decoding_length=max_len,
            replace_unknowns=True,
            length_penalty=1.05,
        )
        return [self._decode(r.hypotheses[0]) for r in res]

    def _chunks(self, text: str) -> List[str]:
        """Sentence / clause pieces under the Opus budget."""
        chunks: List[str] = []
        buf = ""

        def add(piece: str) -> bool:
            nonlocal buf
            cand = f"{buf} {piece}".strip()
            if self._too_long(cand):
                return False
            buf = cand
            return True

        def flush() -> None:
            nonlocal buf
            if buf:
                chunks.append(buf)
                buf = ""

        # sentences -> clauses (commas) -> words
        for part in re.split(r"(?<=[.!?…;])\s+", text.strip()):
            if not part.strip() or add(part):
                continue
            flush()
            if add(part):
                continue
            for sub in re.split(r"(?<=,)\s+", part):
                if add(sub):
                    continue
                flush()
                if add(sub):
                    continue
                for w in sub.split():
                    if not add(w):
                        flush()
                        buf = w
        flush()
        return chunks or [text]

    def translate(self, text: str) -> str:
        src, tgt = self.pair
        text = text.strip()
        key = re.sub(r"\s+", " ", text).lower().rstrip(".!:")
        if (src, tgt) == ("en", "ru") and key in _EXACT_TITLE_RU and len(text.split()) <= 4:
            return _EXACT_TITLE_RU[key] + text[len(text.rstrip(".!:")):]  # keep "Abstract:" colon
        prepared = _sentence_case(text) if src == "en" and _is_mostly_upper(text) else text
        pieces = self._chunks(prepared)
        outs = self._run(pieces)
        fixed: List[str] = []
        for piece, out in zip(pieces, outs):
            # completeness guard: a chunk that shrank too much is retried alone
            if out and len(out.split()) >= max(2, int(len(piece.split()) * 0.35)):
                fixed.append(out)
                continue
            retry = self._run([piece])[0]
            fixed.append(retry if len(retry.split()) > len(out.split()) else out)
        return _postprocess(" ".join(o for o in fixed if o), tgt)


class OpusTranslator(Translator):
    name = "opus"

    def __init__(self, models_dir: Optional[Path] = None):
        self.models_dir = Path(models_dir or get_settings().models_dir)
        self._paths: Dict[Tuple[str, str], Path] = {}
        if self.models_dir.is_dir():
            for p in sorted(self.models_dir.iterdir()):
                if p.is_dir() and _is_ct2_model(p):
                    self._paths.setdefault(_parse_pair(p), p)
        self._models: Dict[Tuple[str, str], _OpusModel] = {}
        self._lock = threading.Lock()

    @property
    def pairs(self) -> List[Tuple[str, str]]:
        return sorted(self._paths)

    def supports_pair(self, source_lang: str, target_lang: str) -> bool:
        return (normalize_lang_code(source_lang), normalize_lang_code(target_lang)) in self._paths

    def _model(self, src: str, tgt: str) -> _OpusModel:
        pair = (src, tgt)
        if pair not in self._paths:
            have = ", ".join(f"{a}->{b}" for a, b in self.pairs) or "нет моделей"
            raise TranslatorError(
                f"Opus не умеет {src}->{tgt} (есть: {have}). Используйте GigaChat."
            )
        with self._lock:
            if pair not in self._models:
                self._models[pair] = _OpusModel(self._paths[pair])
            return self._models[pair]

    def translate_batch(
        self,
        texts: Sequence[str],
        source_lang: str,
        target_lang: str,
        glossary: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        src, tgt = normalize_lang_code(source_lang), normalize_lang_code(target_lang)
        model = self._model(src, tgt)
        out = []
        for text in texts:
            if not (text or "").strip() or detect_language(text) == tgt and len(text) >= 12:
                out.append(text)
            else:
                out.append(model.translate(text))
        return out
