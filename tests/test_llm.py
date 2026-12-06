import json
import re

from doclingua.translators.llm import LLMTranslator, _parse_glossary, _parse_items


class FakeLLM(LLMTranslator):
    """Answers like a chat model; `mode` controls how badly."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.requests = []

    def _chat(self, system, user):
        self.requests.append((system, user))
        if "Фрагменты:" in user:
            items = json.loads(user.split("Фрагменты:\n", 1)[1])
            if self.mode == "garbage" and len(items) > 2:
                return "Извините, не могу", "length"
            if self.mode == "drop_one":
                items = items[:-1]
            out = [{"id": it["id"], "text": "RU:" + it["text"]} for it in items]
            return "```json\n" + json.dumps(out, ensure_ascii=False) + "\n```", "stop"
        if "Выдели из фрагмента" in system:
            return '{"reinforced concrete": "железобетон", "beam": "балка"}', "stop"
        text = user.split("Текст:\n", 1)[1]
        return f"«RU1:{text}»", "stop"


def test_batch_json_and_prompt():
    tr = FakeLLM()
    out = tr.translate_batch(["a <s1>b</s1>", "c <x0/> d"], "en", "ru", {"beam": "балка"})
    assert out == ["RU:a <s1>b</s1>", "RU:c <x0/> d"]
    system, user = tr.requests[0]
    assert "английский (en)" in system and "русский (ru)" in system
    assert "<s1>" in system and "beam -> балка" in user


def test_missing_item_is_translated_alone_and_quotes_stripped():
    tr = FakeLLM("drop_one")
    out = tr.translate_batch(["one", "two", "three"], "en", "ru")
    assert out == ["RU:one", "RU:two", "RU1:three"]


def test_garbage_answer_splits_batch():
    tr = FakeLLM("garbage")
    texts = [f"t{i}" for i in range(6)]
    out = tr.translate_batch(texts, "en", "ru")
    assert all(re.match(r"RU1?:t\d", o) for o in out) and len(out) == 6


def test_glossary_and_parsers():
    tr = FakeLLM()
    assert tr.build_glossary("text", "en", "ru") == {"reinforced concrete": "железобетон", "beam": "балка"}
    assert _parse_items('{"items": [{"id": "2", "text": "x"}]}') == {2: "x"}
    assert _parse_items("not json") == {}
    assert _parse_glossary("```json\n{\"a\": \"б\"}\n```") == {"a": "б"}
