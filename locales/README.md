# Interface translations

English (`en.json`) supplies the default wording and fallback. Simplified Chinese (`zh.json`) and Arabic (`ar.json`) use the same keys. Keep the files in UTF-8 and preserve each named
placeholder, including its format specifier. Translate full messages and use
`tr_count` for counts. Do not translate prompts, OCR output, model identifiers,
file names or URLs. Never pass provider error bodies into interface strings.

Bind static widgets in the window and refresh dynamic labels in `_retranslate`.
Existing log and issue entries keep their original language. Language switching
is disabled while OCR or a connection test is active.

Run the tests from the repository root. Review any wording changes before
regenerating the expected widget text.

```sh
export QT_QPA_PLATFORM=offscreen OCRAIHUB_STRICT_I18N=1
python tests/ui_texts_snapshot.py en > tests/fixtures/ui_texts_en.json
python tests/ui_texts_snapshot.py zh > tests/fixtures/ui_texts_zh.json
python tests/ui_texts_snapshot.py ar > tests/fixtures/ui_texts_ar.json
git diff -- tests/fixtures
python tests/test_i18n.py
python tests/test_rc7.py
python OCRAIHub.py --check-locales
```

The release workflow bundles this directory and checks all three languages in each
packaged executable, using temporary preferences and no provider requests.
