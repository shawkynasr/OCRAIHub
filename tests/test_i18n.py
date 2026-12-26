"""Interface-string tests: every key exists, placeholders match, plural rules, fallback, and the English text
matches the reviewed RC7 snapshot. Run: python tests/test_i18n.py"""
import ast, json, os, re, string, sys, tempfile
os.environ["OCRAIHUB_STRICT_I18N"] = "1"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)

import i18n

EN = json.load(open(os.path.join(ROOT, "locales", "en.json"), encoding="utf-8"))
SOURCE_FILES = ("OCRAIHub.py", "theme.py", "rtl_export.py")


def _calls():
    """(file, line, function name, key or key-prefix, keyword names, is_dynamic) for every tr()/tr_count() call."""
    out = []
    for name in SOURCE_FILES:
        tree = ast.parse(open(os.path.join(ROOT, name), encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "tr_count") and node.args:
                a = node.args[0]
                kws = {k.arg for k in node.keywords if k.arg}
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    out.append((name, node.lineno, node.func.id, a.value, kws, False))
                elif isinstance(a, ast.JoinedStr) and isinstance(a.values[0], ast.Constant):
                    out.append((name, node.lineno, node.func.id, a.values[0].value, kws, True))
                else:
                    raise AssertionError(f"{name}:{node.lineno}: tr() needs a literal key, found {ast.dump(a)[:60]}")
    return out


def _placeholders(text):
    return {f for _, f, _, _ in string.Formatter().parse(text) if f}


def _keys_for(fn, key, dynamic):
    if dynamic:
        return [k for k in EN if k.startswith(key)]
    if fn == "tr_count":
        return [k for k in EN if k in (f"{key}_one", f"{key}_other")]
    return [key] if key in EN else []


def test_every_key_used_in_code_exists_in_english():
    for name, line, fn, key, kws, dynamic in _calls():
        found = _keys_for(fn, key, dynamic)
        assert found, f"{name}:{line}: no string for {key!r} in locales/en.json"
        if fn == "tr_count":
            assert f"{key}_other" in EN and f"{key}_one" in EN, f"{name}:{line}: {key} needs _one and _other"


def test_placeholders_match_the_arguments_passed():
    for name, line, fn, key, kws, dynamic in _calls():
        for k in _keys_for(fn, key, dynamic):
            want = _placeholders(EN[k])
            given = kws | ({"count"} if fn == "tr_count" else set())
            assert want == given, f"{name}:{line}: {k} uses {sorted(want)} but the call passes {sorted(given)}"


def test_no_unused_strings():
    used = set()
    for _, _, fn, key, _, dynamic in _calls():
        used.update(_keys_for(fn, key, dynamic))
    unused = sorted(set(EN) - used)
    assert not unused, f"strings in en.json that no code uses: {unused}"


def test_no_english_literal_is_left_in_a_ui_call():
    UI = {"QLabel", "QPushButton", "QCheckBox", "QGroupBox", "label", "setText", "setToolTip", "setPlaceholderText",
          "setWindowTitle", "showMessage", "append_to_log", "warning", "information", "critical", "question",
          "getSaveFileName", "getOpenFileName", "getOpenFileNames", "getExistingDirectory", "panel", "setting"}
    src = open(os.path.join(ROOT, "OCRAIHub.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    left = []
    for cls in [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in ("GeminiApp", "ImagePreviewDialog")]:
        for call in [n for n in ast.walk(cls) if isinstance(n, ast.Call)]:
            f = call.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else None)
            if name in UI:
                for a in call.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and re.search("[A-Za-z]{3}", a.value):
                        left.append((a.lineno, a.value))
                    elif isinstance(a, ast.JoinedStr):
                        left.append((a.lineno, ast.get_source_segment(src, a)))
    allowed = [x for x in left if "os.path.basename" in str(x[1])]        # a file name is shown as it is
    assert [x for x in left if x not in allowed] == [], left


def test_plural_categories():
    p = i18n.plural_category
    assert [p("en", n) for n in (0, 1, 2, 11)] == ["other", "one", "other", "other"]
    assert [p("zh", n) for n in (0, 1, 2)] == ["other"] * 3
    assert [p("ar", n) for n in (0, 1, 2, 3, 10, 11, 99, 100, 101, 102)] == \
        ["zero", "one", "two", "few", "few", "many", "many", "other", "other", "other"]


def test_tr_count_and_fallback_to_english():
    folder = tempfile.mkdtemp()
    json.dump({"a.b": "English {x}", "n_one": "{count} thing", "n_other": "{count} things", "only_en": "fallback"},
              open(os.path.join(folder, "en.json"), "w", encoding="utf-8"))
    json.dump({"a.b": "عربي {x}", "n_zero": "لا شيء", "n_one": "شيء", "n_two": "شيئان", "n_few": "{count} أشياء",
               "n_many": "{count} شيئًا", "n_other": "{count} شيء"}, open(os.path.join(folder, "ar.json"), "w", encoding="utf-8"))
    t = i18n.Translator(folder)
    assert t.tr("a.b", x=1) == "English 1" and t.tr_count("n", 1) == "1 thing" and t.tr_count("n", 5) == "5 things"
    t.set_language("ar")
    assert t.tr("a.b", x=1) == "عربي 1" and t.tr("only_en") == "fallback"            # missing in ar -> English
    assert [t.tr_count("n", n) for n in (0, 1, 2, 5, 15, 100)] == ["لا شيء", "شيء", "شيئان", "5 أشياء", "15 شيئًا", "100 شيء"]
    t.set_language("fr")                                                                # no such language -> English
    assert t.lang == "en" and t.tr("a.b", x=2) == "English 2"
    try:
        t.tr("no.such.key"); raise AssertionError("strict mode must raise for a missing key")
    except KeyError:
        pass
    t.strict = False
    assert t.tr("no.such.key") == "no.such.key" and "no.such.key" in t.missing


def test_locale_files_are_valid():
    def reject_duplicates(pairs):
        assert len(pairs) == len(dict(pairs)), "Duplicate translation key"
        return dict(pairs)

    for language in ("en", "zh", "ar"):
        with open(os.path.join(ROOT, "locales", language + ".json"), encoding="utf-8") as stream:
            catalog = json.load(stream, object_pairs_hook=reject_duplicates)
        assert catalog.keys() == EN.keys(), (language, catalog.keys() ^ EN.keys())
        for key, value in catalog.items():
            assert isinstance(value, str) and value.strip(), (language, key)
            assert i18n.fields(value) == i18n.fields(EN[key]), (language, key)


def test_interface_snapshots():
    import ui_texts_snapshot
    for language in ("en", "zh", "ar"):
        now = json.loads(json.dumps(ui_texts_snapshot.collect(language), ensure_ascii=False))
        with open(os.path.join(HERE, "fixtures", f"ui_texts_{language}.json"), encoding="utf-8") as stream:
            golden = json.load(stream)
        assert now == golden, (language, [k for k in now if now[k] != golden.get(k)])
    i18n.set_language("en")


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as e:
                import traceback; failed += 1; print("FAIL", name, "->", type(e).__name__, e); traceback.print_exc(limit=3)
    sys.stdout.flush()
    os._exit(1 if failed else 0)
