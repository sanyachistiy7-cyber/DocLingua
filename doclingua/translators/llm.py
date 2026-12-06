"""
LLM translators: prompts, batching and answer parsing shared by all chat models.

LLMTranslator sends fragments in batches as JSON with inline <sN>/<xN/> tags
kept; a per-document glossary keeps terms consistent between batches.
Subclasses only implement _chat(system, user) -> (answer text, finish reason).

AsyncLLMTranslator runs over an async LLM call that returns a parsed JSON
object, for example an LLM gateway of the host application:

    async def request(system: str, user: str) -> dict | None: ...
    translator = AsyncLLMTranslator(request, asyncio.get_running_loop())
    await asyncio.to_thread(translate_document, data, name, "ru", translator=translator)

The document is processed in a worker thread; each LLM call is sent back to
the event loop and awaited there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from ..langs import LANG_LABELS_RU, normalize_lang_code
from .base import Translator, TranslatorError

logger = logging.getLogger("doclingua.llm")

_RULES = """Правила:
1. Переводи полностью и точно: ничего не сокращай, не пересказывай, не добавляй пояснений и примечаний. Фрагмент может начинаться или обрываться посреди предложения - переводи его как есть, не дописывая.
2. Теги <s1>…</s1>, <s2>…</s2> отмечают оформление (жирный, курсив, индекс), <x1/>, <x2/> - встроенные объекты (формулы, сноски, рисунки). Сохрани все теги без изменений и поставь их вокруг соответствующих слов перевода или на соответствующее место.
3. Не изменяй: формулы и обозначения, числа и единицы измерения, ссылки на литературу ([1], (Smith, 2020)), URL, e-mail, DOI, ISSN, коды и идентификаторы. Имена и фамилии людей оставляй в исходном написании.
4. Используй принятую научную терминологию языка перевода и единый перевод терминов во всём документе; если дан глоссарий - следуй ему.
5. Если фрагмент уже на языке перевода или не требует перевода (номер, формула, имя) - верни его без изменений."""


def _lang(code: str) -> str:
    c = normalize_lang_code(code)
    return f"{LANG_LABELS_RU.get(c, c).lower()} ({c})"


def _header(src: str, tgt: str) -> str:
    return (
        "Ты - профессиональный переводчик научных и технических статей.\n"
        f"Исходный язык: {_lang(src)}. Язык перевода: {_lang(tgt)}.\n"
    )


def _glossary_block(glossary: Optional[Dict[str, str]]) -> str:
    if not glossary:
        return ""
    lines = "\n".join(f"- {k} -> {v}" for k, v in glossary.items())
    return f"Глоссарий (термин -> перевод):\n{lines}\n\n"


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    m = re.match(r"^```[a-zA-Z]*\s*\n?(.*?)\n?```$", t, re.S)
    return m.group(1).strip() if m else t


def _parse_items(content: str) -> Dict[int, str]:
    """[{"id": 1, "text": "…"}, …] (or {"items": [...]}) -> {id: text}."""
    t = _strip_fences(content)
    start, end = t.find("["), t.rfind("]")
    data: Any = None
    for cand in ((t[start : end + 1] if start >= 0 and end > start else None), t):
        if not cand:
            continue
        try:
            data = json.loads(cand)
            break
        except ValueError:
            continue
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    out: Dict[int, str] = {}
    for item in data or []:
        if isinstance(item, dict) and "id" in item and isinstance(item.get("text"), str):
            try:
                out[int(item["id"])] = item["text"]
            except (TypeError, ValueError):
                continue
    return out


def _parse_object(content: str) -> Dict[str, Any]:
    t = _strip_fences(content)
    start, end = t.find("{"), t.rfind("}")
    try:
        data = json.loads(t[start : end + 1]) if start >= 0 and end > start else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _parse_glossary(content: str) -> Dict[str, str]:
    data = _parse_object(content)
    out: Dict[str, str] = {}
    for k, v in (data.items() if isinstance(data, dict) else []):
        if isinstance(k, str) and isinstance(v, str) and 0 < len(k) <= 80 and v.strip():
            out[k.strip()] = v.strip()
        if len(out) >= 40:
            break
    return out


class LLMTranslator(Translator):
    name = "llm"
    supports_markup = True
    supports_glossary = True
    # every answer is a JSON object (for LLM wrappers that parse JSON themselves)
    json_only = False

    def _chat(self, system: str, user: str) -> Tuple[str, str]:
        raise NotImplementedError

    # -- public API -------------------------------------------------------

    def translate_batch(
        self,
        texts: Sequence[str],
        source_lang: str,
        target_lang: str,
        glossary: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        texts = list(texts)
        if not texts:
            return []
        if len(texts) == 1:
            return [self._translate_one(texts[0], source_lang, target_lang, glossary)]

        system = (
            _header(source_lang, target_lang)
            + "Тебе дают фрагменты одного документа (абзацы, заголовки, подписи, "
            "ячейки таблиц) в порядке чтения.\n\n"
            + _RULES
            + '\n\nФормат ответа: только JSON-объект {"items": [{"id": 1, "text": "перевод"}, …]} '
            "с теми же id, что во входе, без пояснений и без markdown."
        )
        items = [{"id": i, "text": t} for i, t in enumerate(texts, 1)]
        user = _glossary_block(glossary) + "Фрагменты:\n" + json.dumps(items, ensure_ascii=False)
        content, finish = self._chat(system, user)
        got = _parse_items(content)
        missing = [i for i in range(1, len(texts) + 1) if not (got.get(i) or "").strip()]
        if missing:
            logger.warning(
                "LLM batch: %s/%s fragments missing (finish=%s)",
                len(missing), len(texts), finish,
            )
        if len(missing) > len(texts) // 2 and len(texts) > 2:
            # answer truncated or not JSON - halve the batch
            half = len(texts) // 2
            return self.translate_batch(texts[:half], source_lang, target_lang, glossary) + (
                self.translate_batch(texts[half:], source_lang, target_lang, glossary)
            )
        for i in missing:
            got[i] = self._translate_one(texts[i - 1], source_lang, target_lang, glossary)
        return [got[i] for i in range(1, len(texts) + 1)]

    def _translate_one(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
        glossary: Optional[Dict[str, str]] = None,
    ) -> str:
        fmt = (
            'Формат ответа: только JSON-объект {"text": "перевод"} без пояснений.'
            if self.json_only
            else "Формат ответа: только перевод текста, без кавычек, пояснений и markdown."
        )
        system = _header(source_lang, target_lang) + "\n" + _RULES + "\n\n" + fmt
        content, _ = self._chat(system, _glossary_block(glossary) + "Текст:\n" + text)
        if self.json_only:
            return str(_parse_object(content).get("text") or "").strip()
        out = _strip_fences(content)
        # model sometimes wraps the answer in quotes
        pairs = {'"': '"', "«": "»", "“": "”", "'": "'"}
        if len(out) >= 2 and pairs.get(out[0]) == out[-1] and text.strip()[:1] != out[0]:
            out = out[1:-1].strip()
        return out

    def build_glossary(
        self, sample: str, source_lang: str, target_lang: str
    ) -> Dict[str, str]:
        system = (
            "Ты - терминолог-переводчик научных и технических текстов.\n"
            f"Выдели из фрагмента статьи до 40 ключевых терминов предметной области "
            f"(включая многословные термины и аббревиатуры) и дай их перевод "
            f"с языка {_lang(source_lang)} на язык {_lang(target_lang)}, принятый "
            "в научной литературе. Не включай общеупотребительные слова и имена людей.\n"
            'Формат ответа: только JSON-объект {"термин": "перевод", …} без пояснений.'
        )
        content, _ = self._chat(system, sample[:6000])
        return _parse_glossary(content)


Request = Callable[[str, str], Awaitable[Any]]


class AsyncLLMTranslator(LLMTranslator):
    json_only = True

    def __init__(self, request: Request, loop: asyncio.AbstractEventLoop, timeout: Optional[float] = 600):
        super().__init__()
        self._request = request
        self._loop = loop
        self._timeout = timeout

    def _chat(self, system: str, user: str) -> Tuple[str, str]:
        future = asyncio.run_coroutine_threadsafe(self._request(system, user), self._loop)
        try:
            data = future.result(timeout=self._timeout)
        except Exception as e:
            future.cancel()
            raise TranslatorError(f"LLM: {e}") from e
        if not isinstance(data, (dict, list)):
            return "", "empty"  # parsers see nothing -> batch is split / retried
        return json.dumps(data, ensure_ascii=False), "stop"
