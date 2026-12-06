import re

import pytest

from doclingua.config import get_settings
from doclingua.translators.opus import OpusTranslator

pytestmark = pytest.mark.skipif(
    not OpusTranslator(get_settings().models_dir).supports_pair("en", "ru"),
    reason="models/opus_en_ru not installed",
)


def test_opus_en_ru_text_document():
    from doclingua import translate_document

    src = b"Reinforced concrete structures require careful inspection.\n\nThe beams were tested."
    res = translate_document(src, "a.txt", "ru", engine="opus", output_format="original")
    out = res.data.decode("utf-8")
    assert re.search(r"[А-Яа-я]{4}", out)
    assert out.count("\n\n") == 1  # paragraphs kept
    assert res.report["engine"] == "opus"


def test_opus_refuses_unknown_pair():
    from doclingua import translate_document
    from doclingua.translators import TranslatorError

    with pytest.raises(TranslatorError):
        translate_document(b"Bonjour tout le monde, comment allez-vous?", "a.txt", "de",
                           source_lang="fr", engine="opus")
