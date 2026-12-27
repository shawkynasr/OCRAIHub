"""Offline end-to-end regressions for OCRAIHub 3.3.0."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import i18n
import OCRAIHub as m
from test_gui_v33 import wait_until
from test_network_and_figures import FakeResp, Net, make_pdf, provider_worker
from test_regressions import make_images, make_worker

TEXT = "测试 · مرحبا · English"
GOOD = FakeResp(200, {"code": 200, "data": {"markdown": TEXT}})
BAD = FakeResp(401, {"message": "PRIVATE_BODY"})


class Candidate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prefs = m.QSettings(str(self.root / "settings.ini"), m.QSettings.IniFormat)
        self.images = make_images(tmp.name, 1)
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")

    def window(self):
        win = m.GeminiApp(self.prefs)
        self.addCleanup(win.hide)
        return win

    def test_live_switch_preserves_state(self):
        w = self.window()
        w.current_image_paths = self.images
        w.current_file_paths = ["字典.pdf", "نص.pdf"]
        w.model_combo.setCurrentIndex(2)
        w.api_key_input.setText("private")
        w.prompt_input.setPlainText("<b>untouched</b>")
        w.handle_partial_response(TEXT)
        w._mark_unsaved()
        w._set_connection_state("verified")
        w.edit_connection_button.setChecked(True)
        w.theme_combo.setCurrentIndex(2)
        w.language_combo.setCurrentIndex(1)
        self.assertEqual(w.send_button.text(), "开始识别")
        self.assertEqual(w.image_path_display.text(), "1 张图片")
        self.assertEqual(w.pdf_path_display.text(), "2 个 PDF 文件")
        self.assertEqual(w.model_combo.currentIndex(), 2)
        self.assertEqual(w._connection_state, "verified")
        self.assertTrue(w.edit_connection_button.isChecked())
        self.assertTrue(w._unsaved_results)
        self.assertEqual(w.current_image_paths, self.images)
        self.assertEqual(w.api_key_input.text(), "private")
        self.assertEqual(w.theme_combo.currentIndex(), 2)
        self.assertEqual(w.prompt_input.toPlainText(), "<b>untouched</b>")
        self.assertEqual(w.response_output.toPlainText(), TEXT)
        w.language_combo.setCurrentIndex(0)
        self.assertEqual(w.send_button.text(), "Start OCR")
        self.assertTrue(w._unsaved_results)

    def test_saved_language_and_theme(self):
        w = self.window()
        w.language_combo.setCurrentIndex(1)
        w.theme_combo.setCurrentIndex(1)
        w.close()
        after = self.window()
        self.assertEqual(after.theme_combo.currentText(), "外观：浅色")
        self.assertEqual(after.language_combo.currentData(), "zh")
        self.assertEqual(after.stop_button.text(), "停止")

    def test_disabled_while_running(self):
        w = self.window()
        w._set_running_ui(True)
        self.assertFalse(w.language_combo.isEnabled())
        w.language_combo.setCurrentIndex(1)
        self.assertEqual(i18n.current_language(), "en")
        self.assertEqual(w.language_combo.currentIndex(), 0)
        w._set_running_ui(False)
        self.assertTrue(w.language_combo.isEnabled())

    def test_language_variants_and_invalid_catalog(self):
        for code in ["zh", "zh_CN", "zh-Hans", "zh-CN"]:
            i18n.set_language(code)
            self.assertEqual(i18n.tr_count("count.images", 1), "1 张图片")
        (self.root / "en.json").write_text('{"hello":"Hello {name}"}', encoding="utf-8")
        t = i18n.Translator(self.root)
        t.strict = False
        t.set_language("zh")
        self.assertEqual(t.lang, "en")
        for broken in ("{", "null", "[]", '{"hello":"{wrong}"}', '{"hello":55}', '{"hello":"  "}'):
            (self.root / "zh.json").write_text(broken, encoding="utf-8")
            t.set_language("zh")
            self.assertEqual(t.tr("hello", name="test"), "Hello test")

    def test_selected_model_probe_and_invalidation(self):
        w = self.window()
        w.api_key_input.setText("PRIVATE_KEY")
        w.model_combo.setCurrentIndex(2)
        model = w.model_combo.currentText()
        net = Net(get=[FakeResp(200, {"name": "models/" + model})])
        with net:
            w.test_connection()
            self.assertTrue(wait_until(lambda: not w._test_running))
        self.assertTrue(net.gets[0].endswith("/models/" + model))
        self.assertNotIn("PRIVATE_KEY", net.gets[0])
        self.assertEqual(w._connection_state, "verified")
        w.model_combo.setCurrentIndex(0)
        self.assertEqual(w._connection_state, "configured")

    def test_change_model_then_back_ignores_stale_test(self):
        w = self.window()
        w.api_key_input.setText("abc")
        gate = threading.Event()
        reply = FakeResp(200, {"name": "models/" + m.GEMINI_MODELS[0]})
        def get(*args, **kwargs):
            gate.wait(3)
            return reply
        with patch.object(m.requests, "get", side_effect=get):
            w.test_connection()
            self.assertFalse(w.language_combo.isEnabled())
            w.model_combo.setCurrentIndex(1)
            w.model_combo.setCurrentIndex(0)
            gate.set()
            self.assertTrue(wait_until(lambda: not w._test_running))
        self.assertTrue(w.language_combo.isEnabled())
        self.assertEqual(w._connection_state, "configured")
        self.assertIn("ignored", w.log_output.toPlainText())

    def test_probe_rejects_mismatch_and_wrong_method(self):
        for reply in ({"name":"models/other"}, {"name":"models/" + m.GEMINI_MODELS[0],
                                               "supportedGenerationMethods":["embedContent"]}):
            with Net(get=[FakeResp(200, reply)]):
                self.assertEqual(m.run_connection_test(0, "key", "", "", "")[0], "failed")

    def test_settings_roundtrip_and_obsolete_model(self):
        w = self.window()
        w.model_combo.setCurrentIndex(2)
        data = self.root / "设置.json"
        with patch.object(m.QFileDialog, "getSaveFileName", return_value=(str(data), "")), \
             patch.object(m.QMessageBox, "question", return_value=m.QMessageBox.No):
            w.export_settings_to_file()
        saved = json.loads(data.read_text(encoding="utf-8"))
        self.assertEqual(saved["model_id"], m.GEMINI_MODELS[2])
        self.assertNotIn("model_index", saved)
        w.model_combo.setCurrentIndex(0)
        with patch.object(m.QFileDialog, "getOpenFileName", return_value=(str(data), "")), \
             patch.object(m.QMessageBox, "warning") as warn:
            w.import_settings_from_file()
            self.assertEqual(w.model_combo.currentIndex(), 2)
            data.write_text('{"model_index":0}', encoding="utf-8")
            w.current_image_paths = self.images
            w.api_key_input.setText("key")
            w.import_settings_from_file()
            warn.assert_called_once()
            self.assertEqual(w.model_combo.currentIndex(), -1)
            self.assertFalse(w.send_button.isEnabled())
            w.model_combo.setCurrentIndex(0)
            self.assertTrue(w.send_button.isEnabled())

    def test_historical_index_mapping(self):
        self.assertEqual(m.imported_model({"model_index":2}), "gemini-3.5-flash-lite")
        self.assertEqual(m.imported_model({"model_index":4}), "gemini-3.1-flash-lite")
        for index in (True, -1, 0, 1, 3, 5, 6, 7, 8, None, "2"):
            self.assertIsNone(m.imported_model({"model_index":index}))

    def test_failed_images_and_pdfs_write_no_documents(self):
        for language in ("en", "zh", "ar"):
            i18n.set_language(language)
            for mode in ("image", "render", "native"):
                w = provider_worker(self.images if mode == "image" else [], engine="Textin",
                                    native_pdf=mode == "native", autosave_docx=True)
                if mode != "image":
                    pdf = str(self.root / "字典.pdf")
                    make_pdf(pdf, 1)
                    w.file_paths = [pdf]
                emitted = []
                w.finished.connect(emitted.append)
                with Net(post=[BAD]):
                    w.run()
                self.assertEqual(emitted, [])
                self.assertEqual(w.events["outcome"], ["completed_with_issues"])
                self.assertNotIn("PRIVATE_BODY", str(w.events))
                self.assertIn("401", str(w.events["issues"]))
                self.assertFalse(list(self.root.glob("*.md")))
                self.assertFalse(list(self.root.glob("*.docx")))

    def test_mixed_success_both_languages_same_document(self):
        for language in ("en", "zh", "ar"):
            i18n.set_language(language)
            root = self.root / language
            root.mkdir()
            w = provider_worker(make_images(str(root), 3), engine="Textin", autosave_docx=True)
            with Net(post=[GOOD, BAD, GOOD]):
                w.run()
            self.assertEqual(next(root.glob("*.md")).read_text(encoding="utf-8"), (TEXT + "\n\n") * 2)
            with zipfile.ZipFile(next(root.glob("*.docx"))) as archive:
                xml = archive.read("word/document.xml").decode()
                self.assertIn("测试", xml)
                self.assertNotIn("401", xml)
            self.assertEqual(len(w.events["issues"][0]), 1)
            if language == "zh":
                self.assertIn("已跳过", str(w.events["issues"]))

    def test_last_batch_cancel_and_save_error(self):
        w = make_worker(self.images)
        def cancel(*args):
            w.cancel()
            return TEXT
        w._submit_item = cancel
        with patch.object(m, "_publish_new", side_effect=PermissionError("private")) as save:
            w.run()
        self.assertEqual(save.call_count, 1)
        self.assertEqual(w.events["outcome"], ["cancelled"])
        self.assertIn("could not be saved", str(w.events["status"]))
        self.assertNotIn("were saved", str(w.events["status"]))
        self.assertNotIn("private", str(w.events))

    def test_cancel_after_last_pdf_response(self):
        for mode in (True, False):
            root = self.root / str(mode)
            root.mkdir()
            pdf = str(root / "文档.pdf")
            make_pdf(pdf, 1)
            w = provider_worker(engine="Textin", native_pdf=mode)
            w.file_paths = [pdf]
            w.finished.connect(lambda text: w.cancel())
            with Net(post=[GOOD]):
                w.run()
            self.assertEqual(w.events["outcome"], ["cancelled"])
            self.assertEqual(next(root.glob("*.md")).read_text(encoding="utf-8").strip(), TEXT)

    def test_competing_writers_after_preflight(self):
        w = make_worker(self.images, autosave_docx=True)
        w._set_group(str(self.root / "book"), "![a](book_images/p.png)", "book")
        publish = m._publish_new
        occupied = []
        def collide(path):
            if not occupied:
                Path(path).write_bytes(b"theirs")
                occupied.append(path)
            return publish(path)
        issues = []
        with patch.object(m, "_publish_new", side_effect=collide):
            w._autosave_group(issues)
        self.assertFalse(issues)
        self.assertEqual((self.root / "book.md").read_bytes(), b"theirs")
        self.assertEqual((self.root / "book_2.md").read_text(), "![a](book_images/p.png)")
        self.assertTrue(zipfile.is_zipfile(self.root / "book_2.docx"))

    def test_ui_and_export_contain_only_ocr_text(self):
        w = self.window()
        text = "<b>literal</b>\n--- OCR Result (real text) ---\n" + "-" * 40 + "\n" + TEXT
        w.handle_partial_response(text)
        with patch.object(m.QMessageBox, "warning"):
            w.show_issues_report(["DIAGNOSTIC_ONLY"])
        w.handle_error("DIAGNOSTIC_ONLY")
        self.assertIn("DIAGNOSTIC_ONLY", w.log_output.toPlainText())
        w.language_combo.setCurrentIndex(1)
        self.assertEqual(w.response_output.toPlainText(), text)
        for suffix, key in (("md", "filter.md_plain"), ("txt", "filter.txt"), ("docx", "filter.word")):
            path = self.root / ("测试." + suffix)
            with patch.object(m.QFileDialog, "getSaveFileName", return_value=(str(path), m.tr(key))):
                w.save_results_to_file()
            if suffix == "docx":
                with zipfile.ZipFile(path) as archive:
                    xml = archive.read("word/document.xml")
                    self.assertNotIn(b"DIAGNOSTIC_ONLY", xml)
                    self.assertIn(b"OCR Result", xml)
            else:
                self.assertEqual(path.read_text(encoding="utf-8"), text)
        w.copy_for_word()
        self.assertEqual(m.QApplication.clipboard().text(), text)
        m.QApplication.clipboard().clear()

    def test_gemini_truncation_keeps_partial_text_and_reports_issue(self):
        client = MagicMock()
        result = client.models.generate_content.return_value
        result.candidates = [MagicMock(finish_reason="MAX_TOKENS")]
        result.text = TEXT
        w = provider_worker(self.images, engine="Google Gemini")
        with patch.object(m.genai, "Client", return_value=client):
            w.run()
        self.assertEqual(w.events["outcome"], ["completed_with_issues"])
        self.assertIn("truncated", str(w.events["issues"]))
        self.assertEqual(next(self.root.glob("*.md")).read_text(encoding="utf-8").strip(), TEXT)

    def test_arabic_footer_text_clearance(self):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QStyle, QStyleOptionComboBox
        import theme

        def field(combo):
            option = QStyleOptionComboBox()
            combo.initStyleOption(option)
            return combo.style().subControlRect(
                QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, combo)

        w = self.window()
        w.resize(880, 560)
        w.show()
        m.QApplication.processEvents()
        original = field(w.theme_combo)
        # Exercise the macOS stylesheet rule without replacing Qt's actual platform.
        with patch.object(theme, "sys", SimpleNamespace(platform="darwin")):
            w.language_combo.setCurrentIndex(w.language_combo.findData("ar"))
            for index in range(3):
                w.theme_combo.setCurrentIndex(index)
                m.QApplication.processEvents()
                self.assertEqual(w.theme_combo.height(), w.language_combo.height())
                for combo in (w.theme_combo, w.language_combo):
                    area = field(combo)
                    ink = combo.fontMetrics().tightBoundingRect(combo.currentText())
                    self.assertGreaterEqual(area.height(), max(26, ink.height()))
                    self.assertGreaterEqual(area.width(), ink.width())
                self.assertEqual(field(w.language_combo).top() - field(w.theme_combo).top(), 2)
            w.language_combo.setCurrentIndex(0)
            m.QApplication.processEvents()
            self.assertEqual(field(w.theme_combo), original)

    def test_arabic_roundtrip(self):
        w = self.window()
        w.response_output.setPlainText(TEXT)
        w.prompt_input.setPlainText(TEXT)
        w.language_combo.setCurrentIndex(2)
        self.assertTrue(w.isRightToLeft())
        self.assertTrue(w.api_key_input.isLeftToRight())
        self.assertTrue(w.model_combo.isLeftToRight())
        self.assertEqual(self.prefs.value("language"), "ar")
        self.assertEqual(w.send_button.text(), "بدء استخراج النص")
        w.language_combo.setCurrentIndex(0)
        self.assertTrue(w.isLeftToRight())
        self.assertEqual(w.response_output.toPlainText(), TEXT)
        self.assertEqual(w.prompt_input.toPlainText(), TEXT)

    def test_bilingual_themes_at_minimum_size(self):
        w = self.window()
        w.resize(880, 560)
        w.show()
        for lang in (0, 1, 2):
            w.language_combo.setCurrentIndex(lang)
            for theme in (0, 1, 2):
                w.theme_combo.setCurrentIndex(theme)
                m.QApplication.processEvents()
                self.assertTrue(w.send_button.isVisible() and w.language_combo.isVisible())
                self.assertTrue(w.stop_button.isVisible())
                self.assertEqual(w.scroll_area.horizontalScrollBar().maximum(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
