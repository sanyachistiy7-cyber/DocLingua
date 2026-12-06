from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Sequence


class TranslatorError(RuntimeError):
    """Engine is unavailable or failed (bad credentials, network, no model)."""


class Translator(ABC):
    """
    A translation engine. Documents are translated in batches of fragments
    (paragraphs, table cells, captions) in reading order.

    supports_markup: keeps <s1>…</s1> / <x1/> tags (see doclingua.markup);
        engines without it get plain text and lose inline formatting inside
        a sentence.
    supports_glossary: can build and follow a per-document term glossary.
    """

    name: str = "base"
    supports_markup: bool = False
    supports_glossary: bool = False

    def supports_pair(self, source_lang: str, target_lang: str) -> bool:
        return True

    @abstractmethod
    def translate_batch(
        self,
        texts: Sequence[str],
        source_lang: str,
        target_lang: str,
        glossary: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Same length/order as texts. Never summarise or merge fragments."""

    def build_glossary(
        self, sample: str, source_lang: str, target_lang: str
    ) -> Dict[str, str]:
        return {}

    def translate_text(self, text: str, source_lang: str, target_lang: str) -> str:
        return self.translate_batch([text], source_lang, target_lang)[0]
