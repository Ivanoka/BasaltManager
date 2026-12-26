"""Basalt Manager themes: light/dark palettes, QSS and the Qt palette.

VSCode/OpenCode-style palettes. The current theme is the global _THEME; drawn
widgets (toggles, icons, status dot) read it via theme.current();
switching is done by theme.set_dark() (called from apply_theme).
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QColor, QPainter, QPalette, QPen, QPixmap


FAMILY = "Segoe UI"

# VSCode-style palettes (light / dark)
THEMES = {
    "light": {
        "bg": "#f3f3f3",          # window and content background
        "sidebar": "#ececec",     # side bar (activity bar)
        "field": "#ffffff",       # input fields
        "card": "#f7f7f8",        # group cards (slightly darker than the page)
        "fg": "#1f1f1f",
        "muted": "#616161",
        "border": "#d4d4d4",
        "hover": "#e3e3e3",
        "accent": "#005fb8",      # primary buttons and section indicator
        "accent_fg": "#ffffff",
        "accent_hover": "#1170cd",
        "statusbar": "#005fb8",   # status bar (VSCode signature color)
        "statusbar_fg": "#ffffff",
        "ok": "#1f9d55",          # "server running"
        "off": "#9e9e9e",         # "server not running"
        "bad": "#cf222e",         # field error, Stop button
        "bad_hover": "#a40e26",
    },
    "dark": {
        "bg": "#1e1e1e",
        "sidebar": "#252526",
        "field": "#313133",
        "card": "#252526",        # group cards (slightly darker than the page)
        "fg": "#cccccc",
        "muted": "#8b8b8b",
        "border": "#3c3c3c",
        "hover": "#2a2d2e",
        "accent": "#0e639c",
        "accent_fg": "#ffffff",
        "accent_hover": "#1177bb",
        "statusbar": "#007acc",
        "statusbar_fg": "#ffffff",
        "ok": "#3fb950",
        "off": "#6e7681",
        "bad": "#da3633",         # field error, Stop button
        "bad_hover": "#b62324",
    },
}

# current theme (read by drawn widgets: toggles, icons)
_THEME = THEMES["light"]


def current() -> dict:
    """The current theme palette."""
    return _THEME


def set_dark(dark: bool) -> dict:
    """Switch the theme to dark/light; return the new palette."""
    global _THEME
    _THEME = THEMES["dark" if dark else "light"]
    return _THEME


def _qpalette(t: dict) -> QPalette:
    """Palette for the theme: for things drawn by the style, not QSS
    (combo arrows, context menus, tooltips)."""
    p = QPalette()
    p.setColor(QPalette.ColorRole.Window, QColor(t["bg"]))
    p.setColor(QPalette.ColorRole.WindowText, QColor(t["fg"]))
    p.setColor(QPalette.ColorRole.Base, QColor(t["field"]))
    p.setColor(QPalette.ColorRole.AlternateBase, QColor(t["card"]))
    p.setColor(QPalette.ColorRole.Text, QColor(t["fg"]))
    p.setColor(QPalette.ColorRole.Button, QColor(t["bg"]))
    p.setColor(QPalette.ColorRole.ButtonText, QColor(t["fg"]))
    p.setColor(QPalette.ColorRole.Highlight, QColor(t["accent"]))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor(t["accent_fg"]))
    p.setColor(QPalette.ColorRole.ToolTipBase, QColor(t["card"]))
    p.setColor(QPalette.ColorRole.ToolTipText, QColor(t["fg"]))
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor(t["muted"]))
    return p


def _qss(t: dict) -> str:
    """VSCode/OpenCode-style application style."""
    a_norm = _menu_arrow_png(t["fg"])
    a_sel = _menu_arrow_png(t["accent_fg"])
    qss = f"""
    QWidget {{
        color: {t["fg"]};
        font-family: "{FAMILY}", "Segoe UI", sans-serif;
        font-size: 13px;
    }}
    QMainWindow, QDialog {{ background: {t["bg"]}; }}
    QWidget#central {{ background: {t["bg"]}; }}

    QMenuBar#menubar {{
        background: {t["sidebar"]};
        color: {t["fg"]};
        border-bottom: 1px solid {t["border"]};
        padding: 2px 6px;
    }}
    QMenuBar#menubar::item {{ padding: 5px 10px; }}
    QMenuBar#menubar::item:selected {{ background: {t["hover"]}; }}
    QMenu {{
        background: {t["field"]};
        color: {t["fg"]};
        border: 1px solid {t["border"]};
        padding: 5px;
    }}
    QMenu::item {{ padding: 5px 26px 5px 8px; border-radius: 4px; }}
    QMenu::item:selected {{ background: {t["accent"]}; color: {t["accent_fg"]}; }}
    QMenu::separator {{ height: 1px; background: {t["border"]}; margin: 4px 6px; }}

    QWidget#activityBar {{
        background: {t["sidebar"]};
        border-right: 1px solid {t["border"]};
    }}
    QToolButton#actBtn {{
        background: transparent;
        border: none;
        border-radius: 6px;
        margin: 2px 6px;
    }}
    QToolButton#actBtn:hover {{ background: {t["hover"]}; }}
    QToolButton#actBtn:checked {{ background: {t["hover"]}; }}

    QLabel#sectionTitle {{
        font-size: 18px;
        font-weight: 600;
        color: {t["fg"]};
        background: transparent;
    }}
    QLabel#sectionHint, QLabel#hintLabel, QLabel#fieldNote, QLabel#colHead {{
        color: {t["muted"]};
        background: transparent;
    }}
    QLabel#colHead {{ font-size: 12px; }}
    QLabel#fieldLabel {{ color: {t["fg"]}; background: transparent; }}
    QLabel#cardTitle {{
        font-weight: 600;
        color: {t["fg"]};
        background: transparent;
    }}
    QLabel#lanUrl {{
        font-family: "Consolas", monospace;
        color: {t["fg"]};
        background: {t["field"]};
        border: 1px solid {t["border"]};
        border-radius: 4px;
        padding: 4px 8px;
    }}

    QFrame#card {{
        background: {t["card"]};
        border: 1px solid {t["border"]};
        border-radius: 6px;
    }}
    QFrame#card > QLabel {{ background: transparent; }}

    QWidget#modelRow {{ background: transparent; }}

    QLineEdit, QSpinBox, QComboBox, QPlainTextEdit#logText {{
        background: {t["field"]};
        color: {t["fg"]};
        border: 1px solid {t["border"]};
        border-radius: 4px;
        padding: 4px 6px;
        selection-background-color: {t["accent"]};
        selection-color: {t["accent_fg"]};
    }}
    QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{
        border: 1px solid {t["accent"]};
    }}
    QLineEdit[badField="true"], QComboBox[badField="true"] {{
        border: 1px solid {t["bad"]};
    }}
    QLineEdit:disabled, QComboBox:disabled {{
        background: {t["card"]};
        color: {t["muted"]};
    }}
    QLabel#fieldLabel:disabled {{ color: {t["muted"]}; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{
        background: {t["field"]};
        color: {t["fg"]};
        border: 1px solid {t["border"]};
        selection-background-color: {t["accent"]};
        selection-color: {t["accent_fg"]};
        outline: none;
    }}

    QPushButton {{
        background: {t["field"]};
        color: {t["fg"]};
        border: 1px solid {t["border"]};
        border-radius: 4px;
        padding: 6px 14px;
    }}
    QPushButton:hover {{ background: {t["hover"]}; }}
    QPushButton:pressed {{ background: {t["border"]}; }}
    QPushButton:disabled {{ color: {t["muted"]}; }}
    QPushButton#primaryBtn {{
        background: {t["accent"]};
        color: {t["accent_fg"]};
        border: none;
        font-weight: 600;
    }}
    QPushButton#primaryBtn:hover {{ background: {t["accent_hover"]}; }}
    QPushButton#runBtn {{
        background: {t["ok"]};
        color: #ffffff;
        border: none;
        font-weight: 600;
    }}
    QPushButton#runBtn:hover {{ background: {t["accent_hover"]}; }}
    QPushButton#stopBtn {{
        background: {t["bad"]};
        color: #ffffff;
        border: none;
        font-weight: 600;
    }}
    QPushButton#stopBtn:hover {{ background: {t["bad_hover"]}; }}
    QPushButton#ghostBtn {{
        background: transparent;
        border: 1px solid {t["border"]};
    }}
    QPushButton#ghostBtn:hover {{ background: {t["hover"]}; }}
    QPushButton#ghostBtn[fw="ok"] {{
        border-color: {t["ok"]};
        color: {t["ok"]};
    }}
    QPushButton#ghostBtn[fw="bad"] {{
        border-color: {t["bad"]};
        color: {t["bad"]};
    }}
    QToolButton#rowRemoveBtn {{
        background: transparent;
        border: none;
        color: {t["muted"]};
        font-size: 14px;
    }}
    QToolButton#rowRemoveBtn:hover {{ color: #e74c3c; }}
    QToolButton#rowCheckBtn {{
        background: transparent;
        border: none;
        border-radius: 4px;
    }}
    QToolButton#rowCheckBtn:hover {{ background: {t["hover"]}; }}

    QWidget#statusbar {{
        background: {t["statusbar"]};
        color: {t["statusbar_fg"]};
    }}
    QLabel#statusDot {{ color: {t["off"]}; font-size: 12px; background: transparent; }}
    QLabel#statusText {{
        color: {t["statusbar_fg"]};
        background: transparent;
        font-size: 12px;
    }}
    QLabel#lan {{
        color: {t["statusbar_fg"]};
        background: transparent;
        font-size: 12px;
        text-decoration: underline;
    }}
    QLabel#lan:hover {{ color: #ffffff; }}

    QWidget#toast {{
        background: {t["field"]};
        border: 1px solid {t["border"]};
        border-left: 3px solid {t["accent"]};
        border-radius: 6px;
    }}
    QLabel#toastText {{ background: transparent; color: {t["fg"]}; }}

    QScrollArea#sectionScroll, QWidget#sectionBody {{ background: transparent; border: none; }}

    QScrollBar:vertical {{
        background: transparent; width: 10px; margin: 0;
    }}
    QScrollBar::handle:vertical {{
        background: {t["border"]}; border-radius: 5px; min-height: 30px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {t["muted"]}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
    QScrollBar:horizontal {{
        background: transparent; height: 10px; margin: 0;
    }}
    QScrollBar::handle:horizontal {{
        background: {t["border"]}; border-radius: 5px; min-width: 30px;
    }}
    QScrollBar::handle:horizontal:hover {{ background: {t["muted"]}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}

    QToolTip {{
        background: {t["field"]};
        color: {t["fg"]};
        border: 1px solid {t["border"]};
        padding: 4px 6px;
    }}
    """
    if a_norm and a_sel:
        # custom submenu arrow instead of the native one (QSS right-arrow subcontrol)
        qss = qss.replace(
            "    QMenu::separator",
            f"    QMenu::right-arrow {{ image: url('{a_norm}'); }}\n"
            f"    QMenu::right-arrow:selected {{ image: url('{a_sel}'); }}\n"
            "    QMenu::separator", 1)
    return qss


def _menu_arrow_png(color: str):
    """Submenu arrow as a colored PNG for QSS (QMenu::right-arrow): the native
    one looks broken, so we draw our own — same style as the check marks (16x16, 1.8 line).
    Returns a path with forward slashes or None (then the native one is used)."""
    try:
        d = Path(tempfile.gettempdir()) / "basalt-manager-arrows"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"arrow_{color.lstrip('#')}.png"
        if not path.exists():
            pm = QPixmap(16, 16)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            pen = QPen(QColor(color))
            pen.setWidthF(1.8)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.drawLine(QPointF(5.5, 4), QPointF(10.5, 8))
            p.drawLine(QPointF(10.5, 8), QPointF(5.5, 12))
            p.end()
            pm.save(str(path))
        return str(path).replace("\\", "/")
    except OSError:
        return None
