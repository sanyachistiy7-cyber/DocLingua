# DocLingua

[English](README.md)

Перевод PDF, DOCX, TXT и MD через LLM (GigaChat или Grok) с сохранением оформления: колонки, картинки, таблицы, шрифты, колонтитулы. Меняется только язык.

Работает как сервис на FastAPI со страницей загрузки или как Python-пакет внутри другого проекта.

## Что делает

Результат по умолчанию в Word (DOCX):

- PDF собирается в Word по разметке страницы: колонки, шапка, рисунки, линии, колонтитулы, номера страниц, шрифты и выравнивание. Абзац, разорванный колонкой или страницей, переводится целиком. Сканы проходят через OCR (PaddleOCR).
- DOCX остаётся тем же файлом со стилями, таблицами, колонтитулами и сносками.
- TXT/MD: заголовки и списки Markdown становятся стилями Word.

С `output_format=original` результат в формате оригинала: PDF переводится прямо в PDF (картинки и графика не трогаются, заменяется только текст).

Как идёт перевод:

- текст уходит в модель пачками фрагментов (абзацы, ячейки, подписи) в JSON;
- инлайн-оформление (жирный, курсив, индексы, формулы, сноски) перед переводом превращается в теги `<s1>...</s1>` / `<x1/>`, после перевода возвращается на место;
- на документ строится глоссарий терминов (один доп. запрос), чтобы терминология не плавала между пачками;
- пустые, обрезанные и сломанные ответы переводятся повторно по одному.

## Движки

| движок | что | заметки |
|---|---|---|
| `gigachat` | GigaChat API | любые пары языков |
| `grok` | xAI Grok, Responses API | любые пары языков |
| `opus` | Opus-MT через CTranslate2, локально | только en-ru и ru-en, для проверки без ключа |
| `pseudo` | псевдоперевод | для тестов разметки |

Новый движок добавляется наследником `Translator` из `doclingua/translators/base.py`.

## Запуск

`Запуск.bat` (двойной клик). При первом запуске создаст `.venv`, поставит зависимости и скопирует `.env.example` в `.env`. Потом откроется http://127.0.0.1:8000/.

Порт: `set DOCLINGUA_PORT=8080` перед запуском. Остановка: закрыть окно.

Вручную:

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.venv\Scripts\uvicorn doclingua.api:app --env-file .env --port 8000
```

OCR (`paddleocr`, `paddlepaddle`) и Opus (`ctranslate2`, `sentencepiece`) необязательны. Как скачать модели Opus, написано в [models/README.md](models/README.md).

## GigaChat

В `.env`:

```
GIGACHAT_CREDENTIALS=<ключ авторизации>
GIGACHAT_SCOPE=GIGACHAT_API_PERS
GIGACHAT_MODEL=GigaChat-2-Max
```

Для своей установки `GIGACHAT_BASE_URL`. Если ругается на SSL, указать сертификат Минцифры в `GIGACHAT_CA_BUNDLE_FILE`. Остальные настройки в `.env.example`.

## Grok

В `.env`:

```
XAI_API_KEY=<ключ из console.x.ai>
XAI_MODEL=grok-4.7
```

Запросы уходят с `store: false`, текст документов у xAI не сохраняется. `DOCLINGUA_GROK_MAX_TOKENS` (по умолчанию 16000) - лимит ответа на запрос вместе с рассуждениями модели.

Если ключ задан и у GigaChat, и у Grok, по умолчанию берётся GigaChat. Выбрать явно: `DOCLINGUA_ENGINE=grok`. Без ключей используется Opus из `models/`.

## Подключение к другому проекту

```python
from fastapi import Depends, FastAPI
from doclingua.api import router

app = FastAPI()
app.include_router(router, prefix="/translator", dependencies=[Depends(current_user)])
```

Или напрямую:

```python
from doclingua import translate_document

res = translate_document(data, "article.pdf", target_lang="ru")
open(res.filename, "wb").write(res.data)
```

## API

- `POST /jobs`: `file`, `target_lang`, `source_lang` (по умолчанию `auto`), `engine`, `output_format` (`docx` или `original`). Возвращает задачу.
- `GET /jobs/{id}`: статус (`queued`, `running`, `done`, `failed`), прогресс, отчёт.
- `GET /jobs/{id}/result`: готовый файл.
- `DELETE /jobs/{id}`
- `POST /translate/text`: `{"text": "...", "target_lang": "ru"}`
- `GET /languages`, `/engines`, `/health`

Swagger: `/docs`.

Задачи выполняются в пуле потоков, файлы лежат в `var/jobs` и удаляются через 24 часа (`DOCLINGUA_JOB_TTL_HOURS`). Очередь живёт в процессе, поэтому uvicorn запускать с одним воркером.

## Тесты

```bat
.venv\Scripts\python -m pytest
```

Тестовые документы собираются в коде (`tests/builders.py`), ключ не нужен. Тесты Opus пропускаются, если моделей нет.

## Что не переводится

- текст внутри картинок;
- таблицы в PDF переносятся в Word текстом по ячейкам, не таблицей Word;
- диаграммы и SmartArt в DOCX;
- поля Word (оглавление, перекрёстные ссылки) обновляются в Word по F9.

## Структура

```
doclingua/
  api.py            FastAPI
  jobs.py           очередь задач
  pipeline.py       translate_document()
  agent.py          глоссарий, пачки, повтор неудачных фрагментов
  markup.py         инлайн-оформление в теги и обратно
  formats/          pdf.py, docx.py, text.py, word.py (сборка Word)
  ocr.py            PaddleOCR
  translators/      gigachat.py, grok.py, opus.py, pseudo.py, llm.py
  static/index.html страница загрузки
tests/
models/
```

## Лицензия

MIT, см. [LICENSE](LICENSE).
