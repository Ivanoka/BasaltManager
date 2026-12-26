"""Basalt Manager — конфигуратор и лаунчер сервера Basalt.

Интерфейс на PySide6 (Qt): нативные меню, боковая панель разделов (activity
bar), статус-бар, тосты, темы в духе VSCode/OpenCode (светлая/тёмная/авто),
строка заголовка Windows под цвет темы. Вся прикладная логика прежняя: управление
basalt_config.json (секция server, engine, список моделей) и API-ключом
(basalt-api-key.txt, передаётся через --api-key-file), запуск/остановка
сервера с живым логом, проверка API, LAN-адреса и QR-код, firewall,
автосохранение конфига при изменениях, авто-перезапуск при падении,
значок в трее и автозапуск при включении ПК.

Windows. Запуск:  basalt-manager.exe  |  python basalt_manager.py
Для работы нужен PySide6; для QR-кода — пакет qrcode (без него программа
работает, но кнопка QR недоступна).
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from html import escape
from pathlib import Path
from urllib.parse import quote

try:
    import winreg
except ImportError:                                    # не-Windows: автозапуск недоступен
    winreg = None

try:
    import qrcode
    import qrcode.constants
    HAVE_QR = True
except ImportError:
    qrcode = None
    HAVE_QR = False

from PySide6.QtCore import (Qt, QTimer, QEvent, QObject, Signal, QRectF, QSize,
                            QPointF, QAbstractNativeEventFilter)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPen,
                           QPalette, QPixmap, QPainterPath)
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                               QHBoxLayout, QGridLayout, QLabel, QLineEdit, QComboBox,
                               QPushButton, QToolButton, QFrame,
                               QDialog, QScrollArea, QStackedWidget, QMenu, QMessageBox,
                               QPlainTextEdit, QSystemTrayIcon,
                               QSizePolicy, QFileDialog)
from localization import (LANG_NAMES, _, current_lang, detect_language,
                          set_language)

if getattr(sys, "frozen", False):                      # exe: конфиги ищем рядом с exe
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "basalt_config.json"
BACKUP_PATH = BASE_DIR / "basalt_config.json.pre-manager"
KEY_PATH = BASE_DIR / "basalt-api-key.txt"
PREF_PATH = BASE_DIR / "basalt_manager.json"
RESTORE_FLAG_PATH = BASE_DIR / "basalt_manager.restore"
MODELS_DIR = BASE_DIR / "models"
ENGINE_BIN = BASE_DIR / "bin" / "basalt.exe"
# Иконка окна: в exe она вшита в бандл при сборке (--add-data), при запуске
# из исходников берётся рядом со скриптом.
if getattr(sys, "frozen", False):
    ICON_PATH = Path(getattr(sys, "_MEIPASS", str(BASE_DIR))) / "basalt_manager.ico"
else:
    ICON_PATH = BASE_DIR / "basalt_manager.ico"

HOST_CHOICES = ("127.0.0.1", "0.0.0.0")
KV_CHOICES = ("fp16", "int8", "nvfp4", "k8v4", "k8v5")
KV_DEFAULT_LABEL = "(по умолчанию)"     # пункт «ключ kv не записывать»
LOOPBACK = ("127.0.0.1", "localhost", "::1")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "BasaltManager"
MUTEX_NAME = "Local\\BasaltManager.SingleInstance"
LOG_MAX_LINES = 5000
APP_VERSION = "1.0.0"                # версия для «О программе» и тегов релиза

# разделы боковой панели (activity bar): (ключ, подпись, иконка)
SECTIONS = (
    ("server", "Сервер", "server"),
    ("models", "Модели", "models"),
    ("engine", "Движок", "engine"),
    ("network", "Сеть", "network"),
)

# пункты меню «Вид» — режим темы (код, исходный текст)
THEME_MENU_ITEMS = (
    ("auto", "По умолчанию"),
    ("light", "Светлая"),
    ("dark", "Тёмная"),
)

# поле формы -> ключ в секции "engine" конфига
ENGINE_KEYS = {
    "max_running": "max-running",
    "idle_unload": "idle-unload",
    "temperature": "temperature",
    "top_p": "top-p",
    "top_k": "top-k",
    "ram_reserve": "ram-reserve-mib",
    "vram_reserve": "vram-reserve-mib",
    "expert_cache": "expert-cache",
    "pool_workers": "pool-workers",
    "ple_io": "ple-io",
}

# поле формы движка -> (ключ конфига, короткое имя, описание для подсказки)
ENG_FIELDS = (
    ("max_running", "Одновременно запросов",
     "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running."),
    ("idle_unload", "Выгрузить после простоя",
     "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload."),
    ("temperature", "Температура",
     "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature."),
    ("top_p", "Накопительная вероятность",
     "Накопительная вероятность топовых токенов. Ключ конфига: top-p."),
    ("top_k", "Число кандидатов",
     "Ограничение числа токенов-кандидатов. Ключ конфига: top-k."),
    ("ram_reserve", "Резерв RAM, MiB",
     "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib."),
    ("vram_reserve", "Резерв VRAM, MiB",
     "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib."),
    ("expert_cache", "Эксперты в VRAM",
     "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache."),
    ("pool_workers", "Потоки CPU-пула",
     "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers."),
    ("ple_io", "N-грам таблица",
     "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io."),
)

# палитры в духе VSCode (light / dark)
THEMES = {
    "light": {
        "bg": "#f3f3f3",          # фон окна и контента
        "sidebar": "#ececec",     # боковая панель (activity bar)
        "field": "#ffffff",       # поля ввода
        "card": "#f7f7f8",        # карточки-группы (чуть темнее страницы)
        "fg": "#1f1f1f",
        "muted": "#616161",
        "border": "#d4d4d4",
        "hover": "#e3e3e3",
        "accent": "#005fb8",      # основные кнопки и индикатор раздела
        "accent_fg": "#ffffff",
        "accent_hover": "#1170cd",
        "statusbar": "#005fb8",   # статус-бар (фирменный цвет VSCode)
        "statusbar_fg": "#ffffff",
        "ok": "#1f9d55",          # «сервер работает»
        "off": "#9e9e9e",         # «сервер не запущен»
        "bad": "#cf222e",         # ошибка поля, кнопка «Остановить»
        "bad_hover": "#a40e26",
    },
    "dark": {
        "bg": "#1e1e1e",
        "sidebar": "#252526",
        "field": "#313133",
        "card": "#252526",        # карточки-группы (чуть темнее страницы)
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
        "bad": "#da3633",         # ошибка поля, кнопка «Остановить»
        "bad_hover": "#b62324",
    },
}

# текущая тема (читается рисуемыми виджетами: переключателями, иконками)
_THEME = THEMES["light"]

FAMILY = "Segoe UI"


def windows_dark() -> bool:
    """Тёмная ли тема оформления в Windows (AppsUseLightTheme: 0 = тёмная)."""
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion"
                            r"\Themes\Personalize") as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return int(value) == 0
    except OSError:
        return False


class _WinMsg(ctypes.Structure):
    """Заголовок сообщения Windows (MSG) для nativeEventFilter."""
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_size_t),
        ("time", ctypes.c_uint),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
    ]


def read_config() -> dict:
    """Конфиг как есть; при любой проблеме — пустая заготовка."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 2, "server": {}, "models": []}


def lan_ips() -> list[str]:
    """Не-loopback IPv4-адреса этого ПК (как security.lan_addresses в самом Basalt)."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith(("127.", "169.254.", "0."))]


def port_busy(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def server_pid(port: int) -> int | None:
    """PID процесса Basalt-сервера, слушающего этот порт, если он есть."""
    script = (
        "$c = Get-NetTCPConnection -LocalPort %d -State Listen -ErrorAction SilentlyContinue |"
        " Select-Object -ExpandProperty OwningProcess -Unique;"
        " foreach ($id in $c) {"
        "   $cl = (Get-CimInstance Win32_Process -Filter \"ProcessId=$id\" -ErrorAction SilentlyContinue).CommandLine;"
        "   if ($cl -match 'serve[.]server') { Write-Output $id; break }"
        " }"
    ) % port
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=15,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        text = (out.stdout or "").strip()
        if text:
            return int(text.splitlines()[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def write_key(key: str) -> None:
    with open(KEY_PATH, "w", encoding="utf-8") as f:
        f.write(key.strip() + "\n")


def server_python() -> str:
    """Путь к python.exe для запуска сервера Basalt."""
    if getattr(sys, "frozen", False):
        candidate = BASE_DIR / ".venv" / "Scripts" / "python.exe"
        if not candidate.exists():
            raise FileNotFoundError(f"Не найден python для сервера: {candidate}")
        return str(candidate)
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def read_prefs() -> dict:
    try:
        with open(PREF_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def write_prefs(prefs: dict) -> None:
    try:
        with open(PREF_PATH, "w", encoding="utf-8") as f:
            json.dump(prefs, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def autostart_command() -> str:
    """Команда для ключа автозапуска: сам exe, либо pythonw + скрипт."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        if candidate.exists():
            exe = candidate
    return f'"{exe}" "{Path(__file__).resolve()}"'


def get_autostart() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
            return True
    except OSError:
        return False


def set_autostart(enable: bool) -> None:
    if winreg is None:
        raise OSError("автозапуск недоступен в этой ОС")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_NAME)
            except FileNotFoundError:
                pass


_instance_mutex = None  # дескриптор; храним, чтобы мьютекс не уничтожился


def acquire_single_instance() -> bool:
    """True, если мы единственный экземпляр; False — копия уже работает."""
    if sys.platform != "win32":
        return True
    global _instance_mutex
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:                      # ERROR_ALREADY_EXISTS
        return False
    _instance_mutex = handle
    return True


def signal_running_instance() -> None:
    """Просит работающий экземпляр показать окно (заметит в течение секунды)."""
    try:
        RESTORE_FLAG_PATH.write_text("restore\n", encoding="utf-8")
    except OSError:
        pass


def clear_restore_flag() -> None:
    try:
        RESTORE_FLAG_PATH.unlink()
    except OSError:
        pass


def http_json(url: str, headers: dict | None = None, payload: dict | None = None,
              timeout: float = 10) -> tuple[int, dict]:
    """GET/POST JSON с таймаутом; бросает HTTPError/OSError при проблеме."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
        parsed = json.loads(body) if body.strip() else {}
        if isinstance(parsed, list):
            parsed = {"data": parsed}
        if not isinstance(parsed, dict):
            parsed = {}
        return resp.status, parsed


def _icon_pixmap(kind: str, size: int, color: str) -> QPixmap:
    """Рисует иконку раздела 24x24 (масштабируется до size) цветом color."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 24.0, size / 24.0)
    col = QColor(color)
    pen = QPen(col)
    pen.setWidthF(2.0)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    if kind == "server":                       # два юнита с индикаторами
        p.drawRoundedRect(QRectF(3, 4, 18, 7), 2, 2)
        p.drawRoundedRect(QRectF(3, 13, 18, 7), 2, 2)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawEllipse(QRectF(5.5, 6.5, 3, 3))
        p.drawEllipse(QRectF(5.5, 15.5, 3, 3))
    elif kind == "models":                     # сетка 2x2
        for x, y in ((3, 3), (13, 3), (3, 13), (13, 13)):
            p.drawRoundedRect(QRectF(x, y, 8, 8), 1.5, 1.5)
    elif kind == "engine":                     # ползунки настроек
        for y, kx in ((6, 8), (12, 16), (18, 10)):
            p.drawLine(QPointF(3, y), QPointF(21, y))
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawEllipse(QRectF(kx - 2.6, y - 2.6, 5.2, 5.2))
            p.setPen(pen)
    else:                                      # глобус
        p.drawEllipse(QRectF(3, 3, 18, 18))
        p.drawEllipse(QRectF(8.5, 3, 7, 18))
        p.drawLine(QPointF(3, 12), QPointF(21, 12))
    p.end()
    return pm


class Toast(QWidget):
    """Всплывающее сообщение в правом нижнем углу главного окна."""

    def __init__(self, window: QMainWindow, text: str) -> None:
        super().__init__(window, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint)
        self.setObjectName("toast")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lbl = QLabel(text, self)
        lbl.setObjectName("toastText")
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        self.adjustSize()
        self.setAttribute(Qt.WA_DeleteOnClose, True)

    def showEvent(self, event) -> None:
        win = self.parentWidget()
        if win is not None:
            geo = win.frameGeometry()
            x = geo.right() - self.width() - 16
            y = geo.bottom() - self.height() - 44
            self.move(x, y)
        super().showEvent(event)

    def mousePressEvent(self, event) -> None:
        self.close()


class Bridge(QObject):
    """Доставляет результаты фоновых потоков в поток интерфейса."""
    api_done = Signal(str)
    firewall_done = Signal(str, int)
    firewall_check_done = Signal(int, str)


class SelectCombo(QComboBox):
    """Выпадающий список со стрелкой: кастомный QSS не рисует её — рисуем сами."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        r = self.rect()
        cx = r.right() - 13
        cy = r.center().y()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(_THEME["muted"]))
        p.drawPolygon((QPointF(cx - 4, cy - 2), QPointF(cx + 4, cy - 2),
                      QPointF(cx, cy + 2)))
        p.end()


class SourceCombo(SelectCombo):
    """Комбобокс, обновляющий список из функции-источника перед открытием.

    Нужно, чтобы новые файлы моделей появлялись в списке без перезапуска.
    """

    def __init__(self, source, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source = source

    def showPopup(self) -> None:
        cur = self.currentText()
        blocked = self.signalsBlocked()
        self.blockSignals(True)
        try:
            self.clear()
            self.addItems(self._source())
            idx = self.findText(cur)
            if idx >= 0:
                self.setCurrentIndex(idx)
            elif cur:
                self.insertItem(0, cur)     # значение не из списка — оставляем выбранним
                self.setCurrentIndex(0)
        finally:
            self.blockSignals(blocked)
        super().showPopup()


class ThemeWatcher(QAbstractNativeEventFilter):
    """Мгновенно реагирует на смену темы оформления Windows (WM_SETTINGCHANGE)."""

    def __init__(self, callback) -> None:
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, event_type, message):
        try:
            if bytes(event_type) != b"windows_generic_MSG":
                return False
            addr = message if isinstance(message, int) else int(message)
            if addr:
                msg = ctypes.cast(addr, ctypes.POINTER(_WinMsg)).contents
                if msg.message == 0x001A:                  # WM_SETTINGCHANGE
                    self._callback()
        except Exception:                                  # noqa: BLE001
            pass
        return False


class ActivityBar(QWidget):
    """Левая панель с иконками разделов (как activity bar в VSCode)."""
    clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("activityBar")
        self.setFixedWidth(48)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 10, 0, 10)
        lay.setSpacing(6)
        self.buttons: dict[str, QToolButton] = {}
        self.kinds: dict[str, str] = {}
        for key, label, kind in SECTIONS:
            btn = QToolButton(self)
            btn.setObjectName("actBtn")
            btn.setCheckable(True)
            btn.setFixedSize(48, 42)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(_(label))
            btn.setIconSize(QSize(24, 24))
            btn.clicked.connect(lambda _c=False, k=key: self.clicked.emit(k))
            lay.addWidget(btn)
            self.buttons[key] = btn
            self.kinds[key] = kind
        lay.addStretch(1)
        self._active = ""

    def set_active(self, key: str) -> None:
        self._active = key
        for k, btn in self.buttons.items():
            btn.setChecked(k == key)
        self.refresh_icons()

    def refresh_icons(self) -> None:
        t = _THEME
        for k, btn in self.buttons.items():
            color = t["accent"] if k == self._active else t["muted"]
            btn.setIcon(QIcon(_icon_pixmap(self.kinds[k], 24, color)))


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict] = []
        self._field_pairs: list = []   # (название поля, виджет) — тускнееют вместе
        self._check_acts: list = []    # действия с галочками в меню (тема/язык/опции)
        self.key_shown = False
        prefs = read_prefs()
        mode = str(prefs.get("theme_mode", ""))
        if mode not in ("auto", "light", "dark"):
            mode = "dark" if prefs.get("dark") else "auto"   # миграция со старого ключа
        self.theme_mode = mode
        self.dark = self._effective_dark()
        # состояние сервера, запущенного из менеджера
        self._managed_proc = None
        self._intentional_stop = False
        self._restart_pending = False
        self._ready_notified = False
        self._api_checking = False
        self._last_up: bool | None = None
        self._quitting = False
        # лог сервера
        self.log_queue: queue.Queue = queue.Queue()
        self.log_lines: deque = deque(maxlen=LOG_MAX_LINES)
        self.log_win = None
        self.log_text = None
        # трей / тосты
        self._tray: QSystemTrayIcon | None = None
        self.tray_start_act: QAction | None = None
        self.tray_stop_act: QAction | None = None
        self._toast: Toast | None = None
        # мост сигналов из фоновых потоков
        self.bridge = Bridge(self)
        self.bridge.api_done.connect(self._api_check_done)
        self.bridge.firewall_done.connect(self._firewall_done)
        self.bridge.firewall_check_done.connect(self._fw_check_done)
        # состояние правила файрвола для текущего порта
        self._fw_checked_port: int | None = None
        self._fw_state = "unknown"   # unknown | checking | exists | missing | error

        self.setWindowTitle("Basalt Manager")
        if ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(ICON_PATH)))
        # размер с учётом экрана: на маленьких дисплеях 1000×660 не влезает
        # по высоте; контент внутри — скролл, поэтому окно можно смело уменьшать
        avail = self.screen().availableGeometry() if self.screen() else None
        aw, ah = (avail.width(), avail.height()) if avail else (1000, 660)
        self.resize(min(1000, aw - 24), min(660, ah - 48))
        self.setMinimumSize(min(880, aw - 24), min(540, ah - 48))

        # язык интерфейса: «auto» — как в системе, иначе выбранный код
        lang_pref = str(prefs.get("lang", "auto"))
        if lang_pref not in LANG_NAMES:
            lang_pref = "auto"
        self.lang_pref = lang_pref
        self._current_section = "server"
        self._text_actions: list[tuple[QAction, str]] = []   # действия с переводимым текстом
        self._menu_titles: list[tuple[QMenu, str]] = []      # заголовки меню
        self._lang_actions: dict[str, QAction] = {}
        self._auto_lang_act: QAction | None = None
        set_language(detect_language() if lang_pref == "auto" else lang_pref)
        self._apply_rtl()

        self._build_menu()
        self._build_body()
        self._build_sections()
        self._setup_autosave()       # таймер и связи; ready — после загрузки
        self._load()                 # загрузка не должна ничего сохранять
        self._autosave_ready = True
        self.apply_theme()
        self.switch_section("server")
        self._setup_tray()
        self._fw_check_request()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._refresh)
        self._refresh_timer.start(1000)
        self._log_timer = QTimer(self)
        self._log_timer.timeout.connect(self._pump_logs)
        self._log_timer.start(250)
        if sys.platform == "win32":
            # режим «по умолчанию»: следить за темой Windows (мгновенно)
            self._theme_filter = ThemeWatcher(self._sync_theme)
            QApplication.instance().installNativeEventFilter(self._theme_filter)
        self._theme_timer = QTimer(self)      # страховка на случай пропуска события
        self._theme_timer.timeout.connect(self._sync_theme)
        self._theme_timer.start(3000)

        self._refresh()
        QTimer.singleShot(300, self._apply_title_bar)
        if prefs.get("start_minimized", False):
            QTimer.singleShot(400, self.hide)
        if prefs.get("start_server", False):
            QTimer.singleShot(1200, self._start_on_launch)

    # ---------- меню ----------

    def _act(self, menu: QMenu, text: str, shortcut: str, slot) -> QAction:
        a = menu.addAction(_(text))
        if shortcut:
            a.setShortcut(shortcut)
        a.triggered.connect(lambda _=False: slot())
        self._text_actions.append((a, text))
        return a

    def _build_menu(self) -> None:
        mb = self.menuBar()
        mb.setObjectName("menubar")

        m_file = mb.addMenu(_("Файл"))
        self._menu_titles.append((m_file, "Файл"))
        self._act(m_file, "Сохранить конфиг", "Ctrl+S", self.save)
        m_file.addSeparator()
        self.act_file_start = self._act(m_file, "Запустить сервер", "F5", self.start)
        self.act_file_stop = self._act(m_file, "Остановить сервер", "Shift+F5", self.stop)
        self.act_file_restart = self._act(m_file, "Перезапустить сервер", "Ctrl+F5", self.restart)
        m_file.addSeparator()
        self._act(m_file, "Выход", "Ctrl+Q", self.quit_app)

        m_srv = mb.addMenu(_("Сервер"))
        self._menu_titles.append((m_srv, "Сервер"))
        self._act(m_srv, "Проверить API", "Ctrl+P", self.check_api)
        m_srv.addSeparator()
        self._act(m_srv, "Лог сервера", "Ctrl+L", self.open_log)
        self._act(m_srv, "Открыть веб-морду", "", self.open_page)
        m_srv.addSeparator()
        self._act(m_srv, "Копировать", "Ctrl+Shift+C", self.copy_url)
        self._act(m_srv, "QR-код веб-морды", "Ctrl+Shift+Q", self.show_qr)
        self._act(m_srv, "Firewall: открыть порт", "Ctrl+Shift+F", self.firewall)

        m_view = mb.addMenu(_("Вид"))
        self._menu_titles.append((m_view, "Вид"))
        m_theme = m_view.addMenu(_("Тема"))
        self._menu_titles.append((m_theme, "Тема"))
        group = QActionGroup(self)
        self.theme_actions: dict[str, QAction] = {}
        for mode, label in THEME_MENU_ITEMS:
            act = m_theme.addAction(_(label))
            act.setCheckable(True)
            group.addAction(act)
            act.toggled.connect(
                lambda checked, m=mode: self._theme_menu_toggled(checked, m))
            self.theme_actions[mode] = act
            self._text_actions.append((act, label))
        self.theme_actions["auto"].setToolTip(_("Следовать теме оформления Windows"))
        self.theme_actions[self.theme_mode].setChecked(True)

        m_view.addSeparator()
        m_lang = m_view.addMenu(_("Язык"))
        self._menu_titles.append((m_lang, "Язык"))
        lgroup = QActionGroup(self)
        self._auto_lang_act = m_lang.addAction(self._auto_lang_text())
        self._auto_lang_act.setCheckable(True)
        self._auto_lang_act.setToolTip(_("Как в системе"))
        lgroup.addAction(self._auto_lang_act)
        self._auto_lang_act.toggled.connect(
            lambda checked: self._lang_menu_toggled(checked, "auto"))
        self._lang_actions["auto"] = self._auto_lang_act
        for code, name in LANG_NAMES.items():
            act = m_lang.addAction(name)          # эндоним — не переводится
            act.setCheckable(True)
            lgroup.addAction(act)
            act.toggled.connect(
                lambda checked, c=code: self._lang_menu_toggled(checked, c))
            self._lang_actions[code] = act
        self._lang_actions[self.lang_pref].setChecked(True)

        m_set = mb.addMenu(_("Настройки"))
        self._menu_titles.append((m_set, "Настройки"))
        self.act_min = m_set.addAction(_("Сворачивать в трей при запуске"))
        self.act_min.setCheckable(True)
        self.act_min.setChecked(bool(read_prefs().get("start_minimized", False)))
        self.act_min.toggled.connect(self._toggle_minimized)
        self._text_actions.append((self.act_min, "Сворачивать в трей при запуске"))
        self.act_launch = m_set.addAction(_("Запускать сервер при старте приложения"))
        self.act_launch.setCheckable(True)
        self.act_launch.setChecked(bool(read_prefs().get("start_server", False)))
        self.act_launch.toggled.connect(self._toggle_launch_server)
        self._text_actions.append((self.act_launch, "Запускать сервер при старте приложения"))
        self.act_ar = m_set.addAction(_("Перезапускать сервер при падении"))
        self.act_ar.setCheckable(True)
        self.act_ar.setChecked(bool(read_prefs().get("autorestart", False)))
        self.act_ar.toggled.connect(self._toggle_autorestart)
        self._text_actions.append((self.act_ar, "Перезапускать сервер при падении"))
        self.act_auto = m_set.addAction(_("Запускать при включении ПК"))
        self.act_auto.setCheckable(True)
        self.act_auto.setChecked(get_autostart())
        self.act_auto.toggled.connect(self._toggle_autostart)
        self._text_actions.append((self.act_auto, "Запускать при включении ПК"))

        m_help = mb.addMenu(_("Справка"))
        self._menu_titles.append((m_help, "Справка"))
        self._act(m_help, "О программе", "", self.show_about)

        self._setup_check_icons()
        self._sub_guard = _SubMenuGuard()
        for a in mb.actions():
            if a.menu() is not None:
                self._install_sub_guard(a.menu())

    def _install_sub_guard(self, menu: QMenu) -> None:
        for a in menu.actions():
            m = a.menu()
            if m is not None:
                self._sub_guard.watch(menu, m)
                self._install_sub_guard(m)

    # ---------- язык интерфейса ----------

    def _auto_lang_text(self) -> str:
        """Текст пункта «как в системе» с названием определённого языка."""
        detected = detect_language()
        return _("Следовать языку системы (сейчас: {lang})",
                 lang=LANG_NAMES.get(detected, detected))

    def _lang_menu_toggled(self, checked: bool, pref: str) -> None:
        if not checked or pref == self.lang_pref:
            return
        self.apply_language(pref)

    def apply_language(self, pref: str) -> None:
        """Смена языка интерфейса на лету: pref — 'auto' или код языка."""
        if pref not in LANG_NAMES:
            pref = "auto"
        self.lang_pref = pref
        p = read_prefs()
        p["lang"] = pref
        write_prefs(p)
        if pref in self._lang_actions:
            self._lang_actions[pref].setChecked(True)
        code = detect_language() if pref == "auto" else pref
        if code == current_lang():
            self._retint_lang_menu()
            return
        set_language(code)
        self._apply_rtl()
        self._retint_menu()
        self._rebuild_central()
        self._retint_lang_menu()

    def _apply_rtl(self) -> None:
        """Направление письма: справа-налево только для арабского."""
        self.setLayoutDirection(Qt.RightToLeft if current_lang() == "ar"
                                else Qt.LeftToRight)

    def _retint_menu(self) -> None:
        """Обновить тексты меню и трея на месте (пересборка menuBar течёт)."""
        for act, key in self._text_actions:
            act.setText(_(key))
        for menu, key in self._menu_titles:
            menu.setTitle(_(key))
        self.theme_actions["auto"].setToolTip(_("Следовать теме оформления Windows"))
        if self._tray is not None:
            self._update_tray_icon(self._last_up)

    def _retint_lang_menu(self) -> None:
        if self._auto_lang_act is not None:
            self._auto_lang_act.setText(self._auto_lang_text())

    # ---------- галочки в меню ----------

    def _setup_check_icons(self) -> None:
        """Нативная галочка в QSS-меню рисуется криво — рисуем свою, в цвете темы."""
        acts = list(self.theme_actions.values()) + list(self._lang_actions.values())
        acts += [self.act_min, self.act_launch, self.act_ar, self.act_auto]
        self._check_acts = acts
        for a in acts:
            # именно toggled, а не changed: changed в PySide6 срабатывает
            # и на setIcon (рекурсия), toggled — только на смену отметки
            a.toggled.connect(self._on_check_toggled)
            a.setIcon(self._menu_check_icon(a.isChecked()))

    def _on_check_toggled(self) -> None:
        """Слот для toggled: действие берём из sender(), аргументы не нужны."""
        a = self.sender()
        if a is not None:
            a.setIcon(self._menu_check_icon(a.isChecked()))

    def _menu_check_icon(self, checked: bool) -> QIcon:
        # иконка всегда есть (без отметки — прозрачная): меню держит одну
        # колонку под галочку, и текст пунктов стоит ровно
        pm = QPixmap(16, 16)
        pm.fill(Qt.transparent)
        if checked:
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            pen = QPen(QColor(_THEME["fg"]))
            pen.setWidthF(1.8)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(3, 8.5), QPointF(6.5, 12))
            p.drawLine(QPointF(6.5, 12), QPointF(13, 4.5))
            p.end()
        return QIcon(pm)

    def _sync_check_icons(self) -> None:
        for a in getattr(self, "_check_acts", []):
            a.setIcon(self._menu_check_icon(a.isChecked()))
        for entry in getattr(self, "rows", []):
            chk = entry.get("check")
            if chk is not None:
                chk.setIcon(self._row_check_icon(chk.isChecked()))
        self._update_head_check()

    def _rebuild_central(self) -> None:
        """Перестроить корпус на новом языке; старый виджет безопасно уничтожаем."""
        old = self.centralWidget()
        if old is not None:
            self.setCentralWidget(None)
            old.setParent(None)
            old.deleteLater()
        if self._toast is not None:
            try:
                self._toast.close()
            except RuntimeError:
                pass
            self._toast = None
        if self._save_timer is not None:
            self._save_timer.stop()
            self._save_timer.setParent(None)
            self._save_timer.deleteLater()
            self._save_timer = None
        self.rows = []                      # старые записи указывают на удалённые виджеты
        self._field_pairs = []              # старые подписи указывают на удалённые виджеты
        self._build_body()
        self._build_sections()
        self._setup_autosave()
        self._load()
        self._autosave_ready = True
        self.apply_theme()
        self.switch_section(self._current_section)
        self._sync_lock()
        self._sync_run_buttons()
        self._update_fw_btn()
        self._refresh()          # статус-бар и LAN-ссылка — сразу, не дожидаясь тика
        if self._api_checking:
            self.api_btn.setEnabled(False)
            self.api_btn.setText(_("Проверяю..."))
        if self.log_win is not None:      # окно лога пересоздать на новом языке
            self.log_win.hide()
            self.log_win.deleteLater()
            self.log_win = None
            self.log_text = None
            self.open_log()

    # ---------- корпус ----------

    def _build_body(self) -> None:
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        mid = QWidget()
        mid_lay = QHBoxLayout(mid)
        mid_lay.setContentsMargins(0, 0, 0, 0)
        mid_lay.setSpacing(0)
        self.activity = ActivityBar()
        self.activity.clicked.connect(self.switch_section)
        mid_lay.addWidget(self.activity)
        self.stack = QStackedWidget()
        self.stack.setObjectName("stack")
        mid_lay.addWidget(self.stack, 1)
        outer.addWidget(mid, 1)

        self.status_bar = QWidget()
        self.status_bar.setObjectName("statusbar")
        self.status_bar.setFixedHeight(28)
        sb = QHBoxLayout(self.status_bar)
        sb.setContentsMargins(12, 0, 12, 0)
        sb.setSpacing(8)
        self.status_dot = QLabel("●")
        self.status_dot.setObjectName("statusDot")
        self.status_text = QLabel("")
        self.status_text.setObjectName("statusText")
        self.lan_label = QLabel("")
        self.lan_label.setObjectName("lan")
        self.lan_label.setCursor(Qt.PointingHandCursor)
        self.lan_label.setToolTip(_("Нажми, чтобы скопировать LAN URL"))
        self.lan_label.mousePressEvent = lambda e: self.copy_url()
        sb.addWidget(self.status_dot)
        sb.addWidget(self.status_text)
        sb.addWidget(self.lan_label)
        sb.addStretch(1)
        outer.addWidget(self.status_bar)
    # ---------- разделы ----------

    def _build_sections(self) -> None:
        self._sec_server()
        self._sec_models()
        self._sec_engine()
        self._sec_network()

    def _page(self, title: str, hint: str = "") -> QVBoxLayout:
        """Обёртка раздела: заголовок + прокручиваемое содержимое; возвращает layout тела."""
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(18, 14, 18, 10)
        outer.setSpacing(8)
        head = QLabel(title, page)
        head.setObjectName("sectionTitle")
        outer.addWidget(head)
        if hint:
            sub = QLabel(hint, page)
            sub.setObjectName("sectionHint")
            sub.setWordWrap(True)
            outer.addWidget(sub)
        scroll = QScrollArea()
        scroll.setObjectName("sectionScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("sectionBody")
        scroll.setWidget(body)
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(10)
        outer.addWidget(scroll, 1)
        self.stack.addWidget(page)
        return lay

    def _card(self, lay: QVBoxLayout, title: str = "") -> tuple[QFrame, QVBoxLayout]:
        """Карточка-группа с заголовком; возвращает (виджет, её layout)."""
        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        cl.setSpacing(8)
        if title:
            t = QLabel(title, card)
            t.setObjectName("cardTitle")
            cl.addWidget(t)
        lay.addWidget(card)
        return card, cl

    def _field(self, grid: QGridLayout, row: int, label: str, widget: QWidget,
               note: str = "") -> None:
        lbl = QLabel(label)
        lbl.setObjectName("fieldLabel")
        self._field_pairs.append((lbl, widget))
        grid.addWidget(lbl, row, 0)
        grid.addWidget(widget, row, 1)
        if note:
            n = QLabel(note)
            n.setObjectName("fieldNote")
            n.setWordWrap(True)
            grid.addWidget(n, row, 2)

    # --- Сервер ---

    def _sec_server(self) -> None:
        lay = self._page(_("Сервер"), _("Адрес, порт и API-ключ Basalt-сервера."))
        _card, cl = self._card(lay, _("Подключение"))
        self.host_combo = SelectCombo()
        self.host_combo.setMaximumWidth(280)
        self.host_combo.addItems(HOST_CHOICES)
        self.port_edit = QLineEdit()
        self.port_edit.setFixedWidth(120)
        self.port_edit.editingFinished.connect(self._fw_check_request)
        self.webport_edit = QLineEdit()
        self.webport_edit.setFixedWidth(120)
        self.webport_edit.setPlaceholderText(_("необязательно"))

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self._field(grid, 0, _("Адрес"), self.host_combo)
        self._field(grid, 1, _("Порт"), self.port_edit)
        self._field(grid, 2, _("Web-порт"), self.webport_edit)
        cl.addLayout(grid)

        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setPlaceholderText(_("Bearer-токен для запросов к /v1"))
        key_row = QWidget()
        kr = QHBoxLayout(key_row)
        kr.setContentsMargins(0, 0, 0, 0)
        kr.setSpacing(6)
        kr.addWidget(self.key_edit, 1)
        self.key_show_btn = QPushButton(_("Показать"))
        self.key_show_btn.setObjectName("ghostBtn")
        self.key_show_btn.setFixedWidth(122)
        self.key_show_btn.clicked.connect(self._toggle_key)
        self.key_copy_btn = QPushButton(_("Копировать"))
        self.key_copy_btn.setObjectName("ghostBtn")
        self.key_copy_btn.setFixedWidth(110)
        self.key_copy_btn.clicked.connect(self._copy_key)
        self.key_edit.textChanged.connect(
            lambda: self.key_copy_btn.setEnabled(bool(self.key_edit.text().strip())))
        self.key_gen_btn = QPushButton(_("Сгенерировать"))
        self.key_gen_btn.setObjectName("ghostBtn")
        self.key_gen_btn.setFixedWidth(122)
        self.key_gen_btn.clicked.connect(self._generate_key)
        kr.addWidget(self.key_show_btn)
        kr.addWidget(self.key_copy_btn)
        kr.addWidget(self.key_gen_btn)
        self._field(grid, 3, _("API-ключ"), key_row)
        grid.setColumnStretch(1, 1)

        btns = QWidget()
        bl = QHBoxLayout(btns)
        bl.setContentsMargins(0, 2, 0, 0)
        self.start_btn = QPushButton(_("Запустить сервер   F5"))
        self.start_btn.setObjectName("runBtn")
        self.start_btn.clicked.connect(self.start)
        self.stop_btn = QPushButton(_("Остановить   Shift+F5"))
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.clicked.connect(self.stop)
        self.api_btn = QPushButton(_("Проверить API   Ctrl+P"))
        self.api_btn.setObjectName("ghostBtn")
        self.api_btn.clicked.connect(self.check_api)
        for b in (self.start_btn, self.stop_btn, self.api_btn):
            bl.addWidget(b)
        bl.addStretch(1)
        lay.addWidget(btns)
        lay.addStretch(1)

    # --- Модели ---

    def _sec_models(self) -> None:
        lay = self._page(_("Модели"), _("Файлы моделей, которые может отдавать сервер."))
        card, cl = self._card(lay)

        head = QWidget()
        hl = QHBoxLayout(head)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        head_chk = QToolButton()               # «выбрать все» над колонкой галочек
        head_chk.setObjectName("rowCheckBtn")
        head_chk.setFixedSize(26, 26)
        head_chk.setToolTip(_("Включить или выключить все модели"))
        head_chk.setIcon(self._row_check_icon(False))
        head_chk.clicked.connect(self._toggle_all_models)
        self._models_head_icon = head_chk
        hl.addWidget(self._models_head_icon)
        for text, w, fx in ((_("Файл модели"), 3, 0), (_("Алиас"), 1, 0),
                            ("GPU", 0, 58), ("KV", 1, 0),
                            (_("Контекст, токенов"), 1, 0)):
            lb = QLabel(text, head)
            lb.setObjectName("colHead")
            if fx:
                lb.setFixedWidth(fx)
            hl.addWidget(lb, w)
        spacer = QLabel(" ", head)
        spacer.setFixedWidth(26)                           # место под крестик
        hl.addWidget(spacer)
        cl.addWidget(head)

        self.rows_host = QWidget()
        self.rows_lay = QVBoxLayout(self.rows_host)
        self.rows_lay.setContentsMargins(0, 0, 0, 0)
        self.rows_lay.setSpacing(6)
        cl.addWidget(self.rows_host)

        self.add_model_btn = QPushButton(_("+  Добавить модель"))
        self.add_model_btn.setObjectName("ghostBtn")
        self.add_model_btn.clicked.connect(lambda: self._add_row())
        self.refresh_models_btn = QPushButton(_("↻  Обновить список"))
        self.refresh_models_btn.setObjectName("ghostBtn")
        self.refresh_models_btn.setToolTip(
            _("Пересканировать папку models/ — новые файлы появятся в списках"))
        self.refresh_models_btn.clicked.connect(lambda: self._refresh_model_lists(silent=False))
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 4, 0, 0)
        rl.addWidget(self.add_model_btn)
        rl.addWidget(self.refresh_models_btn)
        rl.addStretch(1)
        cl.addWidget(row)

        lay.addStretch(1)

    def _model_files(self) -> list[str]:
        try:
            names = sorted(p.name for p in MODELS_DIR.iterdir()
                           if p.suffix.lower() == ".basalt")
        except OSError:
            names = []
        return [f"models/{n}" for n in names]

    def _refresh_model_lists(self, silent: bool = True) -> None:
        """Пересканировать models/ и обновить комбобоксы всех строк."""
        files = self._model_files()
        for entry in self.rows:
            combo = entry["model"]
            cur = combo.currentText()
            blocked = combo.signalsBlocked()
            combo.blockSignals(True)
            try:
                combo.clear()
                combo.addItems(files)
                idx = combo.findText(cur)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                elif cur:
                    combo.insertItem(0, cur)       # значение не из папки — сохраняем
                    combo.setCurrentIndex(0)
            finally:
                combo.blockSignals(blocked)
        if not silent:
            self.toast(_("Папка models/: найдено файлов: {n}.", n=len(files)))

    def _add_row(self, base: dict | None = None) -> None:
        base = base or {}
        row = QWidget()
        row.setObjectName("modelRow")
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)

        chk = QToolButton()                     # галочка «запускать эту модель»
        chk.setObjectName("rowCheckBtn")
        chk.setCheckable(True)
        chk.setFixedSize(26, 26)
        chk.setToolTip(_("Запускать эту модель при старте сервера"))
        chk.setChecked(str(base.get("model", "")) not in self._models_off())
        chk.setIcon(self._row_check_icon(chk.isChecked()))
        h.addWidget(chk)

        model = SourceCombo(self._model_files)
        files = self._model_files()
        cur_model = str(base.get("model", ""))
        if cur_model and cur_model not in files:
            files = [cur_model, *files]     # необычное значение из конфига — в список
        model.addItems(files)
        if cur_model:
            model.setCurrentText(cur_model)
        alias = QLineEdit()
        alias.setText(str(base.get("alias", "")))
        alias.setPlaceholderText(_("имя API"))
        gpu = SelectCombo()
        gpu.addItems([str(i) for i in range(8)])
        try:
            gpu_val = int(base.get("gpu", 0))
        except (TypeError, ValueError):
            gpu_val = 0
        gpu.setCurrentText(str(gpu_val) if 0 <= gpu_val <= 7 else "0")
        gpu.setFixedWidth(58)
        kv = SelectCombo()
        kv_items = [KV_DEFAULT_LABEL, *KV_CHOICES]
        kv_cur = str(base.get("kv", "") or "")
        if kv_cur and kv_cur not in KV_CHOICES:
            kv_items.append(kv_cur)          # необычное значение из конфига — сохраняем
        for item in kv_items:
            kv.addItem(_(item))              # «(по умолчанию)» переводится…
            kv.setItemData(kv.count() - 1, item)   # …а в конфиг пишется исходное значение
        kv.setCurrentText(kv_cur if kv_cur else _(KV_DEFAULT_LABEL))
        kv.setToolTip(_("Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется"))
        ctx = QLineEdit()
        ctx.setText(str(base.get("max-context", 131072)))
        rm = QToolButton()
        rm.setText("✕")
        rm.setObjectName("rowRemoveBtn")
        rm.setToolTip(_("Убрать строку"))
        rm.setFixedSize(26, 26)
        h.addWidget(model, 3)
        h.addWidget(alias, 1)
        h.addWidget(gpu)
        h.addWidget(kv, 1)
        h.addWidget(ctx, 1)
        h.addWidget(rm)

        entry = {"base": dict(base), "widget": row, "model": model,
                 "alias": alias, "gpu": gpu, "kv": kv, "ctx": ctx,
                 "check": chk}
        rm.clicked.connect(lambda _=False, e=entry: self._remove_row(e))
        chk.toggled.connect(lambda _=False, e=entry: self._toggle_model_check(e))
        model.currentTextChanged.connect(self._schedule_save)
        alias.textChanged.connect(self._schedule_save)
        alias.editingFinished.connect(self._save_now)
        gpu.currentTextChanged.connect(self._schedule_save)
        kv.currentTextChanged.connect(self._schedule_save)
        ctx.textChanged.connect(self._schedule_save)
        ctx.editingFinished.connect(self._save_now)
        self.rows.append(entry)
        self.rows_lay.addWidget(row)
        self._update_head_check()

    def _remove_row(self, entry: dict) -> None:
        if len(self.rows) <= 1:
            self.toast(_("Должна остаться хотя бы одна модель."))
            return
        self.rows.remove(entry)
        self.rows_lay.removeWidget(entry["widget"])
        entry["widget"].deleteLater()
        self._update_head_check()
        self._schedule_save()          # конфиг изменился — сохранить

    # --- галочки «какие модели запускать» ---

    def _models_off(self) -> set[str]:
        """Пути моделей, снятые галочкой (хранятся в prefs, не в конфиге)."""
        return {str(x) for x in read_prefs().get("models_off", [])}

    def _toggle_model_check(self, entry: dict) -> None:
        """Галочка в начале строки: какие модели запускать при старте сервера.
        Сам конфиг не меняется — сервер всё равно читает все модели из файла,
        а лаунчер при старте отдаёт ему runtime-конфиг без снятых моделей."""
        chk = entry["check"]
        path = entry["model"].currentText().strip()
        chk.setIcon(self._row_check_icon(chk.isChecked()))
        p = read_prefs()
        off = [str(x) for x in p.get("models_off", []) if str(x) != path]
        if not chk.isChecked():
            off.append(path)
        p["models_off"] = off
        write_prefs(p)
        self._update_head_check()

    def _update_head_check(self) -> None:
        """Иконка «выбрать все» в шапке: все включены / все сняты / часть."""
        head = getattr(self, "_models_head_icon", None)
        if head is None:
            return
        entries = getattr(self, "rows", [])
        if entries and all(e["check"].isChecked() for e in entries):
            head.setIcon(self._row_check_icon(True))
        elif entries and not any(e["check"].isChecked() for e in entries):
            head.setIcon(self._row_check_icon(False))
        else:
            head.setIcon(self._row_check_icon(False, mixed=True))

    def _toggle_all_models(self) -> None:
        """Шапковая галочка: если включены все — снять все, иначе включить все."""
        entries = self.rows
        if not entries:
            return
        target = not all(e["check"].isChecked() for e in entries)
        off = []
        for e in entries:
            chk = e["check"]
            chk.blockSignals(True)          # prefs пишем один раз, не по строке
            chk.setChecked(target)
            chk.blockSignals(False)
            chk.setIcon(self._row_check_icon(target))
            if not target:
                off.append(e["model"].currentText().strip())
        p = read_prefs()
        p["models_off"] = off
        write_prefs(p)
        self._update_head_check()

    def _row_check_icon(self, checked: bool, mixed: bool = False) -> QIcon:
        """Квадратик галочки: снята — контур, стоит — акцент с галочкой,
        mixed — контур с прочерком (включены не все модели)."""
        t = _THEME
        pm = QPixmap(18, 18)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        box = QPainterPath()
        box.addRoundedRect(QRectF(1.5, 1.5, 15, 15), 4, 4)
        if checked:
            p.fillPath(box, QColor(t["accent"]))
            p.setPen(QPen(QColor(t["accent_fg"]), 1.6, Qt.SolidLine,
                          Qt.RoundCap, Qt.RoundJoin))
            p.drawLine(QPointF(5, 9), QPointF(7.5, 11.5))
            p.drawLine(QPointF(7.5, 11.5), QPointF(12.5, 6))
        else:
            p.setPen(QPen(QColor(t["border"]), 1.4, Qt.SolidLine,
                          Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(box)
            if mixed:
                p.drawLine(QPointF(5, 9), QPointF(13, 9))
        p.end()
        return QIcon(pm)

    # --- Движок ---

    def _sec_engine(self) -> None:
        lay = self._page(_("Движок"),
                         _("Общие параметры сервера. Пустое поле = не записывать в конфиг."))
        _card, cl = self._card(lay)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.eng_edits: dict[str, QLineEdit] = {}
        for i, (key, name, desc) in enumerate(ENG_FIELDS):
            r, c = divmod(i, 2)
            lbl = QLabel(_(name))
            lbl.setObjectName("fieldLabel")
            lbl.setToolTip(_(desc))     # описание параметра при наведении
            edit = QLineEdit()
            edit.setObjectName("engineEdit")
            edit.setToolTip(_(desc))
            self.eng_edits[key] = edit
            self._field_pairs.append((lbl, edit))
            grid.addWidget(lbl, r, c * 2)
            grid.addWidget(edit, r, c * 2 + 1)
        cl.addLayout(grid)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        lay.addStretch(1)

    # --- Сеть ---

    def _sec_network(self) -> None:
        lay = self._page(_("Сеть"), _("Доступ к серверу с других компьютеров."))
        _card, cl = self._card(lay, _("Адреса"))
        # адрес и кнопка копирования — в одну строку, как ряд API-ключа
        addr_row = QWidget()
        ar = QHBoxLayout(addr_row)
        ar.setContentsMargins(0, 0, 0, 0)
        ar.setSpacing(6)
        self.lan_url_label = QLabel("")
        self.lan_url_label.setObjectName("lanUrl")
        self.lan_url_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ar.addWidget(self.lan_url_label, 1)
        self.copy_url_btn = QPushButton(_("Копировать"))
        self.copy_url_btn.setObjectName("ghostBtn")
        self.copy_url_btn.clicked.connect(self.copy_url)
        ar.addWidget(self.copy_url_btn)
        cl.addWidget(addr_row)      # виджет, не layout: иначе addr_row без родителя и GC его соберёт
        self.local_url_label = QLabel(_("http://127.0.0.1:<порт>"))
        self.local_url_label.setObjectName("fieldNote")
        cl.addWidget(self.local_url_label)

        # остальные действия — одним рядом
        btns = QWidget()
        bl = QHBoxLayout(btns)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        self.fw_btn = QPushButton(_("Firewall: открыть порт"))
        self.fw_btn.setObjectName("ghostBtn")
        self.fw_btn.clicked.connect(self.firewall)
        self.qr_btn = QPushButton(_("QR-код веб-морды"))
        self.qr_btn.setObjectName("ghostBtn")
        self.qr_btn.clicked.connect(self.show_qr)
        self.web_btn = QPushButton(_("Открыть веб-морду"))
        self.web_btn.setObjectName("ghostBtn")
        self.web_btn.clicked.connect(self.open_page)
        for b in (self.fw_btn, self.qr_btn, self.web_btn):
            bl.addWidget(b)
        bl.addStretch(1)
        lay.addWidget(btns)
        lay.addStretch(1)

    def _hint(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("hintLabel")
        lbl.setWordWrap(True)
        return lbl

    def switch_section(self, key: str) -> None:
        keys = [s[0] for s in SECTIONS]
        if key not in keys:
            key = "server"
        self._current_section = key
        self.activity.set_active(key)
        self.stack.setCurrentIndex(keys.index(key))
        if key == "models":
            self._refresh_model_lists()

    # ---------- загрузка и сохранение ----------

    def _load(self) -> None:
        cfg = read_config()
        server = cfg.get("server") if isinstance(cfg.get("server"), dict) else {}
        host = str(server.get("host", "127.0.0.1"))
        if host and self.host_combo.findText(host) < 0:
            self.host_combo.addItem(host)      # необычное значение из конфига — в список
        self.host_combo.setCurrentText(host)
        self.port_edit.setText(str(server.get("port", 8080)))
        wp = server.get("web-port")
        self.webport_edit.setText("" if wp is None else str(wp))
        engine = cfg.get("engine") if isinstance(cfg.get("engine"), dict) else {}
        for key, edit in self.eng_edits.items():
            edit.setText(str(engine.get(ENGINE_KEYS[key], "")))
        if KEY_PATH.exists():
            try:
                lines = KEY_PATH.read_text(encoding="utf-8-sig").splitlines()
                if lines:
                    self.key_edit.setText(lines[0].strip())
            except OSError:
                pass
        for entry in cfg.get("models") or []:
            if isinstance(entry, dict):
                self._add_row(entry)
        if not self.rows:
            self._add_row()

    def _bad_widgets(self) -> list:
        """Все поля, которые проверяются при сохранении."""
        ws = [self.port_edit, self.webport_edit]
        ws += [row["model"] for row in self.rows]
        ws += [row["ctx"] for row in self.rows]
        ws += list(self.eng_edits.values())
        return ws

    def _mark_bad(self, widget: QWidget, bad: bool = True) -> None:
        """Красная подсветка поля (QSS-селектор [badField="true"])."""
        value = "true" if bad else "false"
        if widget.property("badField") != value:
            widget.setProperty("badField", value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _collect(self) -> dict:
        """Собрать конфиг из полей + валидация; чужие ключи файла не трогаем."""
        for w in self._bad_widgets():
            self._mark_bad(w, False)
        host = self.host_combo.currentText().strip() or "127.0.0.1"
        try:
            port = int(self.port_edit.text().strip())
        except ValueError:
            self._mark_bad(self.port_edit)
            raise ValueError(_("Порт должен быть целым числом."))
        if not 1 <= port <= 65535:
            self._mark_bad(self.port_edit)
            raise ValueError(_("Порт вне диапазона 1..65535."))
        wp_text = self.webport_edit.text().strip()
        web_port = None
        if wp_text:
            try:
                web_port = int(wp_text)
            except ValueError:
                self._mark_bad(self.webport_edit)
                raise ValueError(_("Web-порт должен быть целым числом или пустым."))
        models = []
        for row in self.rows:
            model_file = row["model"].currentText().strip()
            if not model_file:
                self._mark_bad(row["model"])
                raise ValueError(_("Укажи файл модели (поле «Файл модели»)."))
            entry = dict(row["base"])
            entry["model"] = model_file
            alias = row["alias"].text().strip()
            if alias:
                entry["alias"] = alias
            else:
                entry.pop("alias", None)
            entry["gpu"] = int(row["gpu"].currentText())
            kv_idx = row["kv"].currentIndex()
            kv = str(row["kv"].itemData(kv_idx) if kv_idx >= 0 else "").strip()
            if kv and kv != KV_DEFAULT_LABEL:
                entry["kv"] = kv
            else:
                entry.pop("kv", None)
            try:
                entry["max-context"] = int(row["ctx"].text().strip())
            except ValueError:
                self._mark_bad(row["ctx"])
                raise ValueError(_("Контекст для {model} должен быть целым числом.",
                                  model=model_file))
            models.append(entry)
        if not models:
            raise ValueError(_("Добавь хотя бы одну модель."))

        engine: dict = {}

        def eng_number(key: str, label: str, *, integer: bool = True,
                       lo: float | None = None, hi: float | None = None) -> None:
            text = self.eng_edits[key].text().strip()
            if not text:
                return
            try:
                value = int(text) if integer else float(text)
            except ValueError:
                self._mark_bad(self.eng_edits[key])
                raise ValueError(_("{label} должно быть числом.", label=label))
            if ((lo is not None and value < lo) or (hi is not None and value > hi)):
                self._mark_bad(self.eng_edits[key])
                raise ValueError(_("{label} вне диапазона {lo}..{hi}.",
                                   label=label, lo=lo, hi=hi))
            engine[ENGINE_KEYS[key]] = value

        eng_number("max_running", _("max-running (одновременно запросов)"), lo=1, hi=256)
        eng_number("temperature", _("temperature"), integer=False, lo=0, hi=2)
        eng_number("top_p", _("top-p"), integer=False, lo=0, hi=1)
        eng_number("top_k", _("top-k"), lo=0, hi=1_000_000)
        eng_number("ram_reserve", _("ram-reserve-mib"), lo=0)
        eng_number("vram_reserve", _("vram-reserve-mib"), lo=0)
        eng_number("pool_workers", _("pool-workers"), lo=1)
        idle = self.eng_edits["idle_unload"].text().strip()
        if idle:
            engine["idle-unload"] = idle
        expert = self.eng_edits["expert_cache"].text().strip().lower()
        if expert:
            if expert != "auto":
                try:
                    engine["expert-cache"] = int(expert)
                except ValueError:
                    self._mark_bad(self.eng_edits["expert_cache"])
                    raise ValueError(_("expert-cache — это «auto» или целое число."))
            else:
                engine["expert-cache"] = "auto"
        ple = self.eng_edits["ple_io"].text().strip().lower()
        if ple:
            if ple not in ("direct", "ram"):
                self._mark_bad(self.eng_edits["ple_io"])
                raise ValueError(_("ple-io — это «direct» или «ram»."))
            engine["ple-io"] = ple

        cfg = read_config()
        server = dict(cfg.get("server") if isinstance(cfg.get("server"), dict) else {})
        server["host"] = host
        server["port"] = port
        if web_port is None:
            server.pop("web-port", None)
            server.pop("web-host", None)
        else:
            server["web-port"] = web_port
        cfg["server"] = server
        cfg["models"] = models
        if engine:
            cfg["engine"] = engine
        else:
            cfg.pop("engine", None)
        return cfg

    def save(self, quiet: bool = False):
        try:
            cfg = self._collect()
        except ValueError as e:
            QMessageBox.critical(self, _("Ошибка конфига"), str(e))
            return None
        self._persist(cfg)
        if not quiet:
            self.toast(_("Конфиг сохранён."))
        return cfg

    def _persist(self, cfg: dict) -> None:
        """Запись конфига с резервной копией и файлом ключа."""
        if CONFIG_PATH.exists():
            shutil.copy2(CONFIG_PATH, BACKUP_PATH)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        key = self.key_edit.text().strip()
        if key:
            write_key(key)
        elif KEY_PATH.exists():
            KEY_PATH.unlink()

    # ---------- автосохранение ----------

    def _setup_autosave(self) -> None:
        """Конфиг сохраняется сам: дебаунс после последнего изменения,
        а при потере фокуса поля (или Enter) — сразу, не дожидаясь таймера."""
        self._autosave_ready = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(800)
        self._save_timer.timeout.connect(self._autosave)
        self.host_combo.currentTextChanged.connect(self._schedule_save)
        for edit in (self.port_edit, self.webport_edit, self.key_edit):
            edit.textChanged.connect(self._schedule_save)
            edit.editingFinished.connect(self._save_now)
        for edit in self.eng_edits.values():
            edit.textChanged.connect(self._schedule_save)
            edit.editingFinished.connect(self._save_now)

    def _schedule_save(self) -> None:
        """Перезапустить дебаунс при каждом изменении (кроме начальной загрузки)."""
        if self._autosave_ready:
            self._save_timer.start()

    def _save_now(self) -> None:
        """Мгновенное сохранение при потере фокуса поля / нажатии Enter."""
        if not self._autosave_ready:
            return
        self._save_timer.stop()
        self._autosave()

    def _autosave(self) -> None:
        """Тихая запись; недопустимые значения (во время ввода) просто пропускаем."""
        if not self._autosave_ready:
            return
        try:
            cfg = self._collect()
        except ValueError:
            return
        try:
            self._persist(cfg)
        except OSError:
            pass

    # ---------- запуск и остановка ----------

    def _current_port(self) -> int:
        try:
            return int(self.port_edit.text().strip())
        except ValueError:
            return 8080

    def _start_on_launch(self) -> None:
        """Опция «запускать сервер при старте приложения»: стартуем, если порт свободен."""
        if not port_busy(self._current_port()):
            self._start(auto=True)

    def start(self) -> None:
        self._start()

    def stop(self) -> None:
        self._stop()

    def restart(self) -> None:
        self._stop(confirm=False)
        self._restart_wait(0)

    def _restart_wait(self, attempt: int) -> None:
        """Ждём, пока порт освободится, и запускаем сервер заново."""
        if not port_busy(self._current_port()) or attempt >= 10:
            self.start()
            return
        QTimer.singleShot(500, lambda: self._restart_wait(attempt + 1))

    def _start(self, auto: bool = False) -> None:
        def complain(msg: str) -> None:
            if auto:
                self._log(_("Запуск отменён: {msg}", msg=msg))
                self._notify(_("Сервер не запущен: {msg}", msg=msg))
            else:
                QMessageBox.critical(self, "Basalt Manager", msg)

        cfg = self.save(quiet=True)
        if cfg is None:
            return
        off = self._models_off()
        enabled = [m for m in cfg["models"] if str(m.get("model", "")) not in off]
        if not enabled:
            complain(_("Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»)."))
            return
        server = cfg["server"]
        port = server["port"]
        if port_busy(port):
            if not auto:
                QMessageBox.information(self, "Basalt Manager",
                                        _("Порт {port} уже занят — похоже, сервер уже работает.",
                                          port=port))
            return
        key = self.key_edit.text().strip()
        if server["host"] not in LOOPBACK and not key:
            if auto:
                complain(_("адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен."))
                return
            ans = QMessageBox.question(self, _("Без ключа"),
                                       _("Сервер будет доступен из сети БЕЗ API-ключа.\n"
                                         "Всё равно запустить?"))
            if ans != QMessageBox.StandardButton.Yes:
                return
        if not ENGINE_BIN.exists():
            complain(_("не найден движок: {bin}", bin=ENGINE_BIN))
            return
        try:
            py = server_python()
        except FileNotFoundError as e:
            complain(str(e))
            return
        config_arg = CONFIG_PATH
        if len(enabled) != len(cfg["models"]):
            # сервер не знает про «enabled»: отдаём ему runtime-конфиг без снятых
            # моделей. В той же папке, что и основной — относительные пути работают.
            config_arg = CONFIG_PATH.with_name(CONFIG_PATH.stem + ".runtime.json")
            rcfg = dict(cfg)
            rcfg["models"] = enabled
            try:
                with open(config_arg, "w", encoding="utf-8") as f:
                    json.dump(rcfg, f, ensure_ascii=False, indent=2)
                    f.write("\n")
            except OSError as e:
                complain(_("не удалось записать конфиг запуска: {err}", err=e))
                return
        cmd = [py, "-m", "serve.server", "--engine-bin", str(ENGINE_BIN),
               "--config", str(config_arg)]
        if key:
            cmd += ["--api-key-file", str(KEY_PATH)]
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self._managed_proc = subprocess.Popen(
                cmd, cwd=str(BASE_DIR), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                errors="replace", creationflags=flags)
        except OSError as e:
            complain(_("не удалось запустить сервер: {err}", err=e))
            return
        self._intentional_stop = False
        self._ready_notified = False
        self._log(f"$ {' '.join(cmd)}")
        if auto:
            self._log(_("Авто-перезапуск сервера..."))
        self.toast(_("Сервер запускается на порту {port}...", port=port))
        threading.Thread(target=self._pump_stdout, daemon=True).start()

    def _stop(self, confirm: bool = True) -> bool:
        port = self._current_port()
        proc = self._managed_proc
        pid = proc.pid if (proc is not None and proc.poll() is None) else server_pid(port)
        if pid is None:
            if confirm:
                QMessageBox.information(self, "Basalt Manager",
                                        _("Сервер на порту {port} не найден.", port=port))
            return False
        if confirm:
            ans = QMessageBox.question(self, _("Остановить сервер"),
                                       _("Остановить сервер Basalt (PID {pid})?", pid=pid))
            if ans != QMessageBox.StandardButton.Yes:
                return False
        self._intentional_stop = True
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self._managed_proc = None
        self._log(_("Сервер остановлен пользователем."))
        self._notify(_("Сервер остановлен."))
        return True

    def _watch_server(self) -> None:
        """Смотрим, не умер ли сервер, запущенный менеджером (для авто-перезапуска)."""
        proc = self._managed_proc
        if proc is None or self._intentional_stop:
            return
        code = proc.poll()
        if code is None:
            return
        self._managed_proc = None
        self._log(_("Сервер завершился, код {code}.", code=code))
        if self.act_ar.isChecked() and not self._restart_pending:
            self._restart_pending = True
            self._notify(_("Сервер упал (код {code}). Перезапуск через 3 с...", code=code))
            QTimer.singleShot(3000, self._auto_restart)
        else:
            self._notify(_("Сервер завершился с кодом {code}.", code=code))

    def _auto_restart(self) -> None:
        self._restart_pending = False
        if port_busy(self._current_port()):
            self._log(_("Порт занят — авто-перезапуск пропущен."))
            return
        self._start(auto=True)

    # ---------- лог сервера ----------

    def _log(self, line: str) -> None:
        stamped = f"[{time.strftime('%H:%M:%S')}] {line}"
        self.log_lines.append(stamped)
        if self.log_text is not None:
            try:
                self.log_text.appendPlainText(stamped)
            except RuntimeError:
                pass

    def _pump_stdout(self) -> None:
        """Читает вывод сервера в очереди (отдельный поток)."""
        proc = self._managed_proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                self.log_queue.put(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        self.log_queue.put(_("[вывод сервера завершён]"))

    def _pump_logs(self) -> None:
        """Перекладывает строки из очереди в буфер и окно лога (поток интерфейса)."""
        batch: list[str] = []
        try:
            while True:
                batch.append(self.log_queue.get_nowait())
        except queue.Empty:
            return
        if not batch:
            return
        now = time.strftime("%H:%M:%S")
        stamped = [f"[{now}] {line}" for line in batch]
        self.log_lines.extend(stamped)
        if self.log_text is not None:
            try:
                self.log_text.appendPlainText("\n".join(stamped))
            except RuntimeError:
                pass

    def open_log(self) -> None:
        if self.log_win is not None:
            self.log_win.show()
            self.log_win.raise_()
            self.log_win.activateWindow()
            return
        dlg = QDialog(self)
        dlg.setObjectName("logDialog")
        dlg.setWindowTitle(_("Лог сервера"))
        dlg.resize(760, 420)
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        self.log_text = QPlainTextEdit(dlg)
        self.log_text.setObjectName("logText")
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumBlockCount(LOG_MAX_LINES)
        lay.addWidget(self.log_text, 1)
        btns = QHBoxLayout()
        clr = QPushButton(_("Очистить"))
        clr.setObjectName("ghostBtn")
        clr.clicked.connect(self._clear_log)
        cp = QPushButton(_("Копировать всё"))
        cp.setObjectName("ghostBtn")
        cp.clicked.connect(self._copy_log)
        close = QPushButton(_("Закрыть"))
        close.setObjectName("ghostBtn")
        close.clicked.connect(dlg.close)
        btns.addWidget(clr)
        btns.addWidget(cp)
        btns.addStretch(1)
        btns.addWidget(close)
        lay.addLayout(btns)
        dlg.finished.connect(self._log_closed)
        self.log_win = dlg
        if self.log_lines:
            self.log_text.appendPlainText("\n".join(self.log_lines))
        if self._managed_proc is None:
            self.log_text.appendPlainText(
                _("(здесь виден вывод только сервера, запущенного из менеджера)"))
        dlg.show()

    def _log_closed(self) -> None:
        self.log_win = None
        self.log_text = None

    def _clear_log(self) -> None:
        self.log_lines.clear()
        if self.log_text is not None:
            self.log_text.clear()

    def _copy_log(self) -> None:
        QApplication.clipboard().setText("\n".join(self.log_lines))
        self.toast(_("Лог скопирован в буфер обмена."))

    # ---------- проверка API ----------

    def check_api(self) -> None:
        if self._api_checking:
            return
        self._api_checking = True
        self.api_btn.setEnabled(False)
        self.api_btn.setText(_("Проверяю..."))
        port = self._current_port()
        key = self.key_edit.text().strip()
        threading.Thread(target=self._api_check_worker, args=(port, key),
                         daemon=True).start()

    def _api_check_worker(self, port: int, key: str) -> None:
        base = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            t0 = time.perf_counter()
            _status, data = http_json(base + "/v1/models", headers, timeout=10)
            ms1 = (time.perf_counter() - t0) * 1000
            models = [m.get("id") for m in data.get("data", [])
                      if isinstance(m, dict) and m.get("id")]
            if models:
                t1 = time.perf_counter()
                payload = {"model": models[0],
                           "messages": [{"role": "user", "content": "ping"}],
                           "max_tokens": 1}
                http_json(base + "/v1/chat/completions", headers,
                          payload=payload, timeout=180)
                ms2 = (time.perf_counter() - t1) * 1000
                msg = _("API OK: /v1/models — {ms1} мс; модели: {models}; "
                        "генерация «{model}» — {ms2} мс",
                        ms1=f"{ms1:.0f}", models=", ".join(models),
                        model=models[0], ms2=f"{ms2:.0f}")
            else:
                msg = _("API OK: /v1/models — {ms1} мс, но список моделей пуст",
                        ms1=f"{ms1:.0f}")
        except urllib.error.HTTPError as e:
            msg = _("API: HTTP {code} — {reason}. Проверь API-ключ и адрес.",
                    code=e.code, reason=e.reason)
        except OSError as e:
            msg = _("API: сервер не отвечает ({err}).", err=e)
        except ValueError as e:
            msg = _("API: некорректный ответ сервера ({err}).", err=e)
        self.bridge.api_done.emit(msg)

    def _api_check_done(self, msg: str) -> None:
        self._api_checking = False
        self.api_btn.setEnabled(True)
        self.api_btn.setText(_("Проверить API   Ctrl+P"))
        self._log(msg)
        self.toast(msg)

    # ---------- firewall ----------

    def firewall(self) -> None:
        if sys.platform != "win32":
            QMessageBox.information(self, "Firewall", _("Доступно только в Windows."))
            return
        port = self._current_port()
        if self._fw_state == "checking":
            return
        if self._fw_state in ("error", "unknown"):
            # проверка не удалась — пробуем ещё раз вместо UAC-окна
            self._fw_checked_port = None
            self._fw_check_request()
            return
        if self._fw_state == "exists":
            self.toast(_("Правило брандмауэра для порта {port}/TCP уже есть — "
                         "открывать не нужно.", port=port))
            return
        ans = QMessageBox.question(
            self, "Firewall",
            _("Открыть порт {port}/TCP в брандмауэре?\n"
              "Потребуются права администратора (окно UAC).\n"
              "Нужно, чтобы другие ПК сети могли подключиться к серверу.",
              port=port))
        if ans != QMessageBox.StandardButton.Yes:
            return
        threading.Thread(target=self._firewall_worker, args=(port,), daemon=True).start()

    # --- проверка существующего правила (без прав администратора) ---

    def _fw_check_request(self) -> None:
        if sys.platform != "win32":
            return
        port = self._current_port()
        if port == self._fw_checked_port and self._fw_state in ("exists", "missing"):
            return
        self._fw_checked_port = port
        self._fw_state = "checking"
        self._update_fw_btn()
        threading.Thread(target=self._fw_check_worker, args=(port,), daemon=True).start()

    def _fw_check_worker(self, port: int) -> None:
        tmp_dir = Path(tempfile.gettempdir()) / "basalt-manager"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        ps1 = tmp_dir / f"fwcheck-{port}.ps1"
        out = tmp_dir / f"fwcheck-{port}.result.txt"
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "try {\n"
            f"  $portStr = '{port}'\n"
            "  $found = $null\n"
            "  $rules = Get-NetFirewallRule -Direction Inbound -Action Allow -Enabled True "
            "-ErrorAction SilentlyContinue\n"
            "  foreach ($r in $rules) {\n"
            "    $pfs = @($r | Get-NetFirewallPortFilter -ErrorAction SilentlyContinue)\n"
            "    foreach ($pf in $pfs) {\n"
            "      if (\"$($pf.Protocol)\" -notin @('TCP', 'Any')) { continue }\n"
            "      $ports = @($pf.LocalPort) | ForEach-Object { \"$_\".Split(',') } |\n"
            "        ForEach-Object { $_.Trim() } | Where-Object { $_ }\n"
            "      foreach ($p in $ports) {\n"
            "        $hit = $false\n"
            "        if ($p -eq $portStr) { $hit = $true }\n"
            "        elseif ($p -match '^(\\d+)-(\\d+)$') {\n"
            "          $lo = [int]$Matches[1]; $hi = [int]$Matches[2]; $pnum = [int]$portStr\n"
            "          if ($lo -le $pnum -and $pnum -le $hi) { $hit = $true }\n"
            "        }\n"
            "        if ($hit) { $found = $r; break }\n"
            "      }\n"
            "      if ($found) { break }\n"
            "    }\n"
            "    if ($found) { break }\n"
            "  }\n"
            "  if ($found) { $result = 'exists' } else { $result = 'missing' }\n"
            "} catch {\n"
            "  $result = 'error: ' + $_.Exception.Message\n"
            "}\n"
            f"Set-Content -Path '{out}' -Value $result -Encoding UTF8\n"
        )
        try:
            ps1.write_text(script, encoding="utf-8")
        except OSError as e:
            self.bridge.firewall_check_done.emit(port, f"error: {e}")
            return
        try:
            out.unlink()
        except OSError:
            pass
        try:
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(ps1)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                           timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            result = "error"
        else:
            try:
                result = out.read_text(encoding="utf-8-sig").strip() or "error"
            except OSError:
                result = "error"
        finally:
            try:
                ps1.unlink()
            except OSError:
                pass
        self.bridge.firewall_check_done.emit(port, result)

    def _fw_check_done(self, port: int, state: str) -> None:
        if port != self._fw_checked_port or port != self._current_port():
            return                      # устаревший результат: порт сменили/сбросили
        self._fw_state = state
        self._fw_checked_port = port
        self._update_fw_btn()

    def _update_fw_btn(self) -> None:
        if sys.platform != "win32":
            return
        state = self._fw_state
        # цвет по состоянию: правило есть — зелёный, нет правила/ошибка — красный;
        # пока проверка идёт — обычный ( property перекрашивает QSS-селектор )
        color = {"exists": "ok", "missing": "bad", "error": "bad"}.get(state, "")
        if self.fw_btn.property("fw") != color:
            self.fw_btn.setProperty("fw", color)
            self.fw_btn.style().unpolish(self.fw_btn)
            self.fw_btn.style().polish(self.fw_btn)
        if state == "checking":
            self.fw_btn.setText(_("Firewall: проверка…"))
            self.fw_btn.setEnabled(False)
            self.fw_btn.setToolTip(_("Проверяю правило брандмауэра для текущего порта…"))
        elif state == "exists":
            self.fw_btn.setText(_("Firewall: правило есть"))
            self.fw_btn.setEnabled(True)
            self.fw_btn.setToolTip(
                _("Входящее правило Allow для порта {port}/TCP уже есть — "
                  "другой ПК сможет достучаться.", port=self._fw_checked_port))
        elif state == "missing":
            self.fw_btn.setText(_("Firewall: открыть порт"))
            self.fw_btn.setEnabled(True)
            self.fw_btn.setToolTip(
                _("Разрешающего правила для порта {port}/TCP нет. "
                  "Нажми, чтобы создать (понадобится подтверждение UAC).",
                  port=self._fw_checked_port))
        else:
            self.fw_btn.setText(_("Firewall: проверить"))
            self.fw_btn.setEnabled(True)
            self.fw_btn.setToolTip(_("Проверить правило не удалось. Нажми, чтобы попробовать снова."))

    def _firewall_worker(self, port: int) -> None:
        tmp_dir = Path(tempfile.gettempdir()) / "basalt-manager"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        ps1 = tmp_dir / f"firewall-{port}.ps1"
        out = tmp_dir / f"firewall-{port}.result.txt"
        # имя правила не переводим: оно стабильно между языками,
        # иначе при смене языка создался бы дубль правила
        rule = f"Basalt Manager: сервер на порту {port}"
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            f"$name = '{rule}'\n"
            "try {\n"
            "  if (-not (Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue)) {\n"
            f"    New-NetFirewallRule -DisplayName $name -Direction Inbound -Protocol TCP "
            f"-LocalPort {port} -Action Allow -Profile Any | Out-Null\n"
            "    $result = 'added'\n"
            "  } else {\n"
            "    $result = 'exists'\n"
            "  }\n"
            "} catch {\n"
            "  $result = 'error: ' + $_.Exception.Message\n"
            "}\n"
            f"Set-Content -Path '{out}' -Value $result -Encoding UTF8\n"
        )
        try:
            ps1.write_text(script, encoding="utf-8")
        except OSError as e:
            self.bridge.firewall_done.emit(
                _("error: не удалось подготовить скрипт: {err}", err=e), port)
            return
        try:
            out.unlink()
        except OSError:
            pass
        cmd = (f"Start-Process powershell -Verb RunAs -Wait -ArgumentList "
               f"'-NoProfile','-ExecutionPolicy','Bypass','-File','{ps1}'")
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                           timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            result = _("error: не удалось выполнить повышенную команду")
        else:
            try:
                result = out.read_text(encoding="utf-8-sig").strip() or _("error: пустой ответ")
            except OSError:
                result = _("error: результат не записан (отменено?)")
        finally:
            try:
                ps1.unlink()
            except OSError:
                pass
        self.bridge.firewall_done.emit(result, port)

    def _firewall_done(self, result: str, port: int) -> None:
        if result == "added":
            self._notify(_("Порт {port} открыт в брандмауэре.", port=port))
        elif result == "exists":
            self.toast(_("Правило для порта {port}/TCP уже есть.", port=port))
        else:
            QMessageBox.critical(self, "Firewall",
                                 _("Не удалось настроить правило:\n{result}", result=result))
            return
        self._fw_state = "exists"
        self._fw_checked_port = port
        self._update_fw_btn()

    # ---------- мелочи ----------

    def _toggle_key(self) -> None:
        self.key_shown = not self.key_shown
        self.key_edit.setEchoMode(QLineEdit.Normal if self.key_shown else QLineEdit.Password)
        self.key_show_btn.setText(_("Скрыть") if self.key_shown else _("Показать"))

    def _copy_key(self) -> None:
        text = self.key_edit.text().strip()
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.toast(_("Ключ скопирован"))

    def _generate_key(self) -> None:
        self.key_edit.setText(secrets.token_hex(16))
        if not self.key_shown:
            self._toggle_key()

    def open_page(self) -> None:
        url = f"http://127.0.0.1:{self._current_port()}/"
        key = self.key_edit.text().strip()
        if key:
            url += "?key=" + quote(key)      # авто-вход в веб-морду, как по QR
        webbrowser.open(url)

    def copy_url(self) -> None:
        port = self._current_port()
        ips = lan_ips()
        host = ips[0] if ips else "127.0.0.1"
        url = f"http://{host}:{port}/v1"
        QApplication.clipboard().setText(url)
        self.toast(_("Скопировано: {url}", url=url))

    def toast(self, text: str) -> None:
        if self._toast is not None:
            try:
                self._toast.close()
            except RuntimeError:
                pass
        t = Toast(self, text)
        self._toast = t
        t.show()

        def dismiss(x: Toast = t) -> None:
            try:
                x.close()
            except RuntimeError:
                pass
        QTimer.singleShot(3500, dismiss)

    def _notify(self, message: str, title: str = "Basalt Manager") -> None:
        """Всплывающее уведомление Windows (через значок в трее)."""
        if self._tray is not None:
            try:
                self._tray.showMessage(title, message,
                                       QSystemTrayIcon.MessageIcon.Information, 4000)
                return
            except RuntimeError:
                pass
        self.toast(message)

    # ---------- QR-код ----------

    def _qr_matrix(self, url: str) -> list[list[bool]] | None:
        if not HAVE_QR:
            return None
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(url)
        qr.make(fit=True)
        return qr.get_matrix()

    def _qr_pixmap(self, matrix: list[list[bool]], scale: int = 8) -> QPixmap:
        quiet = 4
        n = len(matrix) + quiet * 2
        pm = QPixmap(n * scale, n * scale)
        pm.fill(QColor("#ffffff"))
        p = QPainter(pm)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#000000"))
        for y, row in enumerate(matrix):
            for x, cell in enumerate(row):
                if cell:
                    p.drawRect((x + quiet) * scale, (y + quiet) * scale, scale, scale)
        p.end()
        return pm

    def show_qr(self) -> None:
        port = self._current_port()
        ips = lan_ips()
        host = ips[0] if ips else "127.0.0.1"
        url = f"http://{host}:{port}/"          # веб-морда, не API
        key = self.key_edit.text().strip()
        with_key = bool(key)
        if with_key:
            url += "?key=" + quote(key)         # вход по скану без ввода ключа
        matrix = self._qr_matrix(url)
        if matrix is None:
            QMessageBox.information(self, "QR-код",
                                    _("Для QR-кода нужен пакет qrcode.\n"
                                      "Установи в сборочное окружение:  uv pip install qrcode"))
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(_("QR-код веб-морды"))
        dlg.setWindowModality(Qt.ApplicationModal)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 16, 20, 14)
        lay.setSpacing(10)
        img = QLabel(dlg)
        img.setAlignment(Qt.AlignCenter)
        img.setPixmap(self._qr_pixmap(matrix))
        lay.addWidget(img)
        url_lbl = QLabel(f"<code>{escape(url)}</code>", dlg)
        url_lbl.setAlignment(Qt.AlignCenter)
        url_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        url_lbl.setWordWrap(True)
        lay.addWidget(url_lbl)
        btns = QHBoxLayout()
        save_btn = QPushButton(_("Сохранить PNG"))
        save_btn.setObjectName("ghostBtn")
        save_btn.clicked.connect(lambda: self._save_qr_png(self._qr_pixmap(matrix, 12)))
        btns.addWidget(save_btn)
        close_btn = QPushButton(_("Закрыть"))
        close_btn.setObjectName("ghostBtn")
        close_btn.clicked.connect(dlg.accept)
        btns.addWidget(close_btn)
        lay.addLayout(btns)
        dlg.exec()

    def _save_qr_png(self, pm: QPixmap) -> None:
        path, _flt = QFileDialog.getSaveFileName(self, _("Сохранить QR"),
                                                 "basalt-lan-qr.png", "PNG (*.png)")
        if not path:
            return
        try:
            pm.save(path, "PNG")
            self.toast(_("QR сохранён: {path}", path=path))
        except (OSError, RuntimeError) as e:
            QMessageBox.critical(self, "QR-код", _("Не удалось сохранить: {err}", err=e))

    # ---------- трей ----------

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        menu = QMenu(self)
        a_open = menu.addAction(_("Открыть"), self._tray_restore)
        self._text_actions.append((a_open, "Открыть"))
        menu.addSeparator()
        self.tray_start_act = menu.addAction(_("Запустить сервер"), self.start)
        self._text_actions.append((self.tray_start_act, "Запустить сервер"))
        self.tray_stop_act = menu.addAction(_("Остановить сервер"), self.stop)
        self._text_actions.append((self.tray_stop_act, "Остановить сервер"))
        menu.addSeparator()
        a_log = menu.addAction(_("Лог сервера"), self.open_log)
        self._text_actions.append((a_log, "Лог сервера"))
        a_quit = menu.addAction(_("Выход"), self.quit_app)
        self._text_actions.append((a_quit, "Выход"))
        menu.aboutToShow.connect(self._sync_tray_menu)
        self._tray = QSystemTrayIcon(self)
        self._tray.setToolTip("Basalt Manager")
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(
            lambda reason: self._tray_restore()
            if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self._update_tray_icon(None)
        self._tray.show()

    def _tray_pixmap(self, up: bool | None) -> QIcon:
        """Значок «B» + кружок статуса: зелёный (работает) / красный (остановлен)."""
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2f6feb"))
        p.drawRoundedRect(QRectF(2, 2, 60, 60), 14, 14)
        f = QFont(FAMILY)
        f.setPointSizeF(26)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#ffffff"))
        p.drawText(pm.rect(), Qt.AlignCenter, "B")
        if up is not None:
            p.setPen(QPen(QColor("#ffffff"), 3))
            p.setBrush(QColor("#2ecc71" if up else "#e74c3c"))
            p.drawEllipse(QRectF(38, 38, 22, 22))
        p.end()
        return QIcon(pm)

    def _update_tray_icon(self, up: bool | None) -> None:
        if self._tray is None:
            return
        try:
            self._tray.setIcon(self._tray_pixmap(up))
            self._tray.setToolTip(_("Basalt Manager — сервер работает") if up
                                  else _("Basalt Manager — сервер не запущен"))
        except RuntimeError:
            pass
        self._sync_tray_menu()

    def _sync_tray_menu(self) -> None:
        """В трее показываем только уместное действие: запустить или остановить."""
        if self.tray_start_act is None or self.tray_stop_act is None:
            return
        up = self._last_up
        self.tray_start_act.setVisible(up is not True)
        self.tray_stop_act.setVisible(up is not False)

    def _sync_run_buttons(self) -> None:
        """Кнопки на панели — как в трее: показываем только уместную."""
        up = self._last_up
        self.start_btn.setVisible(up is not True)
        self.stop_btn.setVisible(up is not False)
        # те же «умные» пункты в меню Файл
        self.act_file_start.setVisible(up is not True)
        self.act_file_stop.setVisible(up is not False)

    def _settings_widgets(self) -> list:
        """Виджеты редактирования настроек — блокируются при запущенном сервере."""
        ws = [self.host_combo, self.port_edit, self.webport_edit,
              self.key_gen_btn,
              self.add_model_btn, self.refresh_models_btn]
        head = getattr(self, "_models_head_icon", None)   # шапочная галочка «все»
        if head is not None:
            ws.append(head)
        ws += list(self.eng_edits.values())
        ws += [row["widget"] for row in self.rows]
        return ws

    def _sync_lock(self) -> None:
        """Пока сервер работает, настройки менять нельзя: сначала остановить.

        API-ключ остаётся доступным: только чтение (смотреть и копировать).
        Названия полей тускнеют вместе со своими виджетами.
        """
        locked = self._last_up is True
        for w in self._settings_widgets():
            w.setEnabled(not locked)
        self.key_edit.setReadOnly(locked)
        for lbl, w in self._field_pairs:
            lbl.setEnabled(w.isEnabled())

    def _tray_restore(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ---------- тема ----------

    def apply_theme(self) -> None:
        global _THEME
        _THEME = THEMES["dark" if self.dark else "light"]
        app = QApplication.instance()
        app.setPalette(_qpalette(_THEME))
        app.setStyleSheet(_qss(_THEME))
        self.activity.refresh_icons()
        self._apply_title_bar()
        self._sync_check_icons()       # цвет галочек в меню — под новую тему

    def _apply_title_bar(self) -> None:
        """Строка заголовка Windows в цвете темы (DWM-атрибуты 20/19/34/35/36)."""
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            dwmapi = ctypes.windll.dwmapi
            t = _THEME

            def colorref(rgb: str) -> int:      # "#rrggbb" -> 0x00bbggrr
                r = int(rgb[1:3], 16); g = int(rgb[3:5], 16); b = int(rgb[5:7], 16)
                return (b << 16) | (g << 8) | r

            val = ctypes.c_int(1 if self.dark else 0)
            for attr in (20, 19):
                if dwmapi.DwmSetWindowAttribute(hwnd, attr,
                                                ctypes.byref(val), ctypes.sizeof(val)) == 0:
                    break

            def set_color(attr: int, rgb: str) -> None:
                c = ctypes.c_uint(colorref(rgb))
                dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(c), ctypes.sizeof(c))
            set_color(35, t["bg"])        # DWMWA_CAPTION_COLOR
            set_color(36, t["fg"])        # DWMWA_TEXT_COLOR
            set_color(34, t["border"])    # DWMWA_BORDER_COLOR
        except Exception:
            pass

    def _effective_dark(self) -> bool:
        """Тёмная ли тема получится при текущем режиме."""
        if self.theme_mode == "dark":
            return True
        if self.theme_mode == "light":
            return False
        return windows_dark()

    def _sync_theme(self) -> None:
        """Подстроить тему под режим (нужно для «по умолчанию» = как в Windows)."""
        dark = self._effective_dark()
        if dark != self.dark:
            self.dark = dark
            self.apply_theme()

    def _theme_menu_toggled(self, checked: bool, mode: str) -> None:
        if not checked or mode == self.theme_mode:
            return
        self.theme_mode = mode
        self.theme_actions[mode].setChecked(True)
        prefs = read_prefs()
        prefs["theme_mode"] = mode
        prefs.pop("dark", None)
        write_prefs(prefs)
        self._sync_theme()

    def _toggle_minimized(self) -> None:
        prefs = read_prefs()
        prefs["start_minimized"] = bool(self.act_min.isChecked())
        write_prefs(prefs)

    def _toggle_launch_server(self) -> None:
        prefs = read_prefs()
        prefs["start_server"] = bool(self.act_launch.isChecked())
        write_prefs(prefs)

    def _toggle_autorestart(self) -> None:
        prefs = read_prefs()
        prefs["autorestart"] = bool(self.act_ar.isChecked())
        write_prefs(prefs)

    def _toggle_autostart(self) -> None:
        try:
            set_autostart(bool(self.act_auto.isChecked()))
        except OSError as e:
            self.act_auto.blockSignals(True)
            self.act_auto.setChecked(not self.act_auto.isChecked())
            self.act_auto.blockSignals(False)
            QMessageBox.critical(self, _("Автозапуск"),
                                 _("Не удалось изменить автозапуск: {err}", err=e))

    # ---------- обновление состояния ----------

    def _refresh(self) -> None:
        try:
            self._check_restore_flag()
            self._watch_server()
            port = self._current_port()
            ips = lan_ips()
            url = f"http://{ips[0]}:{port}/v1" if ips else f"http://127.0.0.1:{port}/v1"
            up = port_busy(port)
            if up != self._last_up:
                self._last_up = up
                self._update_tray_icon(up)
                self._sync_run_buttons()
                self._sync_lock()
                if up and self._managed_proc is not None and not self._ready_notified:
                    self._ready_notified = True
                    self._notify(_("Сервер запущен: {url}", url=url))
            if up:
                who = _("запущен менеджером") if self._managed_proc is not None else _("внешний")
                state = _("Сервер работает на порту {port} ({who})", port=port, who=who)
                dot = _THEME["ok"]
            else:
                state = _("Сервер не запущен")
                dot = _THEME["bad"]      # красный — сервер не запущен
            self.status_dot.setText("●")
            self.status_dot.setStyleSheet(f"color: {dot};")
            self.status_text.setText(state)
            self.lan_label.setText(url)
            self.local_url_label.setText(f"http://127.0.0.1:{port}")
            self.lan_url_label.setText(url)
        except RuntimeError:
            pass                              # окно закрывается — таймер догоняет

    def _check_restore_flag(self) -> None:
        """Второй запуск оставил файл-флажок — снова показать окно."""
        if not RESTORE_FLAG_PATH.exists():
            return
        try:
            RESTORE_FLAG_PATH.unlink()
        except OSError:
            pass
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ---------- выход ----------

    def quit_app(self) -> None:
        self._quitting = True
        if self._save_timer.isActive():      # не потерять последнюю правку
            self._save_timer.stop()
            self._autosave()
        if self._tray is not None:
            try:
                self._tray.hide()
            except RuntimeError:
                pass
        self.close()
        QApplication.instance().quit()

    def closeEvent(self, event) -> None:
        if self._tray is not None and not self._quitting:
            event.ignore()                    # свернуть в трей вместо выхода
            self.hide()
            return
        super().closeEvent(event)

    def show_about(self) -> None:
        QMessageBox.about(
            self, _("О программе"),
            _("<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>"
              "Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>"
              "Интерфейс: PySide6 (Qt).",
              ver=APP_VERSION, config=CONFIG_PATH, key=KEY_PATH))


def _qpalette(t: dict) -> QPalette:
    """Палитра под тему: для того, что рисуется стилем, а не QSS
    (стрелки выпадающих списков, контекстные меню, подсказки)."""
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
    """Стиль приложения в духе VSCode/OpenCode."""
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
        # своя стрелка подменю вместо нативной (QSS-сабконтрол right-arrow)
        qss = qss.replace(
            "    QMenu::separator",
            f"    QMenu::right-arrow {{ image: url('{a_norm}'); }}\n"
            f"    QMenu::right-arrow:selected {{ image: url('{a_sel}'); }}\n"
            "    QMenu::separator", 1)
    return qss


class _SubMenuGuard(QObject):
    """Qt ставит подменю с нахлёстом ~8px на родительское меню — на узком
    меню она перекрывает стрелки. При показе сдвигаем подменю вправо от
    родительского; если справа нет места — оставляем как решил Qt.
    Пару «подменю → родительское меню» знаем только при установке,
    поэтому кладём родителя в property подменю."""

    def watch(self, parent: QMenu, sub: QMenu) -> None:
        # родитель живёт в property (C++-сторона), а не в словаре Python:
        # обёртки PySide могут пересоздаваться и id() тогда «плывёт»
        sub.setProperty("bmGuardParent", parent)
        sub.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show:
            pm = obj.property("bmGuardParent")
            if pm is not None:
                pg = pm.geometry()
                sg = obj.geometry()
                if sg.x() < pg.x() + pg.width():
                    screen = pm.screen()
                    avail = screen.availableGeometry() if screen else None
                    if avail is None or pg.right() + 1 + sg.width() <= avail.right():
                        obj.move(pg.right() + 1, sg.y())
        return False


def _menu_arrow_png(color: str):
    """Стрелка подменю цветом в PNG для QSS (QMenu::right-arrow): нативная
    выглядит криво, рисуем свою — в одном стиле с галочками (16x16, линия 1.8).
    Возвращает путь с прямыми слешами или None (тогда будет нативная)."""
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


def main() -> None:
    if not acquire_single_instance():
        signal_running_instance()              # работающая копия сама покажется
        return
    clear_restore_flag()
    app = QApplication(sys.argv)
    app.setApplicationName("Basalt Manager")
    app.setApplicationDisplayName("Basalt Manager")
    app.setQuitOnLastWindowClosed(False)
    font = QFont(FAMILY, 10)
    app.setFont(font)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
