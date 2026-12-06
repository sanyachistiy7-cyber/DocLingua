"""
Settings from environment variables (DOCLINGUA_*).

GigaChat itself is configured by the SDK's own GIGACHAT_* variables
(GIGACHAT_CREDENTIALS, GIGACHAT_SCOPE, GIGACHAT_MODEL, GIGACHAT_BASE_URL, …),
Grok by XAI_API_KEY, XAI_MODEL, XAI_BASE_URL.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # gigachat | grok | opus | pseudo; empty -> the first configured of
    # gigachat, grok, else opus
    engine: str
    models_dir: Path
    work_dir: Path
    max_upload_mb: int
    max_pages: int
    job_workers: int
    job_ttl_hours: int
    # OCR recognition language when the source language is "auto"
    ocr_lang: str
    # LLM batching: source characters / fragments per request
    batch_chars: int
    batch_items: int
    glossary: bool
    # docx (editable Word) | original (same format as the input)
    output_format: str


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        engine=_env("DOCLINGUA_ENGINE").lower(),
        models_dir=Path(_env("DOCLINGUA_MODELS_DIR", str(REPO_ROOT / "models"))),
        work_dir=Path(_env("DOCLINGUA_WORK_DIR", str(REPO_ROOT / "var" / "jobs"))),
        max_upload_mb=_env_int("DOCLINGUA_MAX_UPLOAD_MB", 50),
        max_pages=_env_int("DOCLINGUA_MAX_PAGES", 200),
        job_workers=max(1, _env_int("DOCLINGUA_JOB_WORKERS", 1)),
        job_ttl_hours=_env_int("DOCLINGUA_JOB_TTL_HOURS", 24),
        ocr_lang=_env("DOCLINGUA_OCR_LANG", "en").lower(),
        batch_chars=max(500, _env_int("DOCLINGUA_BATCH_CHARS", 3500)),
        batch_items=max(1, _env_int("DOCLINGUA_BATCH_ITEMS", 30)),
        glossary=_env_bool("DOCLINGUA_GLOSSARY", True),
        output_format=_env("DOCLINGUA_OUTPUT_FORMAT", "docx").lower(),
    )


def reset_settings() -> None:
    """Re-read env (tests)."""
    get_settings.cache_clear()
