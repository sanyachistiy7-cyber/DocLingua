"""Translation engines: gigachat and grok (LLM), opus (light, local), pseudo (tests)."""

from __future__ import annotations

import threading
from typing import Dict, Optional

from ..config import get_settings
from .base import Translator, TranslatorError

ENGINES = ("gigachat", "grok", "opus", "pseudo")

_instances: Dict[str, Translator] = {}
_lock = threading.Lock()


def default_engine() -> str:
    configured = get_settings().engine
    if configured:
        return configured
    from .gigachat import GigaChatTranslator
    from .grok import GrokTranslator

    if GigaChatTranslator.configured():
        return "gigachat"
    if GrokTranslator.configured():
        return "grok"
    return "opus"


def get_translator(name: Optional[str] = None) -> Translator:
    name = (name or default_engine()).strip().lower()
    if name not in ENGINES:
        raise TranslatorError(f"Неизвестный движок «{name}». Доступны: {', '.join(ENGINES)}")
    with _lock:
        tr = _instances.get(name)
        if tr is None:
            if name == "gigachat":
                from .gigachat import GigaChatTranslator

                if not GigaChatTranslator.configured():
                    raise TranslatorError(
                        "GigaChat не настроен: задайте GIGACHAT_CREDENTIALS (и GIGACHAT_SCOPE)"
                    )
                tr = GigaChatTranslator()
            elif name == "grok":
                from .grok import GrokTranslator

                if not GrokTranslator.configured():
                    raise TranslatorError("Grok не настроен: задайте XAI_API_KEY")
                tr = GrokTranslator()
            elif name == "opus":
                from .opus import OpusTranslator

                tr = OpusTranslator()
            else:
                from .pseudo import PseudoTranslator

                tr = PseudoTranslator()
            _instances[name] = tr
        return tr


def engines_status() -> Dict[str, dict]:
    from .gigachat import GigaChatTranslator
    from .grok import GrokTranslator
    from .opus import OpusTranslator

    opus_pairs = OpusTranslator().pairs
    return {
        "gigachat": {"available": GigaChatTranslator.configured(), "pairs": "any"},
        "grok": {"available": GrokTranslator.configured(), "pairs": "any"},
        "opus": {
            "available": bool(opus_pairs),
            "pairs": [f"{a}-{b}" for a, b in opus_pairs],
        },
        "pseudo": {"available": True, "pairs": "any", "note": "тестовый псевдоперевод"},
    }


def reset_translators() -> None:
    with _lock:
        _instances.clear()


__all__ = [
    "ENGINES",
    "Translator",
    "TranslatorError",
    "default_engine",
    "engines_status",
    "get_translator",
    "reset_translators",
]
