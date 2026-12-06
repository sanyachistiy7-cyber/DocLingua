import json

import httpx
import pytest

from doclingua import config, translators
from doclingua.translators import TranslatorError, default_engine, engines_status, get_translator
from doclingua.translators.grok import GrokTranslator, _output_text


def _answer(text, status="completed", reason=None):
    data = {
        "id": "resp_1",
        "status": status,
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        ],
    }
    if reason:
        data["incomplete_details"] = {"reason": reason}
    return data


class FakeXAI:
    """Answers like the xAI Responses API; `fail` is a list of status codes to return first."""

    def __init__(self, fail=()):
        self.fail = list(fail)
        self.requests = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append((request, body))
        if self.fail:
            code = self.fail.pop(0)
            return httpx.Response(code, json={"error": {"message": f"error {code}"}})
        system = body["input"][0]["content"]
        user = body["input"][1]["content"]
        if "Фрагменты:" in user:
            items = json.loads(user.split("Фрагменты:\n", 1)[1])
            out = {"items": [{"id": it["id"], "text": "RU:" + it["text"]} for it in items]}
            return httpx.Response(200, json=_answer(json.dumps(out, ensure_ascii=False)))
        if "Выдели из фрагмента" in system:
            return httpx.Response(200, json=_answer('{"beam": "балка"}'))
        return httpx.Response(200, json=_answer("RU1:" + user.split("Текст:\n", 1)[1]))


def _translator(fake):
    client = httpx.Client(
        base_url="https://api.x.ai/v1",
        headers={"Authorization": "Bearer test"},
        transport=httpx.MockTransport(fake),
    )
    tr = GrokTranslator(client=client)
    tr.retry_delay = 0
    return tr


def test_batch_and_request_shape():
    fake = FakeXAI()
    tr = _translator(fake)
    out = tr.translate_batch(["a <s1>b</s1>", "c <x0/> d"], "en", "ru", {"beam": "балка"})
    assert out == ["RU:a <s1>b</s1>", "RU:c <x0/> d"]

    request, body = fake.requests[0]
    assert request.url.path == "/v1/responses"
    assert request.headers["authorization"] == "Bearer test"
    assert body["model"] == "grok-4.7" and body["store"] is False
    assert body["max_output_tokens"] == 16000 and "temperature" not in body
    assert [m["role"] for m in body["input"]] == ["system", "user"]
    assert "beam -> балка" in body["input"][1]["content"]


def test_single_text_and_glossary():
    tr = _translator(FakeXAI())
    assert tr.translate_text("hello", "en", "ru") == "RU1:hello"
    assert tr.build_glossary("text", "en", "ru") == {"beam": "балка"}


def test_retry_on_rate_limit():
    fake = FakeXAI(fail=[429, 503])
    tr = _translator(fake)
    assert tr.translate_text("x", "en", "ru") == "RU1:x"
    assert len(fake.requests) == 3


def test_auth_error_is_reported():
    tr = _translator(FakeXAI(fail=[401]))
    with pytest.raises(TranslatorError, match="401.*error 401"):
        tr.translate_text("x", "en", "ru")


def test_output_text_parsing():
    assert _output_text(_answer("abc")) == "abc"
    assert _output_text({"output_text": "top"}) == "top"
    assert _output_text({"output": [{"type": "reasoning"}]}) == ""


def test_env_settings(monkeypatch):
    monkeypatch.setenv("XAI_MODEL", "grok-x")
    monkeypatch.setenv("DOCLINGUA_GROK_TEMPERATURE", "0.2")
    fake = FakeXAI()
    tr = _translator(fake)
    tr.translate_text("x", "en", "ru")
    body = fake.requests[0][1]
    assert body["model"] == "grok-x" and body["temperature"] == 0.2


def test_engine_registry(monkeypatch):
    with pytest.raises(TranslatorError, match="XAI_API_KEY"):
        get_translator("grok")
    assert engines_status()["grok"]["available"] is False

    monkeypatch.setenv("XAI_API_KEY", "k")
    monkeypatch.setenv("DOCLINGUA_ENGINE", "")
    config.reset_settings()
    translators.reset_translators()
    assert default_engine() == "grok"
    assert get_translator().name == "grok"
    assert engines_status()["grok"]["available"] is True
