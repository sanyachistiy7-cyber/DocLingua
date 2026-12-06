"""Language codes, labels and a lightweight offline language guess."""

from __future__ import annotations

import re
from typing import Dict

# UI + prompts: code -> English name (for LLM prompts)
LANG_NAMES: Dict[str, str] = {
    "auto": "Auto-detect",
    "en": "English",
    "ru": "Russian",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pt": "Portuguese",
    "pl": "Polish",
    "uk": "Ukrainian",
    "nl": "Dutch",
    "tr": "Turkish",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ar": "Arabic",
    "cs": "Czech",
    "sv": "Swedish",
    "fi": "Finnish",
    "hu": "Hungarian",
    "ro": "Romanian",
    "el": "Greek",
    "he": "Hebrew",
    "hi": "Hindi",
    "vi": "Vietnamese",
    "th": "Thai",
    "id": "Indonesian",
}

# Short labels for UI (Russian)
LANG_LABELS_RU: Dict[str, str] = {
    "auto": "Авто",
    "en": "Английский",
    "ru": "Русский",
    "de": "Немецкий",
    "fr": "Французский",
    "es": "Испанский",
    "it": "Итальянский",
    "pt": "Португальский",
    "pl": "Польский",
    "uk": "Украинский",
    "nl": "Нидерландский",
    "tr": "Турецкий",
    "zh": "Китайский",
    "ja": "Японский",
    "ko": "Корейский",
    "ar": "Арабский",
    "cs": "Чешский",
    "sv": "Шведский",
    "fi": "Финский",
    "hu": "Венгерский",
    "ro": "Румынский",
    "el": "Греческий",
    "he": "Иврит",
    "hi": "Хинди",
    "vi": "Вьетнамский",
    "th": "Тайский",
    "id": "Индонезийский",
}


def lang_name(code: str) -> str:
    c = (code or "en").lower().split("-")[0]
    return LANG_NAMES.get(c, code or "English")


def normalize_lang_code(code: str) -> str:
    c = (code or "en").strip().lower().replace("_", "-")
    if c.startswith("zh"):
        return "zh"
    return c.split("-")[0] if c else "en"


def detect_language(text: str) -> str:
    """
    Lightweight offline language guess (no extra packages).
    Good enough to pick model / prompt; user can override in UI.
    """
    if not text or not str(text).strip():
        return "en"
    t = str(text)
    # count script buckets
    cyr = len(re.findall(r"[А-Яа-яЁёІіЇїЄєҐґ]", t))
    lat = len(re.findall(r"[A-Za-z]", t))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
    jap = len(re.findall(r"[\u3040-\u30ff]", t))
    kor = len(re.findall(r"[\uac00-\ud7af]", t))
    arb = len(re.findall(r"[\u0600-\u06ff]", t))
    gre = len(re.findall(r"[\u0370-\u03ff]", t))
    heb = len(re.findall(r"[\u0590-\u05ff]", t))
    scores = {
        "ru": cyr,
        "en": lat,
        "zh": cjk,
        "ja": jap,
        "ko": kor,
        "ar": arb,
        "el": gre,
        "he": heb,
    }
    best = max(scores, key=scores.get)
    if scores[best] < 8:
        return "en"
    # Cyrillic: prefer ru; could be uk - crude check
    if best == "ru":
        if re.search(r"[іїєґІЇЄҐ]", t) and cyr > 20:
            return "uk"
        return "ru"
    if best == "ja" and jap > 0:
        return "ja"
    if best == "zh" and cjk > 0 and jap == 0:
        return "zh"
    return best


# DOCX w:lang values for translated runs (spellcheck in Word)
LOCALES: Dict[str, str] = {
    "en": "en-US",
    "ru": "ru-RU",
    "de": "de-DE",
    "fr": "fr-FR",
    "es": "es-ES",
    "it": "it-IT",
    "pt": "pt-PT",
    "pl": "pl-PL",
    "uk": "uk-UA",
    "nl": "nl-NL",
    "tr": "tr-TR",
    "zh": "zh-CN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "ar": "ar-SA",
    "cs": "cs-CZ",
    "sv": "sv-SE",
    "fi": "fi-FI",
    "hu": "hu-HU",
    "ro": "ro-RO",
    "el": "el-GR",
    "he": "he-IL",
    "hi": "hi-IN",
    "vi": "vi-VN",
    "th": "th-TH",
    "id": "id-ID",
}


def is_supported(code: str, allow_auto: bool = False) -> bool:
    c = normalize_lang_code(code)
    if c == "auto":
        return allow_auto
    return c in LANG_NAMES
