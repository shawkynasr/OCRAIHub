"""Collect representative widget, dialog and status text for the RC7 GUI snapshots.

See locales/README.md for the English and Simplified Chinese update commands.
"""
import json, os, re, sys, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QGroupBox, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QTextEdit, QWidget)
import OCRAIHub as m

_app = QApplication.instance() or QApplication([])


def _window():
    return m.GeminiApp(QSettings(os.path.join(tempfile.mkdtemp(), "s.ini"), QSettings.IniFormat))


def _text(c):
    if isinstance(c, QGroupBox):
        return c.title()
    return c.fullText() if hasattr(c, "fullText") else c.text()


def _widget_texts(w):
    out = {}
    for name, obj in sorted(vars(w).items()):
        if isinstance(obj, QWidget):
            rec = {}
            if isinstance(obj, (QLabel, QPushButton, QCheckBox, QGroupBox)):
                rec["text"] = _text(obj)
            if isinstance(obj, (QLineEdit, QTextEdit)):
                rec["placeholder"] = obj.placeholderText()
            if isinstance(obj, QComboBox):
                rec["items"] = [obj.itemText(i) for i in range(obj.count())]
            if obj.toolTip():
                rec["tooltip"] = obj.toolTip()
            if rec:
                out[name] = rec
    return out


def _all_static_texts(w):
    rows = []
    for cls in (QLabel, QPushButton, QCheckBox, QGroupBox):
        for c in w.findChildren(cls):
            rows.append([cls.__name__, _text(c), c.toolTip()])
    return sorted(rows)


def collect(language="en"):
    data = {}
    tmp = tempfile.mkdtemp()
    scrub = lambda t: str(t).replace(tmp, "<TMP>").replace("\\", "/")
    w = _window()
    w.language_combo.setCurrentIndex(w.language_combo.findData(language))
    data["window_title"] = w.windowTitle()
    data["widgets_at_start"] = _widget_texts(w)
    data["static_texts_at_start"] = _all_static_texts(w)

    per_engine = {}
    for i in range(w.engine_combo.count()):
        w.engine_combo.setCurrentIndex(i)
        per_engine[str(i)] = {k: v for k, v in _widget_texts(w).items()
                              if k in ("api_label", "api_key_input", "image_batch_spin", "prompt_input", "connection_summary",
                                       "connection_chip", "toggle_prompt_btn", "secret_code_input", "custom_url_input")}
    data["per_engine"] = per_engine
    w.engine_combo.setCurrentIndex(0)

    chips = {}
    for state in ("none", "configured", "testing", "verified", "failed"):
        w._set_connection_state(state)
        chips[state] = [w.connection_chip.text(), w.connection_chip.toolTip()]
    data["chips"] = chips
    w.toggle_connection_details(True); data["edit_open"] = w.edit_connection_button.text()
    w.toggle_connection_details(False); data["edit_closed"] = w.edit_connection_button.text()
    w.toggle_settings_visibility(True); data["adv_open"] = w.toggle_settings_btn.text()
    w.toggle_settings_visibility(False); data["adv_closed"] = w.toggle_settings_btn.text()
    w.toggle_prompt_visibility(True); data["prompt_open"] = w.toggle_prompt_btn.text()
    w.toggle_prompt_visibility(False); data["prompt_closed"] = w.toggle_prompt_btn.text()
    w.toggle_details(True); data["details_open"] = w.details_button.text()
    w.toggle_details(False); data["details_closed"] = w.details_button.text()
    w.engine_combo.setCurrentIndex(0); w._update_connection_summary(); data["summary_gemini"] = w.connection_summary.fullText()
    w.engine_combo.setCurrentIndex(1); w.custom_url_input.setText("https://x"); w._update_connection_summary(); data["summary_baidu_custom"] = w.connection_summary.fullText()
    w.custom_url_input.setText(""); w._update_connection_summary(); data["summary_baidu"] = w.connection_summary.fullText()
    w.engine_combo.setCurrentIndex(0)

    idle = {}
    for imgs in (0, 1, 24):
        for pdfs in (0, 1, 2):
            w._final_status = None
            w.current_image_paths = ["x"] * imgs; w.current_file_paths = ["y"] * pdfs
            idle[f"{imgs}img_{pdfs}pdf"] = w._idle_text()
    data["idle"] = idle
    w.current_image_paths = []; w.current_file_paths = []
    prog = {}
    w._set_running_ui(True)
    prog["starting"] = w.status_label.fullText().rsplit("  ·  ", 1)[0]
    w.handle_progress(2, 3, "book.pdf"); full = w.status_label.fullText().split("  ·  ")
    prog["batches"], prog["subject"] = full[0], full[-1]
    w.handle_progress(0, 0, "book.pdf"); prog["working"] = w.status_label.fullText().split("  ·  ")[0]
    w._stopping = True; w._render_status(); prog["stopping"] = w.status_label.fullText().split("  ·  ")[0]
    w._close_after_job = True; w._render_status(); prog["stopping_close"] = w.status_label.fullText().split("  ·  ")[0]
    w._close_after_job = False; w._set_running_ui(False)
    data["progress"] = prog
    finals = {}
    for outcome in ("completed", "completed_with_issues", "cancelled", "failed", "weird"):
        w.status_bar.clearMessage()
        w._last_outcome = outcome; w._job_running = True; w.handle_all_completed(); finals[outcome] = w.status_label.fullText()
        finals[outcome + "_bar"] = w.status_bar.currentMessage()
    data["finals"] = finals

    shown, bar = [], []
    saved = (QMessageBox.warning, QMessageBox.question, QMessageBox.information, QMessageBox.critical,
             QFileDialog.getSaveFileName, QFileDialog.getOpenFileName, QFileDialog.getOpenFileNames)
    QMessageBox.warning = staticmethod(lambda p, t, x, *a, **k: shown.append(["warning", t, x]))
    QMessageBox.information = staticmethod(lambda p, t, x, *a, **k: shown.append(["information", t, x]))
    QMessageBox.critical = staticmethod(lambda p, t, x, *a, **k: shown.append(["critical", t, x]))
    QMessageBox.question = staticmethod(lambda p, t, x, *a, **k: (shown.append(["question", t, x]), QMessageBox.No)[1])
    orig_show = w.status_bar.showMessage
    w.status_bar.showMessage = lambda text, ms=0: (bar.append(scrub(text)), orig_show(text, ms))[1]
    try:
        w.log_output.clear()
        data["issues_button"] = []
        for issues in ([], ["Images Batch 1: boom"], ["a", "b", "c"]):
            w.show_issues_report(issues)
            data["issues_button"].append(w.issues_button.text() if issues else "")
        w.issues_button.click()
        data["response_after_issues"] = w.response_output.toPlainText()
        w.api_key_input.setText("K"); w.current_image_paths = ["x"]
        w._job_running = True; w.close(); w._job_running = False; w._close_after_job = False
        w.handle_partial_response("OCR 文字 مثال")
        w.handle_error("boom")
        w.clear_all_inputs()
        w.api_key_input.setText(""); w.test_connection()
        w.engine_combo.setCurrentIndex(2); w.api_key_input.setText("A"); w.secret_code_input.setText(""); w.test_connection()
        w.engine_combo.setCurrentIndex(0)
        p = os.path.join(tmp, "settings.json")
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (p, ""))
        QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (p, ""))
        w.api_key_input.setText("KEY12345"); w.export_settings_to_file(); w.import_settings_from_file()
        QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (os.path.join(tmp, "missing.json"), ""))
        w.import_settings_from_file()
        w.response_output.setPlainText("| a | b |\n|---|---|\n| 1 | 2 |\n\nمرحبا\n")
        for name, flt in (("r.docx", m.tr("filter.word")), ("r.md", m.tr("filter.md_rtl")),
                          ("r2.md", m.tr("filter.md_plain")), ("r.csv", m.tr("filter.csv")), ("r.txt", m.tr("filter.txt"))):
            QFileDialog.getSaveFileName = staticmethod(lambda *a, _n=name, _f=flt, **k: (os.path.join(tmp, _n), _f))
            w.save_results_to_file()
        w.response_output.setPlainText("no table here")
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (os.path.join(tmp, "plain.csv"), "CSV (*.csv)"))
        w.save_results_to_file()
        w.copy_for_word()
        QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: (["/x/a.pdf", "/x/b.pdf"], ""))
        w.open_file_dialog()
        QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([], ""))
        w.open_file_dialog()
        w.stop_request()
    finally:
        (QMessageBox.warning, QMessageBox.question, QMessageBox.information, QMessageBox.critical,
         QFileDialog.getSaveFileName, QFileDialog.getOpenFileName, QFileDialog.getOpenFileNames) = saved
    data["dialogs"] = [[a, b, scrub(c)] for a, b, c in shown]
    data["status_bar_messages"] = bar
    data["log_lines"] = [re.sub(r"^\[[0-9: -]+\] ", "", scrub(l)) for l in w.log_output.toPlainText().split("\n") if l.strip()]
    w.close()
    return data


if __name__ == "__main__":
    print(json.dumps(collect(sys.argv[1] if len(sys.argv) > 1 else "en"), ensure_ascii=False, indent=1, sort_keys=True))
    sys.stdout.flush()
    os._exit(0)          # skip interpreter teardown: the snapshot opens many windows and never closes them
