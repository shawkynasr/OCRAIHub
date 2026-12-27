import tempfile
from contextlib import contextmanager, suppress
import sys
import os
import requests
import json
import PIL.Image
import PIL.ImageOps
import csv
import io
import pymupdf  # (fitz)
import time
import textwrap
import cv2
import numpy as np
import base64
import zipfile
import re
import threading
from urllib.parse import quote, unquote, urlsplit

# --- GOOGLE GENAI SDK IMPORTS ---
from google import genai
from google.genai import types

from PySide6.QtCore import (
    Qt, QObject, QThread, Signal, Slot, QDateTime, QTimer, QSettings
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QTextEdit, QPushButton, QFileDialog,
    QStatusBar, QFrame, QSizePolicy, QComboBox,
    QDialog, QCheckBox, QSpinBox, QDoubleSpinBox, QMessageBox,
    QScrollArea, QGroupBox, QProgressBar
)
from PySide6.QtGui import QPixmap

# --- RTL / Word export helpers (rtl_export.py, same folder) ---
from rtl_export import (
    export_docx, markdown_to_html, prepare_markdown,
    markdown_tables_for_csv
)
from PySide6.QtCore import QMimeData
from theme import ThemeManager, MODES as THEME_MODES
from pathlib import Path
from PySide6.QtGui import QIcon
from i18n import tr, tr_count, set_language, current_language
from PySide6.QtCore import QTranslator, QLibraryInfo, QUrl, QSignalBlocker
from PySide6.QtGui import QDesktopServices, QTextCursor

APP_VERSION = "3.3.0"
GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash")
RC6_MODELS = ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-3.5-flash-lite",
              "gemini-3.1-pro-preview", "gemini-3.1-flash-lite", "gemini-3-flash-preview",
              "gemini-pro-latest", "gemini-flash-latest")
BAIDU_MODEL = "PaddleOCR-VL-1.6"


def imported_model(data):
    """Decode historical indexes against their original ordering, never the new menu."""
    if "model_id" in data:
        return data["model_id"] if data["model_id"] in GEMINI_MODELS else None
    index = data.get("model_index")
    if type(index) is int and 0 <= index < len(RC6_MODELS):
        model = RC6_MODELS[index]
        return model if model in GEMINI_MODELS else None
    return None


# --- (1. Image Preview Dialog) ---
class ElidedLabel(QLabel):
    """A label that shortens its text with "…" instead of forcing the window wider.
    The full text is kept (fullText()) and shown as the tooltip."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)

    def setFullText(self, text):
        self._full = text
        self.setToolTip(text)
        self._elide()

    def fullText(self):
        return self._full

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def _elide(self):
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideRight, max(self.width() - 2, 10)))


def _textin_markdown(reply):
    """Both probes and OCR accept exactly the same v1/legacy schema."""
    if not isinstance(reply, dict):
        return None
    code = reply.get("code", 0)
    if type(code) is not int or code not in (200, 0):
        return None
    for key in ("data", "result"):
        section = reply.get(key)
        if isinstance(section, dict) and "markdown" in section:
            value = section["markdown"]
            return value if isinstance(value, str) else None
    return None


def _textin_reply_ok(reply):
    return _textin_markdown(reply) is not None



_CODE_TOKEN = re.compile(r"-?[0-9]{1,12}|INVALID_ARGUMENT|PERMISSION_DENIED|UNAUTHENTICATED|"
                         r"RESOURCE_EXHAUSTED|NOT_FOUND|INTERNAL|UNAVAILABLE|DEADLINE_EXCEEDED")
_REPLY_FIELDS = frozenset("error code status errorCode error_code message msg data result name markdown "
                          "pages file_urls batch_id jobId state details".split())


def _error_summary(response):
    """What a failed reply says, for diagnostics that are safe to share: provider status/code tokens
    (for example INVALID_ARGUMENT or 401) and the names of the fields it contains. Free-text values
    (messages, descriptions) are left out because they can echo private content."""
    try:
        body = response.json()
    except Exception:
        return tr("probe.no_fields")
    bits = []
    if isinstance(body, dict):
        for key in ("code", "status", "errorCode", "error_code"):
            value = body.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and _CODE_TOKEN.fullmatch(str(value)):
                bits.append(f"{key}={value}")
        err = body.get("error")
        if isinstance(err, dict):
            for key in ("code", "status"):
                value = err.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool) and _CODE_TOKEN.fullmatch(str(value)):
                    bits.append(f"error.{key}={value}")
        bits.append(tr("probe.fields", fields=_reply_shape(body)))
    return f": {'; '.join(bits)}" if bits else tr("probe.no_fields")


_URL_USERINFO = re.compile(r"(\w+://)[^/@\s]+@")
_SECRET_QUERY = re.compile(r"([?&](?:key|api_key|apikey|token|access_token)=)[^&\s'\"]+", re.I)


def _redact(text, secrets=()):
    """Remove credentials from a message: the given secrets, user:password@ inside any URL, and
    key=/token= query parameters."""
    for secret in secrets:
        if secret and len(secret) >= 3:
            text = text.replace(secret, "***")
    text = _URL_USERINFO.sub(r"\1***@", text)
    return _SECRET_QUERY.sub(r"\1***", text)


def _reply_shape(reply):
    """Field names only, e.g. "code, message, data{markdown, pages}" - safe to show in a log or share."""
    if not isinstance(reply, dict):
        return type(reply).__name__
    parts = []
    for key, value in reply.items():
        if key not in _REPLY_FIELDS:
            continue
        if isinstance(value, dict):
            parts.append(f"{key}{{{', '.join(k for k in value if k in _REPLY_FIELDS)}}}")
        else:
            parts.append(str(key))
    return ", ".join(parts)


def _proxy_options(proxy):
    if not proxy:
        return {}
    url = proxy if "://" in proxy else "http://" + proxy
    return {"http": url, "https": url}


def _public_endpoint(value, *, proxy=False):
    """Omit credential-bearing endpoints rather than exporting a different route."""
    if not value:
        return ""
    try:
        parsed = urlsplit(value if "://" in value else "http://" + value)
        if not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
            return ""
        if proxy and parsed.path not in ("", "/"):
            return ""
        return value
    except ValueError:
        return ""


def _job_token(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,255}", value.strip()):
        return value.strip()
    return None


class TruncatedResult(Exception):
    """Carry partial OCR separately from the diagnostic message."""


class Cancelled(Exception):
    """A local Stop request, never inferred from a server message."""


@contextmanager
def _publish_new(path):
    """Stage next to the result, then publish only if the destination is still free."""
    staged = tempfile.NamedTemporaryFile(dir=os.path.dirname(path) or ".", delete=False)
    temp = staged.name
    try:
        with staged as output:
            yield output
            output.flush()
            os.fsync(output.fileno())
        if os.name == "nt":
            os.rename(temp, path)  # Windows rename refuses an existing destination.
        else:
            os.link(temp, path)    # atomic no-replace on POSIX, including symlinks
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)



def run_connection_test(engine_idx, api_key, secret_code, proxy_text, custom_url, model=GEMINI_MODELS[0]):
    """Blocking network check, run in a background thread (it never touches the GUI).
    Returns (state, status_bar_message, log_lines) where state is "verified" or "failed".
    Credentials are removed from everything that is logged, and response bodies are never copied."""
    state, status, lines = _connection_test_steps(engine_idx, api_key, secret_code, proxy_text, custom_url, model)
    secrets = (api_key, secret_code) + _proxy_secrets(proxy_text)
    return state, _redact(status, secrets), [_redact(line, secrets) for line in lines]


def _proxy_secrets(proxy_text):
    """The username and password of an authenticated proxy URL (they must never reach a log)."""
    try:
        parts = urlsplit(proxy_text if "://" in proxy_text else f"http://{proxy_text}")
        return tuple(x for x in (parts.username, parts.password) if x)
    except ValueError:
        return ()


def _connection_test_steps(engine_idx, api_key, secret_code, proxy_text, custom_url, model=GEMINI_MODELS[0]):
    log = []
    proxies = _proxy_options(proxy_text.strip()) if engine_idx != 1 else {}
    if proxies:
        log.append(tr("probe.proxy"))
    try:
        if engine_idx == 0:      # Gemini
            if model not in GEMINI_MODELS:
                return "failed", tr("model.choose"), []
            test_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}"
            response = requests.get(test_url, headers={"x-goog-api-key": api_key}, proxies=proxies, timeout=10, allow_redirects=False)
            if response.status_code != 200:
                log.append(tr("probe.http", status=response.status_code, summary=_error_summary(response)))
                return "failed", tr("probe.api_status", status=response.status_code), log
            try:
                reply = response.json()
            except ValueError:
                reply = None
            if not (isinstance(reply, dict) and reply.get("name") == f"models/{model}"
                    and ("supportedGenerationMethods" not in reply or (
                        isinstance(reply["supportedGenerationMethods"], list)
                        and "generateContent" in reply["supportedGenerationMethods"]))):
                log.append(tr("probe.gemini_invalid", fields=_reply_shape(reply)))
                return "failed", tr("probe.unexpected"), log
            log.append(tr("probe.gemini_ok"))
            return "verified", tr("probe.ok"), log

        if engine_idx == 1:      # Baidu PaddleOCR-VL-1.6
            test_url = custom_url.strip() or "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
            headers = {"Authorization": f"bearer {api_key}"}
            dummy_np = np.ones((150, 400, 3), dtype=np.uint8) * 255
            cv2.putText(dummy_np, "API Test Connection OK", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 2)
            buffer = io.BytesIO()
            PIL.Image.fromarray(dummy_np).save(buffer, format="JPEG")
            data = {"model": BAIDU_MODEL,
                    "optionalPayload": json.dumps({"useDocOrientationClassify": False, "useDocUnwarping": False,
                                                   "useChartRecognition": False})}
            files = {"file": ("test.jpg", buffer.getvalue(), "image/jpeg")}
            response = requests.post(test_url, headers=headers, allow_redirects=False, data=data, files=files, proxies=proxies, timeout=15)
            try:
                res_json = response.json()
            except ValueError:
                res_json = {}
            if not isinstance(res_json, dict):
                res_json = {}
            if response.status_code == 200 and res_json.get("code") == 0:
                log.append(tr("probe.baidu_ok"))
                return "verified", tr("probe.api_ok"), log
            if response.status_code == 200 and res_json.get("code") == 10010 and not res_json.get("data"):
                log.append(tr("probe.baidu_busy"))
                return "verified", tr("probe.queue_full"), log     # the token was accepted
            log.append(tr("probe.error", status=response.status_code, summary=_error_summary(response)))
            return "failed", tr("probe.api_status", status=response.status_code), log

        if engine_idx == 2:      # TextIn v1
            headers = {"x-ti-app-id": api_key, "x-ti-secret-code": secret_code}
            buffer = io.BytesIO()
            PIL.Image.fromarray(np.ones((10, 10, 3), dtype=np.uint8) * 255).save(buffer, format="JPEG")
            files = {"file": ("test.jpg", buffer.getvalue())}
            data = {"config": json.dumps({"capabilities": {"include_table_structure": True}})}
            response = requests.post("https://api.textin.com/api/v1/xparse/parse/sync", headers=headers, allow_redirects=False, files=files,
                                     data=data, proxies=proxies, timeout=15)
            if response.status_code != 200:
                log.append(tr("probe.http", status=response.status_code, summary=_error_summary(response)))
                return "failed", tr("probe.api_status", status=response.status_code), log
            try:
                reply = response.json()
            except ValueError:
                reply = None
            if not _textin_reply_ok(reply):
                log.append(tr("probe.textin_invalid", fields=_reply_shape(reply)))
                return "failed", tr("probe.unexpected"), log
            log.append(tr("probe.textin_ok", fields=_reply_shape(reply)))
            return "verified", tr("probe.ok"), log

        # MinerU
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        data = {"files": [{"name": "test.jpg", "data_id": "test_connection"}], "model_version": "vlm"}
        response = requests.post("https://mineru.net/api/v4/file-urls/batch", headers=headers, allow_redirects=False, json=data,
                                 proxies=proxies, timeout=10)
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if response.status_code == 200 and isinstance(reply, dict) and reply.get("code") == 0:
            log.append(tr("probe.mineru_ok"))
            return "verified", tr("probe.ok"), log
        log.append(tr("probe.http", status=response.status_code, summary=_error_summary(response)))
        return "failed", tr("probe.api_error"), log
    except requests.exceptions.Timeout:
        log.append(tr("probe.timeout_detail"))
        return "failed", tr("probe.timeout"), log
    except Exception as e:
        log.append(tr("probe.failure", error=type(e).__name__))
        return "failed", tr("probe.failed"), log


class _Fetched:
    """A fully downloaded (and size-checked) HTTP response body."""
    def __init__(self, content, headers, status_code):
        self.content, self.headers, self.status_code = content, headers, status_code

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")


class NoRetryError(Exception):
    """A failure that must NOT trigger an automatic retry: a retry would re-upload a
    document the provider may already have accepted (duplicate work, repeated charges),
    or would just repeat a permanent error.
    job_id               provider job / batch id, when one exists
    remote_may_continue  True when the job might still finish on the provider's side"""
    def __init__(self, message, job_id=None, remote_may_continue=False):
        super().__init__(message)
        self.job_id = job_id
        self.remote_may_continue = remote_may_continue


def describe_failure(e):
    """Only our controlled errors may supply display text."""
    if not isinstance(e, NoRetryError):
        return tr("error.request", error=type(e).__name__)
    extra = []
    if e.job_id:
        extra.append(tr("error.job", job=e.job_id))
    if e.remote_may_continue:
        extra.append(tr("error.pending"))
    elif e.job_id:
        extra.append(tr("error.ended"))
    return str(e) + (" [" + "; ".join(extra) + "]" if extra else "")


# Limits for data that arrives from a provider.
MAX_FIGURE_BYTES = 50 * 1024 * 1024
MAX_RESULT_BYTES = 300 * 1024 * 1024      # Baidu result file
MAX_ZIP_BYTES = 500 * 1024 * 1024         # MinerU archive as downloaded
MAX_MD_BYTES = 50 * 1024 * 1024           # Markdown inside the archive
MAX_ZIP_ENTRIES = 5000
MAX_ZIP_TOTAL = 600 * 1024 * 1024         # all figures together, uncompressed
_USE_DIR_FD = all(hasattr(os, n) for n in ("O_NOFOLLOW", "O_DIRECTORY")) \
    and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd


def safe_relpath(name):
    """Turn a provider-supplied file name into a safe relative path with '/' separators,
    or None. Drops drive letters, leading slashes and '.' / '..' components, so a name
    like '../../x.jpg' can never point outside the output folder."""
    if not isinstance(name, str):
        return None
    name = re.sub(r"^[A-Za-z]:", "", name.replace("\\", "/"))
    parts = [p for p in name.split("/") if p not in ("", ".", "..")]
    parts = [re.sub(r'[<>:"|?*\x00-\x1f]', "_", p).strip() for p in parts]
    parts = [p for p in parts if p]
    return "/".join(parts) if parts else None


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)
_MD_IMAGE = re.compile(
    r"(!\[(?:[^\]\\]|\\.)*\]\(\s*)"
    r"(<[^<>\n]*>|(?:\\.|[^\s()\\]|\((?:\\.|[^\s()\\])*\))+)"
    r"((?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?\s*\))")
_MD_IMAGE_REF_FULL = re.compile(r"!\[((?:[^\]\\]|\\.)*)\]\[((?:[^\]\\]|\\.)*)\]")
_MD_IMAGE_REF_SHORT = re.compile(r"!\[((?:[^\]\\]|\\.)+)\](?![(\[])")
_MD_REF_DEF = re.compile(r"^( {0,3}\[((?:[^\]\\]|\\.)+)\]:[ \t]*)(<[^<>\n]*>|\S+)([^\n]*)$", re.M)
_HTML_IMG = re.compile(r"<img\b[^<>]*>", re.I)
_HTML_ATTR = re.compile(r"""(\s+)([^\s"'<>/=]+)(?:(\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'<>=`]+)))?""")


def _split_protected(md):
    """[(text, protected)]: fenced code blocks and inline code spans are protected."""
    pieces, buf, fence = [], [], None
    for line in md.splitlines(keepends=True):
        if fence is None:
            m = _FENCE_OPEN.match(line)
            if m:
                if buf:
                    pieces.append(("".join(buf), False)); buf = []
                fence = m.group(1)
            buf.append(line)
        else:
            buf.append(line)
            if re.match(r"^ {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$", line):
                pieces.append(("".join(buf), True)); buf = []; fence = None
    if buf:
        pieces.append(("".join(buf), fence is not None))
    out = []
    for text, protected in pieces:
        if protected:
            out.append((text, True)); continue
        pos = 0
        for m in _CODE_SPAN.finditer(text):
            if m.start() > pos:
                out.append((text[pos:m.start()], False))
            out.append((m.group(0), True))
            pos = m.end()
        if pos < len(text):
            out.append((text[pos:], False))
    return out


def rewrite_figure_links(md, mapping, folder_name):
    """Point figure references at the saved files: 'imgs/a.jpg' becomes
    '<folder_name>/imgs/a.jpg' (URL-quoted).

    Only image destinations are changed - inline images, reference-style image
    definitions and <img src>. Prose, other attributes, fenced code and inline code are
    left exactly as they were."""
    if not md or not mapping:
        return md
    prefix = quote(folder_name) + "/"
    lookup = {}
    for orig, actual in mapping.items():
        k = orig.replace("\\", "/")
        while k.startswith("./"):
            k = k[2:]
        lookup[k] = actual

    def resolve(dest):
        for cand in (dest, unquote(dest)):
            cand = cand.replace("\\", "/")
            while cand.startswith("./"):
                cand = cand[2:]
            if cand in lookup:
                return prefix + quote(lookup[cand], safe="/")
        return None

    pieces = _split_protected(md)
    plain = "".join(t for t, prot in pieces if not prot)
    labels = set()
    for m in _MD_IMAGE_REF_FULL.finditer(plain):          # ![alt][label]  and the collapsed ![label][]
        labels.add(" ".join((m.group(2) or m.group(1)).lower().split()))
    for m in _MD_IMAGE_REF_SHORT.finditer(plain):         # shortcut ![label]
        labels.add(" ".join(m.group(1).lower().split()))

    def image_sub(m):
        raw = m.group(2)
        inner = raw[1:-1] if raw.startswith("<") else raw
        new = resolve(re.sub(r"\\(.)", r"\1", inner))
        return m.group(1) + new + m.group(3) if new else m.group(0)

    def def_sub(m):
        if " ".join(m.group(2).lower().split()) not in labels:
            return m.group(0)
        raw = m.group(3)
        new = resolve(re.sub(r"\\(.)", r"\1", raw[1:-1] if raw.startswith("<") else raw))
        return m.group(1) + new + m.group(4) if new else m.group(0)

    def attr_sub(m):
        # Attributes are consumed one by one, so a quoted value such as alt="src='a.png'" or a
        # different attribute such as data-src is never mistaken for src.
        if m.group(2).lower() != "src" or m.group(3) is None:
            return m.group(0)
        dq, sq, bare = m.group(4), m.group(5), m.group(6)
        value = dq if dq is not None else (sq if sq is not None else bare)
        new = resolve(value)
        if not new:
            return m.group(0)
        q = '"' if dq is not None else ("'" if sq is not None else "")
        return m.group(1) + m.group(2) + m.group(3) + q + new + q

    def img_tag_sub(t):
        tag = t.group(0)
        head_end = re.match(r"<img\b", tag, re.I).end()
        return tag[:head_end] + _HTML_ATTR.sub(attr_sub, tag[head_end:])

    out = []
    for text, prot in pieces:
        if not prot:
            text = _MD_IMAGE.sub(image_sub, text)
            text = _MD_REF_DEF.sub(def_sub, text)
            text = _HTML_IMG.sub(img_tag_sub, text)
        out.append(text)
    return "".join(out)


def unique_base(base):
    """Return `base`, or `base_2`, `base_3`... so that an earlier run's
    .md / .docx / _images folder is never overwritten."""
    def taken(b):
        return any(os.path.lexists(x) for x in (f"{b}.md", f"{b}.docx", f"{b}_images"))
    if not taken(base):
        return base
    n = 2
    while taken(f"{base}_{n}"):
        n += 1
    return f"{base}_{n}"


class ImagePreviewDialog(QDialog):
    def __init__(self, image_paths, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("preview.title"))
        self.setMinimumSize(600, 500)
        self.setModal(True)
        self.setLayoutDirection(Qt.RightToLeft if current_language() == "ar" else Qt.LeftToRight)
        self.image_paths = image_paths
        self.current_index = 0
        layout = QVBoxLayout(self)
        self.index_label = QLabel()
        self.index_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.index_label)
        self.image_display = QLabel(tr("preview.loading"))
        self.image_display.setAlignment(Qt.AlignCenter)
        self.image_display.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.image_display)
        button_layout = QHBoxLayout()
        self.prev_button = QPushButton(tr("preview.previous"))
        self.next_button = QPushButton(tr("preview.next"))
        button_layout.addWidget(self.prev_button)
        button_layout.addWidget(self.next_button)
        self.close_button = QPushButton(tr("preview.close"))
        button_layout.addWidget(self.close_button)
        layout.addLayout(button_layout)
        self.prev_button.clicked.connect(self.show_previous_image)
        self.next_button.clicked.connect(self.show_next_image)
        self.close_button.clicked.connect(self.accept)
        self.show_image()

    def show_image(self):
        if not self.image_paths:
            self.image_display.setText(tr("preview.none_found"))
            return
        path = self.image_paths[self.current_index]
        pixmap = QPixmap(path)
        scaled_pixmap = pixmap.scaled(self.image_display.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.image_display.setPixmap(scaled_pixmap)
        self.index_label.setText(tr("preview.counter", index=self.current_index + 1, total=len(self.image_paths)))
        self.prev_button.setEnabled(self.current_index > 0)
        self.next_button.setEnabled(self.current_index < len(self.image_paths) - 1)

    def show_previous_image(self):
        if self.current_index > 0:
            self.current_index -= 1
            self.show_image()

    def show_next_image(self):
        if self.current_index < len(self.image_paths) - 1:
            self.current_index += 1
            self.show_image()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_image()

# --- (2. RequestWorker - Handles Gemini, Baidu PaddleOCR, Textin, and MinerU) ---
class RequestWorker(QObject):
    finished = Signal(str)
    error = Signal(str)
    status_update = Signal(str)
    completed_all = Signal()
    progress = Signal(int, int, str)   # batches processed, total batches (0 = unknown), what is being processed
    outcome = Signal(str)   # completed | completed_with_issues | cancelled | failed
    issues_report = Signal(list)
    save_failed = Signal()

    def __init__(self, api_key, model_name, prompt_text, image_paths, file_paths,
                 pdf_dpi=300, image_batch_size=10, delay_seconds=60,
                 process_images_binarization=False, process_images_denoising=False,
                 process_images_resize_factor=1.0,
                 all_pages=True, start_page=1, end_page=1,
                 num_columns=1, engine="Google Gemini", custom_url="", baidu_prompt="ocr",
                 native_pdf=False, download_figures=False, secret_code="",
                 autosave_docx=False, proxy=""):
        super().__init__()
        self.api_key = api_key
        self.secret_code = secret_code
        self.model_name = model_name
        self.prompt_text = prompt_text
        self.image_paths = image_paths if image_paths else[]
        self.file_paths = file_paths if file_paths else[]
        self.PDF_DPI = pdf_dpi
        self.IMAGE_BATCH_SIZE = image_batch_size
        self.FREE_TIER_DELAY = delay_seconds
        self.PROCESS_BINARIZATION = process_images_binarization
        self.PROCESS_DENOISING = process_images_denoising
        self.RESIZE_FACTOR = process_images_resize_factor
        
        self.ALL_PAGES = all_pages
        self.START_PAGE = start_page
        self.END_PAGE = end_page
        self.NUM_COLUMNS = num_columns
        
        self.engine = engine
        self.custom_url = custom_url
        self.baidu_prompt = baidu_prompt
        self.NATIVE_PDF = native_pdf
        self.DOWNLOAD_FIGURES = download_figures
        self.AUTOSAVE_DOCX = autosave_docx
        
        # STOP FLAG
        self._is_cancelled = False
        self.proxies = _proxy_options(proxy) if engine != "Baidu PaddleOCR-VL" else {}
        self._save_failed = False
        self._group = None   # results of the group (images / one PDF) being processed
        self._clock = time.monotonic   # replaceable in tests

    POLL_DEADLINE_S = 600   # how long to wait for one provider job to finish
    POLL_STALL_S = 90       # stop waiting after this long without a valid status response

    def cancel(self):
        """Called by the UI thread to stop processing"""
        self._is_cancelled = True

    def check_cancelled(self):
        """Throws an exception if the user clicked Stop"""
        if self._is_cancelled:
            raise Cancelled("Task manually stopped by user.")

    def sleep_with_check(self, seconds):
        """Sleeps but wakes up every 0.5s to check if the user clicked Stop"""
        iterations = int(seconds * 2)
        for _ in range(iterations):
            self.check_cancelled()
            time.sleep(0.5)

    def split_image_into_columns(self, pil_img):
        self.check_cancelled()
        if self.NUM_COLUMNS <= 1:
            return [pil_img]
            
        self.status_update.emit(tr("image.split", columns=self.NUM_COLUMNS))
        img_np = np.array(pil_img)
        
        if img_np.ndim == 3:
            gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
        else:
            gray = img_np
            
        _, thresh_deskew = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
        coords = np.column_stack(np.where(thresh_deskew > 0))
        angle = 0.0
        if len(coords) > 0:
            angle = cv2.minAreaRect(coords)[-1]
            if angle < -45:
                angle = -(90 + angle)
            else:
                angle = -angle
                
        if -5.0 < angle < 5.0 and abs(angle) > 0.1:
            self.status_update.emit(tr("image.deskew", angle=angle))
            (h, w) = gray.shape[:2]
            center = (w // 2, h // 2)
            M = cv2.getRotationMatrix2D(center, angle, 1.0)
            img_np = cv2.warpAffine(img_np, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            gray = cv2.warpAffine(gray, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

        (h, w) = gray.shape[:2]
        start_y = int(h * 0.15)
        end_y = int(h * 0.85)
        middle_section = gray[start_y:end_y, :]
        
        _, thresh = cv2.threshold(middle_section, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
        
        kernel = np.ones((1, 5), np.uint8)
        dilated = cv2.dilate(thresh, kernel, iterations=2)
        
        proj = np.sum(dilated, axis=0)
        proj_smoothed = np.convolve(proj, np.ones(30)/30, mode='same')
        
        expected_width = w // self.NUM_COLUMNS
        split_x_coords =[]
        
        for i in range(1, self.NUM_COLUMNS):
            expected_split = i * expected_width
            window = int(w * 0.12)
            start_x = max(0, expected_split - window)
            end_x = min(w, expected_split + window)
            
            if start_x < end_x:
                local_min_idx = np.argmin(proj_smoothed[start_x:end_x])
                best_x = start_x + local_min_idx
                split_x_coords.append(best_x)
            else:
                split_x_coords.append(expected_split)
                
        if img_np.ndim == 2:
            rotated_pil = PIL.Image.fromarray(img_np, mode='L')
        else:
            rotated_pil = PIL.Image.fromarray(img_np)
            
        slices =[]
        last_x = 0
        split_x_coords.append(w)
        
        for x in split_x_coords:
            box = (last_x, 0, x, h)
            sliced_img = rotated_pil.crop(box)
            slices.append(sliced_img)
            last_x = x
            
        return slices

    def process_single_image(self, img):
        self.check_cancelled()
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
            
        img_processed = img.copy()

        if self.RESIZE_FACTOR < 1.0:
            new_size = (int(img_processed.width * self.RESIZE_FACTOR),
                        int(img_processed.height * self.RESIZE_FACTOR))
            img_processed = img_processed.resize(new_size, PIL.Image.Resampling.LANCZOS)
            self.status_update.emit(tr("image.resize", percent=self.RESIZE_FACTOR * 100))

        img_np = np.array(img_processed)
        
        if img_np.ndim == 3:
             img_gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
        else:
             img_gray = img_np

        if self.PROCESS_BINARIZATION:
            _, img_thresh = cv2.threshold(img_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            img_np = img_thresh
            self.status_update.emit(tr("image.binary"))
        else:
            img_np = img_gray

        if self.PROCESS_DENOISING and img_np.ndim == 2:
            kernel = np.ones((2, 2), np.uint8)
            img_np = cv2.morphologyEx(img_np, cv2.MORPH_OPEN, kernel, iterations=1)
            img_np = cv2.morphologyEx(img_np, cv2.MORPH_CLOSE, kernel, iterations=1)
            self.status_update.emit(tr("image.denoise"))

        if img_np.ndim == 2:
            return PIL.Image.fromarray(img_np, mode='L')
        else:
            return PIL.Image.fromarray(img_np)
        
    def convert_pdf_to_images(self, pdf_path):
        self.status_update.emit(tr("pdf.convert", dpi=self.PDF_DPI))
        images =[]
        doc = pymupdf.open(pdf_path)
        
        num_pages = len(doc)
        start_index = 0
        end_index = num_pages - 1

        if not self.ALL_PAGES:
            start_index = max(0, self.START_PAGE - 1)
            end_index = min(num_pages - 1, self.END_PAGE - 1)
            
            if start_index > end_index:
                 self.status_update.emit(tr("pdf.invalid_range"))
                 return[]
                 
            self.status_update.emit(tr("pdf.range", start=start_index + 1, end=end_index + 1))
        else:
             self.status_update.emit(tr("pdf.all", pages=num_pages))
        
        for i in range(start_index, end_index + 1):
            self.check_cancelled()
            page = doc[i]
            pix = page.get_pixmap(dpi=self.PDF_DPI)
            img = PIL.Image.frombytes("RGB",[pix.width, pix.height], pix.samples)
            
            img_processed = self.process_single_image(img)
            slices = self.split_image_into_columns(img_processed)
            images.extend(slices)
            
        doc.close()
        self.status_update.emit(tr("pdf.slices", count=len(images)))
        return images

    def _get_with_retries(self, url, what, headers=None, tries=3, timeout=(10, 60),
                          max_bytes=MAX_RESULT_BYTES, max_seconds=300):
        """GET a result file, streaming it with a size and time limit. Transient failures are
        retried on the SAME url (a document is never re-uploaded because a download failed)."""
        last = None
        deadline = self._clock() + max_seconds          # covers connecting, headers, body and all retries
        for attempt in range(1, tries + 1):
            self.check_cancelled()
            left = deadline - self._clock()
            if left <= 0:
                break
            resp = None
            try:
                resp = requests.get(url, headers=headers, proxies=self.proxies, stream=True,
                                    timeout=(min(timeout[0], left), min(timeout[1], left)))
                resp.raise_for_status()
                declared = str(resp.headers.get("Content-Length", ""))
                if declared.isdigit() and int(declared) > max_bytes:
                    raise NoRetryError(tr("download.too_large", what=what, size=int(declared) // (1024 * 1024), limit=max_bytes // (1024 * 1024)))
                chunks, total = [], 0
                for chunk in resp.iter_content(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise NoRetryError(tr("download.exceeds", what=what, limit=max_bytes // (1024 * 1024)))
                    if self._clock() > deadline:
                        raise requests.Timeout(f"{what} download exceeded {max_seconds} s")
                    chunks.append(chunk)
                return _Fetched(b"".join(chunks), resp.headers, resp.status_code)
            except NoRetryError:
                raise
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if 400 <= code < 500:
                    raise NoRetryError(tr("download.http", what=what, code=code))
                last = e
            except requests.RequestException as e:
                last = e
            finally:
                if resp is not None:
                    try: resp.close()
                    except Exception: pass
            if attempt < tries:
                self.sleep_with_check(2 * attempt)
        raise NoRetryError(tr("download.timeout", what=what, seconds=max_seconds, tries=tries, error=type(last).__name__ if last else tr("download.limit")))

    def _save_figure(self, folder, rel_name, data):
        """Save one figure inside `folder`; returns the relative path actually used, or None.
        Unsafe names are sanitized, symlinks are never followed, nothing is overwritten
        (a different file with the same name gets a _2, _3 suffix)."""
        rel = safe_relpath(rel_name)
        if not rel:
            return None
        parts = rel.split("/")
        os.makedirs(folder, exist_ok=True)
        try:
            if _USE_DIR_FD:
                return self._save_figure_posix(folder, parts, data)
            return self._save_figure_portable(folder, parts, data)
        except OSError:
            return None

    def _save_figure_posix(self, folder, parts, data):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        opened = [os.open(folder, dir_flags)]          # fails if the folder itself is a symlink
        try:
            for comp in parts[:-1]:
                try:
                    os.mkdir(comp, 0o777, dir_fd=opened[-1])
                except FileExistsError:
                    pass
                opened.append(os.open(comp, dir_flags, dir_fd=opened[-1]))   # fails on a symlink
            stem, ext = os.path.splitext(parts[-1])
            name, n = parts[-1], 1
            while True:
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=opened[-1])
                except FileExistsError:
                    try:
                        rfd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=opened[-1])
                        with os.fdopen(rfd, "rb") as f:
                            same = f.read(len(data) + 1) == data
                    except OSError:
                        same = False
                    if same:
                        return "/".join(parts[:-1] + [name])
                    n += 1
                    name = f"{stem}_{n}{ext}"
                    continue
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                return "/".join(parts[:-1] + [name])
        finally:
            for fd in opened:
                try: os.close(fd)
                except OSError: pass

    def _save_figure_portable(self, folder, parts, data):
        """Fallback where directory file descriptors are unavailable (Windows)."""
        root = os.path.realpath(folder)
        if os.path.islink(folder):
            return None
        cur = root
        for comp in parts[:-1]:
            cur = os.path.join(cur, comp)
            if os.path.islink(cur):
                return None
            os.makedirs(cur, exist_ok=True)
            if os.path.commonpath([root, os.path.realpath(cur)]) != root:
                return None
        stem, ext = os.path.splitext(parts[-1])
        name, n = parts[-1], 1
        while True:
            target = os.path.join(cur, name)
            if os.path.islink(target):
                return None
            try:
                with open(target, "xb") as f:
                    f.write(data)
                return "/".join(parts[:-1] + [name])
            except FileExistsError:
                try:
                    with open(target, "rb") as f:
                        same = f.read(len(data) + 1) == data
                except OSError:
                    same = False
                if same:
                    return "/".join(parts[:-1] + [name])
                n += 1
                name = f"{stem}_{n}{ext}"

    def download_extracted_images(self, image_list, save_base_name):
        """Downloads figures; returns {name given by the provider: relative path saved}."""
        self.check_cancelled()
        mapping = {}
        if not image_list:
            return mapping

        folder_path = f"{save_base_name}_images"
        os.makedirs(folder_path, exist_ok=True)
        
        # Convert dictionary or list into a unified list of (name, url) tuples
        items = []
        if isinstance(image_list, dict):
            items = list(image_list.items())
        elif isinstance(image_list, list):
            for idx, item in enumerate(image_list):
                if isinstance(item, dict):
                    name = item.get("imageName", f"img_{idx}.jpg")
                    url = item.get("imageUrl", "")
                    items.append((name, url))
                elif isinstance(item, str):
                    items.append((f"img_{idx}.jpg", item))

        for img_name, img_url in items:
            if not img_url:
                continue
            try:
                self.status_update.emit(tr("figure.download"))
                resp = self._get_with_retries(img_url, tr("figure.name", name=img_name), timeout=(10, 30),
                                              max_bytes=MAX_FIGURE_BYTES, max_seconds=60)
                ctype = resp.headers.get("Content-Type", "").lower()
                if ctype.startswith(("text/", "application/json", "application/xml")):
                    raise Exception(f"the server returned {ctype}, not an image")
                actual = self._save_figure(folder_path, img_name, resp.content)
                if actual is None:
                    raise Exception("unusable file name")
                mapping[img_name] = actual
            except Exception as e:
                if isinstance(e, Cancelled):
                    raise
                self.status_update.emit(tr("figure.failed", error=type(e).__name__))
        return mapping

    def _native_pdf_bytes(self, pdf_path):
        """The PDF to upload in Native mode. When a page range is selected, only those
        pages are uploaded (cut locally); otherwise the file is sent unchanged."""
        with open(pdf_path, "rb") as f:
            whole = f.read()
        if self.ALL_PAGES:
            return whole
        doc = pymupdf.open(pdf_path)
        try:
            n = len(doc)
            start = max(0, self.START_PAGE - 1)
            end = min(n - 1, self.END_PAGE - 1)
            if start > end:
                raise Exception(f"Page range {self.START_PAGE}-{self.END_PAGE} is outside this PDF ({n} pages).")
            if start == 0 and end == n - 1:
                return whole
            part = pymupdf.open()
            try:
                part.insert_pdf(doc, from_page=start, to_page=end)
                data = part.tobytes(garbage=3, deflate=True)
            finally:
                part.close()
            self.status_update.emit(tr("pdf.native_range", start=start + 1, end=end + 1, total=n))
            return data
        finally:
            doc.close()

    def _reserve_base(self, base):
        """Pick output names that do not collide with an earlier run, and start a new result group."""
        new_base = unique_base(base)
        if new_base != base:
            self.status_update.emit(tr("save.renamed", name=os.path.basename(new_base)))
        self._group = None
        return new_base

    def _set_group(self, base, text, label):
        self._group = {"base": base, "text": text, "label": label, "saved": set(), "failed": set()}

    def _autosave_group(self, issues_found):
        """Commit each format independently. A failed write never marks it saved."""
        g = self._group
        if not g or not g["text"].strip():
            return
        formats = [("md", "Markdown")]
        if self.AUTOSAVE_DOCX:
            formats.append(("docx", "Word"))
        # Recheck both names together. Keep the original figure directory: links
        # in Markdown already point to it, relative to this same parent.
        if not g["saved"] and any(os.path.lexists(f"{g['base']}.{ext}") and
                                  not os.path.isdir(f"{g['base']}.{ext}") for ext, _ in formats):
            g["base"] = unique_base(g["base"])
        for ext, name in formats:
            if ext in g["saved"] or ext in g["failed"]:
                continue
            path = f"{g['base']}.{ext}"
            try:
                for attempt in range(32):
                    try:
                        with _publish_new(path) as output:
                            if ext == "md":
                                output.write(g["text"].encode("utf-8"))
                            else:
                                export_docx(g["text"], output, tidy_punctuation=True)
                        break
                    except FileExistsError:
                        if os.path.isdir(path) or attempt == 31:
                            raise
                        # A competing writer appeared after the check. Never replace
                        # their file or rename a sibling that was already published.
                        g["base"] = unique_base(g["base"])
                        path = f"{g['base']}.{ext}"
            except Exception as exc:
                g["failed"].add(ext)
                self._save_failed = True
                self.save_failed.emit()
                reason = tr("save.exists") if isinstance(exc, FileExistsError) else type(exc).__name__
                issue = tr("save.failed", label=g['label'], format=name, reason=reason)
                issues_found.append(issue)
                self.status_update.emit(tr("worker.issue", issue=issue))
            else:
                g["saved"].add(ext)
                self.status_update.emit(tr("save.success", format=name, path=path))

    def parse_paddle_response(self, data, save_base_name=None):
        self.check_cancelled()
        if "result" in data and "layoutParsingResults" in data["result"]:
            results = data["result"]["layoutParsingResults"]
            extracted =[]
            for res in results:
                page_md = None
                figure_map = {}
                if "markdown" in res:
                    if "text" in res["markdown"]:
                        page_md = res["markdown"]["text"]
                    
                    if self.DOWNLOAD_FIGURES and "images" in res["markdown"] and save_base_name:
                        image_urls = res["markdown"]["images"]
                        if image_urls:
                            figure_map.update(self.download_extracted_images(image_urls, save_base_name))
                
                if self.DOWNLOAD_FIGURES and "outputImages" in res and save_base_name:
                    out_images = res["outputImages"]
                    if out_images:
                         figure_map.update(self.download_extracted_images(out_images, save_base_name))
                
                if page_md is not None:
                    extracted.append(rewrite_figure_links(
                        page_md, figure_map, os.path.basename(save_base_name) + "_images"))
                            
            if extracted:
                return "\n\n".join(extracted)

        extracted_lines =[]
        def extract_text(obj):
            if isinstance(obj, dict):
                if 'words_result' in obj:
                    for item in obj['words_result']:
                        if isinstance(item, dict) and 'words' in item:
                            extracted_lines.append(str(item['words']))
                    return
                if 'text' in obj: extracted_lines.append(str(obj['text']))
                if 'words' in obj: extracted_lines.append(str(obj['words']))
                for k, v in obj.items(): extract_text(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, list) and len(item) == 2 and isinstance(item[1], list) and len(item[1]) > 0:
                        if isinstance(item[1][0], str):
                            extracted_lines.append(item[1][0])
                            continue
                    extract_text(item)

        extract_text(data)
        if extracted_lines:
            return "\n".join(extracted_lines)
            
        raise ValueError("Unrecognized Baidu result")

    def parse_textin_response(self, response_json):
        text = _textin_markdown(response_json)
        if text is None:
            raise NoRetryError(tr("textin.invalid"))
        return text

    def _extract_mineru_markdown(self, obj):
        found =[]
        if isinstance(obj, dict):
            if "markdown_content" in obj and isinstance(obj["markdown_content"], str) and obj["markdown_content"].strip():
                found.append(obj["markdown_content"])
            else:
                for v in obj.values():
                    found.extend(self._extract_mineru_markdown(v))
        elif isinstance(obj, list):
            for item in obj:
                found.extend(self._extract_mineru_markdown(item))
        return found

    def _read_zip_member(self, zf, info, limit):
        """Read one archive member, capping the bytes actually decompressed (not just the declared size)."""
        chunks, total = [], 0
        with zf.open(info) as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise NoRetryError(tr("mineru.member", limit=limit // (1024 * 1024)))
                chunks.append(chunk)
        return b"".join(chunks)

    def fetch_mineru_result(self, zip_url, save_base_name):
        self.check_cancelled()
        self.status_update.emit(tr("mineru.download"))
        try:
            data = self._get_with_retries(zip_url, tr("mineru.archive"), timeout=(10, 180),
                                          max_bytes=MAX_ZIP_BYTES, max_seconds=600).content
        except NoRetryError as e:
            raise NoRetryError(tr("mineru.ended", error=e))
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise NoRetryError(tr("mineru.entries", count=len(infos), limit=MAX_ZIP_ENTRIES))
            md_content = ""
            for info in infos:
                if info.filename.endswith(".md"):
                    if info.file_size > MAX_MD_BYTES:
                        raise NoRetryError(tr("mineru.markdown", limit=MAX_MD_BYTES // (1024 * 1024)))
                    md_content = self._read_zip_member(zf, info, MAX_MD_BYTES).decode("utf-8")
                    break

            if self.DOWNLOAD_FIGURES and save_base_name:
                folder_path = f"{save_base_name}_images"
                os.makedirs(folder_path, exist_ok=True)
                figure_map, total = {}, 0
                for info in infos:
                    if not info.filename.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.svg')):
                        continue
                    if info.file_size > MAX_FIGURE_BYTES or total + info.file_size > MAX_ZIP_TOTAL:
                        self.status_update.emit(tr("figure.skipped"))
                        continue
                    try:
                        blob = self._read_zip_member(zf, info, MAX_FIGURE_BYTES)
                    except NoRetryError as e:
                        self.status_update.emit(tr("figure.warning", error=e))
                        continue
                    total += len(blob)
                    actual = self._save_figure(folder_path, info.filename, blob)
                    if actual:
                        figure_map[info.filename] = actual
                md_content = rewrite_figure_links(md_content, figure_map, os.path.basename(save_base_name) + "_images")
            return md_content
        except NoRetryError:
            raise
        except (zipfile.BadZipFile, UnicodeDecodeError, RuntimeError, OSError, EOFError, ValueError) as e:
            raise NoRetryError(tr("mineru.read", error=type(e).__name__))

    # ---- polling helpers shared by Baidu and MinerU ------------------------------------------------
    def _new_poll_clock(self):
        now = self._clock()
        return {"deadline": now + self.POLL_DEADLINE_S, "last_ok": now}

    def _poll_request(self, url, headers, st, provider, job_id, validate):
        """One GET of a job-status endpoint. Returns the parsed JSON when the response is a valid
        answer for this job, None on a transient problem. A request is never started once the job
        deadline or the no-valid-answer limit has been reached, and its timeouts never exceed the
        time left before either."""
        now = self._clock()
        until_deadline = st["deadline"] - now
        until_stall = st["last_ok"] + self.POLL_STALL_S - now
        if until_deadline <= 0:
            raise self._poll_deadline_error(provider, job_id)
        if until_stall <= 0:
            raise self._poll_stall_error(provider, job_id, now - st["last_ok"])
        remaining = min(until_deadline, until_stall)
        payload = None
        try:
            r = requests.get(url, headers=headers, proxies=self.proxies, timeout=(min(10, remaining), min(30, remaining)))
            payload = r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError):
            payload = None
        if isinstance(payload, dict) and validate(payload):
            st["last_ok"] = self._clock()
            return payload
        self.status_update.emit(tr("poll.invalid", provider=provider))
        if self._clock() - st["last_ok"] >= self.POLL_STALL_S:
            raise self._poll_stall_error(provider, job_id, self._clock() - st["last_ok"])
        return None

    def _poll_stall_error(self, provider, job_id, stalled):
        return NoRetryError(tr("poll.stalled", provider=provider, seconds=int(stalled), job=job_id),
                            job_id=job_id, remote_may_continue=True)

    def _poll_deadline_error(self, provider, job_id):
        return NoRetryError(tr("poll.timeout", provider=provider, job=job_id, minutes=self.POLL_DEADLINE_S // 60),
                            job_id=job_id, remote_may_continue=True)

    # ---- MinerU --------------------------------------------------------------------------------------
    def _mineru_file_state(self, poll_url, headers, fname):
        """Ask MinerU what it has recorded for one file of the batch. Returns the state or None."""
        try:
            r = requests.get(poll_url, headers=headers, proxies=self.proxies, timeout=(10, 20))
            rows = (r.json().get("data") or {}).get("extract_result") or []
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                if row.get("file_name") == fname or len(rows) == 1:
                    return str(row.get("state", "")).lower() or None
        except (requests.RequestException, ValueError, AttributeError):
            pass
        return None

    def _mineru_upload(self, put_url, fbytes, fname, batch_id, poll_url, headers, uploaded_any):
        """PUT one file to its presigned URL. A timeout can happen AFTER the server got the whole
        file, so on any doubt the batch is asked what it received instead of creating a new batch."""
        for attempt in range(1, 4):
            self.check_cancelled()
            try:
                r = requests.put(put_url, data=fbytes, proxies=self.proxies, timeout=(10, 300))
                r.raise_for_status()
                return
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if 400 <= code < 500:
                    if uploaded_any:
                        raise NoRetryError(tr("mineru.refused", file=fname, code=code),
                                           job_id=batch_id, remote_may_continue=True)
                    raise Exception(f"MinerU refused the upload (HTTP {code})")   # nothing was received: a new batch is safe
            except requests.RequestException:
                pass
            self.status_update.emit(tr("mineru.check", file=fname))
            self.sleep_with_check(3)
            state = self._mineru_file_state(poll_url, headers, fname)
            if state in ("pending", "running", "converting", "done"):
                self.status_update.emit(tr("mineru.received", file=fname, state=state))
                return
            if state == "failed":
                raise NoRetryError(tr("mineru.file_failed", file=fname), job_id=batch_id, remote_may_continue=False)
            if state != "waiting-file":
                raise NoRetryError(tr("mineru.uncertain", file=fname),
                                   job_id=batch_id, remote_may_continue=True)
            # Confirmed: still waiting for the file. Re-sending to the SAME presigned URL is safe.
        raise NoRetryError(tr("mineru.upload_failed", file=fname),
                           job_id=batch_id, remote_may_continue=True)

    def process_mineru_batch(self, file_tuples, save_base_name=None):
        self.check_cancelled()
        url_batch = "https://mineru.net/api/v4/file-urls/batch"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }
        
        files_payload =[]
        for i, (fname, _) in enumerate(file_tuples):
            safe_id = f"file_{int(time.time())}_{i}"
            files_payload.append({"name": fname, "data_id": safe_id})
            
        data = {
            "files": files_payload,
            "model_version": "vlm"
        }
        
        self.status_update.emit(tr("mineru.request"))
        res = requests.post(url_batch, headers=headers, allow_redirects=False, json=data, proxies=self.proxies, timeout=(10, 60))
        if 400 <= res.status_code < 500 and res.status_code != 429:
            raise NoRetryError(tr("mineru.rejected", status=res.status_code))
        res.raise_for_status()
        res_json = res.json()
        if not isinstance(res_json, dict):
            raise Exception("MinerU Request Error: unexpected response format")   # no upload happened: a retry is safe
        
        if res_json.get("code") != 0:
            raise NoRetryError(tr("mineru.batch_rejected"))
            
        data_obj = res_json.get("data") if isinstance(res_json.get("data"), dict) else {}
        batch_id = data_obj.get("batch_id")
        batch_id = _job_token(batch_id)
        urls = data_obj.get("file_urls")
        if not (isinstance(batch_id, str) and batch_id.strip()):
            raise Exception("MinerU Request Error: the response has no batch ID")   # nothing was created: a retry is safe
        if not (isinstance(urls, list) and len(urls) >= len(file_tuples)):
            raise NoRetryError(tr("mineru.no_links", batch=batch_id),
                               job_id=batch_id, remote_may_continue=False)
        
        # From here on a batch exists on MinerU's side: nothing below may start a new one.
        try:
            return self._mineru_after_batch(batch_id, urls, file_tuples, save_base_name)
        except NoRetryError:
            raise
        except Exception as e:
            if isinstance(e, Cancelled):
                raise
            raise NoRetryError(tr("mineru.batch_failed", error=type(e).__name__),
                               job_id=batch_id, remote_may_continue=True)

    def _mineru_after_batch(self, batch_id, urls, file_tuples, save_base_name):
        poll_url = f"https://mineru.net/api/v4/extract-results/batch/{batch_id}"
        poll_headers = {"Authorization": f"Bearer {self.api_key}"}

        uploaded_any = False
        for i, (fname, fbytes) in enumerate(file_tuples):
            self.status_update.emit(tr("mineru.upload", file=fname))
            self._mineru_upload(urls[i], fbytes, fname, batch_id, poll_url, poll_headers, uploaded_any)
            uploaded_any = True

        self.status_update.emit(tr("mineru.wait", batch=batch_id))
        valid = lambda pl: pl.get("code") == 0 and isinstance(pl.get("data"), dict) \
            and pl["data"].get("batch_id", batch_id) == batch_id
        st = self._new_poll_clock()
        while True:
            remaining = st["deadline"] - self._clock()
            if remaining <= 0:
                raise self._poll_deadline_error("MinerU", batch_id)
            self.sleep_with_check(min(5, remaining)) # Responsive sleep
            poll_json = self._poll_request(poll_url, poll_headers, st, "MinerU", batch_id, valid)
            if poll_json is None:
                continue

            results_array = poll_json["data"].get("extract_result") or []
            if isinstance(results_array, dict):
                results_array = [results_array]
            if not results_array:
                self.status_update.emit(tr("mineru.preparing"))
                continue
                
            all_done = True
            failed_msgs = []
            for item in results_array:
                state = str(item.get("state", "unknown")).lower()
                if state in ["failed", "error"]:
                    failed_msgs.append(state)
                elif state != "done":
                    all_done = False
                    self.status_update.emit(tr("mineru.working"))
                    
            if failed_msgs:
                raise NoRetryError(tr("mineru.failed"),
                                   job_id=batch_id, remote_may_continue=False)
                
            if all_done:
                self.check_cancelled()
                self.status_update.emit(tr("mineru.done"))
                combined_md = []
                for item in results_array:
                    zip_url = item.get("full_zip_url")
                    if not zip_url:
                        raise NoRetryError(tr("mineru.no_link"),
                                           job_id=batch_id, remote_may_continue=False)
                    md = self.fetch_mineru_result(zip_url, save_base_name)
                    if md:
                        combined_md.append(md)
                return "\n\n".join(combined_md)

    def process_baidu_async(self, file_data, file_name, save_base_name):
        self.check_cancelled()
        url = self.custom_url if self.custom_url else "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
        headers = {"Authorization": f"bearer {self.api_key}"}
        
        # Exact optional_payload for PaddleOCR-VL-1.6.
        # (The "Baidu Task" choice is intentionally not sent: the service only honours a
        # prompt label with layout detection switched off, which changes page handling.)
        optional_payload = {
            "useDocOrientationClassify": False,
            "useDocUnwarping": False,
            "useChartRecognition": False,
        }
        
        data = {
            "model": BAIDU_MODEL,
            "optionalPayload": json.dumps(optional_payload)
        }
        
        mime_type = "application/pdf" if file_name.lower().endswith(".pdf") else "image/jpeg"
        files = {"file": (file_name, file_data, mime_type)}
        
        self.status_update.emit(tr("baidu.submit", model=BAIDU_MODEL))
        
        # One budget for all safe retries. Never retry an ambiguous submission.
        for attempt in range(3):
            self.check_cancelled()
            try:
                response = requests.post(url, headers=headers, data=data, files=files,
                                         timeout=(15, 180), allow_redirects=False)
            except requests.ConnectTimeout:
                reason = tr("baidu.timeout")
            except requests.RequestException:
                raise NoRetryError(tr("baidu.uncertain"),
                                   remote_may_continue=True)
            else:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
                body = body if isinstance(body, dict) else {}
                data_obj = body.get("data")
                code = body.get("code")
                if isinstance(data_obj, dict) and "jobId" in data_obj:
                    job_id = _job_token(data_obj["jobId"])
                    if job_id and status == 200 and (code is None or (type(code) is int and code == 0)):
                        break
                    raise NoRetryError(tr("baidu.conflict"), job_id=job_id, remote_may_continue=True)
                if status == 429:
                    reason = tr("baidu.rate")
                elif status == 200 and code == 10010 and (data_obj is None or data_obj == {}):
                    reason = tr("baidu.queue")
                elif 400 <= status < 500 or (status == 200 and type(code) is int and code not in (0, 10010)):
                    raise NoRetryError(tr("baidu.rejected", status=status))
                else:
                    raise NoRetryError(tr("baidu.no_id", status=status),
                                       remote_may_continue=True)
            if attempt < 2:
                self.status_update.emit(tr("baidu.retry", reason=reason))
                self.sleep_with_check(6)
        else:
            raise NoRetryError(tr("baidu.exhausted", reason=reason))
            
        self.status_update.emit(tr("baidu.poll", job=job_id))
        
        # From here on Baidu holds the job: nothing below may submit it again.
        try:
            return self._baidu_after_submit(url, headers, job_id, save_base_name)
        except NoRetryError:
            raise
        except Exception as e:
            if isinstance(e, Cancelled):
                raise
            raise NoRetryError(tr("baidu.process", error=type(e).__name__),
                               job_id=job_id, remote_may_continue=True)

    def _baidu_after_submit(self, url, headers, job_id, save_base_name):
        poll_url = f"{url}/{job_id}"
        valid = lambda pl: isinstance(pl.get("data"), dict) and pl["data"].get("state") is not None \
            and str(pl["data"].get("jobId", job_id)) == str(job_id)
        jsonl_url = ""
        st = self._new_poll_clock()
        while True:
            remaining = st["deadline"] - self._clock()
            if remaining <= 0:
                raise self._poll_deadline_error("Baidu", job_id)
            self.sleep_with_check(min(5, remaining))
            poll_data = self._poll_request(poll_url, headers, st, "Baidu", job_id, valid)
            if poll_data is None:
                continue
            state = poll_data["data"].get("state")
            
            if state == 'pending':
                self.status_update.emit(tr("baidu.pending"))
            elif state == 'running':
                self.status_update.emit(tr("baidu.running"))
            elif state == 'done':
                self.status_update.emit(tr("baidu.done"))
                try:
                    jsonl_url = poll_data['data']['resultUrl']['jsonUrl']
                except (KeyError, TypeError):
                    jsonl_url = ""
                if not jsonl_url:
                    raise NoRetryError(tr("baidu.no_link", job=job_id),
                                       job_id=job_id, remote_may_continue=False)
                break
            elif state == "failed":
                raise NoRetryError(tr("baidu.failed"),
                                   job_id=job_id, remote_may_continue=False)
            
        self.check_cancelled()
        self.status_update.emit(tr("baidu.download"))
        try:
            jsonl_response = self._get_with_retries(jsonl_url, tr("baidu.result"), timeout=(10, 120),
                                                    max_bytes=MAX_RESULT_BYTES, max_seconds=300)
        except NoRetryError as e:
            raise NoRetryError(tr("baidu.ended", error=e, job=job_id),
                               job_id=job_id, remote_may_continue=False)
        
        full_text = []
        try:
            for line in jsonl_response.text.strip().split('\n'):
                line = line.strip()
                if not line:
                    continue
                page_text = self.parse_paddle_response(json.loads(line), save_base_name)
                if page_text:
                    full_text.append(page_text)
        except Exception as e:
            if isinstance(e, Cancelled):
                raise
            raise NoRetryError(tr("baidu.read", job=job_id, error=type(e).__name__),
                               job_id=job_id, remote_may_continue=False)
                
        return "\n\n".join(full_text)

    def send_textin_request(self, file_data, file_name="document.pdf"):
        """Sends document to TextIn v1 xparse with enhanced table merging & markdown settings"""
        url = "https://api.textin.com/api/v1/xparse/parse/sync"
        headers = {
            "x-ti-app-id": self.api_key,
            "x-ti-secret-code": self.secret_code,
        }
        
        # Enhanced xparse v1 Configuration
        config = {
            "capabilities": {
                "include_table_structure": True,
                "title_tree": True,
                "element_merge_mode": "merged",    # 🌟 Merge cross-page tables into one
                "table_view": "markdown",          # 🌟 Force pure Markdown |---| tables instead of HTML
                "remove_watermark": False,         # Set to True if documents have watermarks
                "crop_dewarp": False               # Set to True for curved/photographed book pages
            },
            "config": {
                "force_engine": "textin",
                "engine_params": {
                    "parse_mode": "auto",          # auto, vlm, scan, parse
                    "formula_level": 1             # Enhanced LaTeX formula recognition
                }
            }
        }
        
        files = {"file": (file_name, file_data)}
        data = {"config": json.dumps(config)}
        
        response = requests.post(url, headers=headers, allow_redirects=False, files=files, data=data, proxies=self.proxies, timeout=120)
        return response

    def _submit_item(self, content, filename, base, client, config):
        """Common provider boundary for native PDFs, rendered pages and images."""
        if self.engine == "Google Gemini":
            response = client.models.generate_content(
                model=self.model_name.removeprefix("models/"),
                contents=[self.prompt_text, *content], config=config)
            if not response.candidates:
                raise NoRetryError(tr("gemini.empty"))
            reason = str(response.candidates[0].finish_reason)
            if any(word in reason for word in ("SAFETY", "PROHIBITED", "BLOCK")):
                raise NoRetryError(tr("gemini.blocked"))
            if "MAX_TOKENS" in reason:
                raise TruncatedResult(response.text or "")
            return response.text

        if isinstance(content, bytes):
            payload = content
        else:
            # Non-Gemini providers receive exactly one image per item.
            buffer = io.BytesIO()
            content[0].save(buffer, format="JPEG")
            payload = buffer.getvalue()
        if self.engine == "Baidu PaddleOCR-VL":
            return self.process_baidu_async(payload, filename, base)
        if self.engine == "MinerU":
            return self.process_mineru_batch([(filename, payload)], base)
        if self.engine != "Textin":
            raise NoRetryError(tr("error.engine"))
        response = self.send_textin_request(payload, filename)
        if response.status_code != 200:
            raise NoRetryError(tr("textin.http", status=response.status_code),
                               remote_may_continue=response.status_code >= 500)
        try:
            body = response.json()
        except ValueError:
            raise NoRetryError(tr("textin.json")) from None
        return self.parse_textin_response(body)

    def _run_item(self, content, filename, base, label, issues, client, config):
        for attempt in range(3):
            self.check_cancelled()
            try:
                result = self._submit_item(content, filename, base, client, config)
                if not isinstance(result, str) or not result.strip():
                    raise NoRetryError(tr("worker.empty"))
                return result
            except TruncatedResult as partial:
                issue = tr("worker.truncated", label=label)
                self.status_update.emit(issue)
                issues.append(issue)
                return partial.args[0] or None
            except Cancelled:
                raise
            except Exception as exc:
                # Baidu owns its submission budget. MinerU wraps failures after batch
                # creation. Never replay an ambiguous Gemini or TextIn submission.
                if (attempt < 2 and not isinstance(exc, NoRetryError)
                        and (self.engine == "MinerU" or
                             (self.engine == "Textin" and isinstance(exc, requests.ConnectTimeout)))):
                    self.status_update.emit(tr("worker.retry", label=label, attempt=attempt + 1))
                    self.sleep_with_check(20)
                    continue
                reason = describe_failure(exc)
                if not isinstance(exc, NoRetryError) and self.engine in ("Textin", "Google Gemini"):
                    reason += tr("worker.uncertain")
                reason = _redact(reason, (self.api_key, self.secret_code))
                issue = tr("worker.skipped", label=label, reason=reason)
                self.status_update.emit(tr("worker.issue", issue=issue))
                issues.append(issue)
                return None


    @Slot()
    def run(self):
        issues_found = []
        outcome = "failed"
        client = None
        try:
            self.check_cancelled()
            clean_model_name = self.model_name
            engine_suffix = ""
            
            if self.engine == "Google Gemini":
                transport = {"proxy": self.proxies["https"]} if self.proxies else {}
                options = types.HttpOptions(
                    client_args=transport.copy(), async_client_args=transport.copy(),
                    retry_options=types.HttpRetryOptions(attempts=1))
                client = genai.Client(api_key=self.api_key, http_options=options)
                clean_model_name = self.model_name.replace("models/", "")
                engine_suffix = clean_model_name.replace("/", "-")
            elif self.engine == "Baidu PaddleOCR-VL":
                engine_suffix = "PaddleOCR"
            elif self.engine == "Textin":
                engine_suffix = "Textin"
            elif self.engine == "MinerU":
                engine_suffix = "MinerU"
            else:
                engine_suffix = "OCR"
                
            safe_settings =[
                types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
                types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
                types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
                types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE"),
            ]
            custom_generation_config = types.GenerateContentConfig(
                temperature=0.1,
                safety_settings=safe_settings
            )

            actual_batch_size = self.IMAGE_BATCH_SIZE if self.engine == "Google Gemini" else 1

            # ==========================================
            # 1. PROCESS STANDALONE IMAGES
            # ==========================================
            if self.image_paths:
                self.status_update.emit(tr("worker.images"))
                
                base_img_name = os.path.splitext(os.path.basename(self.image_paths[0]))[0] if self.image_paths else "images_extracted"
                # Save next to the images (not in the process's working directory)
                save_base_name = self._reserve_base(
                    os.path.join(os.path.dirname(self.image_paths[0]), f"{base_img_name}_{engine_suffix}"))
                
                images_to_process =[]
                slice_sources = []
                for p in self.image_paths:
                    self.check_cancelled()
                    img = PIL.Image.open(p)
                    if img.mode not in ('RGB', 'L'):
                        img = img.convert('RGB')
                    img_processed = self.process_single_image(img)
                    slices = self.split_image_into_columns(img_processed)
                    images_to_process.extend(slices)
                    slice_sources.extend([os.path.basename(p)] * len(slices))
                
                if images_to_process:
                    jobs =[]
                    for start in range(0, len(images_to_process), actual_batch_size):
                        names = list(dict.fromkeys(slice_sources[start:start + actual_batch_size]))
                        label = names[0] if len(names) == 1 else f"{names[0]} … {names[-1]}"
                        jobs.append({"type": "image_batch", "content": images_to_process[start:start + actual_batch_size],
                                     "sources": label})

                    total_jobs = len(jobs)
                    images_full_text = ""

                    self.progress.emit(0, total_jobs, tr("worker.image_label"))
                    for i, job in enumerate(jobs):
                        self.check_cancelled()
                        job_content = job["content"]
                        self.status_update.emit(tr("worker.sending", index=i + 1, total=total_jobs))
                        
                        text_response = self._run_item(
                            job_content, f"image_page_{i+1}.jpg", save_base_name,
                            tr("worker.batch", index=i + 1, sources=job['sources']), issues_found, client, custom_generation_config)
                        if text_response:
                            images_full_text += text_response + "\n\n"
                            self._set_group(save_base_name, images_full_text, tr("worker.image_label"))
                            self.finished.emit(text_response)
                        self.progress.emit(i + 1, total_jobs, tr("worker.image_label"))
                        if i < total_jobs - 1:
                            self.sleep_with_check(self.FREE_TIER_DELAY)
                            
                    self._autosave_group(issues_found)

            # ==========================================
            # 2. PROCESS PDFs
            # ==========================================
            if self.file_paths:
                total_pdfs = len(self.file_paths)
                for pdf_idx, pdf_path in enumerate(self.file_paths):
                    self.check_cancelled()
                    pdf_name = os.path.basename(pdf_path)
                    
                    base_pdf_name = os.path.splitext(pdf_path)[0]
                    save_base_name = self._reserve_base(f"{base_pdf_name}_{engine_suffix}")
                    
                    # ✅ Initialize here to prevent UnboundLocalError
                    pdf_full_text = ""
                    
                    self.status_update.emit(tr("worker.pdf", rule='=' * 40, index=pdf_idx + 1, total=total_pdfs, file=pdf_name))
                    
                    if self.engine in ["Baidu PaddleOCR-VL", "Textin", "MinerU"] and self.NATIVE_PDF:
                        self.status_update.emit(tr("worker.direct", engine=self.engine))
                        self.progress.emit(0, 0, tr("worker.one_file", file=pdf_name))
                        pdf_data = self._native_pdf_bytes(pdf_path)
                        
                        text_response = self._run_item(
                            pdf_data, pdf_name, save_base_name, tr("worker.native", file=pdf_name),
                            issues_found, client, custom_generation_config)
                        if text_response:
                            pdf_full_text = text_response + "\n\n"
                            self._set_group(save_base_name, pdf_full_text, pdf_name)
                            self.finished.emit(text_response)
                        self.progress.emit(1, 1, tr("worker.one_file", file=pdf_name))

                    else:
                        pdf_images = self.convert_pdf_to_images(pdf_path)
                        if not pdf_images:
                            issues_found.append(tr("worker.no_pages", file=pdf_name))
                            self.status_update.emit(tr("worker.no_images", file=pdf_name))
                            continue
                        
                        jobs = []
                        actual_batch_size = self.IMAGE_BATCH_SIZE if self.engine == "Google Gemini" else 1
                        image_batches = [pdf_images[i:i+actual_batch_size] for i in range(0, len(pdf_images), actual_batch_size)]
                        for batch in image_batches:
                            jobs.append({"type": "image_batch", "content": batch, "sources": pdf_name})

                        total_jobs = len(jobs)
                        
                        self.progress.emit(0, total_jobs, pdf_name)
                        for i, job in enumerate(jobs):
                            self.check_cancelled()
                            job_content = job["content"]
                            self.status_update.emit(tr("worker.pdf_send", file=pdf_name, index=i + 1, total=total_jobs))
                            
                            text_response = self._run_item(
                                job_content, f"page_{i+1}.jpg", save_base_name, tr("worker.pdf_batch", file=pdf_name, index=i + 1),
                                issues_found, client, custom_generation_config)
                            if text_response:
                                pdf_full_text += text_response + "\n\n"
                                self._set_group(save_base_name, pdf_full_text, pdf_name)
                                self.finished.emit(text_response)
                            self.progress.emit(i + 1, total_jobs, pdf_name)
                            
                            if i < total_jobs - 1 or pdf_idx < total_pdfs - 1:
                                self.sleep_with_check(self.FREE_TIER_DELAY)

                    # 💡 Auto-save to Markdown (+ optional Word)
                    self._autosave_group(issues_found)

            if not self.image_paths and not self.file_paths:
                raise Exception("No images or PDF found for OCR processing.")
                
            self.check_cancelled()
            self.status_update.emit(tr("status.done_issues") if issues_found else tr("msg.all_completed"))
            outcome = "completed_with_issues" if issues_found else "completed"
            self.issues_report.emit(issues_found)
            
        except Exception as critical_error:
            # Keep whatever batches finished before the Stop / error.
            self._autosave_group(issues_found)
            if isinstance(critical_error, Cancelled):
                outcome = "cancelled"
                if self._save_failed:
                    self.status_update.emit(tr("worker.stop_failed"))
                else:
                    self.status_update.emit(tr("worker.stopped"))
            else:
                outcome = "failed"
                self.error.emit(tr("worker.halted", error=type(critical_error).__name__))
            if issues_found:
                self.issues_report.emit(issues_found)
        finally:
            if client is not None:
                with suppress(Exception):
                    client.close()
            self.outcome.emit(outcome)
            self.completed_all.emit()

# --- (3. Main Window) ---
class _TestBridge(QObject):
    """Carries a background connection-test result back to the GUI thread."""
    done = Signal(int, str, str, list)      # token, state, status-bar message, log lines


def _connection_test_thread(bridge, token, engine_idx, api_key, secret_code, proxy_text, custom_url, model=GEMINI_MODELS[0]):
    try:
        state, status, lines = run_connection_test(engine_idx, api_key, secret_code, proxy_text, custom_url, model)
    except Exception as e:      # never let a thread die silently with "Testing…" on screen
        state, status, lines = "failed", tr("probe.failed"), [tr("probe.failed")]
    try:
        bridge.done.emit(token, state, status, lines)
    except RuntimeError:        # the window was closed while the test was running
        pass


class GeminiApp(QMainWindow):
    def __init__(self, settings=None):
        super().__init__()
        self._job_running = False
        self.ocr_thread = None
        self._unsaved_results = False
        self._stopping = False
        self._connection_state = "none"      # none | configured | testing | verified | failed
        self._test_running = False
        self._test_changed = False
        self._test_token = 0
        self._test_snapshot = None
        self._close_after_job = False
        self._progress_subject = ""
        self._issues = []
        self._test_bridge = _TestBridge(self)
        self._test_bridge.done.connect(self._on_test_finished)
        self._progress_text = ""
        self._final_status = None            # outcome of the last run, shown until the inputs change
        self._recovered = False
        self._job_started = 0.0
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._render_status)
        self._last_outcome = "completed"
        self._engine_keys = {0: "", 1: "", 2: "", 3: ""}   # one API key per engine
        self._active_engine_idx = None
        self.preferences = settings if settings is not None else QSettings("OCRAIHub", "OCRAIHub")
        self._set_language(str(self.preferences.value("language", "en")))
        self.setWindowTitle(tr("app.title", version=APP_VERSION))
        self.setGeometry(100, 100, 1200, 800)
        self.setMinimumSize(880, 560)
        self.setLayoutDirection(Qt.RightToLeft if current_language() == "ar" else Qt.LeftToRight)

        self.VLM_MODELS_LIST = GEMINI_MODELS

        self.DEFAULT_OCR_PROMPT = """You are an advanced Optical Character Recognition (OCR) engine. Your task is to extract the *full and accurate* text content from the attached images (book pages/documents).

**Key Instructions:**
1.  **Accuracy:** Extract the text exactly as it appears in the image.
2.  **Formatting:** Preserve paragraphs, lines, and indentation as much as possible.
3.  **Language Detection:** Detect the language automatically and extract text accordingly.
4.  **Structured Data:** If you find tables, convert them to **Markdown** table format.
5.  **Sequence:** Process multiple images (batches) sequentially without mixing content.
6.  **Clean Output:** Return **ONLY the extracted text** without any explanations, introductions, or markdown code blocks tags."""
        
        self.current_image_paths =[]
        self.current_file_paths =[]

        self.theme_manager = ThemeManager(QApplication.instance(), self.preferences)
        self._build_ui()
        for field in (self.api_key_input, self.secret_code_input, self.proxy_input,
                      self.custom_url_input, self.engine_combo, self.model_combo,
                      self.image_path_display, self.pdf_path_display):
            field.setLayoutDirection(Qt.LeftToRight)
        for editor in (self.prompt_input, self.response_output):
            option = editor.document().defaultTextOption()
            option.setTextDirection(Qt.LayoutDirectionAuto)
            editor.document().setDefaultTextOption(option)

        # --- 4. Status Bar and Connections ---
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        
        self.engine_combo.currentIndexChanged.connect(self.toggle_engine_ui)
        self.select_image_button.clicked.connect(self.open_image_dialog)
        self.view_images_button.clicked.connect(self.show_image_previewer)
        self.select_file_button.clicked.connect(self.open_file_dialog)
        self.api_key_input.textChanged.connect(self.check_inputs)
        self.secret_code_input.textChanged.connect(self.check_inputs)
        self.prompt_input.textChanged.connect(self.check_inputs)
        self.response_output.textChanged.connect(self.check_save_button_status)
        self.send_button.clicked.connect(self.start_request)
        self.stop_button.clicked.connect(self.stop_request)
        self.save_button.clicked.connect(self.save_results_to_file)
        self.copy_word_button.clicked.connect(self.copy_for_word)
        self.clear_button.clicked.connect(self.clear_all_inputs)
        
        self.import_settings_button.clicked.connect(self.import_settings_from_file)
        self.export_settings_button.clicked.connect(self.export_settings_to_file)
        self.all_pages_checkbox.stateChanged.connect(self.toggle_page_spins)
        self.edit_connection_button.toggled.connect(self.toggle_connection_details)
        self.details_button.toggled.connect(self.toggle_details)
        self.issues_button.clicked.connect(self.show_issues_dialog)
        self.theme_combo.currentIndexChanged.connect(self.on_theme_changed)
        self.language_combo.currentIndexChanged.connect(self.on_language_changed)
        self.pricing_button.clicked.connect(self.open_pricing)
        for field in (self.api_key_input, self.secret_code_input, self.proxy_input, self.custom_url_input):
            field.textChanged.connect(self._connection_inputs_changed)
        self.model_combo.currentIndexChanged.connect(self._connection_inputs_changed)
        
        self._set_connection_state("none")
        self.toggle_engine_ui()
        self.check_inputs()
        self.check_save_button_status()
        self.append_to_log(tr("log.app_started"))

    def _set_language(self, code):
        set_language(code)
        app = QApplication.instance()
        app._ocr_language = current_language()
        direction = Qt.RightToLeft if current_language() == "ar" else Qt.LeftToRight
        app.setLayoutDirection(direction)
        self.setLayoutDirection(direction)
        old = getattr(app, "_ocr_qt_translator", None)
        if old is not None:
            app.removeTranslator(old)
            app._ocr_qt_translator = None
        if current_language() in ("zh", "ar"):
            translator = QTranslator()
            folder = QLibraryInfo.path(QLibraryInfo.TranslationsPath)
            if translator.load("qtbase_ar" if current_language() == "ar" else "qtbase_zh_CN", folder):
                app.installTranslator(translator)
                app._ocr_qt_translator = translator

    @Slot(int)
    def on_language_changed(self, index):
        if not (self._job_running or self._test_running):
            self._set_language(self.language_combo.itemData(index))
            self.preferences.setValue("language", current_language())
            self.theme_manager.apply()
            self._retranslate()
        with QSignalBlocker(self.language_combo):
            self.language_combo.setCurrentIndex(self.language_combo.findData(current_language()))

    def _retranslate(self):
        """Update labels in place. Never recreate inputs or replay a network request."""
        self.setWindowTitle(tr("app.title", version=APP_VERSION))
        for widget, setter, translate in self._bindings:
            getattr(widget, setter)(translate())
        for i, text in enumerate([tr("theme.system"), tr("theme.light"), tr("theme.dark")]):
            self.theme_combo.setItemText(i, text)
        self.toggle_connection_details(self.edit_connection_button.isChecked())
        self.toggle_settings_visibility(self.toggle_settings_btn.isChecked())
        self.toggle_prompt_visibility(self.toggle_prompt_btn.isChecked())
        self.toggle_details(self.details_button.isChecked())
        self._engine_labels()
        self._set_connection_state(self._connection_state, collapse=False)
        if self.current_image_paths:
            self.image_path_display.setText(tr_count("count.images", len(self.current_image_paths)))
        if len(self.current_file_paths) > 1:
            self.pdf_path_display.setText(tr_count("count.pdfs", len(self.current_file_paths)))
        if self._issues:
            self.issues_button.setText(tr_count("count.issues", len(self._issues)))
        self.status_bar.clearMessage()
        if self._final_status:
            self._final_status = self._completion_text()
        self._render_status()

    @Slot()
    def open_pricing(self):
        QDesktopServices.openUrl(QUrl("https://aistudio.google.com/docs/pricing"))

    # ------------------------------------------------------------------ layout
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(18, 14, 18, 8)
        outer.setSpacing(18)

        self._bindings = []

        def bind(widget, translate, setter="setText"):
            self._bindings.append((widget, setter, translate))
            getattr(widget, setter)(translate())
            return widget

        def label(text, width=None, name=None):
            lab = bind(QLabel(), text)
            if width:
                lab.setFixedWidth(width)
            if name:
                lab.setObjectName(name)
            return lab

        def row(*widgets, stretch_index=None):
            r = QHBoxLayout()
            for i, w in enumerate(widgets):
                r.addWidget(w, 1 if i == stretch_index else 0)
            return r

        # ============ left column: scrolling settings, Start / Stop pinned underneath ============
        left = QWidget()
        left.setMinimumWidth(410)
        left.setMaximumWidth(470)
        left_v = QVBoxLayout(left)
        left_v.setContentsMargins(0, 0, 0, 0)
        left_v.setSpacing(10)
        body = QWidget()
        body.setObjectName("scrollbody")
        body_v = QVBoxLayout(body)
        body_v.setContentsMargins(0, 0, 6, 0)
        body_v.setSpacing(10)

        # ---- Engine ----
        engine_box = bind(QGroupBox(), lambda: tr("group.engine"), "setTitle")
        engine_v = QVBoxLayout(engine_box)
        engine_v.setSpacing(8)
        self.engine_combo = QComboBox()
        self.engine_combo.addItems(["Google Gemini", "Baidu PaddleOCR-VL", "Textin", "MinerU"])
        self.connection_chip = QLabel()
        self.connection_chip.setObjectName("chip")
        engine_v.addLayout(row(self.engine_combo, self.connection_chip, stretch_index=0))
        self.connection_summary = ElidedLabel()
        self.connection_summary.setObjectName("muted")
        self.edit_connection_button = bind(QPushButton(), lambda: tr("conn.edit_open"))
        self.edit_connection_button.setObjectName("link")
        self.edit_connection_button.setCheckable(True)
        self.edit_connection_button.setChecked(True)
        engine_v.addLayout(row(self.connection_summary, self.edit_connection_button, stretch_index=0))

        self.connection_details = QWidget()
        det_v = QVBoxLayout(self.connection_details)
        det_v.setContentsMargins(0, 4, 0, 0)
        det_v.setSpacing(8)
        self.api_label = label(lambda: tr("field.api_key"), 84)
        self.api_key_input = QLineEdit()
        bind(self.api_key_input, lambda: tr("ph.api_key"), "setPlaceholderText")
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.test_conn_button = bind(QPushButton(), lambda: tr("btn.test"))
        bind(self.test_conn_button, lambda: tr("tip.test_connection"), "setToolTip")
        self.test_conn_button.clicked.connect(self.test_connection)
        det_v.addLayout(row(self.api_label, self.api_key_input, self.test_conn_button, stretch_index=1))

        self.secret_code_container = QWidget()
        sc_layout = QHBoxLayout(self.secret_code_container)
        sc_layout.setContentsMargins(0, 0, 0, 0)
        self.secret_code_input = QLineEdit()
        bind(self.secret_code_input, lambda: tr("ph.secret_code"), "setPlaceholderText")
        self.secret_code_input.setEchoMode(QLineEdit.Password)
        sc_layout.addWidget(label(lambda: tr("field.secret_code"), 84))
        sc_layout.addWidget(self.secret_code_input, 1)
        det_v.addWidget(self.secret_code_container)

        self.engine_settings_container = QWidget()
        engine_settings_layout = QVBoxLayout(self.engine_settings_container)
        engine_settings_layout.setContentsMargins(0, 0, 0, 0)
        self.gemini_widget = QWidget()
        gemini_layout = QHBoxLayout(self.gemini_widget)
        gemini_layout.setContentsMargins(0, 0, 0, 0)
        self.model_combo = QComboBox()
        self.model_combo.addItems(self.VLM_MODELS_LIST)
        gemini_layout.addWidget(label(lambda: tr("field.model"), 84))
        self.model_combo.setMinimumWidth(100)
        self.model_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        gemini_layout.addWidget(self.model_combo, 1)
        self.pricing_button = bind(QPushButton(), lambda: tr("btn.pricing"))
        self.pricing_button.setObjectName("link")
        gemini_layout.addWidget(self.pricing_button)
        self.baidu_widget = QWidget()
        baidu_layout = QVBoxLayout(self.baidu_widget)
        baidu_layout.setContentsMargins(0, 0, 0, 0)
        self.custom_url_input = QLineEdit()
        bind(self.custom_url_input, lambda: tr("ph.custom_url"), "setPlaceholderText")
        bind(self.custom_url_input, lambda: tr("tip.custom_url"), "setToolTip")
        baidu_layout.addLayout(row(label(lambda: tr("field.api_url"), 84), self.custom_url_input, stretch_index=1))
        # Hidden on purpose: this choice is not sent to Baidu (see process_baidu_async), so
        # showing it would suggest a feature that does nothing. Re-enable once it is verified.
        baidu_task_label = bind(QLabel(), lambda: tr("field.task"))
        self.baidu_prompt_combo = QComboBox()
        self.baidu_prompt_combo.addItems(["ocr", "table", "formula", "chart"])
        baidu_layout.addLayout(row(baidu_task_label, self.baidu_prompt_combo, stretch_index=1))
        baidu_task_label.setVisible(False)
        self.baidu_prompt_combo.setVisible(False)
        engine_settings_layout.addWidget(self.gemini_widget)
        engine_settings_layout.addWidget(self.baidu_widget)
        det_v.addWidget(self.engine_settings_container)

        self.proxy_container = QWidget()
        proxy_layout = QHBoxLayout(self.proxy_container)
        proxy_layout.setContentsMargins(0, 0, 0, 0)
        self.proxy_input = QLineEdit()
        bind(self.proxy_input, lambda: tr("ph.proxy"), "setPlaceholderText")
        bind(self.proxy_input, lambda: tr("tip.proxy"), "setToolTip")
        proxy_layout.addWidget(label(lambda: tr("field.proxy"), 84))
        proxy_layout.addWidget(self.proxy_input, 1)
        det_v.addWidget(self.proxy_container)
        engine_v.addWidget(self.connection_details)

        # ---- Files ----
        files_box = bind(QGroupBox(), lambda: tr("group.files"), "setTitle")
        files_v = QVBoxLayout(files_box)
        files_v.setSpacing(8)
        self.select_image_button = bind(QPushButton(), lambda: tr("btn.add_images"))
        self.image_path_display = QLineEdit()
        self.image_path_display.setReadOnly(True)
        bind(self.image_path_display, lambda: tr("ph.none"), "setPlaceholderText")
        self.image_path_display.setMinimumWidth(70)
        self.view_images_button = bind(QPushButton(), lambda: tr("btn.view"))
        self.view_images_button.setEnabled(False)
        files_v.addLayout(row(self.select_image_button, self.image_path_display, self.view_images_button, stretch_index=1))
        self.select_file_button = bind(QPushButton(), lambda: tr("btn.add_pdfs"))
        self.pdf_path_display = QLineEdit()
        self.pdf_path_display.setReadOnly(True)
        bind(self.pdf_path_display, lambda: tr("ph.none"), "setPlaceholderText")
        self.pdf_path_display.setMinimumWidth(70)
        files_v.addLayout(row(self.select_file_button, self.pdf_path_display, stretch_index=1))

        self.all_pages_checkbox = bind(QCheckBox(), lambda: tr("chk.all_pages"))
        self.all_pages_checkbox.setChecked(True)
        bind(self.all_pages_checkbox, lambda: tr("tip.all_pages"), "setToolTip")
        self.start_page_spin = QSpinBox()
        self.start_page_spin.setRange(1, 9999)
        self.start_page_spin.setValue(1)
        self.start_page_spin.setEnabled(False)
        self.end_page_spin = QSpinBox()
        self.end_page_spin.setRange(1, 9999)
        self.end_page_spin.setValue(10)
        self.end_page_spin.setEnabled(False)
        self.pages_hint = bind(QLabel(), lambda: tr("hint.pages_pdf_only"))
        self.pages_hint.setObjectName("muted")
        self.pages_hint.setWordWrap(True)
        pages_row = QHBoxLayout()
        files_v.addWidget(self.all_pages_checkbox)
        pages_row.addStretch(1)
        from_label, to_label = bind(QLabel(), lambda: tr("lbl.page_from")), bind(QLabel(), lambda: tr("lbl.page_to"))
        from_label.setObjectName("muted")
        to_label.setObjectName("muted")
        for w in (from_label, self.start_page_spin, to_label, self.end_page_spin):
            pages_row.addWidget(w)
        files_v.addLayout(pages_row)
        files_v.addWidget(self.pages_hint)

        # ---- Options ----
        options_box = bind(QGroupBox(), lambda: tr("group.options"), "setTitle")
        options_v = QVBoxLayout(options_box)
        options_v.setSpacing(6)
        self.pdf_extras_widget = QWidget()
        bx_lay = QVBoxLayout(self.pdf_extras_widget)
        bx_lay.setContentsMargins(0, 0, 0, 0)
        bx_lay.setSpacing(6)
        self.native_pdf_checkbox = bind(QCheckBox(), lambda: tr("chk.native_pdf"))
        bind(self.native_pdf_checkbox, lambda: tr("tip.native_pdf"), "setToolTip")
        self.download_figures_checkbox = bind(QCheckBox(), lambda: tr("chk.download_figures"))
        bind(self.download_figures_checkbox, lambda: tr("tip.download_figures"), "setToolTip")
        bx_lay.addWidget(self.native_pdf_checkbox)
        bx_lay.addWidget(self.download_figures_checkbox)
        options_v.addWidget(self.pdf_extras_widget)
        self.autosave_docx_checkbox = bind(QCheckBox(), lambda: tr("chk.autosave_docx"))
        bind(self.autosave_docx_checkbox, lambda: tr("tip.autosave_docx"), "setToolTip")
        options_v.addWidget(self.autosave_docx_checkbox)

        self.toggle_settings_btn = bind(QPushButton(), lambda: tr("btn.advanced_closed"))
        self.toggle_settings_btn.setObjectName("link")
        self.toggle_settings_btn.setCheckable(True)
        self.toggle_settings_btn.setChecked(False)
        self.toggle_settings_btn.clicked.connect(self.toggle_settings_visibility)
        options_v.addWidget(self.toggle_settings_btn)

        self.settings_container = QWidget()
        settings_layout = QVBoxLayout(self.settings_container)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.setSpacing(8)

        def panel(title):
            frame = QFrame()
            frame.setObjectName("panel")
            v = QVBoxLayout(frame)
            v.setSpacing(6)
            v.addWidget(label(title, name="muted"))
            return frame, v

        def setting(text, widget, v):
            widget.setMinimumWidth(110)
            r = QHBoxLayout()
            r.addWidget(label(text), 1)
            r.addWidget(widget)
            v.addLayout(r)

        pre_frame, pre_v = panel(lambda: tr("panel.preprocessing"))
        self.binarization_checkbox = bind(QCheckBox(), lambda: tr("chk.binarize"))
        bind(self.binarization_checkbox, lambda: tr("tip.binarize"), "setToolTip")
        self.binarization_checkbox.setChecked(True)
        self.denoising_checkbox = bind(QCheckBox(), lambda: tr("chk.denoise"))
        bind(self.denoising_checkbox, lambda: tr("tip.denoise"), "setToolTip")
        self.denoising_checkbox.setChecked(True)
        pre_v.addWidget(self.binarization_checkbox)
        pre_v.addWidget(self.denoising_checkbox)
        self.dpi_spin = QSpinBox()
        self.dpi_spin.setRange(100, 600)
        self.dpi_spin.setSingleStep(50)
        self.dpi_spin.setValue(150)
        setting(lambda: tr("lbl.dpi"), self.dpi_spin, pre_v)
        self.resize_factor_spin = QDoubleSpinBox()
        self.resize_factor_spin.setRange(0.25, 1.0)
        self.resize_factor_spin.setSingleStep(0.05)
        self.resize_factor_spin.setValue(1.0)
        bind(self.resize_factor_spin, lambda: tr("tip.resize_factor"), "setToolTip")
        setting(lambda: tr("lbl.resize_factor"), self.resize_factor_spin, pre_v)
        settings_layout.addWidget(pre_frame)

        batch_frame, batch_v = panel(lambda: tr("panel.batches"))
        self.columns_spin = QSpinBox()
        self.columns_spin.setRange(1, 5)
        self.columns_spin.setValue(1)
        bind(self.columns_spin, lambda: tr("tip.columns"), "setToolTip")
        setting(lambda: tr("lbl.columns"), self.columns_spin, batch_v)
        self.image_batch_spin = QSpinBox()
        self.image_batch_spin.setRange(1, 50)
        self.image_batch_spin.setValue(10)
        setting(lambda: tr("lbl.gemini_batch"), self.image_batch_spin, batch_v)
        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(5, 600)
        self.delay_spin.setValue(60)
        setting(lambda: tr("lbl.delay"), self.delay_spin, batch_v)
        settings_layout.addWidget(batch_frame)
        options_v.addWidget(self.settings_container)
        self.settings_container.setVisible(False)

        self.toggle_prompt_btn = bind(QPushButton(), lambda: tr("btn.prompt_closed"))
        self.toggle_prompt_btn.setObjectName("link")
        self.toggle_prompt_btn.setCheckable(True)
        self.toggle_prompt_btn.setChecked(False)
        self.toggle_prompt_btn.clicked.connect(self.toggle_prompt_visibility)
        options_v.addWidget(self.toggle_prompt_btn)
        self.prompt_container = QWidget()
        prompt_layout = QVBoxLayout(self.prompt_container)
        prompt_layout.setContentsMargins(0, 0, 0, 0)
        prompt_layout.addWidget(label(lambda: tr("lbl.prompt_for_gemini"), name="muted"))
        self.prompt_input = QTextEdit()
        self.prompt_input.setPlainText(self.DEFAULT_OCR_PROMPT)
        self.prompt_input.setMinimumHeight(140)
        prompt_layout.addWidget(self.prompt_input)
        options_v.addWidget(self.prompt_container)
        self.prompt_container.setVisible(False)

        for box in (engine_box, files_box, options_box):
            body_v.addWidget(box)
        body_v.addStretch(1)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setWidget(body)
        self.scroll_area.viewport().setAutoFillBackground(False)
        left_v.addWidget(self.scroll_area, 1)

        # ---- pinned: Start / Stop, import / export, theme ----
        self.send_button = bind(QPushButton(), lambda: tr("btn.start"))
        self.send_button.setObjectName("primary")
        self.send_button.setEnabled(False)
        self.stop_button = bind(QPushButton(), lambda: tr("btn.stop"))
        self.stop_button.setObjectName("danger")
        self.stop_button.setEnabled(False)
        action_layout = QHBoxLayout()
        action_layout.setSpacing(10)
        action_layout.addWidget(self.send_button, 2)
        action_layout.addWidget(self.stop_button, 1)
        left_v.addLayout(action_layout)

        self.import_settings_button = bind(QPushButton(), lambda: tr("btn.import_settings"))
        self.export_settings_button = bind(QPushButton(), lambda: tr("btn.export_settings"))
        for b in (self.import_settings_button, self.export_settings_button):
            b.setObjectName("link")
        self.theme_combo = QComboBox()
        self.theme_combo.setObjectName("themeSelector")
        self.theme_combo.addItems([tr("theme.system"), tr("theme.light"), tr("theme.dark")])
        self.theme_combo.setCurrentIndex(THEME_MODES.index(self.theme_manager.mode))
        self.theme_combo.setFixedWidth(160)
        footer = QHBoxLayout()
        footer.addWidget(self.import_settings_button)
        footer.addWidget(self.export_settings_button)
        footer.addStretch(1)
        left_v.addLayout(footer)
        preferences = QHBoxLayout()
        self.language_combo = QComboBox()
        self.language_combo.setObjectName("languageSelector")
        self.language_combo.addItem("English", "en")
        self.language_combo.addItem("简体中文", "zh")
        self.language_combo.addItem("العربية", "ar")
        self.language_combo.setCurrentIndex(self.language_combo.findData(current_language()))
        preferences.addWidget(label(lambda: tr("field.language")))
        preferences.addWidget(self.language_combo, 1)
        preferences.addWidget(self.theme_combo)
        left_v.addLayout(preferences)

        # ============ right column: result, status, details ============
        right = QWidget()
        right_v = QVBoxLayout(right)
        right_v.setContentsMargins(0, 0, 0, 0)
        right_v.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(label(lambda: tr("lbl.result"), name="h"))
        head.addWidget(label(lambda: tr("pill.markdown"), name="pill"))
        head.addStretch(1)
        self.save_button = bind(QPushButton(), lambda: tr("btn.save"))
        self.save_button.setEnabled(False)
        self.copy_word_button = bind(QPushButton(), lambda: tr("btn.copy_word"))
        self.copy_word_button.setEnabled(False)
        bind(self.copy_word_button, lambda: tr("tip.copy_word"), "setToolTip")
        self.clear_button = bind(QPushButton(), lambda: tr("btn.clear"))
        bind(self.clear_button, lambda: tr("tip.clear"), "setToolTip")
        for b in (self.save_button, self.copy_word_button, self.clear_button):
            head.addWidget(b)
        right_v.addLayout(head)

        self.response_output = QTextEdit()
        self.response_output.setReadOnly(True)
        self.response_output.setObjectName("responseOutputBox")
        bind(self.response_output, lambda: tr("ph.results"), "setPlaceholderText")
        right_v.addWidget(self.response_output, 1)

        self.status_label = ElidedLabel()
        self.status_label.setObjectName("status")
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setMinimumWidth(90)
        status_row = QHBoxLayout()
        status_row.addWidget(self.status_label, 3)
        status_row.addWidget(self.progress_bar, 2)
        right_v.addLayout(status_row)

        self.details_button = bind(QPushButton(), lambda: tr("btn.details_closed"))
        self.details_button.setObjectName("link")
        self.details_button.setCheckable(True)
        self.issues_button = QPushButton()
        self.issues_button.setObjectName("issues")
        self.issues_button.setVisible(False)
        right_v.addLayout(row(self.details_button, self.issues_button, stretch_index=0))
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setObjectName("log")
        self.log_output.setMaximumHeight(150)
        self.log_output.setVisible(False)
        right_v.addWidget(self.log_output)

        outer.addWidget(left)
        outer.addWidget(right, 1)

    # ------------------------------------------------------------------ connection status
    def _credentials_present(self):
        ok = bool(self.api_key_input.text().strip())
        if self.engine_combo.currentIndex() == 2:
            ok = ok and bool(self.secret_code_input.text().strip())
        return ok

    def _set_connection_state(self, state, collapse=True):
        self._connection_state = state
        self.connection_chip.setText(tr(f"chip.{state}"))
        self.connection_chip.setProperty("state", state)
        self.connection_chip.style().unpolish(self.connection_chip)
        self.connection_chip.style().polish(self.connection_chip)
        self.connection_chip.setToolTip(tr(f"chip_tip.{state}"))
        self._update_connection_summary()
        if collapse and state == "verified" and self.edit_connection_button.isChecked():
            self.edit_connection_button.setChecked(False)
            self.toggle_connection_details(False)

    @Slot()
    def _connection_inputs_changed(self, *_):
        """Engine, credentials, proxy or URL changed: an earlier test result no longer applies."""
        if self._test_running:
            self._test_changed = True
        self._set_connection_state("configured" if self._credentials_present() else "none")
        self.check_inputs()

    def _update_connection_summary(self):
        engine = self.engine_combo.currentText()
        text = engine
        if self.engine_combo.currentIndex() == 0:
            text = tr("conn.summary_model", engine=engine, model=self.model_combo.currentText())
        elif self.engine_combo.currentIndex() == 1 and self.custom_url_input.text().strip():
            text = tr("conn.summary_custom_url", engine=engine)
        self.connection_summary.setFullText(text)

    @Slot(bool)
    def toggle_connection_details(self, checked):
        self.connection_details.setVisible(checked)
        self.edit_connection_button.setText(tr("conn.edit_open") if checked else tr("conn.edit_closed"))

    @Slot()
    def _mark_unsaved(self):
        self._unsaved_results = True
        self._close_after_job = False

    def _can_leave_results(self):
        if not self._unsaved_results:
            return True
        choice = QMessageBox.warning(
            self, tr("dlg.unsaved_title"), tr("dlg.unsaved_text"),
            QMessageBox.Save | QMessageBox.Cancel | QMessageBox.Discard, QMessageBox.Cancel)
        if choice == QMessageBox.Save:
            self.save_results_to_file()
            return not self._unsaved_results
        return choice == QMessageBox.Discard


    def closeEvent(self, event):
        """Closing during OCR would destroy a running thread, so ask, stop the job, and close afterwards."""
        if self._job_running and not self._close_after_job:
            answer = QMessageBox.question(
                self, tr("dlg.close_title"), tr("dlg.close_text"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            if self._job_running:          # still running: stop it, and close when it has ended
                self._close_after_job = True
                self.stop_request()
                self._render_status()
                event.ignore()
                return
            # The job ended while the question was open: nothing is left to wait for, so close now.
        if self._job_running:       # already stopping; the window closes as soon as the job ends
            event.ignore()
            return
        if not self._can_leave_results():
            event.ignore()
            return
        thread = self.ocr_thread
        if thread is not None and thread.isRunning():
            self._close_after_job = True
            event.ignore()
            return
        event.accept()

    @Slot()
    def show_details(self):
        self.details_button.setChecked(True)

    @Slot()
    def show_issues_dialog(self):
        """Reopen the list of problems from the last run, and show the log next to it."""
        self.details_button.setChecked(True)
        if self._issues:
            QMessageBox.warning(self, tr("dlg.issues_title"),
                                _redact("\n".join(f"• {issue}" for issue in self._issues), self._secrets_now()))

    @Slot(bool)
    def toggle_details(self, checked):
        self.log_output.setVisible(checked)
        self.details_button.setText(tr("btn.details_open") if checked else tr("btn.details_closed"))

    @Slot(int)
    def on_theme_changed(self, index):
        self.theme_manager.set_mode(THEME_MODES[index])

    # ------------------------------------------------------------------ status line and progress
    def _idle_text(self):
        if self._final_status:
            return self._final_status
        parts = []
        n_img, n_pdf = len(self.current_image_paths), len(self.current_file_paths)
        if n_img:
            parts.append(tr_count("count.images", n_img))
        if n_pdf:
            parts.append(tr_count("count.pdfs", n_pdf))
        return tr("status.ready", items=" + ".join(parts)) if parts else tr("status.idle_empty")

    @Slot()
    def _render_status(self):
        if self._job_running:
            elapsed = int(time.monotonic() - self._job_started)
            if self._stopping:
                text = tr("status.stopping_close") if self._close_after_job else tr("status.stopping")
                subject = ""
            else:
                text, subject = (self._progress_text or tr("status.starting")), self._progress_subject
            full = f"{text}  ·  {elapsed // 60:02d}:{elapsed % 60:02d}" + (f"  ·  {subject}" if subject else "")
            self.status_label.setFullText(full)
        else:
            self.status_label.setFullText(self._idle_text())

    @Slot(int, int, str)
    def handle_progress(self, done, total, label):
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(done)
            self._progress_text = tr("status.progress", done=done, total=total)
        else:
            self.progress_bar.setRange(0, 0)         # unknown length: indeterminate
            self._progress_text = tr("status.working")
        self._progress_subject = label
        self._render_status()

    def _set_running_ui(self, running):
        self._job_running = running
        self.language_combo.setEnabled(not (running or self._test_running))
        self._stopping = False
        self.scroll_area.setEnabled(not running)
        self.import_settings_button.setEnabled(not running)
        self.clear_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        if running:
            self.status_bar.clearMessage()
            self._recovered = False
            self._job_started = time.monotonic()
            self._progress_text = ""
            self._progress_subject = ""
            self._final_status = None
            self.issues_button.setVisible(False)
            self.progress_bar.setRange(0, 0)
            self._issues = []
            self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        self._render_status()

    @Slot()
    def _update_pages_state(self):
        has_pdf = bool(self.current_file_paths)
        free = has_pdf and not self.all_pages_checkbox.isChecked()
        self.all_pages_checkbox.setEnabled(has_pdf)
        self.start_page_spin.setEnabled(free)
        self.end_page_spin.setEnabled(free)
        self.pages_hint.setVisible(not has_pdf)

    @Slot(bool)
    def toggle_settings_visibility(self, checked):
        self.settings_container.setVisible(checked)
        self.toggle_settings_btn.setText(tr("btn.advanced_open") if checked else tr("btn.advanced_closed"))

    @Slot(bool)
    def toggle_prompt_visibility(self, checked):
        self.prompt_container.setVisible(checked)
        self.toggle_prompt_btn.setText(tr("btn.prompt_open") if checked else tr("btn.prompt_closed"))

    @Slot()
    def toggle_engine_ui(self):
        # Keep API keys separate per engine, so a key typed for one provider is never
        # sent to another when the engine selection changes.
        new_idx = self.engine_combo.currentIndex()
        prev_idx = self._active_engine_idx
        if prev_idx is not None and prev_idx != new_idx:
            self._engine_keys[prev_idx] = self.api_key_input.text()
            self.api_key_input.setText(self._engine_keys.get(new_idx, ""))
        self._active_engine_idx = new_idx
        idx = self.engine_combo.currentIndex()
        is_gemini = (idx == 0)
        is_baidu = (idx == 1)
        is_textin = (idx == 2)
        is_mineru = (idx == 3)
        
        # Smartly swap engine widgets
        self.gemini_widget.setVisible(is_gemini)
        self.baidu_widget.setVisible(is_baidu)
        
        self.secret_code_container.setVisible(is_textin)
        self.proxy_container.setVisible(not is_baidu)
        
        self._engine_labels()
        self._connection_inputs_changed()

    def _engine_labels(self):
        idx = self.engine_combo.currentIndex()
        is_gemini, is_baidu, is_textin, is_mineru = idx == 0, idx == 1, idx == 2, idx == 3
        # Change Main API Key label based on engine
        if is_textin:
            self.api_label.setText(tr("field.app_id"))
            self.api_key_input.setPlaceholderText(tr("ph.app_id"))
        elif is_mineru:
            self.api_label.setText(tr("field.api_token"))
            self.api_key_input.setPlaceholderText(tr("ph.mineru_token"))
        else:
            self.api_label.setText(tr("field.api_key"))
            self.api_key_input.setPlaceholderText(tr("ph.api_key"))

        # Disable prompt and its toggle button when non-Gemini is active
        self.prompt_input.setEnabled(is_gemini)
        self.toggle_prompt_btn.setEnabled(is_gemini)
        
        # Enable / Disable Specific Checkboxes
        self.native_pdf_checkbox.setEnabled(not is_gemini)
        self.download_figures_checkbox.setEnabled(is_baidu or is_mineru)
        
        if not is_gemini:
            self.image_batch_spin.setToolTip(tr("tip.batch_non_gemini"))
            self.prompt_input.setPlaceholderText(tr("ph.prompt_disabled"))
        else:
            self.image_batch_spin.setToolTip("")
            self.prompt_input.setPlaceholderText("")
            

    @Slot()
    def export_settings_to_file(self):
        file_path, _ = QFileDialog.getSaveFileName(self, tr("dlg.export_settings_title"), "", tr("filter.json"))
        if not file_path: return
        settings = {
            "engine_index": self.engine_combo.currentIndex(),
            "baidu_prompt": self.baidu_prompt_combo.currentIndex(),
            "custom_url": self.custom_url_input.text().strip(),
            "proxy": self.proxy_input.text().strip(),
            "model_id": self.model_combo.currentText(),
            "prompt": self.prompt_input.toPlainText(),
            "binarization": self.binarization_checkbox.isChecked(),
            "denoising": self.denoising_checkbox.isChecked(),
            "dpi": self.dpi_spin.value(),
            "resize_factor": self.resize_factor_spin.value(),
            "columns": self.columns_spin.value(),
            "batch_size": self.image_batch_spin.value(),
            "delay": self.delay_spin.value(),
            "all_pages": self.all_pages_checkbox.isChecked(),
            "start_page": self.start_page_spin.value(),
            "end_page": self.end_page_spin.value(),
            "native_pdf": self.native_pdf_checkbox.isChecked(),
            "download_figures": self.download_figures_checkbox.isChecked(),
            "autosave_docx": self.autosave_docx_checkbox.isChecked()
        }
        answer = QMessageBox.question(
            self, tr("dlg.credentials_title"), tr("dlg.credentials_text"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            settings["api_key"] = self.api_key_input.text().strip()
            settings["secret_code"] = self.secret_code_input.text().strip()
        else:
            settings["proxy"] = _public_endpoint(settings["proxy"], proxy=True)
            settings["custom_url"] = _public_endpoint(settings["custom_url"])
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=4, ensure_ascii=False)
            self.append_to_log(tr("log.settings_exported", path=file_path))
            self.status_bar.showMessage(tr("msg.settings_exported"), 5000)
        except Exception as e:
            self.append_to_log(tr("log.settings_export_failed", error=type(e).__name__))

    @Slot()
    def import_settings_from_file(self):
        file_path, _ = QFileDialog.getOpenFileName(self, tr("dlg.import_settings_title"), "", tr("filter.json"))
        if not file_path: return
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            
            if "engine_index" in data: self.engine_combo.setCurrentIndex(data["engine_index"])
            if "baidu_prompt" in data: self.baidu_prompt_combo.setCurrentIndex(data["baidu_prompt"])
            if "api_key" in data: self.api_key_input.setText(data["api_key"])
            if "secret_code" in data: self.secret_code_input.setText(data["secret_code"])
            if "custom_url" in data: self.custom_url_input.setText(data["custom_url"])
            if "proxy" in data: self.proxy_input.setText(data["proxy"])
            if "model_id" in data or "model_index" in data:
                model = imported_model(data)
                self.model_combo.setCurrentIndex(GEMINI_MODELS.index(model) if model else -1)
                if not model:
                    self.edit_connection_button.setChecked(True)
                    self.append_to_log(tr("model.choose"))
                    if self.engine_combo.currentIndex() == 0:
                        QMessageBox.warning(self, tr("field.model"), tr("model.choose"))
            if "prompt" in data: self.prompt_input.setPlainText(data["prompt"])
            if "binarization" in data: self.binarization_checkbox.setChecked(data["binarization"])
            if "denoising" in data: self.denoising_checkbox.setChecked(data["denoising"])
            if "dpi" in data: self.dpi_spin.setValue(data["dpi"])
            if "resize_factor" in data: self.resize_factor_spin.setValue(data["resize_factor"])
            if "columns" in data: self.columns_spin.setValue(data["columns"])
            if "batch_size" in data: self.image_batch_spin.setValue(data["batch_size"])
            if "delay" in data: self.delay_spin.setValue(data["delay"])
            if "all_pages" in data:
                self.all_pages_checkbox.setChecked(data["all_pages"])
                self.toggle_page_spins(Qt.Checked if data["all_pages"] else Qt.Unchecked)
            if "start_page" in data: self.start_page_spin.setValue(data["start_page"])
            if "end_page" in data: self.end_page_spin.setValue(data["end_page"])
            if "native_pdf" in data: self.native_pdf_checkbox.setChecked(data["native_pdf"])
            if "download_figures" in data: self.download_figures_checkbox.setChecked(data["download_figures"])
            if "autosave_docx" in data: self.autosave_docx_checkbox.setChecked(data["autosave_docx"])
            
            self.append_to_log(tr("log.settings_imported", path=file_path))
            self.status_bar.showMessage(tr("msg.settings_imported"), 5000)
        except Exception as e:
            self.append_to_log(tr("log.settings_import_failed", error=type(e).__name__))

    @Slot(int)
    def toggle_page_spins(self, state=None):
        self._update_pages_state()

    def _secrets_now(self):
        """Credentials currently typed in the window (and an authenticated proxy's user and password)."""
        return (self.api_key_input.text().strip(), self.secret_code_input.text().strip()) \
            + _proxy_secrets(self.proxy_input.text().strip())

    @Slot(str)
    def append_to_log(self, message):
        """The one place every log line passes through: credentials never reach Details."""
        message = _redact(str(message), self._secrets_now())
        now = QDateTime.currentDateTime().toString("yyyy-MM-dd hh:mm:ss")
        cursor = self.log_output.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(("" if self.log_output.document().isEmpty() else "\n") + f"[{now}] {message}")
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    @Slot()
    def save_results_to_file(self):
        text_to_save = self.response_output.toPlainText()
        if not text_to_save: return
        filters = ";;".join([tr("filter.word"), tr("filter.md_rtl"), tr("filter.md_plain"),
                             tr("filter.csv"), tr("filter.txt"), tr("filter.all")])
        file_path, selected_filter = QFileDialog.getSaveFileName(self, tr("dlg.save_result_title"), "", filters)
        if not file_path: return
        try:
            extension = {tr("filter.word"): ".docx", tr("filter.md_plain"): ".md",
                         tr("filter.md_rtl"): ".md", tr("filter.csv"): ".csv", tr("filter.txt"): ".txt"}
            if not os.path.splitext(file_path)[1] and selected_filter in extension:
                file_path += extension[selected_filter]
                if os.path.lexists(file_path):
                    raise FileExistsError(file_path)
            lower = file_path.lower()
            saved_path = file_path
            if lower.endswith('.csv'): saved_path = self.save_as_csv(text_to_save, file_path)
            elif lower.endswith('.docx') or selected_filter == tr("filter.word"):
                if not lower.endswith(".docx"):
                    file_path += ".docx"
                    if os.path.lexists(file_path):
                        raise FileExistsError(file_path)
                self.save_as_docx(text_to_save, file_path)
                saved_path = file_path
            elif selected_filter == tr("filter.md_rtl"):
                self.save_as_text(prepare_markdown(text_to_save, mode="html"), file_path)
            else: self.save_as_text(text_to_save, file_path)
            self.append_to_log(tr("log.result_saved", path=saved_path))
            # CSV only saves tables, so it cannot clear the unsaved-document guard.
            if not self._job_running and not lower.endswith(".csv"):
                self._recovered = self._recovered or self._unsaved_results
                self._unsaved_results = False
                if self._final_status:
                    self._final_status = self._completion_text()
                    self._render_status()
        except Exception as e:
            message = tr("log.save_failed", error=type(e).__name__)
            self.append_to_log(message)
            self.status_bar.showMessage(message, 8000)

    def save_as_docx(self, text, path):
        export_docx(text, path, tidy_punctuation=True)
        self.status_bar.showMessage(tr("msg.saved_word", path=path), 5000)

    @Slot()
    def copy_for_word(self):
        text = self.response_output.toPlainText()
        if not text.strip(): return
        mime = QMimeData()
        mime.setHtml(markdown_to_html(text, full_page=True))
        mime.setText(text)  # plain-text fallback for editors that ignore HTML
        QApplication.clipboard().setMimeData(mime)
        self.status_bar.showMessage(tr("msg.copied_word"), 5000)

    def save_as_text(self, text, path):
        with open(path, 'w', encoding='utf-8') as f: f.write(text)
        self.status_bar.showMessage(tr("msg.saved_text", path=path), 5000)

    def save_as_csv(self, markdown_text, path):
        """Returns the path that was actually written: the .csv, or the .txt fallback."""
        try:
            rows = markdown_tables_for_csv(markdown_text)
            if not rows: raise Exception("No Markdown table found")
            with open(path, 'w', newline='', encoding='utf-8-sig') as f:
                csv.writer(f).writerows(rows)
            self.status_bar.showMessage(tr("msg.saved_csv", path=path), 5000)
            return path
        except Exception as e:
            text_path = os.path.splitext(path)[0] + ".txt"
            self.append_to_log(tr("log.csv_fallback", error=type(e).__name__, path=text_path))
            with _publish_new(text_path) as stream:
                stream.write(markdown_text.encode("utf-8"))
            self.status_bar.showMessage(tr("msg.csv_failed", error=type(e).__name__), 7000)
            return text_path

    @Slot()
    def clear_all_inputs(self):
        if not self._can_leave_results():
            return
        self._unsaved_results = False
        self.api_key_input.clear()
        self.secret_code_input.clear()
        self.custom_url_input.clear()
        self.prompt_input.setPlainText(self.DEFAULT_OCR_PROMPT)
        self.response_output.clear()
        self.current_image_paths =[]
        self.current_file_paths =[]
        self.image_path_display.clear()
        self.pdf_path_display.clear()
        self.view_images_button.setEnabled(False)
        self._engine_keys = {0: "", 1: "", 2: "", 3: ""}
        self.engine_combo.setCurrentIndex(0)
        self.baidu_prompt_combo.setCurrentIndex(0)
        self.model_combo.setCurrentIndex(0)
        self.binarization_checkbox.setChecked(True)
        self.denoising_checkbox.setChecked(True)
        self.dpi_spin.setValue(150)
        self.resize_factor_spin.setValue(1.0)
        self.columns_spin.setValue(1)
        self.image_batch_spin.setValue(10)
        self.delay_spin.setValue(60)
        self.proxy_input.clear()
        self.native_pdf_checkbox.setChecked(False)
        self.download_figures_checkbox.setChecked(False)
        self.autosave_docx_checkbox.setChecked(False)
        
        self.all_pages_checkbox.setChecked(True)
        self.start_page_spin.setValue(1)
        self.end_page_spin.setValue(10)
        self.toggle_page_spins(Qt.Checked)
        
        self._final_status = None
        self._issues = []
        self.issues_button.setVisible(False)
        self.status_bar.showMessage(tr("msg.cleared"))
        self.append_to_log(tr("log.cleared"))
        self.log_output.clear()
        self.check_inputs()

    @Slot()
    def check_inputs(self):
        api_ok = bool(self.api_key_input.text().strip())
        
        if self.engine_combo.currentIndex() == 2:
            api_ok = api_ok and bool(self.secret_code_input.text().strip())
            
        image_ok = bool(self.current_image_paths)
        file_ok = bool(self.current_file_paths)
        
        # Never re-enable Send while a job is running (it would start a second worker).
        model_ok = self.engine_combo.currentIndex() != 0 or self.model_combo.currentText() in GEMINI_MODELS
        self.send_button.setEnabled(api_ok and model_ok and (image_ok or file_ok) and not self._job_running)
        self.view_images_button.setEnabled(image_ok and not self._job_running)
        self._update_pages_state()
        self._render_status()

    @Slot()
    def check_save_button_status(self):
        response_ok = bool(self.response_output.toPlainText().strip()); self.save_button.setEnabled(response_ok)
        self.copy_word_button.setEnabled(response_ok)

    @Slot()
    def open_image_dialog(self):
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.ExistingFiles)
        dialog.setOption(QFileDialog.DontUseNativeDialog, True)
        dialog.setNameFilter(tr("filter.images"))
        dialog.setWindowTitle(tr("btn.add_images"))
        
        open_folder_button = QPushButton(tr("btn.select_folder"))
        try:
             dialog.layout().addWidget(open_folder_button)
        except Exception:
             pass

        folder_selected =[]
        @Slot()
        def on_folder_button_clicked():
            folder_path = QFileDialog.getExistingDirectory(self, tr("dlg.select_image_folder"))
            if folder_path:
                for filename in os.listdir(folder_path):
                    if filename.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
                        folder_selected.append(os.path.join(folder_path, filename))
            dialog.done(QDialog.Accepted)
            
        open_folder_button.clicked.connect(on_folder_button_clicked)
        
        if dialog.exec() == QDialog.Accepted:
            file_paths = list(dialog.selectedFiles())
            if folder_selected:
                file_paths = folder_selected
            
            if file_paths:
                self.current_image_paths = file_paths
                self._final_status = None
                self.image_path_display.setText(tr_count("count.images", len(file_paths)))
                self.image_path_display.setToolTip("\n".join(file_paths[:20]) + ("\n…" if len(file_paths) > 20 else ""))
                self.append_to_log(tr("log.images_loaded", count=len(file_paths)))
            else:
                self.current_image_paths =[]
                self.image_path_display.clear()
        
        self.check_inputs()

    @Slot()
    def show_image_previewer(self):
        if not self.current_image_paths: return
        dialog = ImagePreviewDialog(self.current_image_paths, self); dialog.exec()

    @Slot()
    def open_file_dialog(self):
        file_paths, _ = QFileDialog.getOpenFileNames(self, tr("dlg.select_pdfs_title"), "", tr("filter.pdf"))
        
        if file_paths:
            self.current_file_paths = file_paths
            self._final_status = None
            if len(file_paths) == 1:
                self.pdf_path_display.setText(f"{os.path.basename(file_paths[0])}")
            else:
                self.pdf_path_display.setText(tr_count("count.pdfs", len(file_paths)))
            self.pdf_path_display.setToolTip("\n".join(file_paths[:20]) + ("\n…" if len(file_paths) > 20 else ""))
            self.append_to_log(tr("log.pdfs_loaded", count=len(file_paths)))
        else:
            return   # dialog cancelled: keep the current selection
            
        if file_paths:
            if len(file_paths) == 1:
                try:
                    doc = pymupdf.open(file_paths[0])
                    num_pages = len(doc)
                    self.start_page_spin.setRange(1, num_pages)
                    self.end_page_spin.setRange(1, num_pages)
                    self.end_page_spin.setValue(num_pages)
                    self.append_to_log(tr("log.pdf_pages", count=num_pages))
                    doc.close()
                except Exception as e:
                    self.append_to_log(tr("log.pdf_read_failed", error=type(e).__name__))
                    self.start_page_spin.setRange(1, 9999)
                    self.end_page_spin.setRange(1, 9999)
            else:
                self.start_page_spin.setRange(1, 9999)
                self.end_page_spin.setRange(1, 9999)

        self.check_inputs()

    @Slot()
    def _connection_snapshot(self):
        return (self.engine_combo.currentIndex(), self.api_key_input.text().strip(), self.secret_code_input.text().strip(),
                self.proxy_input.text().strip(), self.custom_url_input.text().strip(), self.model_combo.currentText())

    def test_connection(self):
        """Checks the server in a background thread, so the window stays responsive."""
        api_key = self.api_key_input.text().strip()
        engine_idx = self.engine_combo.currentIndex()
        secret_code = self.secret_code_input.text().strip()

        if not api_key:
            self.append_to_log(tr("log.missing_credentials"))
            self.status_bar.showMessage(tr("msg.missing_credentials"), 3000)
            return
        if engine_idx == 2 and not secret_code:
            self.append_to_log(tr("log.missing_secret"))
            self.status_bar.showMessage(tr("msg.missing_secret"), 5000)
            self._connection_inputs_changed()
            return
        if self._test_running:
            return

        self._test_running = True
        self._test_changed = False
        self.language_combo.setEnabled(False)
        self._test_token += 1
        self._test_snapshot = self._connection_snapshot()
        self.append_to_log(tr("log.testing"))
        self._set_connection_state("testing")
        self.test_conn_button.setEnabled(False)
        self.status_bar.showMessage(tr("msg.testing"), 0)
        threading.Thread(
            target=_connection_test_thread, daemon=True,
            args=(self._test_bridge, self._test_token, engine_idx, api_key, secret_code,
                  self.proxy_input.text(), self.custom_url_input.text(), self.model_combo.currentText())).start()

    @Slot(int, str, str, list)
    def _on_test_finished(self, token, state, status, lines):
        if token != self._test_token:
            return
        self._test_running = False
        self.language_combo.setEnabled(not self._job_running)
        self.test_conn_button.setEnabled(True)
        stale = self._test_changed or self._connection_snapshot() != self._test_snapshot
        self._test_snapshot = None
        if stale:
            self.status_bar.clearMessage()
            self.append_to_log(tr("log.test_settings_changed"))
            self._connection_inputs_changed()
            return
        for line in lines:
            self.append_to_log(line)
        self.status_bar.showMessage(status, 5000)
        self._set_connection_state(state)

    @Slot()
    def start_request(self):
        if self._job_running:
            return
        engine = self.engine_combo.currentText()
        custom_url = self.custom_url_input.text().strip()
        
        if engine == "Baidu PaddleOCR-VL" and not custom_url:
            custom_url = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"

        user_proxy = self.proxy_input.text().strip() if self.engine_combo.currentIndex() != 1 else ""
        
        api_key = self.api_key_input.text().strip()
        secret_code = self.secret_code_input.text().strip()
        model = self.model_combo.currentText()
        if engine == "Google Gemini" and model not in GEMINI_MODELS:
            self.handle_error(tr("model.choose"))
            return
        prompt = self.prompt_input.toPlainText()
        image_paths = self.current_image_paths
        file_paths = self.current_file_paths
        
        process_images_binarization = self.binarization_checkbox.isChecked()
        process_images_denoising = self.denoising_checkbox.isChecked()
        process_images_resize_factor = self.resize_factor_spin.value()
        
        pdf_dpi = self.dpi_spin.value()
        image_batch_size = self.image_batch_spin.value()
        delay_seconds = self.delay_spin.value()
        baidu_prompt_val = self.baidu_prompt_combo.currentText()
        
        native_pdf_val = self.native_pdf_checkbox.isChecked()
        download_figures_val = self.download_figures_checkbox.isChecked()
        autosave_docx_val = self.autosave_docx_checkbox.isChecked()
        
        num_columns = self.columns_spin.value()
        
        all_pages = self.all_pages_checkbox.isChecked()
        start_page = self.start_page_spin.value()
        end_page = self.end_page_spin.value()
        
        if file_paths and not all_pages and start_page > end_page:
            self.handle_error(tr("error.page_range"))
            return

        if not self._can_leave_results():
            return
        self._unsaved_results = False
        self.response_output.clear()
        self.append_to_log(tr("log.starting", engine=engine))
        if user_proxy:
            self.append_to_log(tr("log.proxy_routing"))
        self.ocr_thread = QThread()
        self.worker = RequestWorker(api_key, model, prompt, image_paths, file_paths,
                                    pdf_dpi, image_batch_size, delay_seconds,
                                    process_images_binarization,
                                    process_images_denoising,
                                    process_images_resize_factor,
                                    all_pages, start_page, end_page,
                                    num_columns,
                                    engine, custom_url, baidu_prompt_val,
                                    native_pdf_val, download_figures_val, secret_code,
                                    autosave_docx_val, proxy=user_proxy)
        self.worker.moveToThread(self.ocr_thread)
        self.worker.status_update.connect(self.append_to_log)
        self.worker.save_failed.connect(self._mark_unsaved)
        self.worker.outcome.connect(self.handle_outcome)
        
        self.worker.issues_report.connect(self.show_issues_report)
        
        self.ocr_thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.handle_partial_response)
        self.worker.error.connect(self.handle_error)
        self.worker.completed_all.connect(self.worker.deleteLater)
        self.worker.completed_all.connect(self.ocr_thread.quit)
        self.ocr_thread.finished.connect(self._worker_exited)
        self.ocr_thread.finished.connect(self.ocr_thread.deleteLater)
        self.worker.progress.connect(self.handle_progress)
        self._set_running_ui(True)
        self.ocr_thread.start()

    @Slot()
    def _worker_exited(self):
        self.ocr_thread = None
        self.worker = None
        self.handle_all_completed()

    @Slot()
    def stop_request(self):
        if hasattr(self, 'worker') and self.worker:
            self.append_to_log(tr("log.stop_sent"))
            self.status_bar.showMessage(tr("msg.stopping"), 3000)
            self.stop_button.setEnabled(False)
            self._stopping = True
            self.progress_bar.setRange(0, 0)
            self._render_status()
            self.worker.cancel()

    @Slot(list)
    def show_issues_report(self, issues):
        if not issues:
            self.status_bar.showMessage(tr("msg.no_errors"), 5000)
        else:
            self._issues = list(issues)
            self.issues_button.setText(tr_count("count.issues", len(issues)))
            self.issues_button.setVisible(True)
            self.details_button.setChecked(True)
            issue_text = _redact("\n".join([f"• {issue}" for issue in issues]), self._secrets_now())
            self.append_to_log(tr("log.issues_review", count=len(issues), issues=issue_text))
            
            QMessageBox.warning(self, tr("dlg.completed_issues_title"),
                                tr("dlg.completed_issues_text", count=len(issues), issues=issue_text))

    @Slot(str)
    def handle_partial_response(self, response_text):
        # Only document text enters this read-only pane. Never interpret OCR as HTML.
        cursor = self.response_output.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(("" if self.response_output.document().isEmpty() else "\n\n") + response_text)
        self.response_output.setTextCursor(cursor)
        self.status_bar.showMessage(tr("msg.partial_received"), 3000)
        self.append_to_log(tr("log.partial_received"))

    @Slot(str)
    def handle_outcome(self, outcome):
        self._last_outcome = outcome

    def _completion_text(self):
        if self._unsaved_results:
            if self._last_outcome == "cancelled":
                return tr("status.cancel_unsaved")
            if self._last_outcome == "failed":
                return tr("status.failed_unsaved")
            return tr("status.done_unsaved")
        if self._recovered:
            return tr("status.stop_recovered") if self._last_outcome == "cancelled" else tr("status.recovered")
        if self._last_outcome == "cancelled" and self.response_output.document().isEmpty():
            return tr("status.stop_empty")
        return {"completed": tr("status.done"),
                "completed_with_issues": tr("status.done_issues"),
                "cancelled": tr("status.stopped"),
                "failed": tr("status.failed")}.get(self._last_outcome, tr("status.finished"))

    @Slot()
    def handle_all_completed(self):
        self._set_running_ui(False)
        self._final_status = self._completion_text()
        if self._unsaved_results:
            self._close_after_job = False
        self._render_status()
        if self._close_after_job:
            QTimer.singleShot(0, self.close)
        if self._unsaved_results:
            self.status_bar.showMessage(self._final_status)
        elif self._last_outcome == "completed":
            self.status_bar.showMessage(tr("msg.all_completed"), 5000)
        elif self._last_outcome == "cancelled":
            self.status_bar.showMessage(tr("msg.stopped"), 8000)
        elif self._last_outcome == "completed_with_issues":
            self.status_bar.showMessage(tr("status.done_issues"), 8000)
        # A failure keeps the detailed error message visible.
        self.append_to_log(tr("log.thread_finished"))
        self.stop_button.setEnabled(False)
        self.check_inputs()

    @Slot(str)
    def handle_error(self, error_message):
        self.status_bar.showMessage(tr("msg.error", message=error_message), 10000)
        self.append_to_log(tr("log.error", message=error_message))
        self.stop_button.setEnabled(False)
        self.details_button.setChecked(True)
        self.check_inputs()

# --- 4. Run Application ---
if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().parent / "assets" / "OCRAIHub.png")))
    if "--check-locales" in sys.argv:
        # Exercise the frozen app without modifying the user's settings or going online.
        with tempfile.TemporaryDirectory() as folder:
            window = GeminiApp(QSettings(os.path.join(folder, "check.ini"), QSettings.IniFormat))
            if app.windowIcon().pixmap(64).isNull():
                sys.exit(3)
            for i, expected in ((0, "Start OCR"), (1, "开始识别"), (2, "بدء استخراج النص"), (0, "Start OCR")):
                window.language_combo.setCurrentIndex(i)
                if window.send_button.text() != expected:
                    sys.exit(1)
                if i in (1, 2) and not getattr(app, "_ocr_qt_translator", None):
                    sys.exit(2)
            window.close()
        sys.exit(0)
    window = GeminiApp()
    window.show()
    sys.exit(app.exec())
