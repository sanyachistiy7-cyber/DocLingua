"""
Background jobs without Redis/Celery: a thread pool + a folder per job.

  <work_dir>/<job_id>/job.json     status, progress, report
  <work_dir>/<job_id>/input.<ext>  uploaded file
  <work_dir>/<job_id>/<result>     translated file

State lives on disk, so a restart re-queues unfinished jobs.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Optional

from .config import get_settings
from .pipeline import FORMATS, translate_document

logger = logging.getLogger("doclingua.jobs")

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"


@dataclass
class Job:
    id: str
    filename: str
    target_lang: str
    source_lang: str = "auto"
    engine: Optional[str] = None
    output_format: Optional[str] = None
    status: str = QUEUED
    progress: float = 0.0  # 0..100
    stage: str = ""
    message: str = "В очереди"
    error: str = ""
    result_filename: str = ""
    media_type: str = ""
    report: Dict = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

    def public(self) -> dict:
        d = asdict(self)
        d["progress"] = round(self.progress, 1)
        return d


class JobStore:
    def __init__(self, root: Path, workers: int = 1, ttl_hours: int = 24):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl_hours * 3600
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="doclingua")
        self._lock = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        self._last_cleanup = 0.0
        self._recover()

    # -- persistence ------------------------------------------------------

    def _dir(self, job_id: str) -> Path:
        return self.root / job_id

    def _save(self, job: Job) -> None:
        d = self._dir(job.id)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(asdict(job), ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, d / "job.json")

    def _input(self, job: Job) -> Path:
        return self._dir(job.id) / f"input{Path(job.filename).suffix.lower()}"

    def result_path(self, job: Job) -> Optional[Path]:
        if job.status != DONE or not job.result_filename:
            return None
        p = self._dir(job.id) / job.result_filename
        return p if p.is_file() else None

    def _recover(self) -> None:
        """Load jobs from disk; unfinished ones go back to the queue."""
        self.cleanup()
        for jf in sorted(self.root.glob("*/job.json")):
            try:
                job = Job(**json.loads(jf.read_text(encoding="utf-8")))
            except Exception:
                logger.warning("broken job file %s", jf)
                continue
            self._jobs[job.id] = job
            if job.status in (QUEUED, RUNNING) and self._input(job).is_file():
                job.status, job.progress, job.message = QUEUED, 0.0, "В очереди (после перезапуска)"
                self._save(job)
                self.pool.submit(self._run, job.id)

    # -- API --------------------------------------------------------------

    def submit(
        self,
        data: bytes,
        filename: str,
        target_lang: str,
        source_lang: str = "auto",
        engine: Optional[str] = None,
        output_format: Optional[str] = None,
    ) -> Job:
        if time.time() - self._last_cleanup > 3600:
            self.cleanup()
        name = Path(filename or "document").name
        if Path(name).suffix.lower() not in FORMATS:
            raise ValueError("unsupported format")
        job = Job(id=uuid.uuid4().hex, filename=name, target_lang=target_lang,
                  source_lang=source_lang or "auto", engine=engine, output_format=output_format)
        self._dir(job.id).mkdir(parents=True)
        self._input(job).write_bytes(data)
        with self._lock:
            self._jobs[job.id] = job
            self._save(job)
        self.pool.submit(self._run, job.id)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def delete(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status == RUNNING:
                return False
            self._jobs.pop(job_id, None)
        shutil.rmtree(self._dir(job_id), ignore_errors=True)
        return True

    def cleanup(self) -> int:
        """Delete finished jobs older than the TTL."""
        self._last_cleanup = time.time()
        if self.ttl <= 0:
            return 0
        cutoff = time.time() - self.ttl
        n = 0
        for jf in self.root.glob("*/job.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("status") in (DONE, FAILED) and (data.get("finished_at") or 0) < cutoff:
                shutil.rmtree(jf.parent, ignore_errors=True)
                self._jobs.pop(data.get("id"), None)
                n += 1
        return n

    # -- worker -----------------------------------------------------------

    def _run(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.status != QUEUED:
            return
        job.status, job.started_at, job.message = RUNNING, time.time(), "Запуск"
        self._save(job)
        last = [0.0]

        def progress(stage: str, frac: float, msg: str) -> None:
            job.stage, job.progress, job.message = stage, min(99.0, frac * 100), msg
            now = time.time()
            if now - last[0] > 0.5:  # don't hammer the disk
                last[0] = now
                self._save(job)

        try:
            res = translate_document(
                self._input(job).read_bytes(),
                job.filename,
                target_lang=job.target_lang,
                source_lang=job.source_lang,
                engine=job.engine,
                progress=progress,
                output_format=job.output_format,
            )
            (self._dir(job.id) / res.filename).write_bytes(res.data)
            job.result_filename, job.media_type, job.report = res.filename, res.media_type, res.report
            job.status, job.progress, job.message = DONE, 100.0, "Готово"
        except Exception as e:
            logger.exception("job %s failed", job.id)
            job.status, job.message, job.error = FAILED, "Ошибка", str(e)[:1000]
        job.finished_at = time.time()
        self._save(job)


_store: Optional[JobStore] = None
_store_lock = threading.Lock()


def get_store() -> JobStore:
    global _store
    with _store_lock:
        if _store is None:
            s = get_settings()
            _store = JobStore(s.work_dir, s.job_workers, s.job_ttl_hours)
        return _store
