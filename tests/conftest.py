import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """Isolated work dir, pseudo engine, no xAI key."""
    from doclingua import config, jobs, translators

    monkeypatch.setenv("DOCLINGUA_WORK_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("DOCLINGUA_ENGINE", "pseudo")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    config.reset_settings()
    translators.reset_translators()
    jobs._store = None
    yield
    if jobs._store is not None:
        jobs._store.pool.shutdown(wait=True)
        jobs._store = None
    config.reset_settings()
    translators.reset_translators()
