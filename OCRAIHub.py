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
from urllib.parse import quote, unquote

# --- GOOGLE GENAI SDK IMPORTS ---
from google import genai
from google.genai import types

from PySide6.QtCore import (
    Qt, QObject, QThread, Signal, Slot, QDateTime
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QTextEdit, QPushButton, QFileDialog,
    QStatusBar, QFrame, QSizePolicy, QComboBox,
    QDialog, QCheckBox, QSpinBox, QDoubleSpinBox, QMessageBox
)
from PySide6.QtGui import QPixmap

# --- RTL / Word export helpers (rtl_export.py, same folder) ---
from rtl_export import (
    export_docx, markdown_to_html, prepare_markdown, strip_ui_decorations,
    markdown_tables_for_csv
)
from PySide6.QtCore import QMimeData

# --- (1. Image Preview Dialog) ---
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
    """The failure text for logs and the issues list, with the provider job and whether it may still run."""
    msg = str(e)
    if isinstance(e, NoRetryError):
        extra = []
        if e.job_id:
            extra.append(f"provider job: {e.job_id}")
        extra.append("may still finish on the provider" if e.remote_may_continue
                     else "no provider job is still running")
        msg += " [" + "; ".join(extra) + "]"
    return msg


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
        return any(os.path.exists(x) for x in (f"{b}.md", f"{b}.docx", f"{b}_images"))
    if not taken(base):
        return base
    n = 2
    while taken(f"{base}_{n}"):
        n += 1
    return f"{base}_{n}"


class ImagePreviewDialog(QDialog):
    def __init__(self, image_paths, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Image Preview")
        self.setMinimumSize(600, 500)
        self.setModal(True)
        self.setLayoutDirection(Qt.LeftToRight)
        self.image_paths = image_paths
        self.current_index = 0
        layout = QVBoxLayout(self)
        self.index_label = QLabel()
        self.index_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.index_label)
        self.image_display = QLabel("Loading image...")
        self.image_display.setAlignment(Qt.AlignCenter)
        self.image_display.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.image_display)
        button_layout = QHBoxLayout()
        self.prev_button = QPushButton("Previous")
        self.next_button = QPushButton("Next")
        button_layout.addWidget(self.prev_button)
        button_layout.addWidget(self.next_button)
        self.close_button = QPushButton("Close")
        button_layout.addWidget(self.close_button)
        layout.addLayout(button_layout)
        self.prev_button.clicked.connect(self.show_previous_image)
        self.next_button.clicked.connect(self.show_next_image)
        self.close_button.clicked.connect(self.accept)
        self.show_image()

    def show_image(self):
        if not self.image_paths:
            self.image_display.setText("No images found.")
            return
        path = self.image_paths[self.current_index]
        pixmap = QPixmap(path)
        scaled_pixmap = pixmap.scaled(self.image_display.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.image_display.setPixmap(scaled_pixmap)
        self.index_label.setText(f"Image {self.current_index + 1} of {len(self.image_paths)}")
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
    outcome = Signal(str)   # completed | completed_with_issues | cancelled | failed
    issues_report = Signal(list)

    def __init__(self, api_key, model_name, prompt_text, image_paths, file_paths,
                 pdf_dpi=300, image_batch_size=10, delay_seconds=60, 
                 process_images_binarization=False, process_images_denoising=False,
                 process_images_resize_factor=1.0, 
                 all_pages=True, start_page=1, end_page=1,
                 num_columns=1, engine="Google Gemini", custom_url="", baidu_prompt="ocr",
                 native_pdf=False, download_figures=False, secret_code="",
                 autosave_docx=False): 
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
            raise Exception("Task manually stopped by user.")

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
            
        self.status_update.emit(f"... ✂️ Auto-slicing image into {self.NUM_COLUMNS} columns...")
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
            self.status_update.emit(f"... 📐 Auto-deskewing: fixing {angle:.2f} degree tilt...")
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
            self.status_update.emit(f"... Image resized by factor: {self.RESIZE_FACTOR * 100:.0f}%")

        img_np = np.array(img_processed)
        
        if img_np.ndim == 3:
             img_gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
        else:
             img_gray = img_np

        if self.PROCESS_BINARIZATION:
            _, img_thresh = cv2.threshold(img_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            img_np = img_thresh
            self.status_update.emit("... Applying advanced binary thresholding (Otsu) ...")
        else:
            img_np = img_gray 

        if self.PROCESS_DENOISING and img_np.ndim == 2:
            kernel = np.ones((2, 2), np.uint8) 
            img_np = cv2.morphologyEx(img_np, cv2.MORPH_OPEN, kernel, iterations=1)
            img_np = cv2.morphologyEx(img_np, cv2.MORPH_CLOSE, kernel, iterations=1)
            self.status_update.emit("... Applying morphological noise reduction ...")

        if img_np.ndim == 2:
            return PIL.Image.fromarray(img_np, mode='L') 
        else:
            return PIL.Image.fromarray(img_np)
        
    def convert_pdf_to_images(self, pdf_path): 
        self.status_update.emit(f"... ⏳ Converting PDF to images at {self.PDF_DPI} DPI...")
        images =[]
        doc = pymupdf.open(pdf_path)
        
        num_pages = len(doc)
        start_index = 0
        end_index = num_pages - 1

        if not self.ALL_PAGES:
            start_index = max(0, self.START_PAGE - 1) 
            end_index = min(num_pages - 1, self.END_PAGE - 1) 
            
            if start_index > end_index:
                 self.status_update.emit(f"Warning: Invalid page range. Ignoring.")
                 return[] 
                 
            self.status_update.emit(f"... Processing PDF page range: from {start_index + 1} to {end_index + 1}...")
        else:
             self.status_update.emit(f"... Processing all PDF pages: {num_pages} pages.")
        
        for i in range(start_index, end_index + 1): 
            self.check_cancelled()
            page = doc[i] 
            pix = page.get_pixmap(dpi=self.PDF_DPI)
            img = PIL.Image.frombytes("RGB",[pix.width, pix.height], pix.samples) 
            
            img_processed = self.process_single_image(img) 
            slices = self.split_image_into_columns(img_processed)
            images.extend(slices)
            
        doc.close()
        self.status_update.emit(f"... PDF processed. Resulting in {len(images)} image slices.")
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
                resp = requests.get(url, headers=headers, stream=True,
                                    timeout=(min(timeout[0], left), min(timeout[1], left)))
                resp.raise_for_status()
                declared = str(resp.headers.get("Content-Length", ""))
                if declared.isdigit() and int(declared) > max_bytes:
                    raise NoRetryError(f"{what} is too large ({int(declared) // (1024 * 1024)} MB; limit {max_bytes // (1024 * 1024)} MB).")
                chunks, total = [], 0
                for chunk in resp.iter_content(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise NoRetryError(f"{what} is larger than the {max_bytes // (1024 * 1024)} MB limit.")
                    if self._clock() > deadline:
                        raise requests.Timeout(f"{what} download exceeded {max_seconds} s")
                    chunks.append(chunk)
                return _Fetched(b"".join(chunks), resp.headers, resp.status_code)
            except NoRetryError:
                raise
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if 400 <= code < 500:
                    raise NoRetryError(f"{what}: HTTP {code}")
                last = e
            except requests.RequestException as e:
                last = e
            finally:
                if resp is not None:
                    try: resp.close()
                    except Exception: pass
            if attempt < tries:
                self.sleep_with_check(2 * attempt)
        raise NoRetryError(f"{what} could not be downloaded within {max_seconds} s / {tries} attempts "
                           f"({type(last).__name__ if last else 'time limit'})")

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
                self.status_update.emit(f"⬇️ Downloading figure: {img_name}...")
                resp = self._get_with_retries(img_url, f"figure {img_name}", timeout=(10, 30),
                                              max_bytes=MAX_FIGURE_BYTES, max_seconds=60)
                ctype = resp.headers.get("Content-Type", "").lower()
                if ctype.startswith(("text/", "application/json", "application/xml")):
                    raise Exception(f"the server returned {ctype}, not an image")
                actual = self._save_figure(folder_path, img_name, resp.content)
                if actual is None:
                    raise Exception("unusable file name")
                mapping[img_name] = actual
            except Exception as e:
                if "manually stopped" in str(e):
                    raise
                self.status_update.emit(f"⚠️ Failed to download {img_name}: {e}")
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
            self.status_update.emit(f"✂️ Native mode: sending only pages {start + 1}-{end + 1} of {n}.")
            return data
        finally:
            doc.close()

    def _reserve_base(self, base):
        """Pick output names that do not collide with an earlier run, and start a new result group."""
        new_base = unique_base(base)
        if new_base != base:
            self.status_update.emit(f"ℹ️ An earlier result exists - saving this run as: {os.path.basename(new_base)}.*")
        self._group = None
        return new_base

    def _set_group(self, base, text, label):
        self._group = {"base": base, "text": text, "label": label, "saved": False}

    def _autosave_group(self, issues_found):
        """Write the .md (and optional .docx) for the current group. Safe to call twice:
        used after a normal finish and, on Stop or error, to keep completed batches."""
        g = self._group
        if not g or g["saved"] or not g["text"].strip():
            return
        g["saved"] = True
        md_path = f"{g['base']}.md"
        try:
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(g["text"])
            self.status_update.emit(f"✅ 💾 Auto-saved Markdown to: {md_path}")
        except Exception as e:
            self.status_update.emit(f"❌ Failed to auto-save {g['label']}: {str(e)}")
            issues_found.append(f"{g['label']}: Auto-save Failed ({str(e)})")
        self.autosave_docx(g["text"], g["base"], g["label"], issues_found)

    def autosave_docx(self, md_text, save_base_name, label, issues_found):
        """Optional: also write a direction-aware Word file next to the auto-saved .md."""
        if not self.AUTOSAVE_DOCX:
            return
        out_docx_path = f"{save_base_name}.docx"
        try:
            export_docx(md_text, out_docx_path, tidy_punctuation=True)
            self.status_update.emit(f"✅ 📝 Auto-saved Word to: {out_docx_path}")
        except Exception as e:
            self.status_update.emit(f"❌ Failed to auto-save Word: {str(e)}")
            issues_found.append(f"{label}: Word auto-save Failed ({str(e)})")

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
            
        return json.dumps(data, ensure_ascii=False, indent=2)

    def parse_textin_response(self, response_json):
        """Extracts markdown from both TextIn v1 schema and legacy schema"""
        # 1. New v1 Schema
        if "data" in response_json and isinstance(response_json["data"], dict):
            if "markdown" in response_json["data"]:
                return response_json["data"]["markdown"]
        
        # 2. Legacy Schema Fallback
        if "result" in response_json and isinstance(response_json["result"], dict):
            if "markdown" in response_json["result"]:
                return response_json["result"]["markdown"]
                
        return json.dumps(response_json, ensure_ascii=False, indent=2)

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
                    raise NoRetryError(f"'{info.filename}' in the MinerU archive is larger than the {limit // (1024 * 1024)} MB limit.")
                chunks.append(chunk)
        return b"".join(chunks)

    def fetch_mineru_result(self, zip_url, save_base_name):
        self.check_cancelled()
        self.status_update.emit("... 📥 Downloading and extracting MinerU ZIP results...")
        try:
            data = self._get_with_retries(zip_url, "MinerU result ZIP", timeout=(10, 180),
                                          max_bytes=MAX_ZIP_BYTES, max_seconds=600).content
        except NoRetryError as e:
            raise NoRetryError(f"{e} MinerU had already finished, so the files were not re-uploaded.")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise NoRetryError(f"The MinerU archive has {len(infos)} entries (limit {MAX_ZIP_ENTRIES}).")
            md_content = ""
            for info in infos:
                if info.filename.endswith(".md"):
                    if info.file_size > MAX_MD_BYTES:
                        raise NoRetryError(f"The Markdown file in the MinerU archive is larger than {MAX_MD_BYTES // (1024 * 1024)} MB.")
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
                        self.status_update.emit(f"⚠️ Skipped oversized or excess figure: {info.filename}")
                        continue
                    try:
                        blob = self._read_zip_member(zf, info, MAX_FIGURE_BYTES)
                    except NoRetryError as e:
                        self.status_update.emit(f"⚠️ {e}")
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
            raise NoRetryError(f"The MinerU result could not be read ({type(e).__name__}). "
                               "MinerU had already finished, so the files were not re-uploaded.")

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
            r = requests.get(url, headers=headers, timeout=(min(10, remaining), min(30, remaining)))
            payload = r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError):
            payload = None
        if isinstance(payload, dict) and validate(payload):
            st["last_ok"] = self._clock()
            return payload
        self.status_update.emit(f"... ⚠️ No valid status from {provider} yet; still trying...")
        if self._clock() - st["last_ok"] >= self.POLL_STALL_S:
            raise self._poll_stall_error(provider, job_id, self._clock() - st["last_ok"])
        return None

    def _poll_stall_error(self, provider, job_id, stalled):
        return NoRetryError(f"Lost contact with {provider} for {int(stalled)} s while waiting for job {job_id}. "
                            "It may still finish there; it was not re-uploaded.",
                            job_id=job_id, remote_may_continue=True)

    def _poll_deadline_error(self, provider, job_id):
        return NoRetryError(f"{provider} job {job_id} did not finish within {self.POLL_DEADLINE_S // 60} minutes. "
                            "It may still complete there; it was not resubmitted.",
                            job_id=job_id, remote_may_continue=True)

    # ---- MinerU --------------------------------------------------------------------------------------
    def _mineru_file_state(self, poll_url, headers, fname):
        """Ask MinerU what it has recorded for one file of the batch. Returns the state or None."""
        try:
            r = requests.get(poll_url, headers=headers, timeout=(10, 20))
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
                r = requests.put(put_url, data=fbytes, timeout=(10, 300))
                r.raise_for_status()
                return
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if 400 <= code < 500:
                    if uploaded_any:
                        raise NoRetryError(f"MinerU refused the upload of {fname} (HTTP {code}) after an earlier file of "
                                           "this batch was uploaded, so the batch was not recreated.",
                                           job_id=batch_id, remote_may_continue=True)
                    raise Exception(f"MinerU refused the upload (HTTP {code})")   # nothing was received: a new batch is safe
            except requests.RequestException:
                pass
            self.status_update.emit(f"... ⚠️ Upload of {fname} did not complete cleanly; asking MinerU what it received...")
            self.sleep_with_check(3)
            state = self._mineru_file_state(poll_url, headers, fname)
            if state in ("pending", "running", "converting", "done"):
                self.status_update.emit(f"... ✅ MinerU already has {fname} (state: {state}).")
                return
            if state == "failed":
                raise NoRetryError(f"MinerU reports {fname} as failed.", job_id=batch_id, remote_may_continue=False)
            if state != "waiting-file":
                raise NoRetryError(f"Could not confirm whether MinerU received {fname}. It was not uploaded again "
                                   "to a new batch; check your MinerU dashboard, then run again if needed.",
                                   job_id=batch_id, remote_may_continue=True)
            # Confirmed: still waiting for the file. Re-sending to the SAME presigned URL is safe.
        raise NoRetryError(f"Upload of {fname} to MinerU could not be completed after 3 attempts.",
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
        
        self.status_update.emit("... 🚀 Requesting MinerU batch upload URLs...")
        res = requests.post(url_batch, headers=headers, json=data, timeout=(10, 60))
        if 400 <= res.status_code < 500 and res.status_code != 429:
            raise NoRetryError(f"MinerU rejected the request (HTTP {res.status_code}): {res.text[:200]}")
        res.raise_for_status()
        res_json = res.json()
        if not isinstance(res_json, dict):
            raise Exception("MinerU Request Error: unexpected response format")   # no upload happened: a retry is safe
        
        if res_json.get("code") != 0:
            raise Exception(f"MinerU Request Error: {res_json.get('msg')}")
            
        data_obj = res_json.get("data") if isinstance(res_json.get("data"), dict) else {}
        batch_id = data_obj.get("batch_id")
        urls = data_obj.get("file_urls")
        if not (isinstance(batch_id, str) and batch_id.strip()):
            raise Exception("MinerU Request Error: the response has no batch ID")   # nothing was created: a retry is safe
        if not (isinstance(urls, list) and len(urls) >= len(file_tuples)):
            raise NoRetryError(f"MinerU created batch {batch_id} but returned no usable upload links. No file was "
                               "uploaded, so nothing is processing; not retried because the response is malformed.",
                               job_id=batch_id, remote_may_continue=False)
        
        # From here on a batch exists on MinerU's side: nothing below may start a new one.
        try:
            return self._mineru_after_batch(batch_id, urls, file_tuples, save_base_name)
        except NoRetryError:
            raise
        except Exception as e:
            if "manually stopped" in str(e):
                raise
            raise NoRetryError(f"MinerU batch {batch_id}: {type(e).__name__}: {e}",
                               job_id=batch_id, remote_may_continue=True)

    def _mineru_after_batch(self, batch_id, urls, file_tuples, save_base_name):
        poll_url = f"https://mineru.net/api/v4/extract-results/batch/{batch_id}"
        poll_headers = {"Authorization": f"Bearer {self.api_key}"}

        uploaded_any = False
        for i, (fname, fbytes) in enumerate(file_tuples):
            self.status_update.emit(f"... 📤 Uploading {fname} to MinerU...")
            self._mineru_upload(urls[i], fbytes, fname, batch_id, poll_url, poll_headers, uploaded_any)
            uploaded_any = True

        self.status_update.emit(f"... ⏳ Waiting for MinerU VLM extraction (Batch: {batch_id})...")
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
                self.status_update.emit("... ⏳ MinerU server working... State: Preparing")
                continue
                
            all_done = True
            failed_msgs = []
            for item in results_array:
                state = str(item.get("state", "unknown")).lower()
                if state in ["failed", "error"]:
                    failed_msgs.append(f"{item.get('file_name', 'Unknown')}: {item.get('err_msg') or state}")
                elif state != "done":
                    all_done = False
                    self.status_update.emit(f"... ⏳ MinerU server working... State: {state}")
                    break 
                    
            if failed_msgs:
                raise NoRetryError(f"MinerU reported a failure: {', '.join(failed_msgs)}. "
                                   "Not retried automatically (a permanent error or a repeated charge is possible).",
                                   job_id=batch_id, remote_may_continue=False)
                
            if all_done:
                self.check_cancelled()
                self.status_update.emit("... ✅ MinerU extraction completed. Downloading ZIP...")
                combined_md = []
                for item in results_array:
                    zip_url = item.get("full_zip_url")
                    if not zip_url:
                        raise NoRetryError(f"MinerU finished {item.get('file_name', 'a file')} but gave no download link.",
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
            "model": "PaddleOCR-VL-1.6",
            "optionalPayload": json.dumps(optional_payload)
        }
        
        mime_type = "application/pdf" if file_name.lower().endswith(".pdf") else "image/jpeg"
        files = {"file": (file_name, file_data, mime_type)}
        
        self.status_update.emit(f"... 🚀 Submitting Async Job to Baidu PaddleOCR-VL-1.6...")
        
        # Submission loop with handling for Queue Full (10010)
        job_id = None
        for submit_attempt in range(5):
            self.check_cancelled()
            try:
                response = requests.post(url, headers=headers, data=data, files=files, timeout=(15, 180))
            except requests.ConnectTimeout:
                # The connection was never established, so nothing was sent: a bounded retry is safe.
                raise Exception("Could not connect to Baidu (connection timed out)")
            except requests.RequestException as e:
                raise NoRetryError(
                    f"Baidu did not give a clear answer to the submission ({type(e).__name__}). "
                    "The job may have been accepted, so this item was skipped and not resubmitted automatically; "
                    "check your Baidu dashboard, then run it again if needed.",
                    remote_may_continue=True)
            try:
                res_json = response.json() if response.status_code == 200 or response.text.startswith("{") else {}
            except ValueError:
                res_json = None
            if not isinstance(res_json, dict):
                if response.status_code == 200:
                    raise NoRetryError("Baidu answered the submission with an unreadable or unexpected response. The job "
                                       "may have been accepted, so this item was skipped and not resubmitted "
                                       "automatically; check your Baidu dashboard.", remote_may_continue=True)
                res_json = {}
            
            # Check for Queue Full (10010): Baidu says it did not take the job, so waiting and asking again is safe.
            if res_json.get("code") == 10010:
                self.status_update.emit("... ⏳ Baidu queue is full (10010). Retrying submission in 6s...")
                self.sleep_with_check(6)
                continue
                
            if response.status_code == 429:
                # Rate limited: the request was refused, so a bounded retry is safe.
                raise Exception("HTTP 429 - Baidu rate limit")
            if response.status_code != 200:
                if response.status_code < 500:
                    # Bad credentials, invalid input, unsupported format: repeating will not help.
                    raise NoRetryError(f"Baidu rejected the submission (HTTP {response.status_code}): {response.text[:300]}")
                # 5xx: a gateway can fail after the service behind it accepted the job, and a POST is
                # not idempotent, so resubmitting could create a duplicate.
                raise NoRetryError(f"Baidu answered the submission with HTTP {response.status_code}. The job may have "
                                   "been accepted, so this item was skipped and not resubmitted automatically; "
                                   "check your Baidu dashboard, then run it again if needed.",
                                   remote_may_continue=True)
                
            data_obj = res_json.get("data")
            if isinstance(data_obj, dict) and isinstance(data_obj.get("jobId"), str) and data_obj["jobId"].strip():
                job_id = data_obj["jobId"].strip()
                break
            if res_json.get("code") not in (None, 0):
                raise NoRetryError(f"Baidu rejected the submission (code {res_json.get('code')}): "
                                   f"{str(res_json.get('msg', res_json.get('message', '')))[:200]}")
            raise NoRetryError("Baidu accepted the request but returned no usable job ID. The job may have been created, "
                               "so this item was skipped and not resubmitted automatically; check your Baidu "
                               "dashboard, then run it again if needed.", remote_may_continue=True)
                
        if not job_id:
            raise Exception("Baidu submission failed: Queue remained full after multiple attempts.")
            
        self.status_update.emit(f"... ⏳ Job successfully submitted (ID: {job_id}). Polling server...")
        
        # From here on Baidu holds the job: nothing below may submit it again.
        try:
            return self._baidu_after_submit(url, headers, job_id, save_base_name)
        except NoRetryError:
            raise
        except Exception as e:
            if "manually stopped" in str(e):
                raise
            raise NoRetryError(f"Baidu job {job_id}: {type(e).__name__}: {e}", job_id=job_id, remote_may_continue=True)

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
                self.status_update.emit("... ⏳ Baidu status: Job in queue (pending)...")
            elif state == 'running':
                try:
                    tp = poll_data['data']['extractProgress']['totalPages']
                    ep = poll_data['data']['extractProgress']['extractedPages']
                    self.status_update.emit(f"... ⏳ Baidu status: running ({ep}/{tp} pages extracted)")
                except KeyError:
                    self.status_update.emit("... ⏳ Baidu status: processing...")
            elif state == 'done':
                try:
                    ep = poll_data['data']['extractProgress']['extractedPages']
                    self.status_update.emit(f"... ✅ Baidu job finished. Extracted pages: {ep}")
                except Exception:
                    self.status_update.emit("... ✅ Baidu job finished.")
                try:
                    jsonl_url = poll_data['data']['resultUrl']['jsonUrl']
                except (KeyError, TypeError):
                    jsonl_url = ""
                if not jsonl_url:
                    raise NoRetryError(f"Baidu finished job {job_id} but returned no result link.",
                                       job_id=job_id, remote_may_continue=False)
                break
            elif state == "failed":
                raise NoRetryError(f"Baidu reported the job failed: {poll_data['data'].get('errorMsg', 'Unknown error')}. "
                                   "Not retried automatically (a permanent error or a repeated charge is possible).",
                                   job_id=job_id, remote_may_continue=False)
            
        self.check_cancelled()
        self.status_update.emit("... ⬇️ Downloading results from Baidu...")
        try:
            jsonl_response = self._get_with_retries(jsonl_url, "Baidu result file", timeout=(10, 120),
                                                    max_bytes=MAX_RESULT_BYTES, max_seconds=300)
        except NoRetryError as e:
            raise NoRetryError(f"{e} Baidu job {job_id} had finished, so it was not re-uploaded.",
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
            if "manually stopped" in str(e):
                raise
            raise NoRetryError(f"The Baidu result for job {job_id} could not be read ({type(e).__name__}). "
                               "The job had finished, so it was not re-uploaded.",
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
        
        response = requests.post(url, headers=headers, files=files, data=data, timeout=120)
        return response

    @Slot()
    def run(self):
        issues_found = []
        outcome = "failed"
        try:
            self.check_cancelled()
            client = None
            clean_model_name = self.model_name
            engine_suffix = ""
            
            if self.engine == "Google Gemini":
                client = genai.Client(api_key=self.api_key)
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
                
            prompt = self.prompt_text
            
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

            MAX_RETRIES = 2
            RETRY_DELAY = 20
            issues_found =[]
            
            actual_batch_size = self.IMAGE_BATCH_SIZE if self.engine == "Google Gemini" else 1

            # ==========================================
            # 1. PROCESS STANDALONE IMAGES
            # ==========================================
            if self.image_paths: 
                self.status_update.emit("=== 🖼️ Processing Standalone Images ===")
                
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

                    for i, job in enumerate(jobs):
                        self.check_cancelled()
                        job_content = job["content"]
                        self.status_update.emit(f"... 🚀 Sending image batch/page {i+1} of {total_jobs}...")
                        
                        text_response = ""
                        for attempt in range(MAX_RETRIES + 1):
                            self.check_cancelled()
                            try:
                                if self.engine == "Google Gemini":
                                    payload = [prompt] 
                                    payload.extend(job_content) 
                                    response = client.models.generate_content(
                                        model=clean_model_name,
                                        contents=payload,
                                        config=custom_generation_config
                                    )
                                    if not response.candidates: raise Exception("Blocked by API (Empty response)")
                                    
                                    finish_reason = str(response.candidates[0].finish_reason)
                                    if "SAFETY" in finish_reason: raise Exception(f"Blocked by API Safety filter. Reason: {finish_reason}")
                                    if "PROHIBITED" in finish_reason or "BLOCK" in finish_reason: raise Exception(f"Blocked by API Prohibited Content. Reason: {finish_reason}")
                                    
                                    if "MAX_TOKENS" in finish_reason: 
                                        text_response = response.text if response.text else ""
                                        text_response += "\n\n[⚠️ WARNING: Text cut off due to MAX_TOKENS limit! Please lower Gemini Batch Size to 1 or 2 in Advanced Settings.]\n"
                                        break
                                        
                                    text_response = response.text
                                    break 
                                elif self.engine == "Baidu PaddleOCR-VL":
                                    img = job_content[0]
                                    buffer = io.BytesIO()
                                    img.save(buffer, format="JPEG")
                                    image_data = buffer.getvalue()
                                    
                                    text_response = self.process_baidu_async(image_data, f"image_page_{i}.jpg", save_base_name)
                                    break
                                elif self.engine == "Textin":
                                    img = job_content[0]
                                    buffer = io.BytesIO()
                                    img.save(buffer, format="JPEG")
                                    image_data = buffer.getvalue()
                                    
                                    response = self.send_textin_request(image_data, f"image_page_{i+1}.jpg")
                                    if response.status_code != 200:
                                        error_msg = response.text[:250]
                                        raise Exception(f"HTTP {response.status_code} - Textin Error. Details: {error_msg}")
                                        
                                    text_response = self.parse_textin_response(response.json())
                                    break
                                elif self.engine == "MinerU":
                                    file_tuples =[]
                                    for idx_img, pil_img in enumerate(job_content):
                                        buf = io.BytesIO()
                                        pil_img.save(buf, format="JPEG")
                                        file_tuples.append((f"img_{i}_{idx_img}.jpg", buf.getvalue()))
                                    text_response = self.process_mineru_batch(file_tuples, save_base_name)
                                    break

                            except Exception as api_error:
                                if "manually stopped" in str(api_error):
                                    raise
                                if attempt < MAX_RETRIES and not isinstance(api_error, NoRetryError):
                                    self.status_update.emit(f"⚠️ Error on Item {i+1}. Retrying... ({attempt + 1}/{MAX_RETRIES})")
                                    self.sleep_with_check(RETRY_DELAY)
                                else:
                                    text_response = f"\n[⚠️ WARNING: Batch {i+1} ({job.get('sources', '')}) Exception - {describe_failure(api_error)}]\n"
                                    self.status_update.emit(f"❌ API Exception on Item {i+1} ({job.get('sources', '')}): {describe_failure(api_error)}")
                                    issues_found.append(f"Images Batch {i+1} ({job.get('sources', '')}): skipped - {describe_failure(api_error)}")
                                    break   # give up on this item; do not retry or resubmit

                        images_full_text += str(text_response or "") + "\n\n"
                        self._set_group(save_base_name, images_full_text, "Images")
                        self.finished.emit(f"--- OCR Result (Images Batch {i+1}/{total_jobs}) ---\n{text_response}")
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
                    
                    self.status_update.emit(f"\n{'='*40}\n=== 📄 Starting PDF {pdf_idx+1}/{total_pdfs}: {pdf_name} ===\n{'='*40}")
                    
                    if self.engine in ["Baidu PaddleOCR-VL", "Textin", "MinerU"] and self.NATIVE_PDF:
                        self.status_update.emit(f"... 🚀 Sending Native PDF file to {self.engine} (bypassing local render)...")
                        pdf_data = self._native_pdf_bytes(pdf_path)
                        
                        text_response = ""
                        for attempt in range(MAX_RETRIES + 1):
                            self.check_cancelled()
                            try:
                                if self.engine == "Baidu PaddleOCR-VL":
                                    text_response = self.process_baidu_async(pdf_data, pdf_name, save_base_name)
                                    break
                                elif self.engine == "Textin":
                                    response = self.send_textin_request(pdf_data, pdf_name)
                                    if response.status_code != 200:
                                        error_msg = response.text[:250]
                                        raise Exception(f"HTTP {response.status_code} - Textin Error. Details: {error_msg}")
                                    text_response = self.parse_textin_response(response.json())
                                    break
                                elif self.engine == "MinerU":
                                    text_response = self.process_mineru_batch([(pdf_name, pdf_data)], save_base_name)
                                    break
                            except Exception as api_error:
                                if "manually stopped" in str(api_error):
                                    raise
                                if attempt < MAX_RETRIES and not isinstance(api_error, NoRetryError):
                                    self.status_update.emit(f"⚠️ Error on Native PDF {pdf_name}. Retrying... ({attempt + 1}/{MAX_RETRIES})")
                                    self.sleep_with_check(RETRY_DELAY)
                                else:
                                    text_response = f"\n[⚠️ WARNING: {pdf_name} Exception - {describe_failure(api_error)}]\n"
                                    self.status_update.emit(f"❌ API Exception on Native PDF: {describe_failure(api_error)}")
                                    issues_found.append(f"{pdf_name} (Native): skipped - {describe_failure(api_error)}")
                                    break   # give up on this item; do not retry or resubmit

                        pdf_full_text = str(text_response or "") + "\n\n"
                        self._set_group(save_base_name, pdf_full_text, pdf_name)
                        self.finished.emit(f"--- OCR Result ({pdf_name} - Native PDF) ---\n{text_response}")

                    else:
                        pdf_images = self.convert_pdf_to_images(pdf_path)
                        if not pdf_images:
                            self.status_update.emit(f"⚠️ Warning: File {pdf_name} yielded no images. Skipping.")
                            continue
                        
                        jobs = []
                        actual_batch_size = self.IMAGE_BATCH_SIZE if self.engine == "Google Gemini" else 1
                        image_batches = [pdf_images[i:i+actual_batch_size] for i in range(0, len(pdf_images), actual_batch_size)]
                        for batch in image_batches: 
                            jobs.append({"type": "image_batch", "content": batch, "sources": pdf_name})

                        total_jobs = len(jobs)
                        
                        for i, job in enumerate(jobs):
                            self.check_cancelled()
                            job_content = job["content"]
                            self.status_update.emit(f"... 🚀 Sending {pdf_name} batch/page {i+1} of {total_jobs}...")
                            
                            text_response = ""
                            for attempt in range(MAX_RETRIES + 1):
                                self.check_cancelled()
                                try:
                                    if self.engine == "Google Gemini":
                                        payload = [prompt] 
                                        payload.extend(job_content) 
                                        response = client.models.generate_content(
                                            model=clean_model_name,
                                            contents=payload,
                                            config=custom_generation_config
                                        )
                                        if not response.candidates: raise Exception("Blocked by API (Empty response)")
                                        
                                        finish_reason = str(response.candidates[0].finish_reason)
                                        if "SAFETY" in finish_reason: raise Exception(f"Blocked by API Safety filter. Reason: {finish_reason}")
                                        if "PROHIBITED" in finish_reason or "BLOCK" in finish_reason: raise Exception(f"Blocked by API Prohibited Content. Reason: {finish_reason}")
                                        
                                        if "MAX_TOKENS" in finish_reason: 
                                            text_response = response.text if response.text else ""
                                            text_response += "\n\n[⚠️ WARNING: Text cut off due to MAX_TOKENS limit! Please lower Gemini Batch Size to 1 or 2 in Advanced Settings.]\n"
                                            break
                                            
                                        text_response = response.text
                                        break 
                                    elif self.engine == "Baidu PaddleOCR-VL":
                                        img = job_content[0]
                                        buffer = io.BytesIO()
                                        img.save(buffer, format="JPEG")
                                        image_data = buffer.getvalue()
                                        text_response = self.process_baidu_async(image_data, f"page_{i}.jpg", save_base_name)
                                        break
                                    elif self.engine == "Textin":
                                        img = job_content[0]
                                        buffer = io.BytesIO()
                                        img.save(buffer, format="JPEG")
                                        image_data = buffer.getvalue()
                                        
                                        response = self.send_textin_request(image_data, f"page_{i}.jpg")
                                        if response.status_code != 200:
                                            error_msg = response.text[:250]
                                            raise Exception(f"HTTP {response.status_code} - Textin Error. Details: {error_msg}")
                                            
                                        text_response = self.parse_textin_response(response.json())
                                        break
                                    elif self.engine == "MinerU":
                                        file_tuples = []
                                        for idx_img, pil_img in enumerate(job_content):
                                            buf = io.BytesIO()
                                            pil_img.save(buf, format="JPEG")
                                            file_tuples.append((f"pdf_page_{idx_img}.jpg", buf.getvalue()))
                                        text_response = self.process_mineru_batch(file_tuples, save_base_name)
                                        break

                                except Exception as api_error:
                                    if "manually stopped" in str(api_error):
                                        raise
                                    if attempt < MAX_RETRIES and not isinstance(api_error, NoRetryError):
                                        self.status_update.emit(f"⚠️ Error on Batch {i+1}. Retrying... ({attempt + 1}/{MAX_RETRIES})")
                                        self.sleep_with_check(RETRY_DELAY)
                                    else:
                                        text_response = f"\n[⚠️ WARNING: Batch {i+1} ({job.get('sources', '')}) Exception - {describe_failure(api_error)}]\n"
                                        self.status_update.emit(f"❌ API Exception on Batch {i+1}: {describe_failure(api_error)}")
                                        issues_found.append(f"{pdf_name} Batch {i+1}: skipped - {describe_failure(api_error)}")
                                        break   # give up on this item; do not retry or resubmit

                            pdf_full_text += str(text_response or "") + "\n\n"
                            self._set_group(save_base_name, pdf_full_text, pdf_name)
                            self.finished.emit(f"--- OCR Result ({pdf_name} - Batch {i+1}/{total_jobs}) ---\n{text_response}")
                            
                            if i < total_jobs - 1 or pdf_idx < total_pdfs - 1:
                                self.sleep_with_check(self.FREE_TIER_DELAY)

                    # 💡 Auto-save to Markdown (+ optional Word)
                    self._autosave_group(issues_found)

            if not self.image_paths and not self.file_paths:
                raise Exception("No images or PDF found for OCR processing.")
                
            self.status_update.emit(f"✅ All OCR tasks completed.")
            outcome = "completed_with_issues" if issues_found else "completed"
            self.issues_report.emit(issues_found)
            
        except Exception as critical_error: 
            # Keep whatever batches finished before the Stop / error.
            self._autosave_group(issues_found)
            if "manually stopped" in str(critical_error):
                outcome = "cancelled"
                self.status_update.emit("🛑 Stopped by user. Results of completed batches were saved.")
                if issues_found:
                    self.issues_report.emit(issues_found)
            else:
                outcome = "failed"
                self.error.emit(f"Task Halted: {critical_error}")
        finally: 
            self.outcome.emit(outcome)
            self.completed_all.emit()

# --- (3. Main Window) ---
class GeminiApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self._job_running = False
        self._last_outcome = "completed"
        self._engine_keys = {0: "", 1: "", 2: "", 3: ""}   # one API key per engine
        self._active_engine_idx = None
        self.setWindowTitle("Multi-Engine AI OCR V3.2 By (Shawky Nasr) shawkynasr@126.com")
        self.setGeometry(100, 100, 1200, 800)
        self.setLayoutDirection(Qt.LeftToRight) 

        self.VLM_MODELS_LIST =[
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-pro-preview",
            "gemini-3.1-flash-lite",
            "gemini-3-flash-preview",
            "gemini-pro-latest",
            "gemini-flash-latest",
        ]
        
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

        main_widget = QWidget()
        self.setCentralWidget(main_widget)
        main_layout = QHBoxLayout(main_widget)
        
        left_column_widget = QWidget()
        left_column_layout = QVBoxLayout(left_column_widget)
        left_column_layout.setSpacing(10)
        
        right_column_widget = QWidget()
        right_column_layout = QVBoxLayout(right_column_widget)
        
        main_layout.addWidget(left_column_widget, 1) 
        main_layout.addWidget(right_column_widget, 2)

        # --- OCR Engine Selection ---
        engine_layout = QHBoxLayout()
        engine_label = QLabel("⚙️ OCR Engine:")
        self.engine_combo = QComboBox()
        self.engine_combo.addItems(["Google Gemini", "Baidu PaddleOCR-VL", "Textin", "MinerU"])
        engine_layout.addWidget(engine_label)
        engine_layout.addWidget(self.engine_combo)
        left_column_layout.addLayout(engine_layout)

        # --- Token / API Key / App ID (Always Visible) ---
        api_layout = QHBoxLayout()
        self.api_label = QLabel("🔑 Token / API Key:")
        self.api_key_input = QLineEdit()
        self.api_key_input.setPlaceholderText("Enter your Token or API Key...")
        self.api_key_input.setEchoMode(QLineEdit.Password) 
        
        self.test_conn_button = QPushButton("⚡ Test Connection")
        self.test_conn_button.clicked.connect(self.test_connection)
        
        api_layout.addWidget(self.api_label)
        api_layout.addWidget(self.api_key_input)
        api_layout.addWidget(self.test_conn_button)
        left_column_layout.addLayout(api_layout)

        # --- Secret Code (Textin Only) ---
        self.secret_code_container = QWidget()
        sc_layout = QHBoxLayout(self.secret_code_container)
        sc_layout.setContentsMargins(0, 0, 0, 0)
        sc_label = QLabel("🔒 Secret Code:")
        self.secret_code_input = QLineEdit()
        self.secret_code_input.setPlaceholderText("Enter Secret Code (Textin)...")
        self.secret_code_input.setEchoMode(QLineEdit.Password)
        sc_layout.addWidget(sc_label)
        sc_layout.addWidget(self.secret_code_input)
        left_column_layout.addWidget(self.secret_code_container)

        # --- Proxy Container (Gemini & Textin & MinerU) ---
        self.proxy_container = QWidget()
        proxy_layout = QHBoxLayout(self.proxy_container)
        proxy_layout.setContentsMargins(0, 0, 0, 0)
        proxy_label = QLabel("🌐 Local Proxy (e.g., 127.0.0.1:8888):")
        self.proxy_input = QLineEdit()
        self.proxy_input.setPlaceholderText("Leave empty if not in China")
        proxy_layout.addWidget(proxy_label)
        proxy_layout.addWidget(self.proxy_input)
        left_column_layout.addWidget(self.proxy_container)

        # --- Model / Task / Custom URL ---
        self.engine_settings_container = QWidget()
        engine_settings_layout = QVBoxLayout(self.engine_settings_container)
        engine_settings_layout.setContentsMargins(0, 0, 0, 0)
        
        # 1. Gemini Widget
        self.gemini_widget = QWidget()
        gemini_layout = QVBoxLayout(self.gemini_widget)
        gemini_layout.setContentsMargins(0, 0, 0, 0)
        md_lay = QHBoxLayout()
        md_lay.addWidget(QLabel("🤖 Gemini Model:"))
        self.model_combo = QComboBox()
        self.model_combo.addItems(self.VLM_MODELS_LIST)
        md_lay.addWidget(self.model_combo)
        gemini_layout.addLayout(md_lay)
        
        # 2. Baidu Widget
        self.baidu_widget = QWidget()
        baidu_layout = QVBoxLayout(self.baidu_widget)
        baidu_layout.setContentsMargins(0, 0, 0, 0)
        url_lay = QHBoxLayout()
        url_lay.addWidget(QLabel("🔗 Custom API URL:"))
        self.custom_url_input = QLineEdit()
        self.custom_url_input.setPlaceholderText("https://paddleocr.aistudio-app.com/api/v2/ocr/jobs")
        url_lay.addWidget(self.custom_url_input)
        tsk_lay = QHBoxLayout()
        baidu_task_label = QLabel("🤖 Baidu Task:")
        tsk_lay.addWidget(baidu_task_label)
        self.baidu_prompt_combo = QComboBox()
        self.baidu_prompt_combo.addItems(["ocr", "table", "formula", "chart"])
        tsk_lay.addWidget(self.baidu_prompt_combo)
        # Hidden on purpose: this choice is not sent to Baidu (see process_baidu_async), so
        # showing it would suggest a feature that does nothing. Re-enable once it is verified.
        baidu_task_label.setVisible(False)
        self.baidu_prompt_combo.setVisible(False)
        baidu_layout.addLayout(url_lay)
        baidu_layout.addLayout(tsk_lay)

        engine_settings_layout.addWidget(self.gemini_widget)
        engine_settings_layout.addWidget(self.baidu_widget)
        left_column_layout.addWidget(self.engine_settings_container)

        # --- COMPACT SINGLE-LINE FILE INPUTS ---
        img_lay = QHBoxLayout()
        self.select_image_button = QPushButton("🖼️ 1. Load Images / Folder")
        self.image_path_display = QLineEdit()
        self.image_path_display.setReadOnly(True)
        self.image_path_display.setPlaceholderText("No images loaded.")
        self.view_images_button = QPushButton("👁️ View")
        self.view_images_button.setEnabled(False)
        img_lay.addWidget(self.select_image_button)
        img_lay.addWidget(self.image_path_display)
        img_lay.addWidget(self.view_images_button)
        left_column_layout.addLayout(img_lay)

        pdf_lay = QHBoxLayout()
        self.select_file_button = QPushButton("📄 2. Select PDF File(s) For Batch")
        self.pdf_path_display = QLineEdit()
        self.pdf_path_display.setReadOnly(True)
        self.pdf_path_display.setPlaceholderText("No file selected.")
        pdf_lay.addWidget(self.select_file_button)
        pdf_lay.addWidget(self.pdf_path_display)
        left_column_layout.addLayout(pdf_lay)

        # Baidu / Textin / MinerU PDF Extras (Right below the PDF selection)
        self.pdf_extras_widget = QWidget()
        bx_lay = QVBoxLayout(self.pdf_extras_widget)
        bx_lay.setContentsMargins(0, 0, 0, 0)
        self.native_pdf_checkbox = QCheckBox("📄 Native PDF Mode (Bypass PyMuPDF - Best for Baidu, Textin, MinerU)")
        self.download_figures_checkbox = QCheckBox("🖼️ Auto-Download Charts & Figures to Folder (Baidu / MinerU)")
        bx_lay.addWidget(self.native_pdf_checkbox)
        bx_lay.addWidget(self.download_figures_checkbox)
        left_column_layout.addWidget(self.pdf_extras_widget)

        # Auto-save Word (.docx): applies to BOTH standalone images and PDFs, so it
        # gets its own row rather than sitting inside the PDF-only extras above.
        self.autosave_docx_checkbox = QCheckBox("📝 Auto-save Word (.docx) [RTL]")
        self.autosave_docx_checkbox.setToolTip(
            "Exports a .docx file with correct Right-to-Left direction for Arabic text.\n"
            "Applies to both images and PDFs."
        )
        left_column_layout.addWidget(self.autosave_docx_checkbox)

        # ==========================================
        # ADVANCED SETTINGS TOGGLE AREA
        # ==========================================
        self.toggle_settings_btn = QPushButton("⚙️ Show Advanced Settings")
        self.toggle_settings_btn.setCheckable(True)
        self.toggle_settings_btn.setChecked(False) 
        self.toggle_settings_btn.clicked.connect(self.toggle_settings_visibility)
        left_column_layout.addWidget(self.toggle_settings_btn)

        self.settings_container = QWidget()
        settings_layout = QVBoxLayout(self.settings_container)
        settings_layout.setContentsMargins(0, 0, 0, 0)

        # --- 1. PDF Page Range Options ---
        pdf_page_range_frame = QFrame()
        pdf_page_range_frame.setFrameShape(QFrame.StyledPanel)
        pdf_page_range_layout = QVBoxLayout(pdf_page_range_frame)
        pdf_page_range_label = QLabel("PDF Page Range Selection:")
        pdf_page_range_layout.addWidget(pdf_page_range_label)
        
        self.all_pages_checkbox = QCheckBox("✅ Process **All Pages** (Ignore Start/Stop)")
        self.all_pages_checkbox.setChecked(True)
        pdf_page_range_layout.addWidget(self.all_pages_checkbox)
        
        range_layout = QHBoxLayout()
        start_page_label = QLabel("From Page:")
        range_layout.addWidget(start_page_label)
        self.start_page_spin = QSpinBox()
        self.start_page_spin.setRange(1, 9999)
        self.start_page_spin.setValue(1)
        self.start_page_spin.setEnabled(False) 
        range_layout.addWidget(self.start_page_spin)
        
        end_page_label = QLabel("To Page:")
        range_layout.addWidget(end_page_label)
        self.end_page_spin = QSpinBox()
        self.end_page_spin.setRange(1, 9999)
        self.end_page_spin.setValue(10)
        self.end_page_spin.setEnabled(False) 
        range_layout.addWidget(self.end_page_spin)
        
        pdf_page_range_layout.addLayout(range_layout)
        settings_layout.addWidget(pdf_page_range_frame) 

        # --- 2. OCR Specific Options & Pre-processing ---
        options_frame = QFrame()
        options_frame.setFrameShape(QFrame.StyledPanel)
        options_layout = QVBoxLayout(options_frame)
        options_label = QLabel("Image Pre-processing Options:")
        options_layout.addWidget(options_label)
        
        self.binarization_checkbox = QCheckBox("✨ Advanced Binarization (Otsu) - Recommended for books")
        self.binarization_checkbox.setChecked(True)
        options_layout.addWidget(self.binarization_checkbox)
        
        self.denoising_checkbox = QCheckBox("🧽 Morphological Noise Reduction (Salt & Pepper)")
        self.denoising_checkbox.setChecked(True)
        options_layout.addWidget(self.denoising_checkbox)
        
        # DPI
        dpi_layout = QHBoxLayout()
        dpi_label = QLabel("PDF Conversion DPI:")
        dpi_layout.addWidget(dpi_label)
        self.dpi_spin = QSpinBox()
        self.dpi_spin.setRange(100, 600)
        self.dpi_spin.setSingleStep(50)
        self.dpi_spin.setValue(150) 
        dpi_layout.addWidget(self.dpi_spin)
        options_layout.addLayout(dpi_layout)
        
        # Resize Factor
        resize_layout = QHBoxLayout()
        resize_label = QLabel("Resize Factor (Save Memory):")
        self.resize_factor_spin = QDoubleSpinBox()
        self.resize_factor_spin.setRange(0.25, 1.0)
        self.resize_factor_spin.setSingleStep(0.05)
        self.resize_factor_spin.setValue(1.0)
        resize_layout.addWidget(resize_label)
        resize_layout.addWidget(self.resize_factor_spin)
        options_layout.addLayout(resize_layout)
        
        settings_layout.addWidget(options_frame)
        
        # --- 3. Batch Settings ---
        batch_frame = QFrame()
        batch_frame.setFrameShape(QFrame.StyledPanel)
        batch_layout = QVBoxLayout(batch_frame)
        batch_label = QLabel("Batch & Slicing Settings:")
        batch_layout.addWidget(batch_label)
        
        columns_layout = QHBoxLayout()
        columns_label = QLabel("✂️ Auto Columns (分栏数):")
        self.columns_spin = QSpinBox()
        self.columns_spin.setRange(1, 5)
        self.columns_spin.setValue(1)
        self.columns_spin.setToolTip("Set to 2 or 3 for multi-column dictionaries.")
        columns_layout.addWidget(columns_label)
        columns_layout.addWidget(self.columns_spin)
        batch_layout.addLayout(columns_layout)
        
        image_batch_layout = QHBoxLayout()
        image_batch_label = QLabel("Gemini Batch Size (Pages):")
        self.image_batch_spin = QSpinBox()
        self.image_batch_spin.setRange(1, 50)
        self.image_batch_spin.setValue(10)
        image_batch_layout.addWidget(image_batch_label)
        image_batch_layout.addWidget(self.image_batch_spin)
        batch_layout.addLayout(image_batch_layout)
        
        delay_layout = QHBoxLayout()
        delay_label = QLabel("Wait Delay (Seconds):")
        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(5, 600)
        self.delay_spin.setValue(60)
        delay_layout.addWidget(delay_label)
        delay_layout.addWidget(self.delay_spin)
        batch_layout.addLayout(delay_layout)
        
        settings_layout.addWidget(batch_frame)
        
        left_column_layout.addWidget(self.settings_container)
        self.settings_container.setVisible(False)
        # ==========================================

        # ==========================================
        # 4. PROMPT TOGGLE AREA
        # ==========================================
        self.toggle_prompt_btn = QPushButton("💬 Show OCR Prompt Settings")
        self.toggle_prompt_btn.setCheckable(True)
        self.toggle_prompt_btn.setChecked(False)
        self.toggle_prompt_btn.clicked.connect(self.toggle_prompt_visibility)
        left_column_layout.addWidget(self.toggle_prompt_btn)

        self.prompt_container = QWidget()
        prompt_layout = QVBoxLayout(self.prompt_container)
        prompt_layout.setContentsMargins(0, 0, 0, 0)
        
        prompt_label = QLabel("💬 3. OCR Text Extraction Prompt:")
        prompt_layout.addWidget(prompt_label)
        
        self.prompt_input = QTextEdit()
        self.prompt_input.setText(self.DEFAULT_OCR_PROMPT)
        self.prompt_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        prompt_layout.addWidget(self.prompt_input)
        left_column_layout.addWidget(self.prompt_container)
        
        self.prompt_container.setVisible(False)
        # ==========================================

        # --- ACTION BUTTONS (Send & Stop) ---
        action_layout = QHBoxLayout()
        self.send_button = QPushButton("🚀 Send OCR Request")
        self.send_button.setEnabled(False) 
        self.send_button.setStyleSheet("font-size: 16px; padding: 10px; background-color: #4CAF50; color: white; border-radius: 4px;")
        
        self.stop_button = QPushButton("🛑 Stop")
        self.stop_button.setEnabled(False) 
        self.stop_button.setStyleSheet("font-size: 16px; padding: 10px; background-color: #F44336; color: white; border-radius: 4px;")
        
        action_layout.addWidget(self.send_button)
        action_layout.addWidget(self.stop_button)
        left_column_layout.addLayout(action_layout)

        settings_io_layout = QHBoxLayout()
        self.import_settings_button = QPushButton("📥 Import Settings")
        self.export_settings_button = QPushButton("📤 Export Settings")
        settings_io_layout.addWidget(self.import_settings_button)
        settings_io_layout.addWidget(self.export_settings_button)
        left_column_layout.addLayout(settings_io_layout)

        # 💡 THE GRAVITY ANCHOR: Pushes everything perfectly to the top, so NO GAPS when hidden!
        left_column_layout.addStretch(1)

        # --- Fill Right Column (Outputs) ---
        response_label = QLabel("🤖 Model Response (Partial results appear here):")
        right_column_layout.addWidget(response_label)
        self.response_output = QTextEdit()
        self.response_output.setReadOnly(True) 
        self.response_output.setObjectName("responseOutputBox")
        right_column_layout.addWidget(self.response_output, 5)
        
        tools_layout = QHBoxLayout()
        self.save_button = QPushButton("💾 Manual Save Result...")
        self.save_button.setEnabled(False)
        tools_layout.addWidget(self.save_button)
        self.copy_word_button = QPushButton("📋 Copy for Word")
        self.copy_word_button.setEnabled(False)
        self.copy_word_button.setToolTip("Copies rich text that keeps Arabic/RTL direction when pasted into Word")
        tools_layout.addWidget(self.copy_word_button)
        self.clear_button = QPushButton("🧹 Clear All")
        tools_layout.addWidget(self.clear_button)
        right_column_layout.addLayout(tools_layout)
        
        log_label = QLabel("🖥️ Backend Event Log:")
        right_column_layout.addWidget(log_label)
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setStyleSheet("""
            QTextEdit {
                background-color: #000033; color: #E0E0E0;
                font-family: 'Menlo', 'Monaco', 'Consolas', 'Courier New', monospace;
                font-size: 11px; border-radius: 4px;
            }
        """)
        right_column_layout.addWidget(self.log_output, 1)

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
        
        self.toggle_engine_ui()
        self.check_inputs()
        self.check_save_button_status()
        self.append_to_log("OCR App started. Ready for processing or settings import.")

    @Slot(bool)
    def toggle_settings_visibility(self, checked):
        self.settings_container.setVisible(checked)
        if checked:
            self.toggle_settings_btn.setText("⚙️ Hide Advanced Settings")
        else:
            self.toggle_settings_btn.setText("⚙️ Show Advanced Settings")

    @Slot(bool)
    def toggle_prompt_visibility(self, checked):
        self.prompt_container.setVisible(checked)
        if checked:
            self.toggle_prompt_btn.setText("💬 Hide OCR Prompt Settings")
        else:
            self.toggle_prompt_btn.setText("💬 Show OCR Prompt Settings")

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
        
        # Change Main API Key label based on engine
        if is_textin:
            self.api_label.setText("🔑 App ID:")
            self.api_key_input.setPlaceholderText("Enter your Textin App ID...")
        elif is_mineru:
            self.api_label.setText("🔑 API Token:")
            self.api_key_input.setPlaceholderText("Enter MinerU Token (426 chars)...")
        else:
            self.api_label.setText("🔑 Token / API Key:")
            self.api_key_input.setPlaceholderText("Enter your Token or API Key...")

        # Disable prompt and its toggle button when non-Gemini is active
        self.prompt_input.setEnabled(is_gemini)
        self.toggle_prompt_btn.setEnabled(is_gemini)
        
        # Enable / Disable Specific Checkboxes
        self.native_pdf_checkbox.setEnabled(not is_gemini)
        self.download_figures_checkbox.setEnabled(is_baidu or is_mineru) 
        
        if not is_gemini:
            self.image_batch_spin.setToolTip("Non-Gemini engines process 1 image at a time natively.")
            self.prompt_input.setPlaceholderText("Custom Prompts disabled for this Engine.")
        else:
            self.image_batch_spin.setToolTip("")
            self.prompt_input.setPlaceholderText("")
            
        self.check_inputs()

    @Slot()
    def export_settings_to_file(self):
        file_path, _ = QFileDialog.getSaveFileName(self, "Export Settings As...", "", "JSON Files (*.json)")
        if not file_path: return
        settings = {
            "engine_index": self.engine_combo.currentIndex(),
            "baidu_prompt": self.baidu_prompt_combo.currentIndex(),
            "custom_url": self.custom_url_input.text().strip(),
            "proxy": self.proxy_input.text().strip(),
            "model_index": self.model_combo.currentIndex(),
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
            self, "Include credentials?",
            "Also save the API key and secret code in this file?\n\n"
            "They would be stored as plain text, readable by anyone with the file. "
            "Recommended: No.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            settings["api_key"] = self.api_key_input.text().strip()
            settings["secret_code"] = self.secret_code_input.text().strip()
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=4, ensure_ascii=False)
            self.append_to_log(f"✅ Settings successfully exported to: {file_path}")
            self.status_bar.showMessage("✅ Settings Exported", 5000)
        except Exception as e:
            self.append_to_log(f"❌ Failed to export settings: {e}")

    @Slot()
    def import_settings_from_file(self):
        file_path, _ = QFileDialog.getOpenFileName(self, "Import Settings File", "", "JSON Files (*.json)")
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
            if "model_index" in data: self.model_combo.setCurrentIndex(data["model_index"])
            if "prompt" in data: self.prompt_input.setText(data["prompt"])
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
            
            self.append_to_log(f"✅ Settings successfully imported from: {file_path}")
            self.status_bar.showMessage("✅ Settings Imported", 5000)
        except Exception as e:
            self.append_to_log(f"❌ Failed to import settings: {e}")

    @Slot(int)
    def toggle_page_spins(self, state):
        enabled = state != Qt.Checked 
        self.start_page_spin.setEnabled(enabled)
        self.end_page_spin.setEnabled(enabled)

    @Slot(str)
    def append_to_log(self, message):
        now = QDateTime.currentDateTime().toString("yyyy-MM-dd hh:mm:ss")
        self.log_output.append(f"[{now}] {message}")
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    @Slot()
    def save_results_to_file(self):
        text_to_save = self.response_output.toPlainText()
        if not text_to_save: return
        filters = (
            "Word Document - Arabic/RTL aware (*.docx);;"
            "Markdown - RTL aware (*.md);;"
            "Markdown - plain (*.md);;"
            "CSV (*.csv);;Text Files (*.txt);;All (*)"
        )
        file_path, selected_filter = QFileDialog.getSaveFileName(self, "Save Result As...", "", filters)
        if not file_path: return
        try:
            lower = file_path.lower()
            saved_path = file_path
            if lower.endswith('.csv'): saved_path = self.save_as_csv(text_to_save, file_path)
            elif lower.endswith('.docx') or selected_filter.startswith("Word"):
                if not lower.endswith('.docx'): file_path += '.docx'
                self.save_as_docx(text_to_save, file_path)
            elif selected_filter.startswith("Markdown - RTL"):
                self.save_as_text(prepare_markdown(strip_ui_decorations(text_to_save), mode="html"), file_path)
            else: self.save_as_text(text_to_save, file_path)
            self.append_to_log(f"Result saved to: {saved_path}")
        except Exception as e: self.append_to_log(f"ERROR: Save failed - {e}")

    def save_as_docx(self, text, path):
        export_docx(strip_ui_decorations(text), path, tidy_punctuation=True)
        self.status_bar.showMessage(f"✅ Saved as Word in: {path}", 5000)

    @Slot()
    def copy_for_word(self):
        text = strip_ui_decorations(self.response_output.toPlainText())
        if not text.strip(): return
        mime = QMimeData()
        mime.setHtml(markdown_to_html(text, full_page=True))
        mime.setText(text)  # plain-text fallback for editors that ignore HTML
        QApplication.clipboard().setMimeData(mime)
        self.status_bar.showMessage("📋 Copied. Paste into Word to keep Arabic/RTL direction.", 5000)

    def save_as_text(self, text, path):
        with open(path, 'w', encoding='utf-8') as f: f.write(text)
        self.status_bar.showMessage(f"✅ Saved as text in: {path}", 5000)

    def save_as_csv(self, markdown_text, path):
        """Returns the path that was actually written: the .csv, or the .txt fallback."""
        try:
            rows = markdown_tables_for_csv(markdown_text)
            if not rows: raise Exception("No Markdown table found")
            with open(path, 'w', newline='', encoding='utf-8-sig') as f:
                csv.writer(f).writerows(rows)
            self.status_bar.showMessage(f"✅ Saved as Table (CSV) in: {path}", 5000)
            return path
        except Exception as e:
            text_path = os.path.splitext(path)[0] + ".txt"
            self.status_bar.showMessage(f"❌ Table conversion failed: {e}. Saved as plain text instead.", 7000)
            self.append_to_log(f"⚠️ CSV not created ({e}); saving as plain text: {text_path}")
            self.save_as_text(markdown_text, text_path)
            return text_path

    @Slot()
    def clear_all_inputs(self):
        self.api_key_input.clear()
        self.secret_code_input.clear()
        self.custom_url_input.clear()
        self.prompt_input.setText(self.DEFAULT_OCR_PROMPT)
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
        
        self.status_bar.showMessage("🧹 All inputs and results cleared.")
        self.append_to_log("Interface cleared.")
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
        self.send_button.setEnabled(api_ok and (image_ok or file_ok) and not self._job_running)
        self.view_images_button.setEnabled(image_ok)

    @Slot()
    def check_save_button_status(self):
        response_ok = bool(self.response_output.toPlainText().strip()); self.save_button.setEnabled(response_ok)
        self.copy_word_button.setEnabled(response_ok)

    @Slot()
    def open_image_dialog(self):
        dialog = QFileDialog(self)
        dialog.setFileMode(QFileDialog.ExistingFiles) 
        dialog.setOption(QFileDialog.DontUseNativeDialog, True)
        dialog.setNameFilter("Image Files (*.png *.jpg *.jpeg *.webp)")
        
        open_folder_button = QPushButton("Select Folder")
        try:
             dialog.layout().addWidget(open_folder_button)
        except Exception:
             pass 

        folder_selected =[]
        @Slot()
        def on_folder_button_clicked():
            folder_path = QFileDialog.getExistingDirectory(self, "Select Image Folder")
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
                self.image_path_display.setText(f"Loaded {len(file_paths)} image(s)")
                self.append_to_log(f"Loaded {len(file_paths)} images for OCR processing.")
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
        file_paths, _ = QFileDialog.getOpenFileNames(self, "Select Scanned PDF File(s)", "", "PDF Files (*.pdf)")
        
        if file_paths:
            self.current_file_paths = file_paths
            if len(file_paths) == 1:
                self.pdf_path_display.setText(f"{os.path.basename(file_paths[0])}")
            else:
                self.pdf_path_display.setText(f"Selected {len(file_paths)} PDF Files.")
            self.append_to_log(f"Loaded {len(file_paths)} PDF File(s).")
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
                    self.append_to_log(f"Detected {num_pages} pages in PDF.")
                    doc.close()
                except Exception as e:
                    self.append_to_log(f"Warning: Failed reading PDF pages - {e}")
                    self.start_page_spin.setRange(1, 9999)
                    self.end_page_spin.setRange(1, 9999)
            else:
                self.start_page_spin.setRange(1, 9999)
                self.end_page_spin.setRange(1, 9999)

        self.check_inputs()

    @Slot()
    def test_connection(self):
        api_key = self.api_key_input.text().strip()
        engine_idx = self.engine_combo.currentIndex()
        
        if not api_key:
            self.append_to_log("❌ Error: Enter your credentials first to test the connection.")
            self.status_bar.showMessage("❌ Missing Credentials", 3000)
            return

        self.append_to_log("🔍 Testing connection...")
        self.test_conn_button.setEnabled(False)
        self.status_bar.showMessage("Testing connection...", 0)
        
        proxies = {}
        user_proxy = self.proxy_input.text().strip()
        if user_proxy and engine_idx != 1:  
            if not user_proxy.startswith("http"):
                user_proxy = f"http://{user_proxy}"
            proxies = {"http": user_proxy, "https": user_proxy}
            self.append_to_log(f"... Using local proxy tunnel: {user_proxy}")

        try:
            if engine_idx == 0:  # Gemini
                test_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash?key={api_key}"
                response = requests.get(test_url, proxies=proxies, timeout=10)
                if response.status_code == 200:
                    self.append_to_log("✅ Connection Successful! Google server reached.")
                    self.status_bar.showMessage("✅ Connection Success", 5000)
                else:
                    self.append_to_log(f"⚠️ Server reached but returned error {response.status_code}: {response.text}")
                    self.status_bar.showMessage(f"⚠️ API Error: {response.status_code}", 5000)
                    
            elif engine_idx == 1:  # Baidu PaddleOCR-VL-1.6
                test_url = self.custom_url_input.text().strip()
                if not test_url:
                    test_url = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
                
                headers = {"Authorization": f"bearer {api_key}"}
                
                dummy_np = np.ones((150, 400, 3), dtype=np.uint8) * 255
                cv2.putText(dummy_np, "API Test Connection OK", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0,0,0), 2)
                dummy_img = PIL.Image.fromarray(dummy_np)
                buffer = io.BytesIO()
                dummy_img.save(buffer, format="JPEG")
                
                data = {
                    "model": "PaddleOCR-VL-1.6",
                    "optionalPayload": json.dumps({
                        "useDocOrientationClassify": False,
                        "useDocUnwarping": False,
                        "useChartRecognition": False
                    })
                }
                files = {"file": ("test.jpg", buffer.getvalue(), "image/jpeg")}
                
                response = requests.post(test_url, headers=headers, data=data, files=files, proxies=proxies, timeout=15)
                res_json = response.json() if response.text.startswith("{") else {}
                
                if response.status_code == 200 and res_json.get("code") == 0:
                    self.append_to_log("✅ Connection Successful! Baidu token & job submission verified.")
                    self.status_bar.showMessage("✅ API Connection Success", 5000)
                elif res_json.get("code") == 10010:
                    self.append_to_log("⚠️ Token verified & Endpoint reached, but Baidu server queue is currently full (10010).")
                    self.status_bar.showMessage("⚠️ Server Queue Full (Try in a moment)", 5000)
                else:
                    self.append_to_log(f"⚠️ Error {response.status_code}: {response.text[:200]}")
                    self.status_bar.showMessage(f"⚠️ API Error: {response.status_code}", 5000)
                    
            elif engine_idx == 2:  # TextIn v1
                secret_code = self.secret_code_input.text().strip()
                if not secret_code:
                    self.append_to_log("❌ Error: Enter your Secret Code for TextIn.")
                    self.status_bar.showMessage("❌ Missing Secret Code", 5000)
                    return
                
                test_url = "https://api.textin.com/api/v1/xparse/parse/sync"
                headers = {
                    "x-ti-app-id": api_key,
                    "x-ti-secret-code": secret_code,
                }
                
                dummy_np = np.ones((10, 10, 3), dtype=np.uint8) * 255
                dummy_img = PIL.Image.fromarray(dummy_np)
                buffer = io.BytesIO()
                dummy_img.save(buffer, format="JPEG")
                
                files = {"file": ("test.jpg", buffer.getvalue())}
                data = {"config": json.dumps({"capabilities": {"include_table_structure": True}})}
                
                response = requests.post(test_url, headers=headers, files=files, data=data, proxies=proxies, timeout=15)
                
                if response.status_code == 200:
                    self.append_to_log("✅ Connection Successful! TextIn v1 server reached.")
                    self.status_bar.showMessage("✅ Connection Success", 5000)
                else:
                    self.append_to_log(f"⚠️ Server reached but returned error {response.status_code}: {response.text}")
                    self.status_bar.showMessage(f"⚠️ API Error: {response.status_code}", 5000)
                    
            elif engine_idx == 3:  # MinerU
                if not api_key:
                    self.append_to_log("❌ Error: Enter your API Token for MinerU.")
                    self.status_bar.showMessage("❌ Missing Token", 5000)
                    return
                    
                test_url = "https://mineru.net/api/v4/file-urls/batch"
                headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
                data = {"files": [{"name": "test.jpg", "data_id": "test_connection"}], "model_version": "vlm"}
                
                response = requests.post(test_url, headers=headers, json=data, proxies=proxies, timeout=10)
                
                if response.status_code == 200 and response.json().get("code") == 0:
                    self.append_to_log("✅ Connection Successful! MinerU API accepted token.")
                    self.status_bar.showMessage("✅ Connection Success", 5000)
                else:
                    self.append_to_log(f"⚠️ Server reached but returned error: {response.text}")
                    self.status_bar.showMessage(f"⚠️ API Error", 5000)
                
        except requests.exceptions.Timeout:
            self.append_to_log("❌ Connection Timeout: Server blocked/down. Check your VPN/Proxy.")
            self.status_bar.showMessage("❌ Connection Timeout", 5000)
        except Exception as e:
            self.append_to_log(f"❌ Connection Failed: {str(e)}")
            self.status_bar.showMessage("❌ Connection Failed", 5000)
        finally:
            self.test_conn_button.setEnabled(True)

    @Slot()
    def start_request(self):
        if self._job_running:
            return
        engine = self.engine_combo.currentText()
        custom_url = self.custom_url_input.text().strip()
        
        if engine == "Baidu PaddleOCR-VL" and not custom_url:
            custom_url = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"

        self.append_to_log(f"Starting OCR request process via {engine}...")
        self.send_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.response_output.clear() 
        
        user_proxy = self.proxy_input.text().strip()
        if user_proxy and self.engine_combo.currentIndex() != 1: 
            if not user_proxy.startswith("http"):
                user_proxy = f"http://{user_proxy}"
            os.environ["http_proxy"] = user_proxy
            os.environ["https_proxy"] = user_proxy
            self.append_to_log(f"Routing traffic through proxy: {user_proxy}")
        else:
            os.environ.pop("http_proxy", None)
            os.environ.pop("https_proxy", None)
        
        api_key = self.api_key_input.text().strip()
        secret_code = self.secret_code_input.text().strip()
        model = self.model_combo.currentText()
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
            self.handle_error("Logic Error: Start page must be less than or equal to End page.")
            return

        self.thread = QThread()
        self.worker = RequestWorker(api_key, model, prompt, image_paths, file_paths,
                                    pdf_dpi, image_batch_size, delay_seconds,
                                    process_images_binarization, 
                                    process_images_denoising, 
                                    process_images_resize_factor,
                                    all_pages, start_page, end_page, 
                                    num_columns,
                                    engine, custom_url, baidu_prompt_val,
                                    native_pdf_val, download_figures_val, secret_code,
                                    autosave_docx_val) 
        self.worker.moveToThread(self.thread)
        self.worker.status_update.connect(self.append_to_log)
        self.worker.outcome.connect(self.handle_outcome)
        
        self.worker.issues_report.connect(self.show_issues_report)
        
        self.thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.handle_partial_response)
        self.worker.error.connect(self.handle_error)
        self.worker.completed_all.connect(self.handle_all_completed)
        self.worker.completed_all.connect(self.thread.quit)
        self.worker.error.connect(self.thread.quit)
        self.worker.completed_all.connect(self.worker.deleteLater)
        self.worker.error.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread.deleteLater)
        self._job_running = True
        self.thread.start()

    @Slot()
    def stop_request(self):
        if hasattr(self, 'worker') and self.worker:
            self.append_to_log("🛑 Stop command sent. Waiting for current task to abort...")
            self.status_bar.showMessage("Stopping...", 3000)
            self.stop_button.setEnabled(False)
            self.worker.cancel()

    @Slot(list)
    def show_issues_report(self, issues):
        if not issues:
            self.status_bar.showMessage("✅ Task finished perfectly with no errors.", 5000)
        else:
            issue_text = "\n".join([f"• {issue}" for issue in issues])
            
            summary_block = f"\n\n{'='*50}\n⚠️ TASK COMPLETED WITH WARNINGS ⚠️\nThe following batches require manual review:\n\n{issue_text}\n{'='*50}\n"
            self.response_output.append(summary_block)
            
            QMessageBox.warning(self, "Task Completed with Issues", 
                                f"The OCR batch task has finished, but {len(issues)} issue(s) were found.\n\n"
                                f"{issue_text}\n\n"
                                f"A summary has been added to the bottom of your output text.")

    @Slot(str)
    def handle_partial_response(self, response_text):
        self.response_output.append(response_text + "\n" + ("-"*40) + "\n")
        self.status_bar.showMessage("✅ Partial result received...", 3000) 
        self.append_to_log("SUCCESS: Partial result received.")

    @Slot(str)
    def handle_outcome(self, outcome):
        self._last_outcome = outcome

    @Slot()
    def handle_all_completed(self):
        self._job_running = False
        if self._last_outcome == "completed":
            self.status_bar.showMessage("✅ All tasks completed.", 5000)
        elif self._last_outcome == "cancelled":
            self.status_bar.showMessage("🛑 Stopped by user. Completed batches were saved.", 8000)
        # "failed" / "completed_with_issues": keep the error or issues message visible
        self.append_to_log("Finished processing background thread.")
        self.stop_button.setEnabled(False)
        self.check_inputs()

    @Slot(str)
    def handle_error(self, error_message):
        self.response_output.append(f"❌ Error:\n\n{error_message}\n" + ("-"*40) + "\n")
        self.status_bar.showMessage(f"❌ Error: {error_message}", 10000) 
        self.append_to_log(f"ERROR: {error_message}")
        self.stop_button.setEnabled(False)
        self.check_inputs()

# --- 4. Run Application ---
if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = GeminiApp()
    window.show()
    sys.exit(app.exec())
