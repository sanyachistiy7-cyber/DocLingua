# DocLingua

[Русская версия](README.ru.md)

Translates PDF, DOCX, TXT and MD documents with an LLM (GigaChat or Grok) and keeps the layout: columns, images, tables, fonts, headers and footers. Only the language changes.

Comes as a FastAPI service with a simple upload page, and as a Python package you can plug into your own backend.

## What it does

Default output is a Word file (DOCX), so the result can be edited and re-saved to any format.

- **PDF** is rebuilt into Word from the page layout: two-column sections, headings, figures, rules, running heads go to header/footer, page numbers, fonts and alignment. A paragraph split by a column or page break is translated as one piece. Scanned pages go through OCR (PaddleOCR).
- **DOCX** stays the same file: styles, tables, headers/footers and footnotes are kept, only the text runs are rewritten.
- **TXT / MD**: Markdown headings and lists become Word styles.

With `output_format=original` the result keeps the input format. PDF is then translated in place: images and vector graphics are untouched, only the text is replaced.

How the translation itself works:

- text goes to the model in batches of fragments (paragraphs, cells, captions) as JSON;
- inline formatting (bold, italic, sub/superscript, formulas, footnote marks) is turned into tags like `<s1>...</s1>` / `<x1/>` before translation and restored after;
- one extra request builds a term glossary per document, so terminology stays the same across batches;
- fragments that came back broken or missing are retried one by one.

## Engines

| engine | what | notes |
|---|---|---|
| `gigachat` | GigaChat API | any language pair |
| `grok` | xAI Grok, Responses API | any language pair |
| `opus` | Opus-MT via CTranslate2, runs locally | en-ru and ru-en only, for checking without an API key |
| `pseudo` | fake translation | for layout tests |

New engines are added by subclassing `Translator` in `doclingua/translators/base.py`.

## Running

Windows: double click `Запуск.bat`. On first run it creates `.venv`, installs dependencies and copies `.env.example` to `.env`, then opens http://127.0.0.1:8000/.

Manually (any OS):

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
uvicorn doclingua.api:app --env-file .env --port 8000
```

OCR (`paddleocr`, `paddlepaddle`) and Opus (`ctranslate2`, `sentencepiece`) are optional. Without OCR, scanned PDFs fail with a clear error. Without Opus models only the API engines work. How to get the Opus models is described in [models/README.md](models/README.md).

## Configuration

Everything is set in `.env`, see `.env.example` for the full list.

Grok:

```
XAI_API_KEY=<key from console.x.ai>
XAI_MODEL=grok-4.7
```

Requests go with `store: false`, so document text is not kept on the xAI side. `DOCLINGUA_GROK_MAX_TOKENS` (16000 by default) is the output limit per request, reasoning tokens included.

GigaChat:

```
GIGACHAT_CREDENTIALS=<authorization key>
GIGACHAT_SCOPE=GIGACHAT_API_PERS
GIGACHAT_MODEL=GigaChat-2-Max
```

Useful ones:

- `DOCLINGUA_ENGINE`: `gigachat`, `grok`, `opus` or `pseudo`. Empty means the first one with a key set (GigaChat, then Grok), otherwise Opus.
- `DOCLINGUA_OUTPUT_FORMAT`: `docx` or `original`.
- `DOCLINGUA_MAX_UPLOAD_MB`, `DOCLINGUA_MAX_PAGES`: limits.
- `DOCLINGUA_BATCH_CHARS`, `DOCLINGUA_BATCH_ITEMS`: batch size for the LLM.
- `DOCLINGUA_GLOSSARY`: build the term glossary or not.

## API

- `POST /jobs`: form fields `file`, `target_lang`, `source_lang` (default `auto`), `engine`, `output_format`. Returns a job.
- `GET /jobs/{id}`: status (`queued`, `running`, `done`, `failed`), progress, report.
- `GET /jobs/{id}/result`: the translated file.
- `DELETE /jobs/{id}`
- `POST /translate/text`: `{"text": "...", "target_lang": "ru"}`
- `GET /languages`, `/engines`, `/health`

Swagger UI is at `/docs`.

Jobs run in a thread pool, files are kept in `var/jobs` and removed after 24 hours (`DOCLINGUA_JOB_TTL_HOURS`). The queue lives in the process, so run uvicorn with one worker.

## Using it in another project

As a router, behind your own auth:

```python
from fastapi import Depends, FastAPI
from doclingua.api import router

app = FastAPI()
app.include_router(router, prefix="/translator", dependencies=[Depends(current_user)])
```

Or directly:

```python
from doclingua import translate_document

res = translate_document(data, "article.pdf", target_lang="ru")
open(res.filename, "wb").write(res.data)
```

## Tests

```bash
python -m pytest
```

Test documents are generated in code (`tests/builders.py`), no API key needed. Opus tests are skipped if the models are not downloaded.

## Known limits

- text inside images is not translated;
- tables in PDF go to Word as text by cells, not as a Word table;
- charts and SmartArt in DOCX are not translated;
- Word fields (table of contents, cross references) need F9 in Word to update.

## Layout

```
doclingua/
  api.py            FastAPI app and router
  jobs.py           job queue
  pipeline.py       translate_document()
  agent.py          glossary, batching, retries
  markup.py         inline formatting to tags and back
  formats/          pdf.py, docx.py, text.py, word.py (Word builder)
  ocr.py            PaddleOCR
  translators/      gigachat.py, grok.py, opus.py, pseudo.py, llm.py
  static/index.html upload page
tests/
models/
```

## License

MIT, see [LICENSE](LICENSE).
