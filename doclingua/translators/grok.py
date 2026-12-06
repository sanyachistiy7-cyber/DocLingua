"""
Grok (xAI) engine over the Responses API.

Environment:
  XAI_API_KEY      API key from console.x.ai
  XAI_MODEL        model id, default grok-4.7
  XAI_BASE_URL     default https://api.x.ai/v1
  DOCLINGUA_GROK_MAX_TOKENS   output limit per request, reasoning included (16000)
  DOCLINGUA_GROK_TEMPERATURE  sent only if set
  DOCLINGUA_GROK_TIMEOUT      seconds per request (300)

Prompts, batching and answer parsing are the same as in GigaChatTranslator,
only the transport is different. Requests go with store=false so document
text is not kept on the xAI side.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from .base import TranslatorError
from .gigachat import GigaChatTranslator

logger = logging.getLogger("doclingua.grok")

DEFAULT_MODEL = "grok-4.7"
DEFAULT_BASE_URL = "https://api.x.ai/v1"
_RETRY_STATUS = (408, 409, 429, 500, 502, 503, 504)


def _output_text(data: Dict[str, Any]) -> str:
    """Text of the assistant message(s) in a Responses API answer."""
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "output_text" and isinstance(c.get("text"), str):
                parts.append(c["text"])
    if not parts and isinstance(data.get("output_text"), str):
        return data["output_text"]
    return "".join(parts)


def _finish(data: Dict[str, Any]) -> str:
    details = data.get("incomplete_details")
    if isinstance(details, dict) and details.get("reason"):
        return str(details["reason"])
    return str(data.get("status") or "")


def _error_text(resp: Any) -> str:
    try:
        body = resp.json()
    except ValueError:
        return (resp.text or "")[:300]
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or err)[:300]
    return str(err or body)[:300]


class GrokTranslator(GigaChatTranslator):
    name = "grok"

    def __init__(self, client: Any = None):
        # client: httpx.Client with base_url and auth set (tests pass a mock)
        super().__init__()
        self._client = client
        self._lock = threading.Lock()
        env = os.environ
        self.model = (env.get("XAI_MODEL") or DEFAULT_MODEL).strip()
        self.max_tokens = int(env.get("DOCLINGUA_GROK_MAX_TOKENS") or 16000)
        temp = (env.get("DOCLINGUA_GROK_TEMPERATURE") or "").strip()
        self.temperature = float(temp) if temp else None
        self.timeout = float(env.get("DOCLINGUA_GROK_TIMEOUT") or 300)
        self.retries = 3
        self.retry_delay = 2.0

    @staticmethod
    def configured() -> bool:
        return bool((os.environ.get("XAI_API_KEY") or "").strip())

    def _get_client(self) -> Any:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    import httpx

                    key = (os.environ.get("XAI_API_KEY") or "").strip()
                    if not key:
                        raise TranslatorError("Grok не настроен: задайте XAI_API_KEY")
                    base = (os.environ.get("XAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
                    self._client = httpx.Client(
                        base_url=base,
                        headers={"Authorization": f"Bearer {key}"},
                        timeout=self.timeout,
                    )
        return self._client

    def _post(self, body: Dict[str, Any]) -> Dict[str, Any]:
        import httpx

        client = self._get_client()
        for attempt in range(self.retries + 1):
            last = attempt == self.retries
            try:
                resp = client.post("/responses", json=body)
            except httpx.HTTPError as e:
                if last:
                    raise TranslatorError(f"Grok: {e}") from e
                logger.warning("Grok: %s, retry %s", e, attempt + 1)
                time.sleep(self.retry_delay * 2 ** attempt)
                continue
            if resp.status_code in _RETRY_STATUS and not last:
                wait = self.retry_delay * 2 ** attempt
                try:
                    wait = max(wait, float(resp.headers.get("retry-after") or 0))
                except ValueError:
                    pass
                logger.warning("Grok: HTTP %s, retry %s in %.0f s", resp.status_code, attempt + 1, wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise TranslatorError(f"Grok: HTTP {resp.status_code}: {_error_text(resp)}")
            try:
                data = resp.json()
            except ValueError as e:
                raise TranslatorError("Grok: ответ не JSON") from e
            return data if isinstance(data, dict) else {}
        raise TranslatorError("Grok: нет ответа")  # pragma: no cover

    def _chat(self, system: str, user: str) -> Tuple[str, str]:
        body: Dict[str, Any] = {
            "model": self.model,
            "input": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_output_tokens": self.max_tokens,
            "store": False,
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        data = self._post(body)
        return _output_text(data), _finish(data)
