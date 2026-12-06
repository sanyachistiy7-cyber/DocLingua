from typing import Dict, List, Optional, Sequence

from doclingua.agent import DocumentTranslator, Segment, needs_translation
from doclingua.markup import Atom, Run, decode, encode, plain_text
from doclingua.translators.base import Translator


def test_encode_decode_roundtrip_keeps_styles_and_atoms():
    pieces = [Run("Abstract: ", "B"), Run("the text of ", None), Atom(0), Run(" more text here", None)]
    tagged, tags, major = encode(pieces)
    assert tagged == "<s1>Abstract:</s1> the text of <x0/> more text here"
    back = decode(tagged, tags, major, [0])
    assert back == [Run("Abstract:", "B"), Run(" the text of ", None), Atom(0), Run(" more text here", None)]


def test_decode_tolerates_lost_and_broken_tags():
    tags = {"s1": "B"}
    out = decode("<s1>Аннотация: текст без закрытия", tags, None, [0, 1])
    assert out[0] == Run("Аннотация: текст без закрытия", "B")
    assert [p for p in out if isinstance(p, Atom)] == [Atom(0), Atom(1)]  # nothing lost


def test_needs_translation():
    assert not needs_translation("12, 34 – 56", "ru")
    assert not needs_translation("https://example.com/a/b doi: 10.1000/xyz", "ru")
    assert not needs_translation("Это уже русский текст абзаца целиком", "ru")
    assert needs_translation("Reinforced concrete", "ru")


class _Plain(Translator):
    """No markup: upper-cases, records what it was asked."""

    name = "plain"

    def __init__(self):
        self.calls: List[List[str]] = []

    def translate_batch(self, texts: Sequence[str], source_lang, target_lang,
                        glossary: Optional[Dict[str, str]] = None) -> List[str]:
        self.calls.append(list(texts))
        return [t.upper() for t in texts]


def test_plain_engine_keeps_label_style_and_atoms():
    tr = _Plain()
    seg = Segment([Run("Abstract: ", "B"), Run("long body text", None), Atom(0), Run("tail words", None)])
    out = DocumentTranslator(tr, "en", "ru").translate([seg])[0]
    assert out == [Run("ABSTRACT: ", "B"), Run("LONG BODY TEXT", None), Atom(0), Run("TAIL WORDS", None)]
    assert ["Abstract:", "long body text", "tail words"] == tr.calls[0]


def test_duplicates_translated_once_and_skips_numbers():
    tr = _Plain()
    segs = [Segment([Run("same text", None)]), Segment([Run("same text", None)]), Segment([Run("42", None)])]
    out = DocumentTranslator(tr, "en", "ru").translate(segs)
    assert [plain_text(o) for o in out] == ["SAME TEXT", "SAME TEXT", "42"]
    assert tr.calls == [["same text"]]


class _Flaky(Translator):
    """Returns empty answers the first time - QA must retry, never erase text."""

    name = "flaky"
    supports_markup = True

    def __init__(self):
        self.n = 0

    def translate_batch(self, texts, source_lang, target_lang, glossary=None):
        self.n += 1
        return ["" for _ in texts] if self.n == 1 else ["перевод" for _ in texts]


def test_qa_retries_empty_answers():
    tr = _Flaky()
    agent = DocumentTranslator(tr, "en", "ru")
    out = agent.translate([Segment([Run("some english words here", None)])])
    assert plain_text(out[0]) == "перевод"
    assert agent.report.retried == 1
