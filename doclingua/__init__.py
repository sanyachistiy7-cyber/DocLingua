"""
DocLingua: PDF / DOCX / TXT / MD translation.

    from doclingua import translate_document
    res = translate_document(pdf_bytes, "article.pdf", target_lang="ru")
    Path(res.filename).write_bytes(res.data)

HTTP API: doclingua.api (FastAPI router / app).
"""

__version__ = "2.0.0"

from .pipeline import DocumentError, TranslationResult, translate_document  # noqa: E402

__all__ = ["DocumentError", "TranslationResult", "translate_document", "__version__"]
