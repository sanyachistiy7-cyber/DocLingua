"""
FastAPI app and router.

Mount into an existing app:
    from doclingua.api import router
    app.include_router(router, prefix="/translator", dependencies=[Depends(your_auth)])

Or run standalone:
    uvicorn doclingua.api:app --port 8000
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import __version__
from .config import get_settings
from .jobs import get_store
from .langs import LANG_LABELS_RU, LANG_NAMES, normalize_lang_code
from .pipeline import FORMATS, OUTPUT_FORMATS, DocumentError, check_document
from .translators import ENGINES, TranslatorError, default_engine, engines_status, get_translator

router = APIRouter(tags=["translator"])


class TextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    target_lang: str = "ru"
    source_lang: str = "auto"
    engine: Optional[str] = None


class TextResponse(BaseModel):
    translation: str
    source_lang: str
    target_lang: str
    engine: str


def _check_langs(target_lang: str, source_lang: str) -> None:
    if normalize_lang_code(target_lang) not in LANG_NAMES or normalize_lang_code(target_lang) == "auto":
        raise HTTPException(422, f"Неизвестный язык перевода: {target_lang}")
    if normalize_lang_code(source_lang) not in LANG_NAMES:
        raise HTTPException(422, f"Неизвестный исходный язык: {source_lang}")


def _check_engine(engine: Optional[str]) -> None:
    if engine and engine.lower() not in ENGINES:
        raise HTTPException(422, f"Неизвестный движок: {engine}. Доступны: {', '.join(ENGINES)}")
    try:
        get_translator(engine)
    except TranslatorError as e:
        raise HTTPException(503, str(e)) from e


@router.get("/health")
def health() -> dict:
    return {"ok": True, "version": __version__, "default_engine": default_engine()}


@router.get("/languages")
def languages() -> dict:
    return {
        "languages": [
            {"code": c, "name": LANG_NAMES[c], "label": LANG_LABELS_RU.get(c, c)}
            for c in LANG_NAMES
            if c != "auto"
        ],
        "formats": sorted(FORMATS),
    }


@router.get("/engines")
def engines() -> dict:
    return {"default": default_engine(), "engines": engines_status()}


@router.post("/jobs", status_code=202)
async def create_job(
    file: UploadFile = File(..., description="PDF, DOCX, TXT или MD"),
    target_lang: str = Form("ru"),
    source_lang: str = Form("auto"),
    engine: Optional[str] = Form(None),
    output_format: Optional[str] = Form(None, description="docx (по умолчанию) или original"),
) -> dict:
    """Поставить документ в очередь. Результат - Word (DOCX) или файл того же формата."""
    _check_langs(target_lang, source_lang)
    _check_engine(engine)
    if output_format and output_format.lower() not in OUTPUT_FORMATS:
        raise HTTPException(422, f"output_format: {', '.join(OUTPUT_FORMATS)}")
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"Файл больше {get_settings().max_upload_mb} МБ")
    name = file.filename or "document"
    try:
        check_document(data, name, deep=False)  # pages are checked in the job, before OCR
    except DocumentError as e:
        raise HTTPException(422, str(e)) from e
    job = await run_in_threadpool(
        get_store().submit, data, name, target_lang, source_lang, engine, output_format
    )
    return job.public()


@router.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict:
    job = get_store().get(job_id)
    if job is None:
        raise HTTPException(404, "Задача не найдена")
    return job.public()


@router.get("/jobs/{job_id}/result")
def job_result(job_id: str) -> FileResponse:
    store = get_store()
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Задача не найдена")
    path = store.result_path(job)
    if path is None:
        raise HTTPException(409, f"Результат не готов (статус: {job.status})")
    return FileResponse(path, media_type=job.media_type, filename=job.result_filename)


@router.delete("/jobs/{job_id}", status_code=204)
def job_delete(job_id: str) -> None:
    store = get_store()
    if store.get(job_id) is None:
        raise HTTPException(404, "Задача не найдена")
    if not store.delete(job_id):
        raise HTTPException(409, "Задача выполняется - удалить можно после завершения")


@router.post("/translate/text", response_model=TextResponse)
def translate_text(req: TextRequest) -> TextResponse:
    """Короткий текст без очереди."""
    from .agent import DocumentTranslator, Segment, guess_source_lang
    from .markup import Run, plain_text

    _check_langs(req.target_lang, req.source_lang)
    _check_engine(req.engine)
    tr = get_translator(req.engine)
    segments = [Segment([Run(p, None)]) for p in req.text.split("\n")]
    src = normalize_lang_code(req.source_lang)
    tgt = normalize_lang_code(req.target_lang)
    if src == "auto":
        src = guess_source_lang(segments)
    if src == tgt:
        return TextResponse(translation=req.text, source_lang=src, target_lang=tgt, engine=tr.name)
    if not tr.supports_pair(src, tgt):
        raise HTTPException(422, f"Движок {tr.name} не умеет {src}->{tgt}")
    try:
        out = DocumentTranslator(tr, src, tgt).translate(segments)
    except TranslatorError as e:
        raise HTTPException(502, str(e)) from e
    text = "\n".join(plain_text(p) for p in out)
    return TextResponse(translation=text, source_lang=src, target_lang=tgt, engine=tr.name)


def create_app(prefix: str = "") -> FastAPI:
    app = FastAPI(title="DocLingua", version=__version__)
    app.include_router(router, prefix=prefix)

    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    page = page.replace("__API_PREFIX__", prefix)

    @app.get("/", include_in_schema=False)
    def root() -> HTMLResponse:
        return HTMLResponse(page)

    return app


app = create_app()
