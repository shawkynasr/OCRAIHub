"""Regression tests for the v3.2.1 safety fixes. Run: python tests/test_regressions.py
(no network access and no real OCR engines are used)."""
import json, os, sys, tempfile, types
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import PIL.Image
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

import OCRAIHub as app_mod

_app = QApplication.instance() or QApplication([])


def make_images(folder, n):
    paths = []
    for i in range(n):
        p = os.path.join(folder, f"scan{i}.png")
        PIL.Image.new("RGB", (60, 80), "white").save(p)
        paths.append(p)
    return paths


def make_worker(images, engine="Textin", **kw):
    w = app_mod.RequestWorker("key", "m", "prompt", images, [], delay_seconds=0,
                              engine=engine, secret_code="s", **kw)
    calls = {"n": 0}

    def fake_send(data, name="document.pdf"):
        calls["n"] += 1
        return types.SimpleNamespace(status_code=200, text="", json=lambda: {"n": calls["n"]})

    w.send_textin_request = fake_send
    w.parse_textin_response = lambda j: f"TEXT-{j['n']}"
    w.calls = calls
    w.events = {"outcome": [], "error": [], "issues": [], "status": []}
    w.outcome.connect(w.events["outcome"].append)
    w.error.connect(w.events["error"].append)
    w.issues_report.connect(w.events["issues"].append)
    w.status_update.connect(w.events["status"].append)
    return w


def test_unique_base():
    with tempfile.TemporaryDirectory() as d:
        base = os.path.join(d, "book_Textin")
        assert app_mod.unique_base(base) == base
        open(base + ".md", "w").close()
        assert app_mod.unique_base(base) == base + "_2"
        os.makedirs(base + "_2_images")
        assert app_mod.unique_base(base) == base + "_3"


def test_stop_keeps_completed_batches_and_reports_cancelled():
    with tempfile.TemporaryDirectory() as d:
        w = make_worker(make_images(d, 3), autosave_docx=True)
        real = w.send_textin_request

        def stop_after_first(data, name="document.pdf"):
            r = real(data, name)
            w.cancel()                      # user presses Stop during batch 1
            return r
        w.send_textin_request = stop_after_first
        w.run()
        md = os.path.join(d, "scan0_Textin.md")
        assert os.path.exists(md), "completed batch must be saved on Stop"
        assert "TEXT-1" in open(md, encoding="utf-8").read()
        assert os.path.exists(os.path.join(d, "scan0_Textin.docx"))
        assert w.events["outcome"] == ["cancelled"]
        assert w.events["error"] == []       # a Stop is not an error


def test_output_is_written_next_to_images_not_in_cwd():
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as elsewhere:
        old = os.getcwd()
        os.chdir(elsewhere)
        try:
            w = make_worker(make_images(d, 1))
            w.run()
        finally:
            os.chdir(old)
        assert os.path.exists(os.path.join(d, "scan0_Textin.md"))
        assert os.listdir(elsewhere) == []
        assert w.events["outcome"] == ["completed"]


def test_existing_output_is_not_overwritten():
    with tempfile.TemporaryDirectory() as d:
        imgs = make_images(d, 1)
        old = os.path.join(d, "scan0_Textin.md")
        open(old, "w", encoding="utf-8").write("OLD RESULT")
        make_worker(imgs).run()
        assert open(old, encoding="utf-8").read() == "OLD RESULT"
        assert "TEXT-1" in open(os.path.join(d, "scan0_Textin_2.md"), encoding="utf-8").read()


def test_word_autosave_failure_reaches_issues_list():
    with tempfile.TemporaryDirectory() as d:
        w = make_worker(make_images(d, 1), autosave_docx=True)
        orig = app_mod.export_docx
        app_mod.export_docx = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full"))
        try:
            w.run()
        finally:
            app_mod.export_docx = orig
        assert w.events["outcome"] == ["completed_with_issues"]
        assert any("Word auto-save Failed" in i for i in w.events["issues"][0])


def test_fatal_error_reports_failed_not_success():
    w = make_worker([])                       # nothing to process -> fatal
    w.run()
    assert w.events["outcome"] == ["failed"] and len(w.events["error"]) == 1


def make_window():
    return app_mod.GeminiApp()


def test_api_keys_do_not_cross_engines():
    w = make_window()
    w.engine_combo.setCurrentIndex(0)
    w.api_key_input.setText("GEMINI-KEY")
    w.engine_combo.setCurrentIndex(1)                     # Baidu
    assert w.api_key_input.text() == "", "Gemini key must not follow into Baidu"
    w.api_key_input.setText("BAIDU-TOKEN")
    w.engine_combo.setCurrentIndex(0)
    assert w.api_key_input.text() == "GEMINI-KEY"
    w.clear_all_inputs()
    assert w.api_key_input.text() == ""
    w.engine_combo.setCurrentIndex(1)
    assert w.api_key_input.text() == "", "Clear All must forget every stored key"


def test_send_cannot_be_enabled_while_job_runs():
    w = make_window()
    w.api_key_input.setText("k"); w.current_image_paths = ["a.png"]
    w.check_inputs(); assert w.send_button.isEnabled()
    w._job_running = True
    w.check_inputs(); assert not w.send_button.isEnabled()
    w.api_key_input.setText("k2")                           # editing mid-job
    assert not w.send_button.isEnabled()
    w._job_running = False
    w.check_inputs(); assert w.send_button.isEnabled()


def test_cancelled_pdf_dialog_keeps_selection():
    w = make_window()
    w.current_file_paths = ["/x/book.pdf"]; w.pdf_path_display.setText("book.pdf")
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([], ""))
    w.open_file_dialog()
    assert w.current_file_paths == ["/x/book.pdf"] and w.pdf_path_display.text() == "book.pdf"


def _save_via_dialog(w, text, path, flt):
    w.response_output.setPlainText(text)
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (path, flt))
    w.save_results_to_file()
    return w.log_output.toPlainText()


def test_csv_fallback_reports_actual_path_and_csv_is_tolerant():
    w = make_window()
    with tempfile.TemporaryDirectory() as d:
        log = _save_via_dialog(w, "just text, no table", os.path.join(d, "o.csv"), "CSV (*.csv)")
        assert os.path.exists(os.path.join(d, "o.txt")) and not os.path.exists(os.path.join(d, "o.csv"))
        assert "Result saved to: " + os.path.join(d, "o.txt") in log
        table = "| a | b | c |\n|:---:|---:|---|\n| 1 | 2 |\n| 3 | 4 | 5 | 6 |\n"
        _save_via_dialog(w, table, os.path.join(d, "t.csv"), "CSV (*.csv)")
        raw = open(os.path.join(d, "t.csv"), encoding="utf-8-sig").read().splitlines()
        assert raw == ["a,b,c,", "1,2,,", "3,4,5,6"], raw


def test_settings_export_omits_credentials_unless_confirmed():
    w = make_window()
    w.api_key_input.setText("SECRET-KEY"); w.secret_code_input.setText("SECRET-CODE")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "s.json")
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (p, ""))
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)
        w.export_settings_to_file()
        txt = open(p, encoding="utf-8").read()
        assert "SECRET" not in txt and "api_key" not in txt
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
        w.export_settings_to_file()
        assert json.load(open(p, encoding="utf-8"))["api_key"] == "SECRET-KEY"


def test_final_status_does_not_hide_errors_or_cancellation():
    w = make_window()
    w.handle_error("boom")
    w.handle_outcome("failed"); w.handle_all_completed()
    assert "boom" in w.status_bar.currentMessage()
    w.handle_outcome("cancelled"); w.handle_all_completed()
    assert "Stopped" in w.status_bar.currentMessage()
    w.handle_outcome("completed"); w.handle_all_completed()
    assert "All tasks completed" in w.status_bar.currentMessage()


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as e:
                failed += 1; print("FAIL", name, "->", type(e).__name__, e)
    sys.exit(1 if failed else 0)
