# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Überwachung ohne Qt: Messwerte abfragen, Warnungen ableiten und jede nur einmal melden."""

from __future__ import annotations

import re
import time

from .i18n import tr
from .serverinfo import DOCKER_PATH, STATUS_CMD, container_state, cpu_percent, parse_status

REMIND_S = 24 * 3600               # solange ein Problem bleibt: höchstens einmal am Tag erinnern
OFFLINE_CHECKS = 2                 # erst nach zwei Fehlversuchen in Folge melden (kurzer Aussetzer, Neustart)
_SKIP_FS = ("/dev/sr", "tmpfs", "devtmpfs", "squashfs", "overlay", "udev", "none", "shm", "efivarfs")

# Nur lesend und ohne root. Der Container-Teil ist leer, wenn Docker fehlt oder dieser Benutzer es nicht benutzen darf.
MONITOR_CMD = (STATUS_CMD + "; echo VCDISKS; df -P 2>/dev/null; echo VCINODES; df -Pi 2>/dev/null; echo VCDOCKER; " + DOCKER_PATH +
               "docker ps -a --format '{{.Names}}\\t{{.State}}\\t{{.Status}}' 2>/dev/null; true")


def parse(out: str, prev: dict | None = None) -> dict:
    head, _, rest = out.partition("VCDISKS")
    disks, _, rest = rest.partition("VCINODES")
    inodes, _, docker = rest.partition("VCDOCKER")
    st = parse_status(head)
    res = {"status": st, "cpu": cpu_percent(prev, st), "disks": _df(disks), "inodes": _df(inodes), "containers": []}
    if "mem_total_kb" in st and "mem_avail_kb" in st:
        res["ram"] = 100.0 * (st["mem_total_kb"] - st["mem_avail_kb"]) / max(1, st["mem_total_kb"])
    for line in docker.splitlines():
        cut = line.split("\t")
        if len(cut) == 3:
            res["containers"].append({"name": cut[0], "state": cut[1], "status": cut[2]})
    return res


def _df(text: str) -> dict[str, int]:
    """Einhängepunkt → Belegung in Prozent; dasselbe Laufwerk nur einmal."""
    out, seen = {}, set()
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+(\d+)\s+(\d+)\s+(-?\d+)\s+(\d+)%\s+(/.*)$", line)
        if not m or m[1].startswith(_SKIP_FS) or m[1] in seen or int(m[2]) == 0 or m[6].startswith(("/boot/efi", "/snap/")):
            continue
        if m[1].startswith("/dev/loop"):
            continue
        seen.add(m[1])
        out[m[6]] = int(m[5])
    return out


def problems(sample: dict, disk_warn: int = 90) -> dict[str, tuple[str, bool]]:
    """Schlüssel → (Text, dringend) für alles, was gerade nicht stimmt."""
    out: dict[str, tuple[str, bool]] = {}
    for mount, pct in sample["disks"].items():
        if pct >= disk_warn:
            out[f"disk:{mount}"] = (tr("Laufwerk {0} ist zu {1} % voll", mount, pct), pct >= 97)
    for mount, pct in sample["inodes"].items():
        if pct >= max(disk_warn, 90):
            out[f"inode:{mount}"] = (tr("Laufwerk {0}: {1} % der möglichen Dateien belegt (Inodes)", mount, pct), pct >= 97)
    for c in sample["containers"]:
        text, level = container_state(c)
        old = c["state"] == "exited" and re.search(r"\b(days?|weeks?|months?|years?) ago", c["status"])
        if level == "crit" and not old:                # seit Tagen beendet: kein Absturz, sondern vergessen
            out[f"container:{c['name']}"] = (tr("Container „{0}“: {1}", c["name"], text), True)
    return out


class Alerts:
    """Merkt sich je Server, was schon gemeldet ist. ``update`` liefert nur Neues, Erinnerungen und Erledigtes."""

    def __init__(self, seen: dict | None = None):
        self.seen: dict[str, dict[str, float]] = {k: dict(v) for k, v in (seen or {}).items() if isinstance(v, dict)}
        self.text: dict[str, dict[str, tuple[str, bool]]] = {}
        self._offline: dict[str, int] = {}

    def update(self, server: str, found: dict[str, tuple[str, bool]], prefix: tuple[str, ...] = ("",),
               now: float | None = None) -> tuple[list[tuple[str, bool]], list[str]]:
        """``prefix``: nur Schlüssel mit diesem Anfang gelten als geprüft (ohne Verbindung sagt das Fehlen einer
        Plattenwarnung nichts). Rückgabe: (neue Meldungen, erledigte Schlüssel)."""
        now = time.time() if now is None else now
        known, texts = self.seen.setdefault(server, {}), self.text.setdefault(server, {})
        fresh = []
        for key, item in found.items():
            if key not in known or now - known[key] >= REMIND_S:
                known[key] = now
                fresh.append(item)
            texts[key] = item
        gone = [k for k in known if k not in found and k.startswith(prefix)]
        for k in gone:
            known.pop(k, None)
            texts.pop(k, None)
        for k in [k for k in texts if k not in found and k.startswith(prefix)]:
            texts.pop(k)
        return fresh, gone

    def reachable(self, server: str, ok: bool, now: float | None = None) -> tuple[list[tuple[str, bool]], list[str]]:
        self._offline[server] = 0 if ok else self._offline.get(server, 0) + 1
        found = {"offline": (tr("nicht erreichbar"), True)} if self._offline[server] >= OFFLINE_CHECKS else {}
        if not ok and not found:
            return [], []
        return self.update(server, found, ("offline",), now)

    def open(self, server: str) -> list[tuple[str, bool]]:
        return list(self.text.get(server, {}).values())

    def forget(self, server: str) -> None:
        for d in (self.seen, self.text, self._offline):
            d.pop(server, None)


def overdue(last_ok: float, days: int, now: float | None = None) -> int:
    """Tage seit der letzten fertigen Sicherung, wenn das zu lange her ist – sonst 0."""
    if days <= 0 or last_ok <= 0:
        return 0
    age = int(((time.time() if now is None else now) - last_ok) // 86400)
    return age if age >= days else 0
