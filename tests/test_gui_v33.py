"""GUI behaviour tests for the v3.3 layout: connection status, progress, running state, page range,
labels, themes, window lifetime. Run: python tests/test_gui_v33.py (offscreen, no network)."""
import gc, os, re, sys, tempfile, threading, time, types, weakref
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtCore import QObject, QSettings, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QCheckBox, QFileDialog, QLabel, QMessageBox, QPushButton

import OCRAIHub as m
import theme

_app = QApplication.instance() or QApplication([])
for name in ("warning", "information", "critical"):
    setattr(QMessageBox, name, staticmethod(lambda *a, **k: None))      # never block on a dialog


def wait_until(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def window(settings=None):
    if settings is None:
        settings = QSettings(os.path.join(tempfile.mkdtemp(), "s.ini"), QSettings.IniFormat)
    return m.GeminiApp(settings)


class Resp:
    _UNSET = object()

    def __init__(self, status=200, text="{}", body=_UNSET):
        self.status_code, self.text = status, text
        self._body = {"code": 0} if body is Resp._UNSET else body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def with_requests(get=None, post=None):
    class Ctx:
        def __enter__(self):
            self.old = (m.requests.get, m.requests.post)
            if get: m.requests.get = get
            if post: m.requests.post = post
        def __exit__(self, *a):
            m.requests.get, m.requests.post = self.old
    return Ctx()


# ---------------------------------------------------------------------------- lifetime
def test_window_is_released_without_reference_cycles():
    w = window()
    ref = weakref.ref(w)
    del w
    gc.collect()
    assert ref() is None, "the window is kept alive (a connect(lambda ...) capturing self?)"


# ---------------------------------------------------------------------------- connection status
def test_connection_chip_lifecycle():
    w = window()
    assert w._connection_state == "none" and "Not configured" in w.connection_chip.text()
    w.api_key_input.setText("KEY")
    assert w._connection_state == "configured" and "Configured" in w.connection_chip.text()
    with with_requests(get=lambda *a, **k: Resp(200, '{"name": "models/gemini-3.5-flash-lite"}', {"name": "models/gemini-3.5-flash-lite"})):
        w.test_connection()
        assert wait_until(lambda: w._connection_state != "testing")
    assert w._connection_state == "verified" and "verified" in w.connection_chip.text()
    assert not w.edit_connection_button.isChecked() and w.connection_details.isHidden()   # collapses once verified
    w.api_key_input.setText("OTHER")                                   # a changed credential invalidates it
    assert w._connection_state == "configured"
    with with_requests(get=lambda *a, **k: Resp(200, '{"name": "models/gemini-3.5-flash-lite"}', {"name": "models/gemini-3.5-flash-lite"})):
        w.test_connection()
        assert wait_until(lambda: w._connection_state != "testing")
    w.proxy_input.setText("127.0.0.1:8888")
    assert w._connection_state == "configured", "a changed proxy must clear 'verified'"
    with with_requests(get=lambda *a, **k: Resp(200, '{"name": "models/gemini-3.5-flash-lite"}', {"name": "models/gemini-3.5-flash-lite"})):
        w.test_connection()
        assert wait_until(lambda: w._connection_state != "testing")
    w.engine_combo.setCurrentIndex(1)
    assert w._connection_state != "verified", "switching engine must clear 'verified'"


def test_failed_and_stuck_test_states():
    w = window(); w.api_key_input.setText("KEY")
    with with_requests(get=lambda *a, **k: Resp(403, "denied")):
        w.test_connection()
        assert wait_until(lambda: w._connection_state != "testing")
    assert w._connection_state == "failed" and w.test_conn_button.isEnabled()
    w.engine_combo.setCurrentIndex(1)                                    # Baidu: queue full still proves the token
    w.api_key_input.setText("TOKEN")
    queue_full = types.SimpleNamespace(status_code=200, text='{"code": 10010}', json=lambda: {"code": 10010})
    with with_requests(post=lambda *a, **k: queue_full):
        w.test_connection()
        assert wait_until(lambda: w._connection_state != "testing")
    assert w._connection_state == "verified"
    w.engine_combo.setCurrentIndex(2)                                    # TextIn without a secret code
    w.api_key_input.setText("APPID")
    w.test_connection()
    assert w._connection_state != "testing", "'Testing…' must never stay on screen"


# ---------------------------------------------------------------------------- page range
def test_page_range_controls_follow_the_inputs():
    w = window()
    assert not w.all_pages_checkbox.isEnabled() and not w.pages_hint.isHidden()       # images only / nothing loaded
    w.current_file_paths = ["/x/a.pdf"]; w.check_inputs()
    assert w.all_pages_checkbox.isEnabled() and w.pages_hint.isHidden()
    assert not w.start_page_spin.isEnabled() and not w.end_page_spin.isEnabled()       # "All pages" is on
    w.all_pages_checkbox.setChecked(False)
    assert w.start_page_spin.isEnabled() and w.end_page_spin.isEnabled()
    w.all_pages_checkbox.setChecked(True)                                                # regression: stayed enabled
    assert not w.start_page_spin.isEnabled() and not w.end_page_spin.isEnabled()


def test_file_counts_are_short_and_number_first():
    w = window()
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: (["/x/a.pdf", "/x/b.pdf"], ""))
    w.open_file_dialog()
    assert w.pdf_path_display.text() == "2 PDFs" and "/x/a.pdf" in w.pdf_path_display.toolTip()


# ---------------------------------------------------------------------------- running, progress, stopping
def test_running_state_progress_and_stop():
    w = window(); w.api_key_input.setText("K"); w.current_image_paths = ["a.png"]; w.check_inputs()
    assert w.send_button.isEnabled() and not w.stop_button.isEnabled()
    w._set_running_ui(True)
    assert not w.scroll_area.isEnabled() and w.stop_button.isEnabled()
    assert not w.import_settings_button.isEnabled() and not w.clear_button.isEnabled()
    assert w.theme_combo.isEnabled() and w.details_button.isEnabled()                    # still usable while running
    w.check_inputs(); assert not w.send_button.isEnabled()
    assert w.progress_bar.maximum() == 0                                                  # unknown length so far
    w.handle_progress(0, 3, "Images")
    assert (w.progress_bar.maximum(), w.progress_bar.value()) == (3, 0)
    w.handle_progress(1, 3, "Images")
    assert w.progress_bar.value() == 1 and "1 of 3 batches processed" in w.status_label.fullText()
    assert "Processing batch" not in w.status_label.fullText()
    w.handle_progress(0, 0, "book.pdf (sent as one file)")
    assert w.progress_bar.maximum() == 0 and "working" in w.status_label.fullText()           # indeterminate, not fake progress
    w.worker = types.SimpleNamespace(cancel=lambda: None)
    w.stop_request()
    assert not w.stop_button.isEnabled() and "Stopping" in w.status_label.fullText()
    w.handle_outcome("cancelled"); w.handle_all_completed()
    assert not w._elapsed_timer.isActive() and w.scroll_area.isEnabled()
    assert "Stopped" in w.status_label.fullText() and w.progress_bar.value() == 0


def test_final_status_and_issues_indicator():
    w = window()
    w.show_issues_report(["a", "b"])
    assert w.issues_button.text() == "2 issues" and not w.issues_button.isHidden() and w.details_button.isChecked()
    w.handle_outcome("completed_with_issues"); w.handle_all_completed()
    assert "issues" in w.status_label.fullText()
    w.clear_all_inputs()
    assert w.issues_button.isHidden() and "issues" not in w.status_label.fullText()
    w.handle_error("boom")
    assert w.details_button.isChecked()                                                   # failures reveal the log


# ---------------------------------------------------------------------------- labels and layout
EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50\u2B06\uFE0F]")


def test_labels_have_no_emoji_stray_ampersands_or_markdown():
    w = window()
    for cls in (QLabel, QPushButton, QCheckBox):
        for c in w.findChildren(cls):
            t = c.text()
            assert not EMOJI.search(t), f"emoji in {t!r}"
            assert "**" not in t, f"markdown asterisks in {t!r}"
            assert not re.search(r"(?<!&)&(?!&)", t), f"a single & becomes a shortcut marker in {t!r}"


def test_short_labels_keep_their_explanations_as_tooltips():
    w = window()
    for cb, text in ((w.native_pdf_checkbox, "Upload PDF directly"), (w.download_figures_checkbox, "Download figures"),
                     (w.autosave_docx_checkbox, "Also save Word (.docx)")):
        assert cb.text() == text and len(cb.toolTip()) > 20


def test_start_stop_stay_outside_the_scrolling_column_and_small_windows_scroll():
    w = window(); w.resize(m.GeminiApp.minimumSize(w)); w.resize(900, 560)
    w.edit_connection_button.setChecked(True); w.toggle_settings_btn.click(); w.toggle_prompt_btn.click()
    w.show(); _app.processEvents()
    assert not w.scroll_area.isAncestorOf(w.send_button) and not w.scroll_area.isAncestorOf(w.stop_button)
    assert w.scroll_area.isAncestorOf(w.api_key_input) and w.scroll_area.isAncestorOf(w.settings_container)
    assert w.scroll_area.verticalScrollBar().maximum() > 0, "settings must stay reachable in a small window"
    assert w.send_button.isVisible() and w.stop_button.isVisible()



# ---------------------------------------------------------------------------- review findings (rc1 -> rc2)
def test_connection_is_not_verified_by_a_bare_http_200():
    cases = [   # (engine, response, expected state)
        (0, Resp(200, "<html>captive portal</html>", None), "failed"),                        # Gemini: not JSON
        (0, Resp(200, '{"error": {}}', {"error": {}}), "failed"),                              # Gemini: no model name
        (0, Resp(200, '{"name": "models/gemini-3.5-flash-lite"}', {"name": "models/gemini-3.5-flash-lite"}), "verified"),
        (2, Resp(200, "not json", None), "failed"),                                           # TextIn: invalid JSON
        (2, Resp(200, '{"code": 401}', {"code": 401, "message": "bad secret"}), "failed"),    # TextIn: error code in a 200
        (2, Resp(200, "{}", {}), "failed"),                                                    # TextIn: no result
        (2, Resp(200, "{}", {"data": {}}), "failed"),                                          # TextIn: empty section
        (2, Resp(200, "{}", {"code": 200, "data": {"pages": []}}), "failed"),                  # no markdown field
        (2, Resp(200, "{}", {"code": 200, "result": "oops"}), "failed"),
        (2, Resp(200, "{}", {"data": {"markdown": None}}), "failed"),                          # markdown must be a string
        (2, Resp(200, "{}", {"data": {"markdown": {}}}), "failed"),
        (2, Resp(200, "{}", {"data": {"markdown": 5}}), "failed"),
        (2, Resp(200, "{}", {"code": 200, "data": {"markdown": ""}}), "verified"),            # blank test page: empty text
        (2, Resp(200, "{}", {"result": {"markdown": "x"}}), "verified"),                      # legacy schema
        (3, Resp(200, "ok", None), "failed"),                                                  # MinerU: not JSON
        (3, Resp(200, "{}", {"code": 0, "data": {}}), "verified"),
    ]
    for engine, resp, expected in cases:
        w = window(); w.engine_combo.setCurrentIndex(engine); w.api_key_input.setText("K"); w.secret_code_input.setText("S")
        post = (lambda *a, **k: resp) if engine in (2, 3) else None
        get = (lambda *a, **k: resp) if engine == 0 else None
        with with_requests(get=get, post=post):
            w.test_connection()
            assert wait_until(lambda: w._connection_state != "testing")
        assert w._connection_state == expected, f"engine {engine}, {resp.text!r}: {w._connection_state}"


def test_connection_test_does_not_block_the_window_and_stale_results_are_ignored():
    w = window(); w.api_key_input.setText("K")
    gate = threading.Event()

    def slow_get(*a, **k):
        gate.wait(5)
        return Resp(200, '{"name": "m"}', {"name": "m"})
    with with_requests(get=slow_get):
        t0 = time.time()
        w.test_connection()
        assert time.time() - t0 < 0.5, "the call must return at once; the request runs in the background"
        assert w._connection_state == "testing" and not w.test_conn_button.isEnabled()
        w.api_key_input.setText("CHANGED")                      # the user edits while the test runs
        _app.processEvents()
        gate.set()
        assert wait_until(lambda: w.test_conn_button.isEnabled())
    assert w._connection_state == "configured", "the result belongs to the old key and must not mark the new one verified"
    assert "ignored" in w.log_output.toPlainText()


def test_issues_button_shows_the_issues():
    w = window()
    shown = []
    QMessageBox.warning = staticmethod(lambda parent, title, text: shown.append(text))
    w.show_issues_report(["Images Batch 2 (scan7.png): skipped", "Images Batch 3: failed"])
    shown.clear()
    assert "Images Batch 2 (scan7.png): skipped" in w.log_output.toPlainText()            # the summary is in Details
    w.details_button.setChecked(False)
    w.issues_button.click()
    assert w.details_button.isChecked()
    assert shown and "Images Batch 3: failed" in shown[0], "the button must reopen the issues report"


def test_status_text_is_shortened_not_clipped_and_numbers_stay_visible():
    w = window(); w.resize(900, 560); w.show(); _app.processEvents()
    w._set_running_ui(True)
    w.handle_progress(2, 3, "Clinical_cardiology_chapter_12.pdf")
    _app.processEvents()
    shown = w.status_label.text()
    assert w.status_label.fontMetrics().horizontalAdvance(shown) <= w.status_label.width()
    assert shown.startswith("2 of 3 batches"), shown                                          # numbers first
    assert "Clinical_cardiology_chapter_12.pdf" in w.status_label.fullText()
    assert "Clinical_cardiology_chapter_12.pdf" in w.status_label.toolTip()


class FakeWorker(QObject):
    """Stands in for RequestWorker: blocks until cancelled (or released), then finishes like the real one."""
    save_failed = Signal(); finished = Signal(str); error = Signal(str); status_update = Signal(str); issues_report = Signal(list)
    completed_all = Signal(); outcome = Signal(str); progress = Signal(int, int, str)
    release = threading.Event()
    instances = []

    def __init__(self, *a, **k):
        super().__init__()
        self.cancelled = False
        FakeWorker.instances.append(self)

    def cancel(self):
        self.cancelled = True

    def run(self):
        self.progress.emit(0, 2, "Images")
        end = time.time() + 10
        while not self.cancelled and not FakeWorker.release.is_set() and time.time() < end:
            time.sleep(0.01)
        self.progress.emit(1, 2, "Images")
        self.outcome.emit("cancelled" if self.cancelled else "completed")
        self.completed_all.emit()


def start_fake_job(w):
    FakeWorker.release = threading.Event(); FakeWorker.instances = []
    m.RequestWorker = FakeWorker
    w.api_key_input.setText("K"); w.current_image_paths = ["a.png"]; w.check_inputs()
    w.start_request()
    assert wait_until(lambda: FakeWorker.instances and w._job_running)


def test_full_job_then_the_window_is_released():
    real = m.RequestWorker
    try:
        w = window(); w.show()
        start_fake_job(w)
        FakeWorker.release.set()
        assert wait_until(lambda: not w._job_running), "the job should finish and unlock the interface"
        assert "Done" in w.status_label.fullText()
        w.close(); _app.processEvents()
        ref = weakref.ref(w); del w; gc.collect()
        assert ref() is None
    finally:
        m.RequestWorker = real


def test_closing_a_window_that_never_ran_a_job_works():
    w = window(); w.show(); _app.processEvents()
    ev = QCloseEvent()
    w.closeEvent(ev)                       # an exception here would be hidden when it happens inside Qt's close()
    assert ev.isAccepted()
    w.close(); _app.processEvents()
    assert not w.isVisible()


def test_job_that_ends_while_the_close_question_is_open_still_closes():
    real = m.RequestWorker
    try:
        w = window(); w.show(); _app.processEvents()
        start_fake_job(w)

        def answer_after_the_job_ended(*a, **k):
            FakeWorker.release.set()
            assert wait_until(lambda: not w._job_running)       # the job finishes while the dialog is open
            return QMessageBox.Yes
        QMessageBox.question = staticmethod(answer_after_the_job_ended)
        w.close(); _app.processEvents()
        assert not w.isVisible(), "nothing is left to wait for, so the window must close"
        assert not w._close_after_job
    finally:
        m.RequestWorker = real


def test_closing_during_a_job_asks_stops_and_closes_afterwards():
    real = m.RequestWorker
    try:
        w = window(); w.show(); _app.processEvents()
        start_fake_job(w)
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)       # "keep running"
        w.close(); _app.processEvents()
        assert w.isVisible() and w._job_running and not FakeWorker.instances[0].cancelled
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)      # "stop and close"
        w.close(); _app.processEvents()
        assert w.isVisible() and FakeWorker.instances[0].cancelled, "the job is asked to stop, the window waits"
        assert "closes when the current request ends" in w.status_label.fullText()
        assert wait_until(lambda: not w.isVisible()), "the window closes once the job has ended"
    finally:
        m.RequestWorker = real

def test_free_text_provider_messages_stay_out_of_the_log():
    w = window(); w.api_key_input.setText("KEY12345")
    body = {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "PRIVATE phrase from my document"}}
    with with_requests(get=lambda *a, **k: Resp(400, "x", body)):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    log = w.log_output.toPlainText()
    assert "PRIVATE" not in log and "error.code=400" in log and "error.status=INVALID_ARGUMENT" in log


def test_gemini_key_travels_in_a_header_not_in_the_url():
    w = window(); w.api_key_input.setText("AIzaSyHEADERKEY")
    seen = {}

    def get(url, **k):
        seen["url"], seen["headers"] = url, k.get("headers", {})
        return Resp(200, '{"name": "m"}', {"name": "m"})
    with with_requests(get=get):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    assert "key=" not in seen["url"] and "AIzaSyHEADERKEY" not in seen["url"]
    assert seen["headers"].get("x-goog-api-key") == "AIzaSyHEADERKEY"


def test_proxy_password_never_reaches_the_log():
    proxy = "http://proxyuser:proxypass@10.0.0.1:8888"
    w = window(); w.api_key_input.setText("KEY12345"); w.proxy_input.setText(proxy)
    seen = {}

    def get(url, **k):
        seen["proxies"] = k.get("proxies")
        raise m.requests.exceptions.ProxyError(f"Cannot connect to proxy. url={proxy}")
    with with_requests(get=get):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    assert seen["proxies"]["https"] == proxy, "the proxy must still be used"
    log = w.log_output.toPlainText()
    assert "proxypass" not in log and "proxyuser" not in log and "Using the configured proxy" in log
    real = m.RequestWorker                                                    # the Start OCR path
    try:
        w2 = window(); w2.proxy_input.setText(proxy); start_fake_job(w2)
        text = w2.log_output.toPlainText()
        assert "proxypass" not in text and "Routing traffic through the configured proxy" in text
        FakeWorker.release.set(); wait_until(lambda: not w2._job_running)
        w2.close()                       # closeEvent waits for the worker thread before the window goes away
    finally:
        m.RequestWorker = real


def test_every_log_line_is_scrubbed_at_the_sink():
    w = window(); w.api_key_input.setText("SUPERSECRETKEY"); w.secret_code_input.setText("TOPSECRETCODE")
    w.append_to_log("failed SUPERSECRETKEY and TOPSECRETCODE at https://user:pw@host/x?key=ABCDEF&a=1 token=123")
    log = w.log_output.toPlainText()
    for leaked in ("SUPERSECRETKEY", "TOPSECRETCODE", "user:pw", "ABCDEF"):
        assert leaked not in log, leaked
    w.show_issues_report(["Batch 1: failed for SUPERSECRETKEY"])
    assert "SUPERSECRETKEY" not in w.log_output.toPlainText() and "SUPERSECRETKEY" not in w.response_output.toPlainText()


def test_connection_log_never_contains_response_bodies_or_credentials():
    secret_body = "PRIVATE-DOCUMENT-TEXT-123"
    # 1. unexpected HTTP 200 from TextIn: field names yes, body no
    w = window(); w.engine_combo.setCurrentIndex(2); w.api_key_input.setText("APPID"); w.secret_code_input.setText("SECRETCODE")
    reply = {"code": 200, "data": {"pages": [{"text": secret_body}]}, "message": "ok"}
    with with_requests(post=lambda *a, **k: Resp(200, str(reply), reply)):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    log = w.log_output.toPlainText()
    assert w._connection_state == "failed" and "reply fields" in log and "data{pages}" in log and secret_body not in log
    # 2. error status: short provider message yes, raw body no
    w = window(); w.api_key_input.setText("KEY12345")
    body = {"error": {"message": "API key not valid", "status": "INVALID_ARGUMENT"}, "echo": secret_body}
    with with_requests(get=lambda *a, **k: Resp(400, "raw " + secret_body, body)):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    log = w.log_output.toPlainText()
    assert "API key not valid" not in log and secret_body not in log          # free text is never copied
    assert "error.status=INVALID_ARGUMENT" in log and "fields:" in log          # codes and field names are
    # 3. a connection error whose message contains the key (Gemini puts it in the URL) must not leak it
    w = window(); w.api_key_input.setText("AIzaSyVERYSECRETKEY")
    def boom(url, **k):
        raise m.requests.exceptions.ConnectionError(f"Max retries exceeded with url: https://example.invalid/v1beta/models/x?key=AIzaSyVERYSECRETKEY")
    with with_requests(get=boom):
        w.test_connection(); assert wait_until(lambda: w._connection_state != "testing")
    log = w.log_output.toPlainText()
    assert "AIzaSyVERYSECRETKEY" not in log and "ConnectionError" in log and "example.invalid" not in log


# ---------------------------------------------------------------------------- themes
def test_theme_modes_apply_and_are_remembered():
    path = os.path.join(tempfile.mkdtemp(), "s.ini")
    w = window(QSettings(path, QSettings.IniFormat))
    w.theme_combo.setCurrentIndex(2)                                           # Dark
    assert theme.PALETTES["dark"]["bg"] in _app.styleSheet() and w.theme_manager.resolved == "dark"
    w.theme_combo.setCurrentIndex(1)                                           # Light
    assert theme.PALETTES["light"]["bg"] in _app.styleSheet()
    w.theme_combo.setCurrentIndex(2)
    w2 = window(QSettings(path, QSettings.IniFormat))                           # next start
    assert w2.theme_combo.currentIndex() == 2 and theme.PALETTES["dark"]["bg"] in _app.styleSheet()
    old = theme.system_scheme
    try:
        theme.system_scheme = lambda: "dark"
        w2.theme_combo.setCurrentIndex(0)                                      # System follows the OS
        assert w2.theme_manager.resolved == "dark"
        theme.system_scheme = lambda: "light"
        w2.theme_manager.apply()
        assert theme.PALETTES["light"]["bg"] in _app.styleSheet()
    finally:
        theme.system_scheme = old


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as e:
                import traceback; failed += 1; print("FAIL", name, "->", type(e).__name__, e); traceback.print_exc(limit=4)
    sys.exit(1 if failed else 0)
