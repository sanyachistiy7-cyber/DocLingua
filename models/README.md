# Модели

Основной движок - GigaChat. Локально нужен только Opus-MT (CTranslate2), чтобы проверять перевод без ключа. В репозиторий модели не входят (по 300 МБ), их надо сконвертировать один раз:

```
pip install ctranslate2 sentencepiece transformers torch
ct2-transformers-converter --model Helsinki-NLP/opus-mt-en-ru --output_dir models/opus_en_ru --copy_files source.spm target.spm
ct2-transformers-converter --model Helsinki-NLP/opus-mt-ru-en --output_dir models/opus_ru_en --copy_files source.spm target.spm
```

Должно получиться:

```
models/opus_en_ru/   English -> Russian
models/opus_ru_en/   Russian -> English
  model.bin, source.spm, target.spm, ...
```

Одна папка - одна пара языков. Пара определяется по `manifest.json` или имени папки (`opus_en_ru`).
Папку моделей можно поменять через `DOCLINGUA_MODELS_DIR`.
