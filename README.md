# OCRAIHub (Multi-Engine AI OCR)

![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)
![Python](https://img.shields.io/badge/python-3.12-green.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

[中文文档](README_CN.md)  &  [تعريف باللغة العربية](README_AR.md)

**OCRAIHub** is a powerful, multi-engine Desktop GUI application designed to extract highly accurate text, markdown tables, math formulas, and charts from images and PDFs. It leverages the world's most advanced Vision-Language Models (VLMs) to provide perfect document digitization.

Currently supports **Google Gemini (2.5/ 3.7)** , **Baidu PaddleOCR-VL (1.6)**, **TextIn (v1 xparse)**, and **MinerU (vlm)**.

---

## ✨ Key Features

*   **🤖 Multi-Engine Support:** Seamlessly switch between Google Gemini API and Baidu AI Studio PaddleOCR endpoints.
*   **📊 Smart Markdown Formatting:** Perfectly reconstructs document layouts, including headers, paragraphs, complex tables, and LaTeX math formulas.
*   **📄 Native PDF & Page Slicing:** 
    *   *Local Mode:* Rasterize PDFs locally using PyMuPDF, with advanced image pre-processing (Otsu Binarization & Morphological Denoising).
    *   *Native Mode (Baidu, TextIn, MinerU):* Send the PDF directly to the engine. A selected page range is respected: only those pages are cut out locally and uploaded.
*   **🖼️ Auto-Download Figures:** Automatically detects, crops, and downloads charts, figures, and inline images from your documents into a local folder.
*   **✂️ Auto-Column Slicing:** Intelligently splits multi-column documents (like dictionaries or academic papers) to prevent text-mixing.
*   **💾 Auto-Save & Batch Processing:** Process folders of 100+ images or massive PDF books automatically with rate-limit handling. Results are auto-saved as `.md` (and optionally `.docx`) next to your source files, and a re-run is saved under a new name (`_2`, `_3`, ...) instead of overwriting earlier results.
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
2. Paste the Key into the app, select your preferred model (e.g., `gemini-flash-latest`), and type your extraction prompt.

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

*   **Credentials:** Each engine keeps its own API key, so a key typed for one provider is never sent to another. Exported settings leave credentials out unless you explicitly choose to include them (they are then stored as plain text).
*   **Your results are kept:** Pressing *Stop* (or a failure) still saves the batches that already finished. A failed Word export is listed in the issues report.
*   **No duplicate submissions (Baidu and MinerU):** Once Baidu or MinerU has accepted a job, the app never submits it again automatically. If a Baidu submission result is uncertain (a timeout, an HTTP 5xx, or an unexpected answer) the item is **skipped and reported** so you can check the provider's dashboard and run it again yourself. A provider-reported failure is reported, not retried. Only cases that cannot have created a job (HTTP 429, a connection that never opened, Baidu's queue-full code) are retried, a limited number of times. MinerU may retry creating a batch (which only issues upload links) before any file has been uploaded; once a file has been uploaded, a new batch is never created automatically.
*   **Gemini and TextIn:** these engines use a general, limited retry after an error. A request that failed after the provider had already processed it can therefore be sent again, which may count against your quota or cost.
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
```
No network access or API keys are needed. The same three scripts run in CI, and a build is only produced when all of them pass.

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
