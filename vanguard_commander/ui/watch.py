# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Wächter: Server im Hintergrund überwachen, Verlauf aufzeichnen, Tresor nach einer Pause sperren."""

from __future__ import annotations

import json
import logging
import sys
import time

from PyQt6.QtCore import QEvent, QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication

from ..history import History
from ..i18n import tr
from ..monitor import MONITOR_CMD, Alerts, overdue, parse, problems
from .. import paths
from .workers import error_text

CHECK_S = 5 * 60
_LOG = logging.getLogger("vanguard.watch")


class Watcher(QObject):
    """Alle fünf Minuten: Platte, Container, Erreichbarkeit – für den verbundenen Server und alle, bei denen im Profil
    „überwachen“ eingeschaltet ist. Gemeldet wird jedes Problem einmal, danach höchstens täglich."""

    changed = pyqtSignal()

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.history = History()
        self._file = paths.config_dir() / "warnungen.json"
        self.alerts = Alerts(self._load())
        self._prev: dict[str, dict] = {}
        self._busy: set[str] = set()
        self._asked: dict[str, float] = {}
        self.last: dict[str, float] = {}              # Server → Zeitpunkt der letzten gelungenen Messung
        self.timer = QTimer(self)
        self.timer.setInterval(60 * 1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self._due = 0.0

    def _load(self) -> dict:
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            return {str(s): {str(k): float(t) for k, t in v.items()} for s, v in raw.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def _save(self) -> None:
        try:
            paths.write_private(self._file, json.dumps({k: v for k, v in self.alerts.seen.items() if v}).encode("utf-8"))
        except OSError:
            pass

    # ------------------------------------------------------------------ Takt
    @property
    def on(self) -> bool:
        return bool(self.main.config.data.get("alerts", True))

    def watched(self) -> list[str]:
        return [n for n, p in self.main.config.profiles.items() if p.get("watch")]

    def tick(self, now: bool = False) -> None:
        if not self.on or not now and time.time() < self._due:
            return
        self._due = time.time() + CHECK_S
        links = self.main.sync_tab.links
        names = self.watched()
        cur = self.main.current_profile_name()
        if self.main.backend is not None and cur not in names:
            names.append(cur)
        for name in names:
            b = links.backend(name)
            if b is not None:
                self._asked.pop(name, None)
                self.check(name, b)
                continue
            first = self._asked.setdefault(name, time.time())
            links.want(name)
            # erst wenn der Versuch gelaufen ist und der Server wirklich nicht antwortet (nicht: Passwort fehlt)
            if time.time() - first >= CHECK_S - 5 and links.state(name) == "offline":
                self._report(name, self.alerts.reachable(name, False))
        self._backups()

    def link_changed(self, name: str) -> None:
        """Eine Hintergrund-Verbindung steht: gleich messen statt bis zum nächsten Takt zu warten."""
        if self.on and name in self._asked and (b := self.main.sync_tab.links.backend(name)) is not None:
            self._asked.pop(name, None)
            self.check(name, b)

    def check(self, name: str, backend) -> None:
        if name in self._busy:
            return
        self._busy.add(name)

        def ok(res):
            self._busy.discard(name)
            if not res.out.strip():
                return
            sample = parse(res.out, self._prev.get(name))
            self._prev[name] = sample["status"]
            self.last[name] = time.time()
            if not self.main.backend or name != self.main.current_profile_name():     # sonst misst das Hauptfenster selbst
                self.record(name, sample["status"], sample["cpu"])
            self._report(name, self.alerts.reachable(name, True))
            if sample["disks"] or sample["containers"]:
                self._report(name, self.alerts.update(name, problems(sample, self.main.config.data["disk_warn_pct"]),
                                                      ("disk:", "inode:", "container:")))
            self.changed.emit()

        def fail(exc):
            self._busy.discard(name)
            _LOG.info("Monitor %s: %s", name, error_text(exc))

        self.main.tasks.run(backend.exec, MONITOR_CMD, timeout=60, quiet=True, on_ok=ok, on_fail=fail)

    def record(self, name: str, st: dict, cpu: float | None) -> None:
        ram = 100.0 * (st["mem_total_kb"] - st["mem_avail_kb"]) / max(1, st["mem_total_kb"]) \
            if "mem_total_kb" in st and "mem_avail_kb" in st else None
        try:
            self.history.add(name, cpu=cpu, ram=ram, disk=st.get("disk_pct"), load=st.get("load1"))
        except Exception as exc:  # noqa: BLE001 – Platte voll o. ä.: der Verlauf ist entbehrlich
            _LOG.warning("Verlauf nicht gespeichert: %s", exc)

    def _backups(self) -> None:
        days = self.main.config.data.get("backup_warn_days", 7)
        tab = self.main.sync_tab
        found = {}
        for p in tab.pairs():
            if p.get("kind") == "backup" and not p.get("paused"):
                late = overdue(tab._backup_ok(p), days)
                if late:
                    found[f"backup:{p['id']}"] = (tr("Die Sicherung „{0}“ ist seit {1} Tagen nicht mehr gelaufen", p["name"], late), True)
        self._report("", self.alerts.update("", found, ("backup:",)))

    def _report(self, name: str, res) -> None:
        fresh, gone = res
        for text, urgent in fresh:
            line = f"{name}: {text}" if name else text
            self.main.log(f"⚠️ {line}", error=True)
            self.main.notify(tr("Warnung"), line, urgent=urgent, target=self.main.server_tab)
        if gone:
            self.main.log(tr("{0}: wieder in Ordnung ({1})", name or tr("Sicherungen"),
                             ", ".join(sorted(self._word(k) for k in gone))))
        if fresh or gone:
            self._save()
            self.changed.emit()

    @staticmethod
    def _word(key: str) -> str:
        kind, _, what = key.partition(":")
        return {"offline": tr("erreichbar"), "disk": tr("Laufwerk {0}", what), "inode": tr("Laufwerk {0}", what),
                "container": tr("Container {0}", what), "backup": tr("Sicherung")}.get(kind, key)

    def open_problems(self) -> list[tuple[str, str, bool]]:
        """[(Server, Text, dringend)]"""
        return [(s, t, u) for s in list(self.alerts.text) for t, u in self.alerts.open(s)]

    def profiles_changed(self, renames: list[tuple[str, str]], deleted: list[str]) -> None:
        for old, new in renames:
            self.history.rename(old, new)
            self.alerts.forget(old)
        for name in deleted:
            self.alerts.forget(name)
            self.history.remove(name)
        for name in [n for n in self.alerts.seen if n and n not in self.main.config.profiles]:
            self.alerts.forget(name)
        self._save()
        self.changed.emit()

    def shutdown(self) -> None:
        self.timer.stop()
        self.history.close()


class VaultGuard(QObject):
    """Sperrt den Tresor nach einer Pause ohne Tastatur und Maus im Commander oder mit der Windows-Sperre."""

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self._last = time.monotonic()
        self._registered = False
        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.setInterval(15 * 1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def eventFilter(self, _obj, ev):
        if ev.type() in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.MouseMove):
            self._last = time.monotonic()
        return False

    def tick(self) -> None:
        minutes = self.main.config.data.get("vault_lock_min", 0)
        if minutes and time.monotonic() - self._last >= minutes * 60:
            self.lock(tr("Der Tresor wurde nach {0} Minuten Pause gesperrt.", minutes))

    def lock(self, text: str) -> None:
        m = self.main
        if not m.vault.is_unlocked and not m._session_secrets:
            return
        m.vault.lock()
        m._session_secrets.clear()
        m.log(text)

    # ------------------------------------------------------------------ Windows: Sperrbildschirm
    def register(self) -> None:
        if self._registered or not sys.platform.startswith("win"):
            return
        try:
            import ctypes
            from ctypes import wintypes
            fn = ctypes.windll.wtsapi32.WTSRegisterSessionNotification
            fn.argtypes, fn.restype = [wintypes.HWND, wintypes.DWORD], wintypes.BOOL
            self._registered = bool(fn(int(self.main.winId()), 0))
        except (AttributeError, OSError):
            pass

    def native(self, event_type, message) -> None:
        """Aus MainWindow.nativeEvent: WM_WTSSESSION_CHANGE mit WTS_SESSION_LOCK."""
        if not self._registered or bytes(event_type) != b"windows_generic_MSG":
            return
        from ctypes import wintypes
        msg = wintypes.MSG.from_address(int(message))
        if msg.message == 0x02B1 and msg.wParam == 0x7 and self.main.config.data.get("vault_lock_screen"):
            QTimer.singleShot(0, lambda: self.lock(tr("Der Tresor wurde mit dem Windows-Bildschirm gesperrt.")))
