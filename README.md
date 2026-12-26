<div align="center">

# Basalt Manager

**A modern desktop control panel for the [Basalt] local LLM server.**

Configure models, networking and engine parameters, start / stop the server and share
the web UI — all from a single window.

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat&logo=python&logoColor=white)
![Qt](https://img.shields.io/badge/GUI-PySide6-41CD52?style=flat&logo=qt&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6?style=flat&logo=windows&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green?style=flat)

<img src="docs/server-dark.png" alt="Basalt Manager — Server section (dark theme)" width="820">

</div>

---

## What is this?

**Basalt** is a local LLM inference server that exposes an OpenAI-compatible HTTP API.
**Basalt Manager** is its graphical companion: instead of hand-editing JSON config files
and running the engine from a terminal, you get a clean, single-window dashboard that
reads and writes the server's configuration, launches and stops it, and exposes the
web UI to your network.

The manager is a single self-contained Windows executable built with **PySide6 (Qt 6)**.

## Features

### Server
- Bind address (`127.0.0.1` for local-only, `0.0.0.0` for the whole network) and port.
- Optional separate web-UI port.
- API key: generate, reveal, copy — stored alongside the server, never in the config.
- Live status bar, one-click **Check API** and server log viewer.

### Models
- Manage any number of model files the server can serve.
- Per model: alias, GPU index, KV-cache quantization
  (`fp16`, `int8`, `nvfp4`, `k8v4`, `k8v5`), context length.
- Enable / disable a model without deleting it, pick which model auto-starts.

### Engine
- Tunable inference parameters (temperature, top-k / candidate count,
  cumulative-probability / top-p, and more) with inline descriptions.

### Network
- Shows local and LAN addresses with one-click copy.
- Checks and opens the Windows Firewall rule for the active port (color-coded button).
- **QR code** for the web UI with the API key embedded — scan on a phone and you're in.

### Quality of life
- Start / stop / restart the server with smart buttons, auto-restart and tray integration.
- Minimize-to-tray on start, optional launch at Windows boot.
- Auto-save with a rolling backup before every change; settings lock while the server runs.
- Dark / light / follow-Windows themes.
- Interface localized to 9 languages with automatic system detection.
- Single-instance enforcement, inline error highlighting, non-intrusive toasts.

## Screenshots

| Server | Models |
|---|---|
| <img src="docs/server-dark.png" width="440"> | <img src="docs/models.png" width="440"> |

| Engine | Network |
|---|---|
| <img src="docs/engine.png" width="440"> | <img src="docs/network.png" width="440"> |

Light theme:

<img src="docs/server-light.png" width="440">

## Installation

Basalt Manager is designed to live **inside your Basalt installation folder**: it reads
`basalt_config.json`, `models\` and `bin\basalt.exe` from the directory it is placed in.

1. Download `basalt-manager.exe` (from [Releases], or build it yourself — see below).
2. Copy it into your Basalt folder, e.g. `D:\AI\Basalt 0.10.0\`.
3. Double-click it. That's it.

> The manager never modifies your server while it is running — settings are locked until
> you stop the server, and every save keeps a `basalt_config.json.pre-manager` backup.

## Building from source

**Requirements:** Windows, Python 3.10+ (tested on 3.13), and the packages below.

```bash
pip install -r requirements.txt
```

Build the single-file executable:

```bash
pyinstaller --onefile --windowed --name basalt-manager \
  --icon basalt_manager.ico --add-data "basalt_manager.ico;." \
  --hidden-import qrcode.constants \
  basalt_manager.py
```

The result is `dist\basalt-manager.exe`. Copy it into your Basalt folder (see above).

### Running from source (development)

```bash
python basalt_manager.py
```

Because the script resolves server files relative to its own location, run a copy that
sits inside the Basalt folder, or build the executable and place it there.

## Configuration files

All of these live next to the manager (i.e. in your Basalt folder):

| File | Purpose |
|---|---|
| `basalt_config.json` | Server configuration (edited by the manager) |
| `basalt_config.json.pre-manager` | Rolling backup taken before each save |
| `basalt-api-key.txt` | The server's API key |
| `basalt_manager.json` | Manager preferences (theme, language, window) |

## Keyboard shortcuts

| Action | Shortcut |
|---|---|
| Start server | `F5` |
| Stop server | `Shift+F5` |
| Restart server | `Ctrl+F5` |
| Save config | `Ctrl+S` |
| Check API | `Ctrl+P` |
| Server log | `Ctrl+L` |
| Copy LAN URL | `Ctrl+Shift+C` |
| Web-UI QR code | `Ctrl+Shift+Q` |
| Open firewall port | `Ctrl+Shift+F` |
| Quit | `Ctrl+Q` |

## License

Released under the [MIT License](LICENSE).

[Basalt]: #
[Releases]: #
