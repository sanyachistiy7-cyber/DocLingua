"""
translate_document(): file bytes in -> translated file out.

Output "docx" (default, editable Word):
  PDF   -> DOCX built from the page layout: columns, side-by-side blocks,
         figures, rules, running heads, paragraph styles
  DOCX  -> DOCX in place
  TXT/MD -> DOCX
Output "original": PDF -> PDF in place, DOCX -> DOCX, TXT/MD -> same.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .agent import DocumentTranslator, Segment, guess_source_lang
from .config import get_settings
from .langs import is_supported, normalize_lang_code
from .translators import Translator, TranslatorError, get_translator

logger = logging.getLogger("doclingua")

# stage, fraction of the whole job 0..1, human message
Progress = Callable[[str, float, str], None]

FORMATS = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".txt": ("text", "text/plain; charset=utf-8"),
    ".md": ("markdown", "text/markdown; charset=utf-8"),
    ".markdown": ("markdown", "text/markdown; charset=utf-8"),
}

# share of the progress bar per stage
_STAGES = {"extract": (0.0, 0.15), "translate": (0.15, 0.90), "render": (0.90, 1.0)}


class DocumentError(ValueError):
    """Bad input: unsupported format, too large, broken file, bad language."""


@dataclass
class TranslationResult:
    data: bytes
    filename: str
    media_type: str
    report: dict


OUTPUT_FORMATS = ("docx", "original")
DOCX_TYPE = FORMATS[".docx"][1]


def output_name(filename: str, target_lang: str, ext: Optional[str] = None) -> str:
    p = Path(filename or "document")
    return f"{p.stem}_{normalize_lang_code(target_lang)}{ext or p.suffix.lower()}"


def check_document(data: bytes, filename: str, deep: bool = True) -> str:
    """
    Validate input; returns the format kind. deep=False skips opening the
    file (API thread: PyMuPDF must not run next to a working job).
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in FORMATS:
        raise DocumentError(f"Формат {ext or '?'} не поддерживается. Нужен PDF, DOCX, TXT или MD.")
    s = get_settings()
    if len(data) > s.max_upload_mb * 1024 * 1024:
        raise DocumentError(f"Файл больше {s.max_upload_mb} МБ")
    kind = FORMATS[ext][0]
    if kind == "pdf" and not data.lstrip()[:5].startswith(b"%PDF"):
        raise DocumentError("Файл не похож на PDF")
    if kind == "pdf" and deep:
        from .formats.pdf import count_pages

        pages = count_pages(data)
        if pages is None:
            raise DocumentError("Не удалось открыть PDF")
        if pages > s.max_pages:
            raise DocumentError(f"Слишком много страниц: {pages} (лимит {s.max_pages})")
    return kind


def translate_document(
    data: bytes,
    filename: str,
    target_lang: str,
    source_lang: str = "auto",
    engine: Optional[str] = None,
    progress: Optional[Progress] = None,
    translator: Optional[Translator] = None,
    output_format: Optional[str] = None,
) -> TranslationResult:
    t0 = time.time()
    kind = check_document(data, filename)
    tgt = normalize_lang_code(target_lang)
    src = normalize_lang_code(source_lang or "auto")
    out_fmt = (output_format or get_settings().output_format).lower()
    if out_fmt not in OUTPUT_FORMATS:
        raise DocumentError(f"Неизвестный формат результата: {output_format}")
    if not is_supported(tgt):
        raise DocumentError(f"Неизвестный язык перевода: {target_lang}")
    if not is_supported(src, allow_auto=True):
        raise DocumentError(f"Неизвестный исходный язык: {source_lang}")
    tr = translator or get_translator(engine)
    ext = Path(filename).suffix.lower()
    word = out_fmt == "docx"
    out_ext, out_type = (".docx", DOCX_TYPE) if word else (ext, FORMATS[ext][1])

    def notify(stage: str, done: int, total: int, msg: str) -> None:
        if progress:
            a, b = _STAGES[stage]
            progress(stage, a + (b - a) * (done / max(total, 1)), msg)

    def on(stage: str) -> Callable[[int, int, str], None]:
        return lambda d, t, m: notify(stage, d, t, m)

    from .formats import word as wordfmt

    lock: object = contextlib.nullcontext()
    pdf = None  # PdfDocument, closed at the end
    report: dict = {"format": kind, "output": out_ext.lstrip(".")}
    try:
        # 1. open + split into fragments; pick how the result is rendered
        if kind == "pdf":
            from .formats.pdf import PDF_LOCK, PdfDocument

            lock = PDF_LOCK
            with lock:
                pdf = PdfDocument(data, ocr_lang=src if src != "auto" else get_settings().ocr_lang)
                segments = pdf.extract(on("extract"))
            report.update(pdf.report)
            doc = pdf
            if word:
                # Word: a paragraph cut by a column/page break is translated as one
                parts = wordfmt.chains(pdf)
                segments = [Segment(c.pieces) for c in parts]
                render = lambda t: wordfmt.build_from_pdf(pdf, parts, t, tgt)  # noqa: E731
            else:
                render = lambda t: pdf.render(t, on("render"))  # noqa: E731
        elif kind == "docx":
            from .formats.docx import DocxDocument

            try:
                doc = DocxDocument(data)
            except Exception as e:
                raise DocumentError(f"Не удалось открыть DOCX: {e}") from e
            segments = doc.extract(on("extract"))
            render = lambda t: doc.render(t, tgt, on("render"))  # noqa: E731
        else:
            from .formats.text import TextDocument

            doc = TextDocument(data, markdown=kind == "markdown")
            segments = doc.extract(on("extract"))
            if word:
                render = lambda t: wordfmt.build_from_text(doc, t, tgt)  # noqa: E731
            else:
                render = lambda t: doc.render(t, on("render"))  # noqa: E731
        notify("extract", 1, 1, f"Фрагментов: {len(segments)}")

        # 2. translate
        if src == "auto":
            src = guess_source_lang(segments)
        report.update({"source_lang": src, "target_lang": tgt, "engine": tr.name})
        if src == tgt and not word:
            report["note"] = "Документ уже на языке перевода"
            return TranslationResult(data, output_name(filename, tgt), out_type, report)
        if src != tgt and not tr.supports_pair(src, tgt):
            raise TranslatorError(f"Движок {tr.name} не умеет {src}->{tgt}")
        agent = DocumentTranslator(tr, src, tgt, on("translate"))
        translations = agent.translate(segments) if src != tgt else [s.pieces for s in segments]
        if src == tgt:
            report["note"] = "Документ уже на языке перевода"

        # 3. render
        with lock:
            out = render(translations)
        notify("render", 1, 1, "Готово")
        report.update({k: v for k, v in doc.report.items() if k not in report})
        report.update({k: v for k, v in agent.report.as_dict().items() if k not in report})
    finally:
        if pdf is not None:
            with lock:
                pdf.close()
    report["seconds"] = round(time.time() - t0, 1)
    logger.info("translated %s %s->%s via %s in %.1fs", filename, src, tgt, tr.name, report["seconds"])
    return TranslationResult(out, output_name(filename, tgt, out_ext), out_type, report)
