"""
Translator over an async LLM call that returns a parsed JSON object,
for example an LLM gateway of the host application. Prompts are the same
as in GigaChatTranslator.

    async def request(system: str, user: str) -> dict | None: ...
    translator = AsyncLLMTranslator(request, asyncio.get_running_loop())
    await asyncio.to_thread(translate_document, data, name, "ru", translator=translator)

The document is processed in a worker thread; each LLM call is sent back to
the event loop and awaited there.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable, Optional, Tuple

from .base import TranslatorError
from .gigachat import GigaChatTranslator

Request = Callable[[str, str], Awaitable[Any]]


class AsyncLLMTranslator(GigaChatTranslator):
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
