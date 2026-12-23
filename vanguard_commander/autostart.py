# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Mit dem Rechner starten – nur für den angemeldeten Benutzer, ohne Administratorrechte.

* Windows: Eintrag unter HKEY_CURRENT_USER\\…\\Run (sichtbar im Task-Manager → Autostart)
* macOS:   ~/Library/LaunchAgents
* Linux:   ~/.config/autostart
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

NAME = "VanguardCommander"
FLAG = "--autostart"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def command() -> list[str]:
    """So startet sich das Programm selbst: die fertige .exe/App oder Python mit dem Paket."""
    if getattr(sys, "frozen", False):
        return [os.environ.get("APPIMAGE") or sys.executable, FLAG]
    exe = Path(sys.executable)
    if sys.platform.startswith("win") and exe.name.lower() == "python.exe" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")                 # ohne schwarzes Fenster
    return [str(exe), str(Path(__file__).resolve().parent.parent / "run_commander.py"), FLAG]


def start_again() -> None:
    """Das Programm noch einmal starten (nach dem Beenden, z. B. für eine neue Sprache)."""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")      # die neue exe entpackt sich selbst
    subprocess.Popen([a for a in command() if a != FLAG], env=env, close_fds=True,  # noqa: S603
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _win_quote(args: list[str]) -> str:
    return " ".join(f'"{a}"' if a != FLAG else a for a in args)


def _desktop_quote(a: str) -> str:
    esc = a.replace("\\", "\\\\\\\\").replace('"', '\\\\"').replace("`", "\\\\`").replace("$", "\\\\$").replace("%", "%%")
    return f'"{esc}"'


def _file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / "de.lunacentauri.vanguardcommander.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / f"{NAME}.desktop"


def _content() -> str:
    if sys.platform == "darwin":
        from xml.sax.saxutils import escape
        args = "".join(f"<string>{escape(a)}</string>" for a in command())
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict><key>Label</key>'
                f"<string>de.lunacentauri.vanguardcommander</string><key>ProgramArguments</key><array>{args}</array>"
                "<key>RunAtLoad</key><true/></dict></plist>\n")
    return ("[Desktop Entry]\nType=Application\nName=Vanguard Commander\n"
            f"Exec={' '.join(_desktop_quote(a) for a in command())}\nTerminal=false\n")


def current() -> str:
    """Eingetragener Befehl oder '' (aus)."""
    if sys.platform.startswith("win"):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
                return str(winreg.QueryValueEx(key, NAME)[0])
        except OSError:
            return ""
    try:
        return _file().read_text(encoding="utf-8")
    except OSError:
        return ""


def is_enabled() -> bool:
    return bool(current())


def enable() -> None:
    if sys.platform.startswith("win"):
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, _win_quote(command()))
        return
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(_content(), encoding="utf-8")


def disable() -> None:
    if sys.platform.startswith("win"):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, NAME)
        except FileNotFoundError:
            pass
        return
    _file().unlink(missing_ok=True)


def refresh() -> bool:
    """Programm verschoben oder neu gebaut? Den Eintrag auf den jetzigen Ort umstellen (nur, wenn er an ist)."""
    if not is_enabled():
        return False
    want = _win_quote(command()) if sys.platform.startswith("win") else _content()
    if current() == want:
        return False
    enable()
    return True
