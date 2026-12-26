# OCRAIHub (Multi-Engine AI OCR)

![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)
![Python](https://img.shields.io/badge/python-3.12-green.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

[中文文档](README_CN.md)  &  [تعريف باللغة العربية](README_AR.md)

**OCRAIHub** is a powerful, multi-engine Desktop GUI application designed to extract highly accurate text, markdown tables, math formulas, and charts from images and PDFs. It leverages the world's most advanced Vision-Language Models (VLMs) to provide perfect document digitization.

Currently supports **Google Gemini**, **Baidu PaddleOCR-VL (1.6)**, **TextIn (v1 xparse)**, and **MinerU (vlm)**.

---

## Version 3.3.0-rc.8

* Select **English**, **العربية** or **简体中文** next to Appearance while idle. The choice is remembered. Prompts, recognized text, existing logs and Arabic right-to-left export stay unchanged.
* Gemini defaults to `gemini-3.5-flash-lite`. Other choices are `gemini-3.1-flash-lite` and `gemini-3.8-flash`. Check [Google's pricing](https://aistudio.google.com/docs/pricing) before running a job. Test Connection checks the selected model's metadata. Run a small image separately to verify OCR.
* Settings now use model IDs. If an old model is unavailable at import, select a replacement. Automatic saves try a numbered name when a file already exists. If saving fails, use Save to recover your results. Check Issues for missing or incomplete batches before using the output.

## ✨ Key Features

*   **🤖 Multi-Engine Support:** Seamlessly switch between Google Gemini API and Baidu AI Studio PaddleOCR endpoints.
*   **📊 Smart Markdown Formatting:** Perfectly reconstructs document layouts, including headers, paragraphs, complex tables, and LaTeX math formulas.
*   **📄 Native PDF & Page Slicing:** 
    *   *Local Mode:* Rasterize PDFs locally using PyMuPDF, with advanced image pre-processing (Otsu Binarization & Morphological Denoising).
    *   *Native Mode (Baidu, TextIn, MinerU):* Send the PDF directly to the engine. A selected page range is respected: only those pages are cut out locally and uploaded.
*   **🖼️ Auto-Download Figures:** Automatically detects, crops, and downloads charts, figures, and inline images from your documents into a local folder.
*   **✂️ Auto-Column Slicing:** Intelligently splits multi-column documents (like dictionaries or academic papers) to prevent text-mixing.
*   **💾 Auto-Save & Batch Processing:** Process folders of 100+ images or massive PDF books automatically with rate-limit handling. Results are auto-saved as `.md` (and optionally `.docx`) next to your source files, and a re-run is saved under a new name (`_2`, `_3`, ...) instead of overwriting earlier results.
*   **🎨 Light, Dark or System appearance:** pick it in the footer (System follows your operating system); the choice is remembered. The window is organized as Engine → Files → Options with Start/Stop always visible, and the settings column scrolls on small windows.
*   **📝 Word export with correct Arabic/RTL layout:** Save or auto-save a `.docx` where each paragraph gets its own direction (right-to-left for Arabic, left-to-right for English), plus an RTL-aware Markdown option and a *Copy for Word* button.

---

## Screenshots
<img width="3360" height="1898" alt="Gemini OCR" src="https://github.com/user-attachments/assets/a23e11f7-9404-4306-a695-c040ee04e366" />
<img width="3360" height="1896" alt="Baidu VL 1 15" src="https://github.com/user-attachments/assets/e7efe9cb-d31a-447d-b370-c421121b92c9" />

---
## 🚀 Installation

### 1. Install Dependencies
Developed and tested with Python 3.12. Run the following command:
```bash
pip install -r requirements.txt
```

### 2. Run the Application
```bash
python OCRAIHub.py
```

---

## ⚙️ API Configuration

### Google Gemini
1. Get your free API key from [Google AI Studio](https://aistudio.google.com/app/apikey).
2. Paste the Key into the app, select your preferred model (e.g., `gemini-3.5-flash-lite`), and type your extraction prompt.

### Baidu PaddleOCR-VL
1. Go to [Baidu AI Studio](https://aistudio.baidu.com/) and deploy the `PaddleOCR-VL` model.
2. Copy your **Token** and your **Custom API URL** (e.g., `https://aistudio.baidu.com/serving/online/xxxx?xxxx`).

### TextIn
1. Obtain your `App ID` and `Secret Code` from [TextIn](https://www.textin.com/).
2. Paste both credentials into the app.

### MinerU
1. Get your API Token from [MinerU](https://mineru.net/).
2. Paste your token into the app.

---

## 🛡️ Reliability & Safety Behavior

*   **Settings.** Choosing No omits API keys, secret codes, authenticated proxy and endpoint URLs, and URLs with queries or fragments. Choosing Yes stores them in plain text. Review prompts, file paths and custom URL paths before sharing settings or logs.
*   **Saving.** The app attempts to save completed batches after Stop or an error. Automatic Markdown and Word saves preserve existing files. On Linux and macOS they need a filesystem supporting hard links. If autosave fails, use Save to recover the combined results to a writable location. CSV exports only tables.
*   **Closing during OCR.** Confirming Stop waits for the current request to end. A save failure keeps the results window open. Closing, clearing or starting another run then prompts you to save, cancel or discard.
*   **Baidu and MinerU.** Baidu makes at most three submission attempts per item. It retries a connection timeout, HTTP 429 or an unambiguous queue-full response. Conflicting job information and uncertain outcomes stop automatic submission. Check the provider dashboard before retrying. MinerU may retry batch creation before any upload. It checks the existing batch after an uncertain upload.
*   **Gemini and TextIn.** The app does not automatically replay ambiguous requests. TextIn retries connection timeouts up to three total attempts. Empty results and invalid replies are reported as issues. Each job uses its own proxy configuration. System proxy settings may still apply.
*   **Waiting limits:** Waiting for a job is limited to 10 minutes, and to 90 seconds without a valid status answer. These are elapsed-time checks between network operations and received data, combined with socket inactivity timeouts; they are not a strict wall-clock guarantee.
*   **Downloaded data is untrusted:** Figure names are sanitized so they cannot leave the output folder, symlinks are not followed, existing files are never overwritten, and downloads and ZIP archives have size and entry limits (for example 50 MB per figure and 5,000 archive entries). On Windows the symlink protection checks before writing and is less strict than on macOS/Linux.
*   **Known limitations:** *Stop* cannot interrupt a network call that is already waiting; in Local mode all selected PDF pages are rendered into memory before sending; the Baidu task selector is hidden because the choice is not sent to the service. The automated tests use mocked providers, so live behavior ultimately depends on each provider.

---

## 🧪 Running the Tests

```bash
export QT_QPA_PLATFORM=offscreen      # Windows PowerShell: $env:QT_QPA_PLATFORM="offscreen"
python tests/test_rtl_export.py
python tests/test_regressions.py
python tests/test_network_and_figures.py
python tests/test_gui_v33.py
python tests/test_rc6.py
python tests/test_i18n.py
python tests/test_rc7.py
python OCRAIHub.py --check-locales
```
No network access or API keys are needed. The same seven scripts run in CI, and a build is only produced when all of them pass.

---

## 🙏 Acknowledgments

This tool would not be possible without the incredible work of the open-source and AI communities:
*   Special thanks to [Gemini-OCR-Arabic](https://github.com/the-cataloger/Gemini-OCR-Arabic) by the-cataloger, which served as the foundational fork and inspiration for the early versions of this tool.
*   [Google Gemini](https://deepmind.google/technologies/gemini/) for their cutting-edge multimodal VLM APIs.
*   [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) by Baidu for their industry-leading layout detection and document parsing models.
*   [TextIn](https://www.textin.com/) for their high-precision document parsing engine.
*   [MinerU](https://github.com/opendatalab/MinerU) by OpenDataLab for their state-of-the-art PDF extraction.
*   [PyMuPDF (Fitz)](https://github.com/pymupdf/PyMuPDF) for lightning-fast local PDF rasterization.
*	[PySide6](https://doc.qt.io/qtforpython-6/) for the robust GUI framework.

---

## 📝 Citation

If you use this tool in your research or project, please consider citing it:

```bibtex
@software{Nasr_OCRAIHub_2026,
  author = {Nasr, Shawky},
  title = {OCRAIHub: Multi-Engine AI Document Parsing Tool},
  year = {2026},
  publisher = {GitHub},
  url = {https://github.com/shawkynasr/OCRAIHub}
}
```
## 📜 License
This project is licensed under the **GNU General Public License v3.0** - see the [LICENSE](LICENSE) file for details.

---
