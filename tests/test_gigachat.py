import json
import re
from types import SimpleNamespace

from doclingua.translators.gigachat import GigaChatTranslator, _parse_glossary, _parse_items


def _resp(content, finish="stop"):
    msg = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)])


class FakeClient:
    """Answers like GigaChat; `mode` controls how badly."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.requests = []

    def chat(self, chat):
        system, user = chat.messages[0].content, chat.messages[1].content
        self.requests.append((system, user))
        if "Фрагменты:" in user:
            items = json.loads(user.split("Фрагменты:\n", 1)[1])
            if self.mode == "garbage" and len(items) > 2:
                return _resp("Извините, не могу", "length")
            if self.mode == "drop_one":
                items = items[:-1]
            out = [{"id": it["id"], "text": "RU:" + it["text"]} for it in items]
            return _resp("```json\n" + json.dumps(out, ensure_ascii=False) + "\n```")
        if "Выдели из фрагмента" in system:
            return _resp('{"reinforced concrete": "железобетон", "beam": "балка"}')
        text = user.split("Текст:\n", 1)[1]
        return _resp(f"«RU1:{text}»")


def test_batch_json_and_prompt():
    fake = FakeClient()
    tr = GigaChatTranslator(client=fake)
    out = tr.translate_batch(["a <s1>b</s1>", "c <x0/> d"], "en", "ru", {"beam": "балка"})
    assert out == ["RU:a <s1>b</s1>", "RU:c <x0/> d"]
    system, user = fake.requests[0]
    assert "английский (en)" in system and "русский (ru)" in system
    assert "<s1>" in system and "beam -> балка" in user


def test_missing_item_is_translated_alone_and_quotes_stripped():
    tr = GigaChatTranslator(client=FakeClient("drop_one"))
    out = tr.translate_batch(["one", "two", "three"], "en", "ru")
    assert out == ["RU:one", "RU:two", "RU1:three"]


def test_garbage_answer_splits_batch():
    fake = FakeClient("garbage")
    tr = GigaChatTranslator(client=fake)
    texts = [f"t{i}" for i in range(6)]
    out = tr.translate_batch(texts, "en", "ru")
    assert all(re.match(r"RU1?:t\d", o) for o in out) and len(out) == 6


def test_glossary_and_parsers():
    tr = GigaChatTranslator(client=FakeClient())
    assert tr.build_glossary("text", "en", "ru") == {"reinforced concrete": "железобетон", "beam": "балка"}
    assert _parse_items('{"items": [{"id": "2", "text": "x"}]}') == {2: "x"}
    assert _parse_items("not json") == {}
    assert _parse_glossary("```json\n{\"a\": \"б\"}\n```") == {"a": "б"}


def test_configured_flag(monkeypatch):
    assert not GigaChatTranslator.configured()
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "x")
    assert GigaChatTranslator.configured()
