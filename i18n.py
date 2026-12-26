"""Interface strings for OCRAIHub.

* One flat JSON file per language in locales/<code>.json: stable keys, named placeholders ({done}), complete
  sentences (never assemble a sentence from pieces); English (en.json) is the source and the fallback.
* tr("key", name=value)            -> text with placeholders filled in
* tr_count("key", n, name=value)   -> picks key_one / key_other (and zero/two/few/many for Arabic) by language rules
* Not translated by design: OCR prompts, extracted document text, file names, URLs, API keys, product names.
"""
import json
import os
import sys
from string import Formatter
from pathlib import Path

DEFAULT_LANGUAGE = "en"


def locales_dir():
    """locales/ next to this file, or inside the PyInstaller bundle."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "locales"


def plural_category(lang, n):
    """CLDR plural category for a whole number: zero, one, two, few, many or other."""
    lang = lang.replace("_", "-").split("-")[0].lower()
    n = abs(int(n))
    if lang == "ar":
        if n == 0:
            return "zero"
        if n == 1:
            return "one"
        if n == 2:
            return "two"
        if 3 <= n % 100 <= 10:
            return "few"
        if 11 <= n % 100 <= 99:
            return "many"
        return "other"
    if lang in ("zh", "ja", "ko"):
        return "other"
    return "one" if n == 1 else "other"


def fields(text):
    return {(name, spec, conversion) for _, name, spec, conversion in Formatter().parse(text)
            if name is not None}


class Translator:
    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else locales_dir()
        self.strict = os.environ.get("OCRAIHUB_STRICT_I18N") == "1"     # tests and CI: a missing key is an error
        self.missing = set()
        self.lang = DEFAULT_LANGUAGE
        self.english = self._load(DEFAULT_LANGUAGE)
        if not self.english:
            raise RuntimeError(f"Interface strings not found: {self.folder / 'en.json'}")
        self.strings = self.english

    def _load(self, lang):
        path = self.folder / f"{lang}.json"
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("Language catalog must be an object")
            if lang == DEFAULT_LANGUAGE:
                return data
            result = {}
            for key, text in data.items():
                source = self.english.get(key)
                try:
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError(key)
                    if source is not None:
                        required = fields(source)
                        actual = fields(text)
                        # Arabic singular and dual nouns can express the number implicitly.
                        if lang == "ar" and key.endswith(("_one", "_two", "_zero")):
                            if ("count", "", None) not in actual:
                                required.discard(("count", "", None))
                        if actual != required:
                            raise ValueError(key)
                except ValueError:
                    if self.strict:
                        raise
                    continue
                result[key] = text
            return result
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            if self.strict or lang == DEFAULT_LANGUAGE:
                raise
            return {}

    def set_language(self, lang):
        code = str(lang).lower().replace("_", "-")
        if code.startswith("ar-"):
            code = "ar"
        if code in ("zh-cn", "zh-hans", "zh-hans-cn", "zh-sg"):
            code = "zh"
        if code not in ("en", "zh", "ar"):
            code = DEFAULT_LANGUAGE
        strings = self._load(code) if code != DEFAULT_LANGUAGE else self.english
        self.lang, self.strings = (code, strings) if strings else (DEFAULT_LANGUAGE, self.english)

    def tr(self, key, **params):
        text = self.strings.get(key, self.english.get(key))
        if text is None:
            self.missing.add(key)
            if self.strict:
                raise KeyError(f"missing interface string: {key}")
            return key
        try:
            return text.format_map(params)
        except (KeyError, IndexError, TypeError, ValueError):
            if self.strict:
                raise
            return self.english.get(key, key).format_map(params)

    def tr_count(self, key, n, **params):
        category = plural_category(self.lang, n)
        for k in (f"{key}_{category}", f"{key}_other"):
            if k in self.strings or k in self.english:
                return self.tr(k, count=n, **params)
        return self.tr(f"{key}_other", count=n, **params)


_translator = Translator()
tr = _translator.tr
tr_count = _translator.tr_count
set_language = _translator.set_language


def current_language():
    return _translator.lang
