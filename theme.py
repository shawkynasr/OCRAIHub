"""Appearance for OCRAIHub: one stylesheet, three modes (System / Light / Dark).

No third-party packages. The few images the stylesheet needs (a check mark and
chevrons) are tiny SVG files written to the temp folder at start-up.

    manager = ThemeManager(app)      # reads the saved choice, applies it
    manager.set_mode("dark")         # "system" | "light" | "dark", saved for next time

"System" follows the operating system and switches live when the OS does.
"""
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, Slot
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QPalette

MODES = ("system", "light", "dark")

PALETTES = {
    "light": dict(bg="#f4f5f7", card="#ffffff", input="#ffffff", border="#dfe3e8", border_strong="#c4cad3",
                  text="#1f2937", muted="#6b7280", hover="#f0f2f5", disabled="#a8afba",
                  accent="#2563eb", accent_hover="#1d4ed8", accent_off="#b4c8f5",
                  danger="#b91c1c", danger_border="#efc2c2", danger_bg="#fdf2f2",
                  ok="#15803d", warn="#b45309", log_bg="#fafbfc", log_text="#374151"),
    "dark": dict(bg="#14171c", card="#1c2027", input="#14171c", border="#2b313b", border_strong="#3a4250",
                 text="#e6e8ec", muted="#8e97a6", hover="#252b34", disabled="#5c6573",
                 accent="#4c8dff", accent_hover="#3a78e6", accent_off="#2a3f66",
                 danger="#ff8a8a", danger_border="#5a2f33", danger_bg="#2a1c1f",
                 ok="#4ade80", warn="#fbbf24", log_bg="#0f1216", log_text="#b8c0cc"),
}


def system_scheme():
    """'dark' or 'light' according to the operating system (light when it cannot tell)."""
    try:
        scheme = QGuiApplication.styleHints().colorScheme()
        return "dark" if scheme == Qt.ColorScheme.Dark else "light"
    except AttributeError:      # Qt older than 6.5
        return "light"


def resolve_mode(mode):
    return system_scheme() if mode == "system" else (mode if mode in PALETTES else "light")


def _write_assets(p):
    """Tiny SVGs used by the stylesheet. Returns {name: posix path}."""
    folder = Path(tempfile.gettempdir()) / "ocraihub_theme"
    folder.mkdir(exist_ok=True)

    def svg(name, body, box):
        path = folder / f"{name}_{p['muted'].strip('#')}_{p['accent'].strip('#')}.svg"
        if not path.exists():
            path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {box} {box}">{body}</svg>', encoding="utf-8")
        return path.as_posix()

    stroke = lambda d, c, w=1.6: f'<path d="{d}" fill="none" stroke="{c}" stroke-width="{w}" stroke-linecap="round" stroke-linejoin="round"/>'
    return {
        "check": svg("check", stroke("M3.5 8.5l3 3 6-7", "white", 2), 16),
        "down": svg("down", stroke("M2.5 4.5l3.5 3.5 3.5-3.5", p["muted"]), 12),
        "spin_up": svg("spin_up", stroke("M2 6.5l3-3 3 3", p["muted"], 1.5), 10),
        "spin_down": svg("spin_down", stroke("M2 3.5l3 3 3-3", p["muted"], 1.5), 10),
    }


def build_qss(p):
    a = _write_assets(p)
    return f"""
* {{ color: {p['text']}; font-size: 13px; }}
QMainWindow, QWidget#root, QDialog, QMessageBox {{ background: {p['bg']}; }}
QLabel {{ background: transparent; }}
QToolTip {{ background: {p['card']}; color: {p['text']}; border: 1px solid {p['border_strong']}; padding: 4px 6px; }}
QGroupBox {{ background: {p['card']}; border: 1px solid {p['border']}; border-radius: 10px; margin-top: 16px; padding: 16px 12px 12px 12px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 14px; padding: 0 6px; color: {p['muted']}; font-weight: 600; background: {p['bg']}; }}
QFrame#panel {{ background: transparent; border: 1px solid {p['border']}; border-radius: 8px; }}
QFrame#panel QLabel {{ border: none; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit {{ background: {p['input']}; border: 1px solid {p['border']}; border-radius: 6px; padding: 5px 8px; selection-background-color: {p['accent']}; selection-color: white; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTextEdit:focus {{ border: 1px solid {p['accent']}; }}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{ color: {p['disabled']}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url({a['down']}); width: 12px; height: 12px; }}
QComboBox QAbstractItemView {{ background: {p['card']}; border: 1px solid {p['border']}; selection-background-color: {p['accent']}; selection-color: white; }}
QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-origin: border; subcontrol-position: top right; width: 20px; border: none; }}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-origin: border; subcontrol-position: bottom right; width: 20px; border: none; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({a['spin_up']}); width: 8px; height: 8px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({a['spin_down']}); width: 8px; height: 8px; }}
QPushButton {{ background: {p['card']}; border: 1px solid {p['border']}; border-radius: 6px; padding: 6px 12px; }}
QPushButton:hover {{ background: {p['hover']}; }}
QPushButton:disabled {{ color: {p['disabled']}; background: {p['bg']}; border-color: {p['border']}; }}
QPushButton#primary {{ background: {p['accent']}; color: white; border: none; font-weight: 600; font-size: 14px; padding: 10px 16px; }}
QPushButton#primary:hover {{ background: {p['accent_hover']}; }}
QPushButton#primary:disabled {{ background: {p['accent_off']}; color: rgba(255,255,255,0.75); }}
QPushButton#danger {{ color: {p['danger']}; border: 1px solid {p['danger_border']}; font-weight: 600; font-size: 14px; padding: 10px 16px; }}
QPushButton#danger:hover {{ background: {p['danger_bg']}; }}
QPushButton#danger:disabled {{ color: {p['disabled']}; border-color: {p['border']}; }}
QPushButton#link {{ background: transparent; border: none; color: {p['accent']}; text-align: left; padding: 4px 2px; }}
QPushButton#link:hover {{ text-decoration: underline; }}
QPushButton#link:disabled {{ color: {p['disabled']}; }}
QCheckBox {{ spacing: 8px; background: transparent; }}
QCheckBox:disabled {{ color: {p['disabled']}; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {p['border_strong']}; border-radius: 4px; background: {p['input']}; }}
QCheckBox::indicator:checked {{ background: {p['accent']}; border-color: {p['accent']}; image: url({a['check']}); }}
QCheckBox::indicator:disabled {{ background: {p['bg']}; }}
QCheckBox::indicator:checked:disabled {{ background: {p['border_strong']}; border-color: {p['border_strong']}; image: url({a['check']}); }}
QTextEdit#log {{ background: {p['log_bg']}; color: {p['log_text']}; border: 1px solid {p['border']}; font-family: Menlo, Consolas, "DejaVu Sans Mono", monospace; font-size: 12px; }}
QStatusBar {{ background: transparent; color: {p['muted']}; }}
QScrollArea {{ background: transparent; border: none; }}
QWidget#scrollbody {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {p['border_strong']}; border-radius: 4px; min-height: 24px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QProgressBar {{ background: {p['border']}; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; }}
QProgressBar::chunk {{ background: {p['accent']}; border-radius: 3px; }}
QLabel#h {{ font-weight: 600; font-size: 15px; }}
QLabel#muted, QLabel#status {{ color: {p['muted']}; }}
QLabel#pill {{ background: {p['hover']}; border: 1px solid {p['border']}; border-radius: 9px; padding: 1px 8px; color: {p['muted']}; font-size: 11px; }}
QLabel#chip {{ font-weight: 600; color: {p['muted']}; }}
QLabel#chip[state="configured"] {{ color: {p['warn']}; }}
QLabel#chip[state="testing"] {{ color: {p['accent']}; }}
QLabel#chip[state="verified"] {{ color: {p['ok']}; }}
QLabel#chip[state="failed"] {{ color: {p['danger']}; }}
QPushButton#issues {{ background: transparent; border: none; color: {p['danger']}; font-weight: 600; padding: 4px 2px; }}
"""


def make_palette(p):
    pal = QPalette()
    c = QColor
    for role, key in ((QPalette.Window, "bg"), (QPalette.WindowText, "text"), (QPalette.Base, "input"),
                      (QPalette.AlternateBase, "card"), (QPalette.Text, "text"), (QPalette.Button, "card"),
                      (QPalette.ButtonText, "text"), (QPalette.ToolTipBase, "card"), (QPalette.ToolTipText, "text"),
                      (QPalette.Highlight, "accent"), (QPalette.PlaceholderText, "muted")):
        pal.setColor(role, c(p[key]))
    pal.setColor(QPalette.HighlightedText, c("#ffffff"))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, c(p["disabled"]))
    return pal


class ThemeManager(QObject):
    def __init__(self, app, settings=None):
        super().__init__()
        self.app = app
        self.settings = settings or QSettings("OCRAIHub", "OCRAIHub")
        saved = str(self.settings.value("theme", "system"))
        self.mode = saved if saved in MODES else "system"
        try:   # follow the operating system live while in "system" mode
            QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_scheme_changed)
        except AttributeError:
            pass
        self.apply()

    @Slot()
    def _on_scheme_changed(self, *_):
        if self.mode == "system":
            self.apply()

    @property
    def resolved(self):
        return resolve_mode(self.mode)

    def set_mode(self, mode):
        if mode not in MODES:
            return
        self.mode = mode
        self.settings.setValue("theme", mode)
        self.apply()

    def apply(self):
        p = PALETTES[self.resolved]
        self.app.setStyle("Fusion")                 # stylesheets render the same on every platform
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)
        if getattr(self.app, "_ocr_language", "en") == "zh":
            for family in ("PingFang SC", "Microsoft YaHei UI", "Noto Sans CJK SC", "Source Han Sans SC"):
                if family in QFontDatabase.families():
                    font.setFamily(family)
                    break
        if getattr(self.app, "_ocr_language", "en") == "ar":
            for family in ("Geeza Pro", "Segoe UI", "Noto Sans Arabic", "DejaVu Sans"):
                if family in QFontDatabase.families():
                    font.setFamily(family)
                    break
        self.app.setFont(font)
        self.app.setPalette(make_palette(p))
        style = build_qss(p)
        if getattr(self.app, "_ocr_language", "en") == "ar":
            style = style.replace("text-align: left", "text-align: right")
            # Reserve space inside the edit field for Arabic descenders. Qt's
            # macOS font baseline sits low for Geeza Pro in the closed combo.
            style += """
QComboBox#themeSelector, QComboBox#languageSelector { min-height: 26px; }
"""
            if sys.platform == "darwin":
                style += """
QComboBox#themeSelector { padding-top: 3px; padding-bottom: 7px; }
"""
        self.app.setStyleSheet(style)
