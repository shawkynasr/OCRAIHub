"""Offline regression checks for the rc6 worker, settings and save lifecycle."""
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_network_and_figures import (
    FakeResp, Net, BATCH_OK, JOB_OK, make_pdf, mineru_state, provider_worker,
)
from test_regressions import make_images, make_worker
from test_gui_v33 import wait_until
import OCRAIHub as m

PRIVATE = "SYNTHETIC_PRIVATE_TEXT"
BAIDU = "Baidu PaddleOCR-VL"


class RC6(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.images = make_images(tmp.name, 1)

    def run_job(self, engine, net, mode="images", **options):
        w = provider_worker(self.images if mode == "images" else [], engine=engine,
                            native_pdf=mode == "native", autosave_docx=True, **options)
        if mode != "images":
            pdf = str(self.root / "book.pdf")
            make_pdf(pdf, 1)
            w.file_paths = [pdf]
        w.events["result"] = []
        w.finished.connect(w.events["result"].append)
        with net:
            w.run()
        self.assertEqual(w.events["error"], [])
        return w.events

    def check_private(self, events):
        self.assertNotIn(PRIVATE, str(events))
        self.assertEqual(events["outcome"], ["completed_with_issues"])
        self.assertTrue(events["issues"][0])
        for path in self.root.glob("*.md"):
            self.assertNotIn(PRIVATE, path.read_text(encoding="utf-8"))
        for path in self.root.glob("*.docx"):
            with zipfile.ZipFile(path) as archive:
                self.assertNotIn(PRIVATE.encode(), archive.read("word/document.xml"))

    def test_textin_http_privacy_all_input_modes(self):
        for mode in ("images", "native", "rendered"):
            with self.subTest(mode=mode):
                net = Net([FakeResp(403, {"message": PRIVATE})])
                self.check_private(self.run_job("Textin", net, mode))
                self.assertEqual(len(net.posts), 1)

    def test_textin_auth_rejection_once(self):
        net = Net([FakeResp(401, {"message": "rejected"})])
        events = self.run_job("Textin", net)
        self.assertEqual(len(net.posts), 1)
        self.assertIn("401", str(events["issues"]))

    def test_textin_200_with_error_code(self):
        net = Net([FakeResp(200, {"code": 401, "message": PRIVATE, "data": {"markdown": PRIVATE}})])
        self.check_private(self.run_job("Textin", net))
        self.assertEqual(len(net.posts), 1)

    def test_textin_invalid_and_empty_results(self):
        for body in (None, [], {}, {"data": {"markdown": None}}, {"result": {"markdown": {}}},
                     {"code": False, "data": {"markdown": PRIVATE}}, {"data": {"markdown": ""}}):
            with self.subTest(body=body):
                net = Net([FakeResp(200, body)])
                self.check_private(self.run_job("Textin", net))
                self.assertEqual(len(net.posts), 1)

    def test_textin_valid_output_preserves_text(self):
        self.assertTrue(m._textin_reply_ok({"data": {"markdown": ""}}))
        for section in ("data", "result"):
            text = "مرحبا Hello 中文"
            net = Net([FakeResp(200, {"code": 200, section: {"markdown": text}})])
            events = self.run_job("Textin", net)
            self.assertEqual(events["outcome"], ["completed"])
            self.assertIn(text, events["result"][0])
        self.assertEqual(len(list(self.root.glob("*.docx"))), 2)

    def test_textin_ambiguous_timeout_no_replay(self):
        net = Net([m.requests.ReadTimeout(PRIVATE)])
        self.check_private(self.run_job("Textin", net))
        self.assertEqual(len(net.posts), 1)

    def test_baidu_body_and_poll_privacy(self):
        for net in (Net([FakeResp(403, content=PRIVATE.encode())]),
                    Net([FakeResp(200, {"code": 77, "msg": PRIVATE})]),
                    Net([JOB_OK], [FakeResp(200, {"data": {"jobId": "J1", "state": "failed",
                                                          "errorMsg": PRIVATE}})])):
            with self.subTest(net=net):
                self.check_private(self.run_job(BAIDU, net))
                self.assertEqual(len(net.posts), 1)

    def test_baidu_queue_on_server_error(self):
        net = Net([FakeResp(503, {"code": 10010})])
        events = self.run_job(BAIDU, net)
        self.assertEqual(len(net.posts), 1)
        self.assertIn("dashboard", str(events["issues"]))

    def test_baidu_conflicting_job_id(self):
        for status in (200, 429, 503):
            with self.subTest(status=status):
                net = Net([FakeResp(status, {"code": 10010, "data": {"jobId": "JOB1"}})])
                events = self.run_job(BAIDU, net)
                self.assertEqual(len(net.posts), 1)
                self.assertIn("JOB1", str(events["issues"]))
                self.assertIn("may still finish", str(events["issues"]))

    def test_baidu_one_submission_budget(self):
        net = Net([FakeResp(200, {"code": 10010}), FakeResp(429), m.requests.ConnectTimeout()])
        self.run_job(BAIDU, net)
        self.assertEqual(len(net.posts), 3)

    def test_mineru_message_privacy(self):
        for net in (Net([FakeResp(403, {"message": PRIVATE})]),
                    Net([FakeResp(200, {"code": 123, "msg": PRIVATE})]),
                    Net([BATCH_OK], [mineru_state("failed", err_msg=PRIVATE)], [FakeResp()])):
            with self.subTest(net=net):
                self.check_private(self.run_job("MinerU", net))
                self.assertEqual(len(net.posts), 1)

    def test_gemini_exception_privacy(self):
        client = MagicMock()
        client.models.generate_content.side_effect = RuntimeError(PRIVATE)
        with patch.object(m.genai, "Client", return_value=client):
            self.check_private(self.run_job("Google Gemini", Net()))
        client.models.generate_content.assert_called_once()
        client.close.assert_called_once()

    def test_proxy_and_endpoint_export_consent(self):
        window = m.GeminiApp(m.QSettings(str(self.root / "settings.ini"), m.QSettings.IniFormat))
        proxy = f"http://user:{PRIVATE}@localhost:8080"
        url = f"https://example.invalid/ocr?token={PRIVATE}"
        window.proxy_input.setText(proxy)
        window.custom_url_input.setText(url)
        dest = self.root / "settings.json"
        with patch.object(m.QFileDialog, "getSaveFileName", return_value=(str(dest), "")):
            for answer in (m.QMessageBox.No, m.QMessageBox.Yes):
                with patch.object(m.QMessageBox, "question", return_value=answer):
                    window.export_settings_to_file()
                result = json.loads(dest.read_text(encoding="utf-8"))
                if answer == m.QMessageBox.No:
                    self.assertNotIn(PRIVATE, str(result))
                else:
                    self.assertEqual((result["proxy"], result["custom_url"]), (proxy, url))
        window.close()

    def test_connection_diagnostics_allowlisted(self):
        net = Net([FakeResp(400, {PRIVATE: 3, "status": PRIVATE, "data": {PRIVATE: 7}})])
        with net:
            result = m.run_connection_test(2, "app", "secret", "", "")
        self.assertNotIn(PRIVATE, str(result))

    def test_no_proxy_mutation_during_real_worker(self):
        window = m.GeminiApp(m.QSettings(str(self.root / "settings.ini"), m.QSettings.IniFormat))
        window.engine_combo.setCurrentIndex(2)
        window.api_key_input.setText("app")
        window.secret_code_input.setText("secret")
        window.proxy_input.setText("localhost:9876")
        window.current_image_paths = self.images
        net = Net([FakeResp(200, {"data": {"markdown": "READABLE"}})])
        with patch.dict(os.environ, {"http_proxy": "http://localhost:5010"}), net:
            window.start_request()
            self.assertTrue(wait_until(lambda: not window._job_running))
            self.assertEqual(os.environ["http_proxy"], "http://localhost:5010")
            self.assertEqual(net.kwargs["post"][0]["proxies"]["https"], "http://localhost:9876")
            self.assertIn("READABLE", window.response_output.toPlainText())
        window.close()

    def test_save_failures_during_cancel(self):
        w = make_worker(make_images(str(self.root), 2))
        original = w.send_textin_request
        def cancel(*args):
            result = original(*args)
            (self.root / "scan0_Textin.md").mkdir()
            w.cancel()
            return result
        w.send_textin_request = cancel
        w.run()
        self.assertEqual(w.events["outcome"], ["cancelled"])
        self.assertNotIn("were saved", str(w.events["status"]))
        self.assertIn("could not be saved", str(w.events["status"]))

    def test_concurrent_file_creation_cannot_overwrite(self):
        w = make_worker(self.images, autosave_docx=True)
        base = w._reserve_base(str(self.root / "race"))
        w._set_group(base, "new", "race")
        for ext in ("md", "docx"):
            (self.root / ("race." + ext)).write_bytes(b"original")
        issues = []
        w._autosave_group(issues)
        for ext in ("md", "docx"):
            self.assertEqual((self.root / ("race." + ext)).read_bytes(), b"original")
        self.assertEqual(issues, [])
        self.assertEqual((self.root / "race_2.md").read_text(), "new")
        self.assertTrue(zipfile.is_zipfile(self.root / "race_2.docx"))

    def test_stop_and_close_recovers_after_write_failure(self):
        window = m.GeminiApp(m.QSettings(str(self.root / "settings.ini"), m.QSettings.IniFormat))
        window.show()
        window.engine_combo.setCurrentIndex(2)
        window.api_key_input.setText("app")
        window.secret_code_input.setText("secret")
        window.current_image_paths = make_images(str(self.root), 2)
        started, release = threading.Event(), threading.Event()
        def post(*args, **kwargs):
            started.set()
            release.wait(5)
            return FakeResp(200, {"data": {"markdown": "RECOVER"}})
        with patch.object(m.requests, "post", side_effect=post), \
                patch.object(m.QMessageBox, "question", return_value=m.QMessageBox.Yes), \
                patch.object(m.QMessageBox, "warning", return_value=m.QMessageBox.Cancel):
            window.start_request()
            self.assertTrue(wait_until(started.is_set))
            (self.root / "scan0_Textin.md").mkdir()
            window.close()
            release.set()
            self.assertTrue(wait_until(lambda: not window._job_running))
            m.QApplication.processEvents()
            self.assertTrue(window.isVisible())
            window.close()
            self.assertTrue(window.isVisible())
            window.clear_all_inputs()
            self.assertIn("RECOVER", window.response_output.toPlainText())
        dest = self.root / "recovered.md"
        with patch.object(m.QMessageBox, "warning", return_value=m.QMessageBox.Save), \
                patch.object(m.QFileDialog, "getSaveFileName", return_value=(str(dest), "Markdown - plain (*.md)")):
            window.close()
        self.assertFalse(window.isVisible())
        self.assertIn("RECOVER", dest.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
