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
                            QPointF, QAbstractNativeEventFilter, QLocale)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPen,
                           QPalette, QPixmap, QPainterPath)
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                               QHBoxLayout, QGridLayout, QLabel, QLineEdit, QComboBox,
                               QPushButton, QToolButton, QFrame,
                               QDialog, QScrollArea, QStackedWidget, QMenu, QMessageBox,
                               QPlainTextEdit, QSystemTrayIcon,
                               QSizePolicy, QFileDialog)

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

# ---------- локализация ----------
# Исходник интерфейса — русский; переводы хранятся в TR по коду языка.
# Ключ — точная русская строка; пропущенные строки (типа «Top-p», «GPU»)
# одинаковы на всех языках и переводом не помечаются.

LANG_NAMES = {
    "ru": "Русский",
    "en": "English",
    "es": "Español",
    "zh": "中文",
    "hi": "हिन्दी",
    "ar": "العربية",
    "fr": "Français",
    "pt": "Português",
    "de": "Deutsch",
}

TR: dict[str, dict[str, str]] = {
    "en": {
        "Сервер": "Server",
        "Модели": "Models",
        "Движок": "Engine",
        "Сеть": "Network",
        "Подключение": "Connection",
        "Адреса": "Addresses",
        "Адрес": "Address",
        "Порт": "Port",
        "Web-порт": "Web port",
        "API-ключ": "API key",
        "Адрес, порт и API-ключ Basalt-сервера.":
            "Server address, port and API key.",
        "Файлы моделей, которые может отдавать сервер.":
            "Model files the server can serve.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.":
            "General server parameters. Empty field = do not write to config.",
        "Доступ к серверу с других компьютеров.":
            "Access to the server from other computers.",
        "необязательно": "optional",
        "Bearer-токен для запросов к /v1": "Bearer token for /v1 requests",
        "Показать": "Show",
        "Тема": "Theme",
        "Копировать": "Copy",
        "Ключ скопирован": "Key copied",
        "Сгенерировать": "Generate",
        "Скрыть": "Hide",
        "Запустить сервер   F5": "Start server   F5",
        "Остановить   Shift+F5": "Stop   Shift+F5",
        "Проверить API   Ctrl+P": "Check API   Ctrl+P",
        "Файл модели": "Model file",
        "Алиас": "Alias",
        "Контекст, токенов": "Context, tokens",
        "+  Добавить модель": "+  Add model",
        "↻  Обновить список": "↻  Refresh list",
        "Пересканировать папку models/ — новые файлы появятся в списках":
            "Rescan the models/ folder — new files will appear in the lists.",
        "имя API": "API name",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется":
            "KV cache quantization; \"default\" is fp16, the key is not written to config.",
        "Убрать строку": "Remove row",
        "Должна остаться хотя бы одна модель.":
            "At least one model must remain.",
        "Одновременно запросов": "Concurrent requests",
        "Накопительная вероятность": "Cumulative probability",
        "Число кандидатов": "Candidate count",
        "Запускать эту модель при старте сервера": "Start this model when the server launches",
        "Включить или выключить все модели": "Enable or disable all models",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "All models are unchecked — enable at least one (Models tab).",
        "Не удалось записать конфиг запуска: {err}": "could not write the launch config: {err}",
        "Выгрузить после простоя": "Unload after idle",
        "Температура": "Temperature",
        "Резерв RAM, MiB": "RAM reserve, MiB",
        "Резерв VRAM, MiB": "VRAM reserve, MiB",
        "Эксперты в VRAM": "Experts in VRAM",
        "Потоки CPU-пула": "CPU pool threads",
        "N-грам таблица": "N-gram table",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "How many requests the server processes in parallel. Config key: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "Unload the model from memory after N minutes of idle time (format: 30m, 1h; 0 = never). Config key: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "Answer randomness: higher = more creative, lower = more predictable. Config key: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "Cumulative probability of the top tokens. Config key: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "Limit on the number of candidate tokens. Config key: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "How many MiB of RAM to reserve in addition to the model. Config key: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "How many MiB of VRAM to reserve. Config key: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "MoE expert cache: auto = automatic, number = size in MiB. Config key: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "Number of CPU threads for processing requests. Config key: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "How to load the n-gram table: direct = from disk, ram = into memory. Config key: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<port>",
        "Нажми, чтобы скопировать LAN URL": "Click to copy the LAN URL",
        "QR-код веб-морды": "Web UI QR code",
        "Открыть веб-морду": "Open web UI",
        "Firewall: открыть порт": "Firewall: open port",
        "Файл": "File",
        "Сохранить конфиг": "Save config",
        "Запустить сервер": "Start server",
        "Остановить сервер": "Stop server",
        "Перезапустить сервер": "Restart server",
        "Выход": "Quit",
        "Проверить API": "Check API",
        "Лог сервера": "Server log",
        "Вид": "View",
        "По умолчанию": "Default",
        "Светлая": "Light",
        "Тёмная": "Dark",
        "Следовать теме оформления Windows": "Follow the Windows theme",
        "Настройки": "Settings",
        "Сворачивать в трей при запуске": "Minimize to tray on startup",
        "Запускать сервер при старте приложения":
            "Start server when app launches",
        "Перезапускать сервер при падении": "Restart server on crash",
        "Запускать при включении ПК": "Start when PC boots",
        "Справка": "Help",
        "О программе": "About",
        "Язык": "Language",
        "Как в системе": "Follow system",
        "Следовать языку системы (сейчас: {lang})":
            "Follow the system language (currently: {lang})",
        "Порт должен быть целым числом.": "Port must be an integer.",
        "Порт вне диапазона 1..65535.": "Port out of range 1..65535.",
        "Web-порт должен быть целым числом или пустым.":
            "Web port must be an integer or empty.",
        "Укажи файл модели (поле «Файл модели»).":
            "Specify a model file (the \"Model file\" field).",
        "Контекст для {model} должен быть целым числом.":
            "Context for {model} must be an integer.",
        "Добавь хотя бы одну модель.": "Add at least one model.",
        "{label} должно быть числом.": "{label} must be a number.",
        "{label} вне диапазона {lo}..{hi}.":
            "{label} out of range {lo}..{hi}.",
        "max-running (одновременно запросов)":
            "max-running (concurrent requests)",
        "expert-cache — это «auto» или целое число.":
            "expert-cache must be \"auto\" or an integer.",
        "ple-io — это «direct» или «ram».":
            "ple-io must be \"direct\" or \"ram\".",
        "Ошибка конфига": "Config error",
        "Конфиг сохранён.": "Config saved.",
        "Запуск отменён: {msg}": "Start cancelled: {msg}",
        "Сервер не запущен: {msg}": "Server not started: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.":
            "Port {port} is already in use — the server seems to be running.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.":
            "address 0.0.0.0 without an API key — network access is unsafe.",
        "Без ключа": "Without a key",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?":
            "The server will be accessible from the network WITHOUT an API key.\nStart anyway?",
        "не найден движок: {bin}": "engine not found: {bin}",
        "не удалось запустить сервер: {err}":
            "failed to start the server: {err}",
        "Авто-перезапуск сервера...": "Auto-restarting the server...",
        "Сервер запускается на порту {port}...":
            "Starting the server on port {port}...",
        "Сервер на порту {port} не найден.":
            "No server found on port {port}.",
        "Остановить сервер Basalt (PID {pid})?":
            "Stop the Basalt server (PID {pid})?",
        "Сервер остановлен пользователем.": "Server stopped by the user.",
        "Сервер остановлен.": "Server stopped.",
        "Сервер завершился, код {code}.": "Server exited, code {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...":
            "Server crashed (code {code}). Restarting in 3 s...",
        "Сервер завершился с кодом {code}.":
            "Server exited with code {code}.",
        "Порт занят — авто-перезапуск пропущен.":
            "Port busy — auto-restart skipped.",
        "[вывод сервера завершён]": "[server output ended]",
        "Очистить": "Clear",
        "Копировать всё": "Copy all",
        "Закрыть": "Close",
        "(здесь виден вывод только сервера, запущенного из менеджера)":
            "(only the output of a server started from the manager is shown here)",
        "Лог скопирован в буфер обмена.": "Log copied to clipboard.",
        "Проверяю...": "Checking...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс":
            "API OK: /v1/models — {ms1} ms; models: {models}; generation «{model}» — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст":
            "API OK: /v1/models — {ms1} ms, but the model list is empty",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.":
            "API: HTTP {code} — {reason}. Check the API key and address.",
        "API: сервер не отвечает ({err}).":
            "API: server not responding ({err}).",
        "API: некорректный ответ сервера ({err}).":
            "API: invalid server response ({err}).",
        "Доступно только в Windows.": "Windows only.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.":
            "A firewall rule for port {port}/TCP already exists — no need to open it.",
        "Открыть порт {port}/TCP в брандмауэре?\n"
        "Потребуются права администратора (окно UAC).\n"
        "Нужно, чтобы другие ПК сети могли подключиться к серверу.":
            "Open port {port}/TCP in the firewall?\n"
            "Administrator rights are required (UAC prompt).\n"
            "Needed so other PCs on the network can connect to the server.",
        "Firewall: проверка…": "Firewall: checking...",
        "Проверяю правило брандмауэра для текущего порта…":
            "Checking the firewall rule for the current port...",
        "Firewall: правило есть": "Firewall: rule exists",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.":
            "An inbound Allow rule for port {port}/TCP already exists — another PC will be able to reach it.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).":
            "There is no allow rule for port {port}/TCP. Click to create one (UAC confirmation required).",
        "Firewall: проверить": "Firewall: check",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.":
            "The rule could not be verified. Click to try again.",
        "error: не удалось подготовить скрипт: {err}":
            "error: failed to prepare the script: {err}",
        "error: не удалось выполнить повышенную команду":
            "error: failed to run the elevated command",
        "error: пустой ответ": "error: empty response",
        "error: результат не записан (отменено?)":
            "error: result not written (cancelled?)",
        "Порт {port} открыт в брандмауэре.": "Port {port} opened in the firewall.",
        "Правило для порта {port}/TCP уже есть.":
            "A rule for port {port}/TCP already exists.",
        "Не удалось настроить правило:\n{result}":
            "Failed to set up the rule:\n{result}",
        "Скопировано: {url}": "Copied: {url}",
        "Для QR-кода нужен пакет qrcode.\n"
        "Установи в сборочное окружение:  uv pip install qrcode":
            "The qrcode package is required for the QR code.\n"
            "Install it in the build environment:  uv pip install qrcode",
        "Сохранить PNG": "Save PNG",
        "Сохранить QR": "Save QR",
        "QR сохранён: {path}": "QR saved: {path}",
        "Не удалось сохранить: {err}": "Failed to save: {err}",
        "Открыть": "Open",
        "Basalt Manager — сервер работает": "Basalt Manager — server running",
        "Basalt Manager — сервер не запущен":
            "Basalt Manager — server not running",
        "Не удалось изменить автозапуск: {err}":
            "Failed to change autostart: {err}",
        "запущен менеджером": "started by the manager",
        "внешний": "external",
        "Сервер работает на порту {port} ({who})":
            "Server running on port {port} ({who})",
        "Сервер не запущен": "Server not running",
        "Сервер запущен: {url}": "Server started: {url}",
        "<b>Basalt Manager</b> v{ver}<br>"
        "Конфигуратор и лаунчер сервера Basalt.<br><br>"
        "Конфиг: <code>{config}</code><br>"
        "Ключ: <code>{key}</code><br><br>"
        "Интерфейс: PySide6 (Qt).":
            "<b>Basalt Manager</b> v{ver}<br>"
            "Configurator and launcher for the Basalt server.<br><br>"
            "Config: <code>{config}</code><br>"
            "Key: <code>{key}</code><br><br>"
            "Interface: PySide6 (Qt).",
        "(по умолчанию)": "(default)",
        "Папка models/: найдено файлов: {n}.":
            "models/ folder: {n} files found.",
        "Автозапуск": "Autostart",
    },
    "es": {
        "Сервер": "Servidor",
        "Модели": "Modelos",
        "Движок": "Motor",
        "Сеть": "Red",
        "Подключение": "Conexión",
        "Адреса": "Direcciones",
        "Адрес": "Dirección",
        "Порт": "Puerto",
        "Web-порт": "Puerto web",
        "API-ключ": "Clave API",
        "Адрес, порт и API-ключ Basalt-сервера.":
            "Dirección, puerto y clave API del servidor Basalt.",
        "Файлы моделей, которые может отдавать сервер.":
            "Archivos de modelos que puede servir el servidor.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.":
            "Parámetros generales del servidor. Campo vacío = no escribir en la config.",
        "Доступ к серверу с других компьютеров.":
            "Acceso al servidor desde otros ordenadores.",
        "необязательно": "opcional",
        "Bearer-токен для запросов к /v1":
            "Token Bearer para solicitudes a /v1",
        "Показать": "Mostrar",
        "Тема": "Tema",
        "Копировать": "Copiar",
        "Ключ скопирован": "Clave copiada",
        "Сгенерировать": "Generar",
        "Скрыть": "Ocultar",
        "Запустить сервер   F5": "Iniciar servidor   F5",
        "Остановить   Shift+F5": "Detener   Shift+F5",
        "Проверить API   Ctrl+P": "Comprobar API   Ctrl+P",
        "Файл модели": "Archivo de modelo",
        "Алиас": "Alias",
        "Контекст, токенов": "Contexto, tokens",
        "+  Добавить модель": "+  Añadir modelo",
        "↻  Обновить список": "↻  Actualizar lista",
        "Пересканировать папку models/ — новые файлы появятся в списках":
            "Volver a escanear la carpeta models/: los archivos nuevos aparecerán en las listas.",
        "имя API": "nombre API",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется":
            "Cuantización de la caché KV; «predeterminado» es fp16, la clave no se escribe en la config.",
        "Убрать строку": "Quitar fila",
        "Должна остаться хотя бы одна модель.":
            "Debe quedar al menos un modelo.",
        "Одновременно запросов": "Solicitudes simultáneas",
        "Накопительная вероятность": "Probabilidad acumulada",
        "Число кандидатов": "Número de candidatos",
        "Запускать эту модель при старте сервера": "Iniciar este modelo al arrancar el servidor",
        "Включить или выключить все модели": "Activar o desactivar todos los modelos",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "Todos los modelos están desmarcados: activa al menos uno (pestaña «Modelos»).",
        "Не удалось записать конфиг запуска: {err}":
            "no se pudo escribir la config de inicio: {err}",
        "Выгрузить после простоя": "Descargar tras inactividad",
        "Температура": "Temperatura",
        "Резерв RAM, MiB": "Reserva de RAM, MiB",
        "Резерв VRAM, MiB": "Reserva de VRAM, MiB",
        "Эксперты в VRAM": "Expertos en VRAM",
        "Потоки CPU-пула": "Hilos del pool de CPU",
        "N-грам таблица": "Tabla n-gram",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "Cuántas solicitudes procesa el servidor en paralelo. Clave de config: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "Descarga el modelo de la memoria tras N minutos de inactividad (formato: 30m, 1h; 0 = no descargar). Clave de config: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "Aleatoriedad de las respuestas: más alta = más creativa, más baja = más predecible. Clave de config: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "Probabilidad acumulada de los mejores tokens. Clave de config: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "Límite del número de tokens candidatos. Clave de config: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "Cuántos MiB de RAM reservar además del modelo. Clave de config: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "Cuántos MiB de VRAM reservar. Clave de config: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "Caché de expertos MoE: auto = automático, número = tamaño en MiB. Clave de config: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "Número de hilos de CPU para procesar solicitudes. Clave de config: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "Cómo cargar la tabla n-gram: direct = desde el disco, ram = en memoria. Clave de config: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<puerto>",
        "Нажми, чтобы скопировать LAN URL":
            "Haz clic para copiar la URL LAN",
        "QR-код веб-морды": "QR de la interfaz web",
        "Открыть веб-морду": "Abrir la interfaz web",
        "Firewall: открыть порт": "Firewall: abrir puerto",
        "Файл": "Archivo",
        "Сохранить конфиг": "Guardar config",
        "Запустить сервер": "Iniciar servidor",
        "Остановить сервер": "Detener servidor",
        "Перезапустить сервер": "Reiniciar servidor",
        "Выход": "Salir",
        "Проверить API": "Comprobar API",
        "Лог сервера": "Log del servidor",
        "Вид": "Ver",
        "По умолчанию": "Predeterminado",
        "Светлая": "Clara",
        "Тёмная": "Oscura",
        "Следовать теме оформления Windows":
            "Seguir el tema de diseño de Windows",
        "Настройки": "Ajustes",
        "Сворачивать в трей при запуске":
            "Minimizar a la bandeja al iniciar",
        "Запускать сервер при старте приложения":
            "Iniciar el servidor al abrir la app",
        "Перезапускать сервер при падении":
            "Reiniciar el servidor si falla",
        "Запускать при включении ПК": "Iniciar al encender el PC",
        "Справка": "Ayuda",
        "О программе": "Acerca de",
        "Язык": "Idioma",
        "Как в системе": "Seguir el sistema",
        "Следовать языку системы (сейчас: {lang})":
            "Seguir el idioma del sistema (ahora: {lang})",
        "Порт должен быть целым числом.":
            "El puerto debe ser un número entero.",
        "Порт вне диапазона 1..65535.":
            "El puerto está fuera del rango 1..65535.",
        "Web-порт должен быть целым числом или пустым.":
            "El puerto web debe ser entero o estar vacío.",
        "Укажи файл модели (поле «Файл модели»).":
            "Indica un archivo de modelo (campo «Archivo de modelo»).",
        "Контекст для {model} должен быть целым числом.":
            "El contexto de {model} debe ser un entero.",
        "Добавь хотя бы одну модель.": "Añade al menos un modelo.",
        "{label} должно быть числом.": "{label} debe ser un número.",
        "{label} вне диапазона {lo}..{hi}.":
            "{label} fuera del rango {lo}..{hi}.",
        "max-running (одновременно запросов)":
            "max-running (solicitudes simultáneas)",
        "expert-cache — это «auto» или целое число.":
            "expert-cache debe ser «auto» o un entero.",
        "ple-io — это «direct» или «ram».":
            "ple-io debe ser «direct» o «ram».",
        "Ошибка конфига": "Error de config",
        "Конфиг сохранён.": "Config guardada.",
        "Запуск отменён: {msg}": "Inicio cancelado: {msg}",
        "Сервер не запущен: {msg}": "Servidor no iniciado: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.":
            "El puerto {port} ya está ocupado: parece que el servidor ya funciona.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.":
            "dirección 0.0.0.0 sin clave API: el acceso de red no es seguro.",
        "Без ключа": "Sin clave",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?":
            "El servidor será accesible desde la red SIN clave API.\n¿Iniciar igualmente?",
        "не найден движок: {bin}": "no se encontró el motor: {bin}",
        "не удалось запустить сервер: {err}":
            "no se pudo iniciar el servidor: {err}",
        "Авто-перезапуск сервера...":
            "Reiniciando el servidor automáticamente...",
        "Сервер запускается на порту {port}...":
            "Iniciando el servidor en el puerto {port}...",
        "Сервер на порту {port} не найден.":
            "No se encontró servidor en el puerto {port}.",
        "Остановить сервер Basalt (PID {pid})?":
            "¿Detener el servidor Basalt (PID {pid})?",
        "Сервер остановлен пользователем.":
            "Servidor detenido por el usuario.",
        "Сервер остановлен.": "Servidor detenido.",
        "Сервер завершился, код {code}.":
            "El servidor terminó, código {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...":
            "El servidor falló (código {code}). Reinicio en 3 s...",
        "Сервер завершился с кодом {code}.":
            "El servidor terminó con código {code}.",
        "Порт занят — авто-перезапуск пропущен.":
            "Puerto ocupado: reinicio automático omitido.",
        "[вывод сервера завершён]": "[fin de la salida del servidor]",
        "Очистить": "Limpiar",
        "Копировать всё": "Copiar todo",
        "Закрыть": "Cerrar",
        "(здесь виден вывод только сервера, запущенного из менеджера)":
            "(aquí solo se ve la salida del servidor iniciado desde el gestor)",
        "Лог скопирован в буфер обмена.":
            "Log copiado al portapapeles.",
        "Проверяю...": "Comprobando...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс":
            "API OK: /v1/models — {ms1} ms; modelos: {models}; generación «{model}» — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст":
            "API OK: /v1/models — {ms1} ms, pero la lista de modelos está vacía",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.":
            "API: HTTP {code} — {reason}. Revisa la clave API y la dirección.",
        "API: сервер не отвечает ({err}).":
            "API: el servidor no responde ({err}).",
        "API: некорректный ответ сервера ({err}).":
            "API: respuesta inválida del servidor ({err}).",
        "Доступно только в Windows.": "Solo disponible en Windows.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.":
            "Ya existe una regla de firewall para el puerto {port}/TCP: no hace falta abrirla.",
        "Открыть порт {port}/TCP в брандмауэре?\n"
        "Потребуются права администратора (окно UAC).\n"
        "Нужно, чтобы другие ПК сети могли подключиться к серверу.":
            "¿Abrir el puerto {port}/TCP en el firewall?\n"
            "Se requiere derecho de administrador (ventana UAC).\n"
            "Hace falta para que otros PC de la red se conecten al servidor.",
        "Firewall: проверка…": "Firewall: comprobando...",
        "Проверяю правило брандмауэра для текущего порта…":
            "Comprobando la regla de firewall del puerto actual...",
        "Firewall: правило есть": "Firewall: regla existente",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.":
            "Ya existe una regla Allow de entrada para el puerto {port}/TCP: otro PC podrá conectar.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).":
            "No hay regla de permiso para el puerto {port}/TCP. Haz clic para crearla (se necesitará confirmación UAC).",
        "Firewall: проверить": "Firewall: comprobar",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.":
            "No se pudo verificar la regla. Haz clic para intentarlo de nuevo.",
        "error: не удалось подготовить скрипт: {err}":
            "error: no se pudo preparar el script: {err}",
        "error: не удалось выполнить повышенную команду":
            "error: no se pudo ejecutar el comando elevado",
        "error: пустой ответ": "error: respuesta vacía",
        "error: результат не записан (отменено?)":
            "error: resultado no grabado (¿cancelado?)",
        "Порт {port} открыт в брандмауэре.":
            "Puerto {port} abierto en el firewall.",
        "Правило для порта {port}/TCP уже есть.":
            "Ya existe una regla para el puerto {port}/TCP.",
        "Не удалось настроить правило:\n{result}":
            "No se pudo configurar la regla:\n{result}",
        "Скопировано: {url}": "Copiado: {url}",
        "Для QR-кода нужен пакет qrcode.\n"
        "Установи в сборочное окружение:  uv pip install qrcode":
            "Para el QR se necesita el paquete qrcode.\n"
            "Instálalo en el entorno de compilación:  uv pip install qrcode",
        "Сохранить PNG": "Guardar PNG",
        "Сохранить QR": "Guardar QR",
        "QR сохранён: {path}": "QR guardado: {path}",
        "Не удалось сохранить: {err}": "No se pudo guardar: {err}",
        "Открыть": "Abrir",
        "Basalt Manager — сервер работает":
            "Basalt Manager — servidor en ejecución",
        "Basalt Manager — сервер не запущен":
            "Basalt Manager — servidor no iniciado",
        "Не удалось изменить автозапуск: {err}":
            "No se pudo cambiar el inicio automático: {err}",
        "запущен менеджером": "iniciado por el gestor",
        "внешний": "externo",
        "Сервер работает на порту {port} ({who})":
            "El servidor funciona en el puerto {port} ({who})",
        "Сервер не запущен": "Servidor no iniciado",
        "Сервер запущен: {url}": "Servidor iniciado: {url}",
        "<b>Basalt Manager</b> v{ver}<br>"
        "Конфигуратор и лаунчер сервера Basalt.<br><br>"
        "Конфиг: <code>{config}</code><br>"
        "Ключ: <code>{key}</code><br><br>"
        "Интерфейс: PySide6 (Qt).":
            "<b>Basalt Manager</b> v{ver}<br>"
            "Configurador y lanzador del servidor Basalt.<br><br>"
            "Config: <code>{config}</code><br>"
            "Clave: <code>{key}</code><br><br>"
            "Interfaz: PySide6 (Qt).",
        "(по умолчанию)": "(predeterminado)",
        "Папка models/: найдено файлов: {n}.":
            "Carpeta models/: archivos encontrados: {n}.",
        "Автозапуск": "Inicio automático",
    },
    "zh": {
        "Сервер": "服务器",
        "Модели": "模型",
        "Движок": "引擎",
        "Сеть": "网络",
        "Подключение": "连接",
        "Адреса": "网络地址",
        "Адрес": "地址",
        "Порт": "端口",
        "Web-порт": "Web 端口",
        "API-ключ": "API 密钥",
        "Адрес, порт и API-ключ Basalt-сервера.": "Basalt 服务器的地址、端口和 API 密钥。",
        "Файлы моделей, которые может отдавать сервер.": "服务器可提供的模型文件。",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "服务器常规参数。空字段 = 不写入配置。",
        "Доступ к серверу с других компьютеров.": "允许其他计算机访问服务器。",
        "необязательно": "可选",
        "Bearer-токен для запросов к /v1": "用于 /v1 请求的 Bearer 令牌",
        "Показать": "显示",
        "Тема": "主题",
        "Копировать": "复制",
        "Ключ скопирован": "密钥已复制",
        "Сгенерировать": "生成",
        "Скрыть": "隐藏",
        "Запустить сервер   F5": "启动服务器   F5",
        "Остановить   Shift+F5": "停止   Shift+F5",
        "Проверить API   Ctrl+P": "检查 API   Ctrl+P",
        "Файл модели": "模型文件",
        "Алиас": "别名",
        "Контекст, токенов": "上下文（token）",
        "+  Добавить модель": "+  添加模型",
        "↻  Обновить список": "↻  刷新列表",
        "Пересканировать папку models/ — новые файлы появятся в списках": "重新扫描 models/ 文件夹——新文件会出现在列表中",
        "имя API": "API 名称",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "KV 缓存量化；“默认”为 fp16，该键不写入配置",
        "Убрать строку": "移除该行",
        "Должна остаться хотя бы одна модель.": "至少需要保留一个模型。",
        "Одновременно запросов": "并发请求数",
        "Накопительная вероятность": "累积概率",
        "Число кандидатов": "候选数量",
        "Запускать эту модель при старте сервера": "服务器启动时加载此模型",
        "Включить или выключить все модели": "启用或停用所有模型",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "所有模型都被取消勾选——请至少启用一个（「模型」标签页）。",
        "Не удалось записать конфиг запуска: {err}": "无法写入启动配置：{err}",
        "Выгрузить после простоя": "闲置后卸载",
        "Температура": "温度",
        "Резерв RAM, MiB": "RAM 预留，MiB",
        "Резерв VRAM, MiB": "VRAM 预留，MiB",
        "Эксперты в VRAM": "VRAM 中的专家",
        "Потоки CPU-пула": "CPU 池线程",
        "N-грам таблица": "N-gram 表",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "服务器并行处理的请求数。配置键: max-running。",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "闲置 N 分钟后将模型从内存卸载（格式: 30m、1h；0 = 不卸载）。配置键: idle-unload。",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "回答随机性: 越高越有创意, 越低越可预测。配置键: temperature。",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.": "顶部标记的累积概率。配置键: top-p。",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.": "候选标记数量限制。配置键: top-k。",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "除模型外预留多少 MiB RAM。配置键: ram-reserve-mib。",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "预留多少 MiB VRAM。配置键: vram-reserve-mib。",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "MoE 专家缓存: auto = 自动, 数字 = 大小（MiB）。配置键: expert-cache。",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "处理请求的 CPU 线程数。配置键: pool-workers。",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "如何加载 n-gram 表: direct = 从磁盘, ram = 加载到内存。配置键: ple-io。",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<端口>",
        "Нажми, чтобы скопировать LAN URL": "点击复制 LAN URL",
        "QR-код веб-морды": "网页界面二维码",
        "Открыть веб-морду": "打开网页界面",
        "Firewall: открыть порт": "防火墙：开放端口",
        "Файл": "文件",
        "Сохранить конфиг": "保存配置",
        "Запустить сервер": "启动服务器",
        "Остановить сервер": "停止服务器",
        "Перезапустить сервер": "重启服务器",
        "Выход": "退出",
        "Проверить API": "检查 API",
        "Лог сервера": "服务器日志",
        "Вид": "视图",
        "По умолчанию": "默认",
        "Светлая": "浅色",
        "Тёмная": "深色",
        "Следовать теме оформления Windows": "跟随 Windows 主题",
        "Настройки": "设置",
        "Сворачивать в трей при запуске": "启动时最小化到系统托盘",
        "Запускать сервер при старте приложения": "应用启动时启动服务器",
        "Перезапускать сервер при падении": "服务器崩溃时自动重启",
        "Запускать при включении ПК": "开机时启动",
        "Справка": "帮助",
        "О программе": "关于",
        "Язык": "语言",
        "Как в системе": "跟随系统",
        "Следовать языку системы (сейчас: {lang})": "跟随系统语言（当前：{lang}）",
        "Порт должен быть целым числом.": "端口必须是整数。",
        "Порт вне диапазона 1..65535.": "端口超出范围 1..65535。",
        "Web-порт должен быть целым числом или пустым.": "Web 端口必须是整数或留空。",
        "Укажи файл модели (поле «Файл модели»).": "请指定模型文件（“模型文件”字段）。",
        "Контекст для {model} должен быть целым числом.": "{model} 的上下文必须是整数。",
        "Добавь хотя бы одну модель.": "请至少添加一个模型。",
        "{label} должно быть числом.": "{label} 必须是数字。",
        "{label} вне диапазона {lo}..{hi}.": "{label} 超出范围 {lo}..{hi}。",
        "max-running (одновременно запросов)": "max-running（并发请求数）",
        "expert-cache — это «auto» или целое число.": "expert-cache 必须是 “auto” 或整数。",
        "ple-io — это «direct» или «ram».": "ple-io 必须是 “direct” 或 “ram”。",
        "Ошибка конфига": "配置错误",
        "Конфиг сохранён.": "配置已保存。",
        "Запуск отменён: {msg}": "启动已取消：{msg}",
        "Сервер не запущен: {msg}": "服务器未启动：{msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "端口 {port} 已被占用——服务器可能已在运行。",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "地址 0.0.0.0 且无 API 密钥——网络访问不安全。",
        "Без ключа": "无密钥",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "服务器将在没有 API 密钥的情况下对网络开放。\n仍要启动吗？",
        "не найден движок: {bin}": "未找到引擎：{bin}",
        "не удалось запустить сервер: {err}": "启动服务器失败：{err}",
        "Авто-перезапуск сервера...": "正在自动重启服务器...",
        "Сервер запускается на порту {port}...": "服务器正在端口 {port} 上启动...",
        "Сервер на порту {port} не найден.": "端口 {port} 上未找到服务器。",
        "Остановить сервер Basalt (PID {pid})?": "停止 Basalt 服务器 (PID {pid})？",
        "Сервер остановлен пользователем.": "服务器已被用户停止。",
        "Сервер остановлен.": "服务器已停止。",
        "Сервер завершился, код {code}.": "服务器已退出，代码 {code}。",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "服务器崩溃（代码 {code}）。3 秒后重启...",
        "Сервер завершился с кодом {code}.": "服务器以代码 {code} 退出。",
        "Порт занят — авто-перезапуск пропущен.": "端口被占用——跳过自动重启。",
        "[вывод сервера завершён]": "[服务器输出已结束]",
        "Очистить": "清空",
        "Копировать всё": "复制全部",
        "Закрыть": "关闭",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "（这里只显示由管理器启动的服务器的输出）",
        "Лог скопирован в буфер обмена.": "日志已复制到剪贴板。",
        "Проверяю...": "正在检查...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API 正常：/v1/models — {ms1} ms；模型：{models}；生成“{model}”——{ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API 正常：/v1/models — {ms1} ms，但模型列表为空",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API：HTTP {code} — {reason}。请检查 API 密钥和地址。",
        "API: сервер не отвечает ({err}).": "API：服务器无响应（{err}）。",
        "API: некорректный ответ сервера ({err}).": "API：服务器响应无效（{err}）。",
        "Доступно только в Windows.": "仅 Windows 可用。",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "端口 {port}/TCP 的防火墙规则已存在——无需开放。",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "要在防火墙中开放端口 {port}/TCP 吗？\n需要管理员权限（UAC 提示）。\n这样局域网中的其他电脑才能连接到服务器。",
        "Firewall: проверка…": "防火墙：检查中…",
        "Проверяю правило брандмауэра для текущего порта…": "正在检查当前端口的防火墙规则…",
        "Firewall: правило есть": "防火墙：规则已存在",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "端口 {port}/TCP 的入站 Allow 规则已存在——其他电脑可以访问。",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "没有端口 {port}/TCP 的允许规则。点击创建（需要 UAC 确认）。",
        "Firewall: проверить": "防火墙：检查",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "无法验证规则。点击重试。",
        "error: не удалось подготовить скрипт: {err}": "错误：准备脚本失败：{err}",
        "error: не удалось выполнить повышенную команду": "错误：无法执行提权命令",
        "error: пустой ответ": "错误：响应为空",
        "error: результат не записан (отменено?)": "错误：结果未写入（已取消？）",
        "Порт {port} открыт в брандмауэре.": "端口 {port} 已在防火墙中开放。",
        "Правило для порта {port}/TCP уже есть.": "端口 {port}/TCP 的规则已存在。",
        "Не удалось настроить правило:\n{result}": "设置规则失败：\n{result}",
        "Скопировано: {url}": "已复制：{url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "二维码需要 qrcode 包。\n在构建环境中安装：  uv pip install qrcode",
        "Сохранить PNG": "保存 PNG",
        "Сохранить QR": "保存二维码",
        "QR сохранён: {path}": "二维码已保存：{path}",
        "Не удалось сохранить: {err}": "保存失败：{err}",
        "Открыть": "打开",
        "Basalt Manager — сервер работает": "Basalt Manager——服务器正在运行",
        "Basalt Manager — сервер не запущен": "Basalt Manager——服务器未运行",
        "Не удалось изменить автозапуск: {err}": "更改自动启动失败：{err}",
        "запущен менеджером": "由管理器启动",
        "внешний": "外部",
        "Сервер работает на порту {port} ({who})": "服务器正在端口 {port} 上运行（{who}）",
        "Сервер не запущен": "服务器未运行",
        "Сервер запущен: {url}": "服务器已启动：{url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>Basalt 服务器的配置器和启动器。<br><br>配置：<code>{config}</code><br>密钥：<code>{key}</code><br><br>界面：PySide6 (Qt)。",
        "(по умолчанию)": "（默认）",
        "Папка models/: найдено файлов: {n}.": "models/ 文件夹：找到 {n} 个文件。",
        "Автозапуск": "自动启动",
    },
    "hi": {
        "Сервер": "सर्वर",
        "Модели": "मॉडल",
        "Движок": "इंजन",
        "Сеть": "नेटवर्क",
        "Подключение": "कनेक्शन",
        "Адреса": "पते",
        "Адрес": "पता",
        "Порт": "पोर्ट",
        "Web-порт": "वेब पोर्ट",
        "API-ключ": "API कुंजी",
        "Адрес, порт и API-ключ Basalt-сервера.": "Basalt सर्वर का पता, पोर्ट और API कुंजी।",
        "Файлы моделей, которые может отдавать сервер.": "मॉडल फ़ाइलें जिन्हें सर्वर सर्व कर सकता है।",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "सर्वर के सामान्य पैरामीटर। खेत खाली = कॉन्फ़िग में न लिखें।",
        "Доступ к серверу с других компьютеров.": "अन्य कंप्यूटरों से सर्वर तक पहुँच।",
        "необязательно": "वैकल्पिक",
        "Bearer-токен для запросов к /v1": "/v1 अनुरोधों के लिए Bearer टोकन",
        "Показать": "दिखाएँ",
        "Тема": "थीम",
        "Копировать": "कॉपी",
        "Ключ скопирован": "कुंजी कॉपी हुई",
        "Сгенерировать": "जनरेट करें",
        "Скрыть": "छिपाएँ",
        "Запустить сервер   F5": "सर्वर शुरू करें   F5",
        "Остановить   Shift+F5": "रोकें   Shift+F5",
        "Проверить API   Ctrl+P": "API जाँचें   Ctrl+P",
        "Файл модели": "मॉडल फ़ाइल",
        "Алиас": "उपनाम",
        "Контекст, токенов": "संदर्भ, टोकन",
        "+  Добавить модель": "+  मॉडल जोड़ें",
        "↻  Обновить список": "↻  सूची ताज़ा करें",
        "Пересканировать папку models/ — новые файлы появятся в списках": "models/ फ़ोल्डर पुनःस्कैन करें — नई फ़ाइलें सूचियों में दिखेंगी",
        "имя API": "API नाम",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "KV कैश क्वांटाइज़ेशन; \"डिफ़ॉल्ट\" — fp16, कुंजी कॉन्फ़िग में नहीं लिखी जाती",
        "Убрать строку": "पंक्ति हटाएँ",
        "Должна остаться хотя бы одна модель.": "कम से कम एक मॉडल बचना चाहिए।",
        "Одновременно запросов": "एक साथ अनुरोध",
        "Накопительная вероятность": "संचयी संभावना",
        "Число кандидатов": "उम्मीदवारों की संख्या",
        "Запускать эту модель при старте сервера": "सर्वर शुरू होने पर यह मॉडल चालू करें",
        "Включить или выключить все модели": "सभी मॉडल चालू या बंद करें",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "सभी मॉडल अनचेक हैं — कम से कम एक को चालू करें («मॉडल्स» टैब)।",
        "Не удалось записать конфиг запуска: {err}": "लॉन्च कॉन्फ़िग लिखा नहीं जा सका: {err}",
        "Выгрузить после простоя": "निष्क्रियता के बाद अनलोड",
        "Температура": "तापमान",
        "Резерв RAM, MiB": "RAM आरक्षण, MiB",
        "Резерв VRAM, MiB": "VRAM आरक्षण, MiB",
        "Эксперты в VRAM": "VRAM में एक्सपर्ट",
        "Потоки CPU-пула": "CPU pool थ्रेड्स",
        "N-грам таблица": "N-gram टेबल",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "सर्वर कितने अनुरोध समानांतर में संसाधित करता है। कॉन्फ़िग कुंजी: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "निष्क्रियता के N मिनट बाद मॉडल को मेमोरी से अनलोड करें (प्रारूप: 30m, 1h; 0 = अनलोड न करें)। कॉन्फ़िग कुंजी: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "उत्तरों की यादृच्छिकता: अधिक = अधिक रचनात्मक, कम = अधिक अनुमानित। कॉन्फ़िग कुंजी: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "शीर्ष टोकन्स की संचयी संभावना। कॉन्फ़िग कुंजी: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "उम्मीदवार टोकन्स की संख्या की सीमा। कॉन्फ़िग कुंजी: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "मॉडल के अतिरिक्त कितने MiB RAM आरक्षित करें। कॉन्फ़िग कुंजी: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "कितने MiB VRAM आरक्षित करें। कॉन्फ़िग कुंजी: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "MoE एक्सपर्ट कैश: auto = स्वचालित, संख्या = MiB में आकार। कॉन्फ़िग कुंजी: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "अनुरोध संसाधित करने के लिए CPU थ्रेड्स की संख्या। कॉन्फ़िग कुंजी: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "n-gram टेबल कैसे लोड करें: direct = डिस्क से, ram = मेमोरी में। कॉन्फ़िग कुंजी: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<पोर्ट>",
        "Нажми, чтобы скопировать LAN URL": "LAN URL कॉपी करने के लिए क्लिक करें",
        "QR-код веб-морды": "वेब UI QR कोड",
        "Открыть веб-морду": "वेब UI खोलें",
        "Firewall: открыть порт": "फ़ायरवॉल: पोर्ट खोलें",
        "Файл": "फ़ाइल",
        "Сохранить конфиг": "कॉन्फ़िग सहेजें",
        "Запустить сервер": "सर्वर शुरू करें",
        "Остановить сервер": "सर्वर रोकें",
        "Перезапустить сервер": "सर्वर पुनःारंभ करें",
        "Выход": "बाहर निकलें",
        "Проверить API": "API जाँचें",
        "Лог сервера": "सर्वर लॉग",
        "Вид": "दृश्य",
        "По умолчанию": "डिफ़ॉल्ट",
        "Светлая": "हल्का",
        "Тёмная": "गहरा",
        "Следовать теме оформления Windows": "Windows थीम का अनुसरण करें",
        "Настройки": "सेटिंग्स",
        "Сворачивать в трей при запуске": "शुरू होने पर ट्रे में कम करें",
        "Запускать сервер при старте приложения": "ऐप शुरू होने पर सर्वर चालू करें",
        "Перезапускать сервер при падении": "क्रैश होने पर सर्वर पुनःारंभ करें",
        "Запускать при включении ПК": "PC चालू होते ही शुरू करें",
        "Справка": "सहायता",
        "О программе": "के बारे में",
        "Язык": "भाषा",
        "Как в системе": "सिस्टम के अनुसार",
        "Следовать языку системы (сейчас: {lang})": "सिस्टम भाषा का अनुसरण करें (अभी: {lang})",
        "Порт должен быть целым числом.": "पोर्ट पूर्णांक होना चाहिए।",
        "Порт вне диапазона 1..65535.": "पोर्ट सीमा 1..65535 के बाहर है।",
        "Web-порт должен быть целым числом или пустым.": "वेब पोर्ट पूर्णांक या खाली होना चाहिए।",
        "Укажи файл модели (поле «Файл модели»).": "\"मॉडल फ़ाइल\" फ़ील्ड में मॉडल फ़ाइल बताएँ।",
        "Контекст для {model} должен быть целым числом.": "{model} का संदर्भ पूर्णांक होना चाहिए।",
        "Добавь хотя бы одну модель.": "कम से कम एक मॉडल जोड़ें।",
        "{label} должно быть числом.": "{label} संख्या होनी चाहिए।",
        "{label} вне диапазона {lo}..{hi}.": "{label} सीमा {lo}..{hi} के बाहर है।",
        "max-running (одновременно запросов)": "max-running (समवर्ती अनुरोध)",
        "expert-cache — это «auto» или целое число.": "expert-cache \"auto\" या पूर्णांक होना चाहिए।",
        "ple-io — это «direct» или «ram».": "ple-io \"direct\" या \"ram\" होना चाहिए।",
        "Ошибка конфига": "कॉन्फ़िग त्रुटि",
        "Конфиг сохранён.": "कॉन्फ़िग सहेजा गया।",
        "Запуск отменён: {msg}": "आरंभ रद्द: {msg}",
        "Сервер не запущен: {msg}": "सर्वर नहीं चला: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "पोर्ट {port} पहले से उपयोग में है — लगता है सर्वर पहले से चल रहा है।",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "API कुंजी के बिना पता 0.0.0.0 — नेटवर्क पहुँच असुरक्षित है।",
        "Без ключа": "कुंजी के बिना",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "सर्वर नेटवर्क से API कुंजी के बिना उपलब्ध होगा।\nफिर भी शुरू करें?",
        "не найден движок: {bin}": "इंजन नहीं मिला: {bin}",
        "не удалось запустить сервер: {err}": "सर्वर शुरू करने में विफल: {err}",
        "Авто-перезапуск сервера...": "सर्वर पुनःारंभ हो रहा है...",
        "Сервер запускается на порту {port}...": "सर्वर पोर्ट {port} पर शुरू हो रहा है...",
        "Сервер на порту {port} не найден.": "पोर्ट {port} पर सर्वर नहीं मिला।",
        "Остановить сервер Basalt (PID {pid})?": "Basalt सर्वर (PID {pid}) रोकें?",
        "Сервер остановлен пользователем.": "सर्वर उपयोगकर्ता द्वारा रोका गया।",
        "Сервер остановлен.": "सर्वर रुका।",
        "Сервер завершился, код {code}.": "सर्वर समाप्त, कोड {code}।",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "सर्वर क्रैश (कोड {code})। 3 सेकंड में पुनःारंभ...",
        "Сервер завершился с кодом {code}.": "सर्वर कोड {code} के साथ समाप्त।",
        "Порт занят — авто-перезапуск пропущен.": "पोर्ट व्यस्त — पुनःारंभ छोड़ा गया।",
        "[вывод сервера завершён]": "[सर्वर आउटपुट समाप्त]",
        "Очистить": "साफ़ करें",
        "Копировать всё": "सब कॉपी करें",
        "Закрыть": "बंद करें",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "(यहाँ केवल मैनेजर से शुरू किए गए सर्वर का आउटपुट दिखता है)",
        "Лог скопирован в буфер обмена.": "लॉग क्लिपबोर्ड पर कॉपी हुआ।",
        "Проверяю...": "जाँच रहा हूँ...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API ठीक: /v1/models — {ms1} ms; मॉडल: {models}; जनरेशन \"{model}\" — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API ठीक: /v1/models — {ms1} ms, लेकिन मॉडल सूची खाली है",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API: HTTP {code} — {reason}। API कुंजी और पता जाँचें।",
        "API: сервер не отвечает ({err}).": "API: सर्वर जवाब नहीं दे रहा ({err})।",
        "API: некорректный ответ сервера ({err}).": "API: सर्वर का अमान्य जवाब ({err})।",
        "Доступно только в Windows.": "केवल Windows पर उपलब्ध।",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "पोर्ट {port}/TCP का फ़ायरवॉल नियम पहले से है — खोलने की ज़रूरत नहीं।",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "फ़ायरवॉल में पोर्ट {port}/TCP खोलें?\nप्रशासक अधिकार चाहिए (UAC विंडो)।\nताकि नेटवर्क के अन्य PC सर्वर से जुड़ सकें।",
        "Firewall: проверка…": "फ़ायरवॉल: जाँच…",
        "Проверяю правило брандмауэра для текущего порта…": "वर्तमान पोर्ट के लिए फ़ायरवॉल नियम जाँचा जा रहा है…",
        "Firewall: правило есть": "फ़ायरवॉल: नियम मौजूद",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "पोर्ट {port}/TCP का इनबाउंड Allow नियम पहले से है — दूसरा PC पहुँच सकेगा।",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "पोर्ट {port}/TCP का अनुमति नियम नहीं है। बनाने के लिए क्लिक करें (UAC पुष्टि चाहिए)।",
        "Firewall: проверить": "फ़ायरवॉल: जाँचें",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "नियम जाँचा नहीं जा सका। पुनः प्रयास के लिए क्लिक करें।",
        "error: не удалось подготовить скрипт: {err}": "त्रुटि: स्क्रिप्ट तैयार करने में विफल: {err}",
        "error: не удалось выполнить повышенную команду": "त्रुटि: elevated कमांड चलाने में विफल",
        "error: пустой ответ": "त्रुटि: खाली जवाब",
        "error: результат не записан (отменено?)": "त्रुटि: परिणाम नहीं लिखा गया (रद्द?)",
        "Порт {port} открыт в брандмауэре.": "पोर्ट {port} फ़ायरवॉल में खोला गया।",
        "Правило для порта {port}/TCP уже есть.": "पोर्ट {port}/TCP का नियम पहले से है।",
        "Не удалось настроить правило:\n{result}": "नियम सेट नहीं हो सका:\n{result}",
        "Скопировано: {url}": "कॉपी हुआ: {url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "QR कोड के लिए qrcode पैकेज चाहिए।\nबिल्ड वातावरण में इंस्टॉल करें:  uv pip install qrcode",
        "Сохранить PNG": "PNG सहेजें",
        "Сохранить QR": "QR सहेजें",
        "QR сохранён: {path}": "QR सहेजा गया: {path}",
        "Не удалось сохранить: {err}": "सहेजा नहीं जा सका: {err}",
        "Открыть": "खोलें",
        "Basalt Manager — сервер работает": "Basalt Manager — सर्वर चल रहा है",
        "Basalt Manager — сервер не запущен": "Basalt Manager — सर्वर नहीं चल रहा",
        "Не удалось изменить автозапуск: {err}": "ऑटोस्टार्ट बदलने में विफल: {err}",
        "запущен менеджером": "मैनेजर द्वारा चालित",
        "внешний": "बाहरी",
        "Сервер работает на порту {port} ({who})": "सर्वर पोर्ट {port} पर चल रहा है ({who})",
        "Сервер не запущен": "सर्वर नहीं चल रहा",
        "Сервер запущен: {url}": "सर्वर चालू: {url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>Basalt सर्वर का कॉन्फ़िगुरेटर और लॉन्चर।<br><br>कॉन्फ़िग: <code>{config}</code><br>कुंजी: <code>{key}</code><br><br>इंटरफ़ेस: PySide6 (Qt)।",
        "(по умолчанию)": "(डिफ़ॉल्ट)",
        "Папка models/: найдено файлов: {n}.": "models/ फ़ोल्डर: {n} फ़ाइलें मिलीं।",
        "Автозапуск": "ऑटोस्टार्ट",
    },
    "ar": {
        "Сервер": "الخادم",
        "Модели": "النماذج",
        "Движок": "المحرك",
        "Сеть": "الشبكة",
        "Подключение": "الاتصال",
        "Адреса": "العناوين",
        "Адрес": "العنوان",
        "Порт": "المنفذ",
        "Web-порт": "منفذ الويب",
        "API-ключ": "مفتاح API",
        "Адрес, порт и API-ключ Basalt-сервера.": "عنوان ومنفذ ومفتاح API لخادم Basalt.",
        "Файлы моделей, которые может отдавать сервер.": "ملفات النماذج التي يمكن للخادم تقديمها.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "المعلمات العامة للخادم. الحقل الفارغ = لا يُكتب في التهيئة.",
        "Доступ к серверу с других компьютеров.": "الوصول إلى الخادم من أجهزة أخرى.",
        "необязательно": "اختياري",
        "Bearer-токен для запросов к /v1": "رمز Bearer لطلبات /v1",
        "Показать": "إظهار",
        "Тема": "السمة",
        "Копировать": "نسخ",
        "Ключ скопирован": "تم نسخ المفتاح",
        "Сгенерировать": "إنشاء",
        "Скрыть": "إخفاء",
        "Запустить сервер   F5": "تشغيل الخادم   F5",
        "Остановить   Shift+F5": "إيقاف   Shift+F5",
        "Проверить API   Ctrl+P": "فحص API   Ctrl+P",
        "Файл модели": "ملف النموذج",
        "Алиас": "الاسم المستعار",
        "Контекст, токенов": "السياق، عدد الرموز",
        "+  Добавить модель": "+  إضافة نموذج",
        "↻  Обновить список": "↻  تحديث القائمة",
        "Пересканировать папку models/ — новые файлы появятся в списках": "إعادة فحص مجلد models/ — ستظهر الملفات الجديدة في القوائم",
        "имя API": "اسم API",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "تكميم ذاكرة KV؛ \"الافتراضي\" هو fp16، ولا يُكتب المفتاح في التهيئة.",
        "Убрать строку": "إزالة السطر",
        "Должна остаться хотя бы одна модель.": "يجب بقاء نموذج واحد على الأقل.",
        "Одновременно запросов": "طلبات متزامنة",
        "Накопительная вероятность": "الاحتمال التراكمي",
        "Число кандидатов": "عدد المرشحين",
        "Запускать эту модель при старте сервера": "تشغيل هذا النموذج عند بدء تشغيل الخادم",
        "Включить или выключить все модели": "تفعيل أو تعطيل جميع النماذج",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "جميع النماذج غير محددة — فعّل نموذجًا واحدًا على الأقل (علامة «النماذج»).",
        "Не удалось записать конфиг запуска: {err}": "تعذّرت كتابة إعداد التشغيل: {err}",
        "Выгрузить после простоя": "التفريغ بعد الخمول",
        "Температура": "الحرارة",
        "Резерв RAM, MiB": "احتياطي RAM، MiB",
        "Резерв VRAM, MiB": "احتياطي VRAM، MiB",
        "Эксперты в VRAM": "الخبراء في VRAM",
        "Потоки CPU-пула": "خيوط مجمّع CPU",
        "N-грам таблица": "جدول n-gram",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "عدد الطلبات التي يعالجها الخادم بالتوازي. مفتاح الإعداد: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "تفريغ النموذج من الذاكرة بعد N دقائق من الخمول (الصيغة: 30m، 1h؛ 0 = عدم التفريغ). مفتاح الإعداد: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "عشوائية الإجابات: أعلى = أكثر إبداعًا، أقل = أكثر قابلية للتنبؤ. مفتاح الإعداد: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "الاحتمال التراكمي لأفضل الرموز. مفتاح الإعداد: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "حد عدد الرموز المرشحة. مفتاح الإعداد: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "كم من MiB من RAM حجز بالإضافة إلى النموذج. مفتاح الإعداد: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "كم من MiB من VRAM حجز. مفتاح الإعداد: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "تخزين مؤقت للخبراء MoE: auto = تلقائي، الرقم = الحجم بـ MiB. مفتاح الإعداد: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "عدد خيوط CPU لمعالجة الطلبات. مفتاح الإعداد: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "كيفية تحميل جدول n-gram: direct = من القرص، ram = إلى الذاكرة. مفتاح الإعداد: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<المنفذ>",
        "Нажми, чтобы скопировать LAN URL": "انقر لنسخ عنوان LAN",
        "QR-код веб-морды": "رمز QR لواجهة الويب",
        "Открыть веб-морду": "فتح واجهة الويب",
        "Firewall: открыть порт": "الجدار الناري: فتح المنفذ",
        "Файл": "ملف",
        "Сохранить конфиг": "حفظ التهيئة",
        "Запустить сервер": "تشغيل الخادم",
        "Остановить сервер": "إيقاف الخادم",
        "Перезапустить сервер": "إعادة تشغيل الخادم",
        "Выход": "خروج",
        "Проверить API": "فحص API",
        "Лог сервера": "سجل الخادم",
        "Вид": "عرض",
        "По умолчанию": "الافتراضي",
        "Светлая": "فاتح",
        "Тёмная": "داكن",
        "Следовать теме оформления Windows": "اتباع سمة Windows",
        "Настройки": "الإعدادات",
        "Сворачивать в трей при запуске": "التصغير إلى صينية النظام عند التشغيل",
        "Запускать сервер при старте приложения": "تشغيل الخادم عند بدء التطبيق",
        "Перезапускать сервер при падении": "إعادة تشغيل الخادم عند التعطل",
        "Запускать при включении ПК": "البدء عند تشغيل الكمبيوتر",
        "Справка": "مساعدة",
        "О программе": "حول",
        "Язык": "اللغة",
        "Как в системе": "مثل النظام",
        "Следовать языку системы (сейчас: {lang})": "اتباع لغة النظام (حالياً: {lang})",
        "Порт должен быть целым числом.": "يجب أن يكون المنفذ عدداً صحيحاً.",
        "Порт вне диапазона 1..65535.": "المنفذ خارج النطاق 1..65535.",
        "Web-порт должен быть целым числом или пустым.": "يجب أن يكون منفذ الويب عدداً صحيحاً أو فارغاً.",
        "Укажи файл модели (поле «Файл модели»).": "حدد ملف النموذج (حقل \"ملف النموذج\").",
        "Контекст для {model} должен быть целым числом.": "يجب أن يكون سياق {model} عدداً صحيحاً.",
        "Добавь хотя бы одну модель.": "أضف نموذجاً واحداً على الأقل.",
        "{label} должно быть числом.": "يجب أن يكون {label} رقماً.",
        "{label} вне диапазона {lo}..{hi}.": "{label} خارج النطاق {lo}..{hi}.",
        "max-running (одновременно запросов)": "max-running (الطلبات المتزامنة)",
        "expert-cache — это «auto» или целое число.": "يجب أن يكون expert-cache هو \"auto\" أو رقماً صحيحاً.",
        "ple-io — это «direct» или «ram».": "يجب أن يكون ple-io هو \"direct\" أو \"ram\".",
        "Ошибка конфига": "خطأ في التهيئة",
        "Конфиг сохранён.": "تم حفظ التهيئة.",
        "Запуск отменён: {msg}": "أُلغي التشغيل: {msg}",
        "Сервер не запущен: {msg}": "لم يعمل الخادم: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "المنفذ {port} مستخدم بالفعل — يبدو أن الخادم يعمل.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "العنوان 0.0.0.0 بدون مفتاح API — الوصول من الشبكة غير آمن.",
        "Без ключа": "بدون مفتاح",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "سيكون الخادم متاحاً من الشبكة بدون مفتاح API.\nهل تريد التشغيل على أي حال؟",
        "не найден движок: {bin}": "المحرك غير موجود: {bin}",
        "не удалось запустить сервер: {err}": "فشل تشغيل الخادم: {err}",
        "Авто-перезапуск сервера...": "إعادة تشغيل الخادم تلقائياً...",
        "Сервер запускается на порту {port}...": "يتم تشغيل الخادم على المنفذ {port}...",
        "Сервер на порту {port} не найден.": "لم يتم العثور على خادم على المنفذ {port}.",
        "Остановить сервер Basalt (PID {pid})?": "إيقاف الخادم Basalt (PID {pid})؟",
        "Сервер остановлен пользователем.": "أوقف المستخدم الخادم.",
        "Сервер остановлен.": "تم إيقاف الخادم.",
        "Сервер завершился, код {code}.": "خرج الخادم، الرمز {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "تعطل الخادم (الرمز {code}). إعادة التشغيل خلال 3 ثوانٍ...",
        "Сервер завершился с кодом {code}.": "خرج الخادم بالرمز {code}.",
        "Порт занят — авто-перезапуск пропущен.": "المنفذ مشغول — تم تخطي إعادة التشغيل التلقائي.",
        "[вывод сервера завершён]": "[انتهت مخرجات الخادم]",
        "Очистить": "مسح",
        "Копировать всё": "نسخ الكل",
        "Закрыть": "إغلاق",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "(تظهر هنا مخرجات الخادم الذي بدأه المدير فقط)",
        "Лог скопирован в буфер обмена.": "تم نسخ السجل إلى الحافظة.",
        "Проверяю...": "أفحص...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API سليم: /v1/models — {ms1} ms؛ النماذج: {models}؛ التوليد \"{model}\" — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API سليم: /v1/models — {ms1} ms، لكن قائمة النماذج فارغة",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API: HTTP {code} — {reason}. تحقق من مفتاح API والعنوان.",
        "API: сервер не отвечает ({err}).": "API: الخادم لا يستجيب ({err}).",
        "API: некорректный ответ сервера ({err}).": "API: استجابة غير صالحة من الخادم ({err}).",
        "Доступно только в Windows.": "متاح فقط على Windows.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "قاعدة الجدار الناري للمنفذ {port}/TCP موجودة بالفعل — لا حاجة لفتحها.",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "فتح المنفذ {port}/TCP في الجدار الناري؟\nمطلوب صلاحيات مسؤول (نافذة UAC).\nمطلوب ليتمكن أجهزة أخرى في الشبكة من الاتصال بالخادم.",
        "Firewall: проверка…": "الجدار الناري: فحص…",
        "Проверяю правило брандмауэра для текущего порта…": "أفحص قاعدة الجدار الناري للمنفذ الحالي…",
        "Firewall: правило есть": "الجدار الناري: القاعدة موجودة",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "قاعدة Allow واردة للمنفذ {port}/TCP موجودة — سيتمكن جهاز آخر من الوصول.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "لا توجد قاعدة سماح للمنفذ {port}/TCP. انقر للإنشاء (مطلوب تأكيد UAC).",
        "Firewall: проверить": "الجدار الناري: فحص",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "تعذر التحقق من القاعدة. انقر للمحاولة مرة أخرى.",
        "error: не удалось подготовить скрипт: {err}": "خطأ: فشل تجهيز السكربت: {err}",
        "error: не удалось выполнить повышенную команду": "خطأ: فشل تنفيذ الأمر المرتفع",
        "error: пустой ответ": "خطأ: استجابة فارغة",
        "error: результат не записан (отменено?)": "خطأ: لم تُكتب النتيجة (أُلغي؟)",
        "Порт {port} открыт в брандмауэре.": "تم فتح المنفذ {port} في الجدار الناري.",
        "Правило для порта {port}/TCP уже есть.": "قاعدة المنفذ {port}/TCP موجودة بالفعل.",
        "Не удалось настроить правило:\n{result}": "فشل إعداد القاعدة:\n{result}",
        "Скопировано: {url}": "تم النسخ: {url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "حزمة qrcode مطلوبة لرمز QR.\nثبّتها في بيئة البناء:  uv pip install qrcode",
        "Сохранить PNG": "حفظ PNG",
        "Сохранить QR": "حفظ رمز QR",
        "QR сохранён: {path}": "تم حفظ رمز QR: {path}",
        "Не удалось сохранить: {err}": "فشل الحفظ: {err}",
        "Открыть": "فتح",
        "Basalt Manager — сервер работает": "Basalt Manager — الخادم يعمل",
        "Basalt Manager — сервер не запущен": "Basalt Manager — الخادم متوقف",
        "Не удалось изменить автозапуск: {err}": "فشل تغيير التشغيل التلقائي: {err}",
        "запущен менеджером": "بدأ بواسطة المدير",
        "внешний": "خارجي",
        "Сервер работает на порту {port} ({who})": "الخادم يعمل على المنفذ {port} ({who})",
        "Сервер не запущен": "الخادم متوقف",
        "Сервер запущен: {url}": "تم تشغيل الخادم: {url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>مهيئ ومشغّل خادم Basalt.<br><br>التهيئة: <code>{config}</code><br>المفتاح: <code>{key}</code><br><br>الواجهة: PySide6 (Qt).",
        "(по умолчанию)": "(افتراضي)",
        "Папка models/: найдено файлов: {n}.": "مجلد models/: تم العثور على {n} ملفات.",
        "Автозапуск": "التشغيل التلقائي",
    },
    "fr": {
        "Сервер": "Serveur",
        "Модели": "Modèles",
        "Движок": "Moteur",
        "Сеть": "Réseau",
        "Подключение": "Connexion",
        "Адреса": "Adresses",
        "Адрес": "Adresse",
        "Порт": "Port",
        "Web-порт": "Port web",
        "API-ключ": "Clé API",
        "Адрес, порт и API-ключ Basalt-сервера.": "Adresse, port et clé API du serveur Basalt.",
        "Файлы моделей, которые может отдавать сервер.": "Fichiers de modèles que le serveur peut servir.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "Paramètres généraux du serveur. Champ vide = ne pas écrire dans la config.",
        "Доступ к серверу с других компьютеров.": "Accès au serveur depuis d'autres ordinateurs.",
        "необязательно": "facultatif",
        "Bearer-токен для запросов к /v1": "Jeton Bearer pour les requêtes /v1",
        "Показать": "Afficher",
        "Тема": "Thème",
        "Копировать": "Copier",
        "Ключ скопирован": "Clé copiée",
        "Сгенерировать": "Générer",
        "Скрыть": "Masquer",
        "Запустить сервер   F5": "Démarrer le serveur   F5",
        "Остановить   Shift+F5": "Arrêter   Shift+F5",
        "Проверить API   Ctrl+P": "Vérifier l'API   Ctrl+P",
        "Файл модели": "Fichier de modèle",
        "Алиас": "Alias",
        "Контекст, токенов": "Contexte, tokens",
        "+  Добавить модель": "+  Ajouter un modèle",
        "↻  Обновить список": "↻  Actualiser la liste",
        "Пересканировать папку models/ — новые файлы появятся в списках": "Rescanner le dossier models/ — les nouveaux fichiers apparaîtront dans les listes",
        "имя API": "nom API",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "Quantification du cache KV ; « par défaut » — fp16, la clé n'est pas écrite dans la config",
        "Убрать строку": "Supprimer la ligne",
        "Должна остаться хотя бы одна модель.": "Au moins un modèle doit rester.",
        "Одновременно запросов": "Requêtes simultanées",
        "Накопительная вероятность": "Probabilité cumulée",
        "Число кандидатов": "Nombre de candidats",
        "Запускать эту модель при старте сервера": "Démarrer ce modèle au lancement du serveur",
        "Включить или выключить все модели": "Activer ou désactiver tous les modèles",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "Tous les modèles sont décochés — activez-en au moins un (onglet « Modèles »).",
        "Не удалось записать конфиг запуска: {err}":
            "impossible d'écrire la config de lancement : {err}",
        "Выгрузить после простоя": "Décharger après inactivité",
        "Температура": "Température",
        "Резерв RAM, MiB": "Réserve RAM, MiB",
        "Резерв VRAM, MiB": "Réserve VRAM, MiB",
        "Эксперты в VRAM": "Experts en VRAM",
        "Потоки CPU-пула": "Threads du pool CPU",
        "N-грам таблица": "Table n-gram",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "Nombre de requêtes traitées en parallèle par le serveur. Clé de config : max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "Décharger le modèle de la mémoire après N minutes d'inactivité (format : 30m, 1h ; 0 = ne pas décharger). Clé de config : idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "Aléatoire des réponses : plus élevé = plus créatif, plus bas = plus prévisible. Clé de config : temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "Probabilité cumulée des meilleurs tokens. Clé de config : top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "Limite du nombre de tokens candidats. Clé de config : top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "Combien de MiB de RAM réserver en plus du modèle. Clé de config : ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "Combien de MiB de VRAM réserver. Clé de config : vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "Cache d'experts MoE : auto = automatique, nombre = taille en MiB. Clé de config : expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "Nombre de threads CPU pour le traitement des requêtes. Clé de config : pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "Comment charger la table n-gram : direct = depuis le disque, ram = en mémoire. Clé de config : ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<port>",
        "Нажми, чтобы скопировать LAN URL": "Clique pour copier l'URL LAN",
        "QR-код веб-морды": "QR code de l'interface web",
        "Открыть веб-морду": "Ouvrir l'interface web",
        "Firewall: открыть порт": "Pare-feu : ouvrir le port",
        "Файл": "Fichier",
        "Сохранить конфиг": "Enregistrer la config",
        "Запустить сервер": "Démarrer le serveur",
        "Остановить сервер": "Arrêter le serveur",
        "Перезапустить сервер": "Redémarrer le serveur",
        "Выход": "Quitter",
        "Проверить API": "Vérifier l'API",
        "Лог сервера": "Journal du serveur",
        "Вид": "Affichage",
        "По умолчанию": "Par défaut",
        "Светлая": "Clair",
        "Тёмная": "Sombre",
        "Следовать теме оформления Windows": "Suivre le thème Windows",
        "Настройки": "Paramètres",
        "Сворачивать в трей при запуске": "Réduire dans la barre des tâches au démarrage",
        "Запускать сервер при старте приложения": "Démarrer le serveur au lancement de l'appli",
        "Перезапускать сервер при падении": "Redémarrer le serveur en cas de plantage",
        "Запускать при включении ПК": "Lancer au démarrage du PC",
        "Справка": "Aide",
        "О программе": "À propos",
        "Язык": "Langue",
        "Как в системе": "Comme le système",
        "Следовать языку системы (сейчас: {lang})": "Suivre la langue du système (actuellement : {lang})",
        "Порт должен быть целым числом.": "Le port doit être un entier.",
        "Порт вне диапазона 1..65535.": "Port hors plage 1..65535.",
        "Web-порт должен быть целым числом или пустым.": "Le port web doit être un entier ou vide.",
        "Укажи файл модели (поле «Файл модели»).": "Indique un fichier de modèle (champ « Fichier de modèle »).",
        "Контекст для {model} должен быть целым числом.": "Le contexte pour {model} doit être un entier.",
        "Добавь хотя бы одну модель.": "Ajoute au moins un modèle.",
        "{label} должно быть числом.": "{label} doit être un nombre.",
        "{label} вне диапазона {lo}..{hi}.": "{label} hors plage {lo}..{hi}.",
        "max-running (одновременно запросов)": "max-running (requêtes simultanées)",
        "expert-cache — это «auto» или целое число.": "expert-cache doit être « auto » ou un entier.",
        "ple-io — это «direct» или «ram».": "ple-io doit être « direct » ou « ram ».",
        "Ошибка конфига": "Erreur de config",
        "Конфиг сохранён.": "Config enregistrée.",
        "Запуск отменён: {msg}": "Démarrage annulé : {msg}",
        "Сервер не запущен: {msg}": "Serveur non démarré : {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "Le port {port} est déjà occupé — le serveur semble déjà fonctionner.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "adresse 0.0.0.0 sans clé API — l'accès réseau est dangereux.",
        "Без ключа": "Sans clé",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "Le serveur sera accessible depuis le réseau SANS clé API.\nDémarrer quand même ?",
        "не найден движок: {bin}": "moteur introuvable : {bin}",
        "не удалось запустить сервер: {err}": "échec du démarrage du serveur : {err}",
        "Авто-перезапуск сервера...": "Redémarrage automatique du serveur...",
        "Сервер запускается на порту {port}...": "Le serveur démarre sur le port {port}...",
        "Сервер на порту {port} не найден.": "Aucun serveur trouvé sur le port {port}.",
        "Остановить сервер Basalt (PID {pid})?": "Arrêter le serveur Basalt (PID {pid}) ?",
        "Сервер остановлен пользователем.": "Serveur arrêté par l'utilisateur.",
        "Сервер остановлен.": "Serveur arrêté.",
        "Сервер завершился, код {code}.": "Le serveur s'est terminé, code {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "Le serveur a planté (code {code}). Redémarrage dans 3 s...",
        "Сервер завершился с кодом {code}.": "Le serveur s'est terminé avec le code {code}.",
        "Порт занят — авто-перезапуск пропущен.": "Port occupé — redémarrage automatique ignoré.",
        "[вывод сервера завершён]": "[sortie du serveur terminée]",
        "Очистить": "Vider",
        "Копировать всё": "Tout copier",
        "Закрыть": "Fermer",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "(seule la sortie du serveur lancé depuis le gestionnaire est visible ici)",
        "Лог скопирован в буфер обмена.": "Journal copié dans le presse-papiers.",
        "Проверяю...": "Vérification...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API OK : /v1/models — {ms1} ms ; modèles : {models} ; génération « {model} » — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API OK : /v1/models — {ms1} ms, mais la liste des modèles est vide",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API : HTTP {code} — {reason}. Vérifie la clé API et l'adresse.",
        "API: сервер не отвечает ({err}).": "API : le serveur ne répond pas ({err}).",
        "API: некорректный ответ сервера ({err}).": "API : réponse invalide du serveur ({err}).",
        "Доступно только в Windows.": "Disponible uniquement sous Windows.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "Une règle de pare-feu pour le port {port}/TCP existe déjà — inutile de l'ouvrir.",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "Ouvrir le port {port}/TCP dans le pare-feu ?\nDes droits administrateur sont requis (fenêtre UAC).\nNécessaire pour que d'autres PC du réseau puissent se connecter au serveur.",
        "Firewall: проверка…": "Pare-feu : vérification…",
        "Проверяю правило брандмауэра для текущего порта…": "Vérification de la règle de pare-feu pour le port actuel…",
        "Firewall: правило есть": "Pare-feu : règle présente",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "Une règle entrante Allow pour le port {port}/TCP existe déjà — un autre PC pourra y accéder.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "Aucune règle d'autorisation pour le port {port}/TCP. Clique pour la créer (confirmation UAC requise).",
        "Firewall: проверить": "Pare-feu : vérifier",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "Échec de la vérification de la règle. Clique pour réessayer.",
        "error: не удалось подготовить скрипт: {err}": "erreur : échec de préparation du script : {err}",
        "error: не удалось выполнить повышенную команду": "erreur : échec de l'exécution de la commande élevée",
        "error: пустой ответ": "erreur : réponse vide",
        "error: результат не записан (отменено?)": "erreur : résultat non écrit (annulé ?)",
        "Порт {port} открыт в брандмауэре.": "Port {port} ouvert dans le pare-feu.",
        "Правило для порта {port}/TCP уже есть.": "Une règle pour le port {port}/TCP existe déjà.",
        "Не удалось настроить правило:\n{result}": "Échec de la configuration de la règle :\n{result}",
        "Скопировано: {url}": "Copié : {url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "Le paquet qrcode est requis pour le QR code.\nInstalle-le dans l'environnement de build :  uv pip install qrcode",
        "Сохранить PNG": "Enregistrer PNG",
        "Сохранить QR": "Enregistrer QR",
        "QR сохранён: {path}": "QR enregistré : {path}",
        "Не удалось сохранить: {err}": "Échec de l'enregistrement : {err}",
        "Открыть": "Ouvrir",
        "Basalt Manager — сервер работает": "Basalt Manager — le serveur fonctionne",
        "Basalt Manager — сервер не запущен": "Basalt Manager — le serveur n'est pas lancé",
        "Не удалось изменить автозапуск: {err}": "Échec de la modification du démarrage automatique : {err}",
        "запущен менеджером": "lancé par le gestionnaire",
        "внешний": "externe",
        "Сервер работает на порту {port} ({who})": "Le serveur fonctionne sur le port {port} ({who})",
        "Сервер не запущен": "Le serveur n'est pas lancé",
        "Сервер запущен: {url}": "Serveur démarré : {url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>Configurateur et lanceur du serveur Basalt.<br><br>Config : <code>{config}</code><br>Clé : <code>{key}</code><br><br>Interface : PySide6 (Qt).",
        "(по умолчанию)": "(par défaut)",
        "Папка models/: найдено файлов: {n}.": "Dossier models/ : {n} fichiers trouvés.",
        "Автозапуск": "Démarrage automatique",
    },
    "pt": {
        "Сервер": "Servidor",
        "Модели": "Modelos",
        "Движок": "Motor",
        "Сеть": "Rede",
        "Подключение": "Conexão",
        "Адреса": "Endereços",
        "Адрес": "Endereço",
        "Порт": "Porta",
        "Web-порт": "Porta web",
        "API-ключ": "Chave API",
        "Адрес, порт и API-ключ Basalt-сервера.": "Endereço, porta e chave API do servidor Basalt.",
        "Файлы моделей, которые может отдавать сервер.": "Arquivos de modelos que o servidor pode servir.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "Parâmetros gerais do servidor. Campo vazio = não gravar na config.",
        "Доступ к серверу с других компьютеров.": "Acesso ao servidor a partir de outros computadores.",
        "необязательно": "opcional",
        "Bearer-токен для запросов к /v1": "Token Bearer para requisições /v1",
        "Показать": "Mostrar",
        "Тема": "Tema",
        "Копировать": "Copiar",
        "Ключ скопирован": "Chave copiada",
        "Сгенерировать": "Gerar",
        "Скрыть": "Ocultar",
        "Запустить сервер   F5": "Iniciar servidor   F5",
        "Остановить   Shift+F5": "Parar   Shift+F5",
        "Проверить API   Ctrl+P": "Verificar API   Ctrl+P",
        "Файл модели": "Arquivo de modelo",
        "Алиас": "Alias",
        "Контекст, токенов": "Contexto, tokens",
        "+  Добавить модель": "+  Adicionar modelo",
        "↻  Обновить список": "↻  Atualizar lista",
        "Пересканировать папку models/ — новые файлы появятся в списках": "Reanalisar a pasta models/ — novos arquivos aparecerão nas listas",
        "имя API": "nome da API",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "Quantização do cache KV; «padrão» — fp16, a chave não é gravada na config",
        "Убрать строку": "Remover linha",
        "Должна остаться хотя бы одна модель.": "Deve ficar pelo menos um modelo.",
        "Одновременно запросов": "Solicitações simultâneas",
        "Накопительная вероятность": "Probabilidade acumulada",
        "Число кандидатов": "Número de candidatos",
        "Запускать эту модель при старте сервера": "Iniciar este modelo ao iniciar o servidor",
        "Включить или выключить все модели": "Ativar ou desativar todos os modelos",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "Todos os modelos estão desmarcados — ative pelo menos um (aba « Modelos »).",
        "Не удалось записать конфиг запуска: {err}":
            "não foi possível gravar a config de inicialização: {err}",
        "Выгрузить после простоя": "Descarregar após inatividade",
        "Температура": "Temperatura",
        "Резерв RAM, MiB": "Reserva de RAM, MiB",
        "Резерв VRAM, MiB": "Reserva de VRAM, MiB",
        "Эксперты в VRAM": "Especialistas em VRAM",
        "Потоки CPU-пула": "Threads do pool de CPU",
        "N-грам таблица": "Tabela n-gram",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "Quantas solicitações o servidor processa em paralelo. Chave de config: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "Descarregar o modelo da memória após N minutos de inatividade (formato: 30m, 1h; 0 = não descarregar). Chave de config: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "Aleatoriedade das respostas: maior = mais criativo, menor = mais previsível. Chave de config: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "Probabilidade acumulada dos melhores tokens. Chave de config: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "Limite do número de tokens candidatos. Chave de config: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "Quantos MiB de RAM reservar além do modelo. Chave de config: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "Quantos MiB de VRAM reservar. Chave de config: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "Cache de especialistas MoE: auto = automático, número = tamanho em MiB. Chave de config: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "Número de threads de CPU para processar solicitações. Chave de config: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "Como carregar a tabela n-gram: direct = do disco, ram = na memória. Chave de config: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<porta>",
        "Нажми, чтобы скопировать LAN URL": "Clique para copiar o URL LAN",
        "QR-код веб-морды": "QR code da interface web",
        "Открыть веб-морду": "Abrir interface web",
        "Firewall: открыть порт": "Firewall: abrir porta",
        "Файл": "Arquivo",
        "Сохранить конфиг": "Salvar config",
        "Запустить сервер": "Iniciar servidor",
        "Остановить сервер": "Parar servidor",
        "Перезапустить сервер": "Reiniciar servidor",
        "Выход": "Sair",
        "Проверить API": "Verificar API",
        "Лог сервера": "Log do servidor",
        "Вид": "Ver",
        "По умолчанию": "Padrão",
        "Светлая": "Claro",
        "Тёмная": "Escuro",
        "Следовать теме оформления Windows": "Seguir o tema do Windows",
        "Настройки": "Configurações",
        "Сворачивать в трей при запуске": "Minimizar para a bandeja ao iniciar",
        "Запускать сервер при старте приложения": "Iniciar o servidor ao abrir o aplicativo",
        "Перезапускать сервер при падении": "Reiniciar o servidor se cair",
        "Запускать при включении ПК": "Iniciar quando o PC ligar",
        "Справка": "Ajuda",
        "О программе": "Sobre",
        "Язык": "Idioma",
        "Как в системе": "Como no sistema",
        "Следовать языку системы (сейчас: {lang})": "Seguir o idioma do sistema (atualmente: {lang})",
        "Порт должен быть целым числом.": "A porta deve ser um número inteiro.",
        "Порт вне диапазона 1..65535.": "Porta fora do intervalo 1..65535.",
        "Web-порт должен быть целым числом или пустым.": "A porta web deve ser um número inteiro ou vazia.",
        "Укажи файл модели (поле «Файл модели»).": "Informe um arquivo de modelo (campo «Arquivo de modelo»).",
        "Контекст для {model} должен быть целым числом.": "O contexto de {model} deve ser um número inteiro.",
        "Добавь хотя бы одну модель.": "Adicione pelo menos um modelo.",
        "{label} должно быть числом.": "{label} deve ser um número.",
        "{label} вне диапазона {lo}..{hi}.": "{label} fora do intervalo {lo}..{hi}.",
        "max-running (одновременно запросов)": "max-running (requisições simultâneas)",
        "expert-cache — это «auto» или целое число.": "expert-cache deve ser «auto» ou um número inteiro.",
        "ple-io — это «direct» или «ram».": "ple-io deve ser «direct» ou «ram».",
        "Ошибка конфига": "Erro de config",
        "Конфиг сохранён.": "Config salva.",
        "Запуск отменён: {msg}": "Iniciação cancelada: {msg}",
        "Сервер не запущен: {msg}": "Servidor não iniciado: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "A porta {port} já está em uso — o servidor parece estar rodando.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "endereço 0.0.0.0 sem chave API — o acesso pela rede é inseguro.",
        "Без ключа": "Sem chave",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "O servidor ficará acessível pela rede SEM chave API.\nMesmo assim iniciar?",
        "не найден движок: {bin}": "motor não encontrado: {bin}",
        "не удалось запустить сервер: {err}": "falha ao iniciar o servidor: {err}",
        "Авто-перезапуск сервера...": "Reiniciando o servidor automaticamente...",
        "Сервер запускается на порту {port}...": "O servidor está iniciando na porta {port}...",
        "Сервер на порту {port} не найден.": "Nenhum servidor encontrado na porta {port}.",
        "Остановить сервер Basalt (PID {pid})?": "Parar o servidor Basalt (PID {pid})?",
        "Сервер остановлен пользователем.": "Servidor parado pelo usuário.",
        "Сервер остановлен.": "Servidor parado.",
        "Сервер завершился, код {code}.": "Servidor terminou, código {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "O servidor falhou (código {code}). Reiniciando em 3 s...",
        "Сервер завершился с кодом {code}.": "O servidor terminou com código {code}.",
        "Порт занят — авто-перезапуск пропущен.": "Porta ocupada — reinício automático ignorado.",
        "[вывод сервера завершён]": "[saída do servidor encerrada]",
        "Очистить": "Limpar",
        "Копировать всё": "Copiar tudo",
        "Закрыть": "Fechar",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "(aqui aparece somente a saída do servidor iniciado pelo gerenciador)",
        "Лог скопирован в буфер обмена.": "Log copiado para a área de transferência.",
        "Проверяю...": "Verificando...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API OK: /v1/models — {ms1} ms; modelos: {models}; geração «{model}» — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API OK: /v1/models — {ms1} ms, mas a lista de modelos está vazia",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API: HTTP {code} — {reason}. Verifique a chave API e o endereço.",
        "API: сервер не отвечает ({err}).": "API: o servidor não responde ({err}).",
        "API: некорректный ответ сервера ({err}).": "API: resposta inválida do servidor ({err}).",
        "Доступно только в Windows.": "Disponível apenas no Windows.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "Já existe regra de firewall para a porta {port}/TCP — não é preciso abrir.",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "Abrir a porta {port}/TCP no firewall?\nSão necessários direitos de administrador (janela UAC).\nNecessário para que outros PCs da rede possam conectar-se ao servidor.",
        "Firewall: проверка…": "Firewall: verificando…",
        "Проверяю правило брандмауэра для текущего порта…": "Verificando a regra de firewall para a porta atual…",
        "Firewall: правило есть": "Firewall: regra existe",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "Já existe regra Allow de entrada para a porta {port}/TCP — outro PC conseguirá acessar.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "Não há regra de permissão para a porta {port}/TCP. Clique para criar (confirmação UAC necessária).",
        "Firewall: проверить": "Firewall: verificar",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "Não foi possível verificar a regra. Clique para tentar novamente.",
        "error: не удалось подготовить скрипт: {err}": "erro: falha ao preparar o script: {err}",
        "error: не удалось выполнить повышенную команду": "erro: falha ao executar o comando elevado",
        "error: пустой ответ": "erro: resposta vazia",
        "error: результат не записан (отменено?)": "erro: resultado não gravado (cancelado?)",
        "Порт {port} открыт в брандмауэре.": "Porta {port} aberta no firewall.",
        "Правило для порта {port}/TCP уже есть.": "Já existe regra para a porta {port}/TCP.",
        "Не удалось настроить правило:\n{result}": "Falha ao configurar a regra:\n{result}",
        "Скопировано: {url}": "Copiado: {url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "O pacote qrcode é necessário para o QR code.\nInstale no ambiente de build:  uv pip install qrcode",
        "Сохранить PNG": "Salvar PNG",
        "Сохранить QR": "Salvar QR",
        "QR сохранён: {path}": "QR salvo: {path}",
        "Не удалось сохранить: {err}": "Falha ao salvar: {err}",
        "Открыть": "Abrir",
        "Basalt Manager — сервер работает": "Basalt Manager — servidor em execução",
        "Basalt Manager — сервер не запущен": "Basalt Manager — servidor não iniciado",
        "Не удалось изменить автозапуск: {err}": "Falha ao alterar a inicialização automática: {err}",
        "запущен менеджером": "iniciado pelo gerenciador",
        "внешний": "externo",
        "Сервер работает на порту {port} ({who})": "O servidor está rodando na porta {port} ({who})",
        "Сервер не запущен": "Servidor não iniciado",
        "Сервер запущен: {url}": "Servidor iniciado: {url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>Configurador e lançador do servidor Basalt.<br><br>Config: <code>{config}</code><br>Chave: <code>{key}</code><br><br>Interface: PySide6 (Qt).",
        "(по умолчанию)": "(padrão)",
        "Папка models/: найдено файлов: {n}.": "Pasta models/: {n} arquivos encontrados.",
        "Автозапуск": "Inicialização automática",
    },
    "de": {
        "Сервер": "Server",
        "Модели": "Modelle",
        "Движок": "Engine",
        "Сеть": "Netzwerk",
        "Подключение": "Verbindung",
        "Адреса": "Adressen",
        "Адрес": "Adresse",
        "Порт": "Port",
        "Web-порт": "Web-Port",
        "API-ключ": "API-Schlüssel",
        "Адрес, порт и API-ключ Basalt-сервера.": "Adresse, Port und API-Schlüssel des Basalt-Servers.",
        "Файлы моделей, которые может отдавать сервер.": "Modelldateien, die der Server bereitstellen kann.",
        "Общие параметры сервера. Пустое поле = не записывать в конфиг.": "Allgemeine Server-Parameter. Leeres Feld = nicht in die Config schreiben.",
        "Доступ к серверу с других компьютеров.": "Zugriff auf den Server von anderen Computern.",
        "необязательно": "optional",
        "Bearer-токен для запросов к /v1": "Bearer-Token für /v1-Anfragen",
        "Показать": "Anzeigen",
        "Тема": "Thema",
        "Копировать": "Kopieren",
        "Ключ скопирован": "Schlüssel kopiert",
        "Сгенерировать": "Generieren",
        "Скрыть": "Verbergen",
        "Запустить сервер   F5": "Server starten   F5",
        "Остановить   Shift+F5": "Stoppen   Shift+F5",
        "Проверить API   Ctrl+P": "API prüfen   Ctrl+P",
        "Файл модели": "Modelldatei",
        "Алиас": "Alias",
        "Контекст, токенов": "Kontext, Tokens",
        "+  Добавить модель": "+  Modell hinzufügen",
        "↻  Обновить список": "↻  Liste aktualisieren",
        "Пересканировать папку models/ — новые файлы появятся в списках": "models/-Ordner neu einlesen — neue Dateien erscheinen in den Listen",
        "имя API": "API-Name",
        "Квантование KV-кэша; «по умолчанию» — fp16, ключ в конфиг не пишется": "KV-Cache-Quantisierung; „Standard“ ist fp16, der Schlüssel wird nicht in die Config geschrieben",
        "Убрать строку": "Zeile entfernen",
        "Должна остаться хотя бы одна модель.": "Es muss mindestens ein Modell übrig bleiben.",
        "Одновременно запросов": "Gleichzeitige Anfragen",
        "Накопительная вероятность": "Kumulative Wahrscheinlichkeit",
        "Число кандидатов": "Anzahl der Kandidaten",
        "Запускать эту модель при старте сервера": "Dieses Modell beim Serverstart laden",
        "Включить или выключить все модели": "Alle Modelle aktivieren oder deaktivieren",
        "Все модели сняты галочками — включи хотя бы одну (вкладка «Модели»).":
            "Alle Modelle sind abgewählt — aktiviere mindestens eines (Registerkarte « Modelle »).",
        "Не удалось записать конфиг запуска: {err}":
            "Startkonfiguration konnte nicht geschrieben werden: {err}",
        "Выгрузить после простоя": "Nach Inaktivität entladen",
        "Температура": "Temperatur",
        "Резерв RAM, MiB": "RAM-Reserve, MiB",
        "Резерв VRAM, MiB": "VRAM-Reserve, MiB",
        "Эксперты в VRAM": "Experten in VRAM",
        "Потоки CPU-пула": "CPU-Pool-Threads",
        "N-грам таблица": "N-Gram-Tabelle",
        "Сколько запросов сервер обрабатывает параллельно. Ключ конфига: max-running.":
            "Wie viele Anfragen der Server parallel verarbeitet. Config-Schlüssel: max-running.",
        "Выгрузить модель из памяти после N минут простоя (формат: 30m, 1h; 0 — не выгружать). Ключ конфига: idle-unload.":
            "Modell nach N Minuten Inaktivität aus dem Speicher entladen (Format: 30m, 1h; 0 = nie entladen). Config-Schlüssel: idle-unload.",
        "Случайность ответов: больше — креативнее, меньше — предсказуемее. Ключ конфига: temperature.":
            "Zufall der Antworten: höher = kreativer, niedriger = vorhersagbarer. Config-Schlüssel: temperature.",
        "Накопительная вероятность топовых токенов. Ключ конфига: top-p.":
            "Kumulative Wahrscheinlichkeit der Top-Tokens. Config-Schlüssel: top-p.",
        "Ограничение числа токенов-кандидатов. Ключ конфига: top-k.":
            "Begrenzung der Anzahl der Kandidaten-Tokens. Config-Schlüssel: top-k.",
        "Сколько MiB RAM зарезервировать помимо модели. Ключ конфига: ram-reserve-mib.":
            "Wie viele MiB RAM zusätzlich zum Modell reservieren. Config-Schlüssel: ram-reserve-mib.",
        "Сколько MiB VRAM зарезервировать. Ключ конфига: vram-reserve-mib.":
            "Wie viele MiB VRAM reservieren. Config-Schlüssel: vram-reserve-mib.",
        "Кэш экспертов MoE: auto — автоматически, число — объём в MiB. Ключ конфига: expert-cache.":
            "MoE-Experten-Cache: auto = automatisch, Zahl = Größe in MiB. Config-Schlüssel: expert-cache.",
        "Число потоков CPU для обработки запросов. Ключ конфига: pool-workers.":
            "Anzahl der CPU-Threads zur Verarbeitung von Anfragen. Config-Schlüssel: pool-workers.",
        "Как загружать n-грам таблицу: direct — с диска, ram — в память. Ключ конфига: ple-io.":
            "Wie die N-Gram-Tabelle geladen wird: direct = von der Festplatte, ram = in den Speicher. Config-Schlüssel: ple-io.",
        "http://127.0.0.1:<порт>": "http://127.0.0.1:<Port>",
        "Нажми, чтобы скопировать LAN URL": "Zum Kopieren der LAN-URL klicken",
        "QR-код веб-морды": "Web-UI-QR-Code",
        "Открыть веб-морду": "Web-Oberfläche öffnen",
        "Firewall: открыть порт": "Firewall: Port öffnen",
        "Файл": "Datei",
        "Сохранить конфиг": "Config speichern",
        "Запустить сервер": "Server starten",
        "Остановить сервер": "Server stoppen",
        "Перезапустить сервер": "Server neu starten",
        "Выход": "Beenden",
        "Проверить API": "API prüfen",
        "Лог сервера": "Server-Log",
        "Вид": "Ansicht",
        "По умолчанию": "Standard",
        "Светлая": "Hell",
        "Тёмная": "Dunkel",
        "Следовать теме оформления Windows": "Windows-Design folgen",
        "Настройки": "Einstellungen",
        "Сворачивать в трей при запуске": "Beim Start in den Infobereich minimieren",
        "Запускать сервер при старте приложения": "Server beim App-Start starten",
        "Перезапускать сервер при падении": "Server bei Absturz neu starten",
        "Запускать при включении ПК": "Bei PC-Start ausführen",
        "Справка": "Hilfe",
        "О программе": "Über",
        "Язык": "Sprache",
        "Как в системе": "Wie im System",
        "Следовать языку системы (сейчас: {lang})": "Systemsprache folgen (aktuell: {lang})",
        "Порт должен быть целым числом.": "Der Port muss eine ganze Zahl sein.",
        "Порт вне диапазона 1..65535.": "Port außerhalb des Bereichs 1..65535.",
        "Web-порт должен быть целым числом или пустым.": "Der Web-Port muss eine ganze Zahl oder leer sein.",
        "Укажи файл модели (поле «Файл модели»).": "Gib eine Modelldatei an (Feld „Modelldatei“).",
        "Контекст для {model} должен быть целым числом.": "Der Kontext für {model} muss eine ganze Zahl sein.",
        "Добавь хотя бы одну модель.": "Füge mindestens ein Modell hinzu.",
        "{label} должно быть числом.": "{label} muss eine Zahl sein.",
        "{label} вне диапазона {lo}..{hi}.": "{label} außerhalb des Bereichs {lo}..{hi}.",
        "max-running (одновременно запросов)": "max-running (gleichzeitige Anfragen)",
        "expert-cache — это «auto» или целое число.": "expert-cache muss „auto“ oder eine ganze Zahl sein.",
        "ple-io — это «direct» или «ram».": "ple-io muss „direct“ oder „ram“ sein.",
        "Ошибка конфига": "Config-Fehler",
        "Конфиг сохранён.": "Config gespeichert.",
        "Запуск отменён: {msg}": "Start abgebrochen: {msg}",
        "Сервер не запущен: {msg}": "Server nicht gestartet: {msg}",
        "Порт {port} уже занят — похоже, сервер уже работает.": "Port {port} ist bereits belegt — der Server scheint bereits zu laufen.",
        "адрес 0.0.0.0 без API-ключа — доступ из сети небезопасен.": "Adresse 0.0.0.0 ohne API-Schlüssel — Netzwerkzugriff ist unsicher.",
        "Без ключа": "Ohne Schlüssel",
        "Сервер будет доступен из сети БЕЗ API-ключа.\nВсё равно запустить?": "Der Server ist ohne API-Schlüssel über das Netzwerk erreichbar.\nTrotzdem starten?",
        "не найден движок: {bin}": "Engine nicht gefunden: {bin}",
        "не удалось запустить сервер: {err}": "Server starten fehlgeschlagen: {err}",
        "Авто-перезапуск сервера...": "Server wird automatisch neu gestartet...",
        "Сервер запускается на порту {port}...": "Der Server startet auf Port {port}...",
        "Сервер на порту {port} не найден.": "Kein Server auf Port {port} gefunden.",
        "Остановить сервер Basalt (PID {pid})?": "Basalt-Server (PID {pid}) stoppen?",
        "Сервер остановлен пользователем.": "Server vom Benutzer gestoppt.",
        "Сервер остановлен.": "Server gestoppt.",
        "Сервер завершился, код {code}.": "Server beendet, Code {code}.",
        "Сервер упал (код {code}). Перезапуск через 3 с...": "Server abgestürzt (Code {code}). Neustart in 3 s...",
        "Сервер завершился с кодом {code}.": "Server mit Code {code} beendet.",
        "Порт занят — авто-перезапуск пропущен.": "Port belegt — Auto-Neustart übersprungen.",
        "[вывод сервера завершён]": "[Serverausgabe beendet]",
        "Очистить": "Leeren",
        "Копировать всё": "Alles kopieren",
        "Закрыть": "Schließen",
        "(здесь виден вывод только сервера, запущенного из менеджера)": "(hier wird nur die Ausgabe des vom Manager gestarteten Servers angezeigt)",
        "Лог скопирован в буфер обмена.": "Log in die Zwischenablage kopiert.",
        "Проверяю...": "Prüfe...",
        "API OK: /v1/models — {ms1} мс; модели: {models}; генерация «{model}» — {ms2} мс": "API OK: /v1/models — {ms1} ms; Modelle: {models}; Generierung „{model}“ — {ms2} ms",
        "API OK: /v1/models — {ms1} мс, но список моделей пуст": "API OK: /v1/models — {ms1} ms, aber die Modellliste ist leer",
        "API: HTTP {code} — {reason}. Проверь API-ключ и адрес.": "API: HTTP {code} — {reason}. API-Schlüssel und Adresse prüfen.",
        "API: сервер не отвечает ({err}).": "API: Server antwortet nicht ({err}).",
        "API: некорректный ответ сервера ({err}).": "API: ungültige Serverantwort ({err}).",
        "Доступно только в Windows.": "Nur unter Windows verfügbar.",
        "Правило брандмауэра для порта {port}/TCP уже есть — открывать не нужно.": "Eine Firewall-Regel für Port {port}/TCP ist bereits vorhanden — Öffnen nicht nötig.",
        "Открыть порт {port}/TCP в брандмауэре?\nПотребуются права администратора (окно UAC).\nНужно, чтобы другие ПК сети могли подключиться к серверу.": "Port {port}/TCP in der Firewall öffnen?\nAdministratorrechte erforderlich (UAC-Fenster).\nNötig, damit andere PCs im Netzwerk den Server erreichen können.",
        "Firewall: проверка…": "Firewall: Prüfung…",
        "Проверяю правило брандмауэра для текущего порта…": "Firewall-Regel für den aktuellen Port wird geprüft…",
        "Firewall: правило есть": "Firewall: Regel vorhanden",
        "Входящее правило Allow для порта {port}/TCP уже есть — другой ПК сможет достучаться.": "Eine eingehende Allow-Regel für Port {port}/TCP ist bereits vorhanden — ein anderer PC kann zugreifen.",
        "Разрешающего правила для порта {port}/TCP нет. Нажми, чтобы создать (понадобится подтверждение UAC).": "Keine Zulassungsregel für Port {port}/TCP. Klicken zum Erstellen (UAC-Bestätigung nötig).",
        "Firewall: проверить": "Firewall: prüfen",
        "Проверить правило не удалось. Нажми, чтобы попробовать снова.": "Regel konnte nicht geprüft werden. Klicken für einen neuen Versuch.",
        "error: не удалось подготовить скрипт: {err}": "Fehler: Skript konnte nicht vorbereitet werden: {err}",
        "error: не удалось выполнить повышенную команду": "Fehler: Elevierter Befehl konnte nicht ausgeführt werden",
        "error: пустой ответ": "Fehler: leere Antwort",
        "error: результат не записан (отменено?)": "Fehler: Ergebnis nicht geschrieben (abgebrochen?)",
        "Порт {port} открыт в брандмауэре.": "Port {port} in der Firewall geöffnet.",
        "Правило для порта {port}/TCP уже есть.": "Regel für Port {port}/TCP ist bereits vorhanden.",
        "Не удалось настроить правило:\n{result}": "Regel konnte nicht eingerichtet werden:\n{result}",
        "Скопировано: {url}": "Kopiert: {url}",
        "Для QR-кода нужен пакет qrcode.\nУстанови в сборочное окружение:  uv pip install qrcode": "Für den QR-Code wird das qrcode-Paket benötigt.\nIm Build-Umfeld installieren:  uv pip install qrcode",
        "Сохранить PNG": "PNG speichern",
        "Сохранить QR": "QR speichern",
        "QR сохранён: {path}": "QR gespeichert: {path}",
        "Не удалось сохранить: {err}": "Speichern fehlgeschlagen: {err}",
        "Открыть": "Öffnen",
        "Basalt Manager — сервер работает": "Basalt Manager — Server läuft",
        "Basalt Manager — сервер не запущен": "Basalt Manager — Server läuft nicht",
        "Не удалось изменить автозапуск: {err}": "Autostart ändern fehlgeschlagen: {err}",
        "запущен менеджером": "vom Manager gestartet",
        "внешний": "extern",
        "Сервер работает на порту {port} ({who})": "Server läuft auf Port {port} ({who})",
        "Сервер не запущен": "Server läuft nicht",
        "Сервер запущен: {url}": "Server gestartet: {url}",
        "<b>Basalt Manager</b> v{ver}<br>Конфигуратор и лаунчер сервера Basalt.<br><br>Конфиг: <code>{config}</code><br>Ключ: <code>{key}</code><br><br>Интерфейс: PySide6 (Qt).": "<b>Basalt Manager</b> v{ver}<br>Configurator und Launcher für den Basalt-Server.<br><br>Config: <code>{config}</code><br>Schlüssel: <code>{key}</code><br><br>Benutzeroberfläche: PySide6 (Qt).",
        "(по умолчанию)": "(Standard)",
        "Папка models/: найдено файлов: {n}.": "models/-Ordner: {n} Dateien gefunden.",
        "Автозапуск": "Autostart",
    },
}

# ---------- локализация: хелперы ----------
# Исходник интерфейса — русский; _LANG — активный код языка ('ru' = исходник).
_LANG = "ru"


def set_language(code: str) -> None:
    """Активировать язык интерфейса (код из LANG_NAMES; неизвестный игнорируется)."""
    global _LANG
    if code in LANG_NAMES:
        _LANG = code


def detect_language() -> str:
    """Язык системы по списку локалей Qt; если ни один не поддерживается — en."""
    names: list[str] = []
    try:
        names = [str(x) for x in QLocale().uiLanguages()]
    except Exception:                                    # noqa: BLE001
        pass
    try:
        names.append(QLocale.system().name())
    except Exception:                                    # noqa: BLE001
        pass
    for name in names:
        base = name.replace("-", "_").split("_")[0].split("-")[0].lower()
        if base in LANG_NAMES:
            return base
    return "en"


def _(text: str, /, **fmt) -> str:
    """Перевести строку на активный язык; неизвестную — вернуть как есть.

    fmt подставляет {плейсхолдеры} как в исходнике, так и в переводе.
    """
    s = TR.get(_LANG, {}).get(text, text)
    if fmt:
        try:
            s = s.format(**fmt)
        except (KeyError, IndexError, ValueError):
            pass
    return s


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
        if code == _LANG:
            self._retint_lang_menu()
            return
        set_language(code)
        self._apply_rtl()
        self._retint_menu()
        self._rebuild_central()
        self._retint_lang_menu()

    def _apply_rtl(self) -> None:
        """Направление письма: справа-налево только для арабского."""
        self.setLayoutDirection(Qt.RightToLeft if _LANG == "ar" else Qt.LeftToRight)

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