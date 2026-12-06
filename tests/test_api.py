import io
import time

from docx import Document
from fastapi.testclient import TestClient

from builders import make_pdf
from doclingua.api import create_app


def _client():
    return TestClient(create_app(prefix="/api"))


def _wait(c, job_id, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = c.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.2)
    raise AssertionError("job did not finish")


def test_upload_page():
    r = _client().get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "Перетащите файл" in r.text
    assert 'const API = "/api"' in r.text and "__API_PREFIX__" not in r.text


def test_meta_endpoints():
    c = _client()
    assert c.get("/api/health").json()["default_engine"] == "pseudo"
    langs = c.get("/api/languages").json()
    assert {"code": "ru", "name": "Russian", "label": "Русский"} in langs["languages"]
    assert ".pdf" in langs["formats"]
    eng = c.get("/api/engines").json()["engines"]
    assert eng["gigachat"]["available"] is False and eng["pseudo"]["available"]


def test_pdf_job_roundtrip():
    c = _client()
    r = c.post(
        "/api/jobs",
        files={"file": ("paper.pdf", make_pdf(), "application/pdf")},
        data={"target_lang": "ru"},
    )
    assert r.status_code == 202, r.text
    job = _wait(c, r.json()["id"])
    assert job["status"] == "done", job
    assert job["report"]["engine"] == "pseudo"
    res = c.get(f"/api/jobs/{job['id']}/result")
    assert res.status_code == 200
    assert "wordprocessingml" in res.headers["content-type"]
    assert 'filename="paper_ru.docx"' in res.headers["content-disposition"]
    text = " ".join(p.text for p in Document(io.BytesIO(res.content)).paragraphs)
    assert "Струцтурал" in text
    assert c.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert c.get(f"/api/jobs/{job['id']}").status_code == 404


def test_validation_errors():
    c = _client()
    assert c.post("/api/jobs", files={"file": ("a.exe", b"x")}, data={"target_lang": "ru"}).status_code == 422
    assert c.post("/api/jobs", files={"file": ("a.txt", b"hello")}, data={"target_lang": "xx"}).status_code == 422
    assert c.post("/api/jobs", files={"file": ("a.pdf", b"not a pdf")}).status_code == 422
    assert c.post("/api/jobs", files={"file": ("a.txt", b"hi")}, data={"engine": "gigachat"}).status_code == 503
    assert c.get("/api/jobs/nope/result").status_code == 404
    bad = c.post("/api/jobs", files={"file": ("a.txt", b"hi")}, data={"output_format": "xls"})
    assert bad.status_code == 422


def test_text_endpoint():
    c = _client()
    r = c.post("/api/translate/text", json={"text": "Hello world\n\nSecond line", "target_lang": "ru"})
    assert r.status_code == 200
    body = r.json()
    assert body["source_lang"] == "en" and body["engine"] == "pseudo"
    assert body["translation"].split("\n") == ["Хелло шорлд", "", "Сецондия лине"]
