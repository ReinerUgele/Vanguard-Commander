# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Verlauf von CPU, Speicher, Platte und Last: Minutenwerte in einer kleinen SQLite-Datei auf diesem PC.

Aufgezeichnet wird, solange der Commander läuft und mit dem Server verbunden ist – auf dem Server wird nichts installiert.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from . import paths

KEEP_S = 35 * 86400
FIELDS = ("cpu", "ram", "disk", "load")


class History:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.config_dir() / "verlauf.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.db = self._open()
        except sqlite3.DatabaseError:                 # beschädigt: Verlauf ist entbehrlich, neu anfangen
            try:
                self.path.replace(self.path.with_name("verlauf.defekt.sqlite"))
                self.db = self._open()
            except (OSError, sqlite3.DatabaseError):  # gesperrt oder kein Platz: diesmal nur im Arbeitsspeicher
                self.path = Path(":memory:")
                self.db = self._open()
        self._minute: dict[str, tuple[int, list[dict]]] = {}
        self._tidied = 0.0

    def _open(self):
        db = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS samples (server TEXT, ts INTEGER, cpu REAL, ram REAL, disk REAL, load REAL, "
                       "PRIMARY KEY (server, ts)) WITHOUT ROWID")
            db.commit()
        except sqlite3.Error:
            db.close()                                # sonst bleibt die Datei unter Windows gesperrt
            raise
        return db

    def add(self, server: str, now: float | None = None, **values: float | None) -> None:
        """Messwert merken; je Minute wird der Mittelwert gespeichert."""
        now = time.time() if now is None else now
        minute = int(now // 60) * 60
        ts, rows = self._minute.get(server, (minute, []))
        if ts != minute:
            self._write(server, ts, rows)
            rows = []
        rows.append(values)
        self._minute[server] = (minute, rows)

    def _write(self, server: str, ts: int, rows: list[dict]) -> None:
        vals = []
        for f in FIELDS:
            nums = [r[f] for r in rows if r.get(f) is not None]
            vals.append(round(sum(nums) / len(nums), 2) if nums else None)
        if all(v is None for v in vals):
            return
        self.db.execute("INSERT OR REPLACE INTO samples VALUES (?, ?, ?, ?, ?, ?)", (server, ts, *vals))
        if time.time() - self._tidied > 3600:
            self._tidied = time.time()
            self.db.execute("DELETE FROM samples WHERE ts < ?", (int(time.time() - KEEP_S),))
        self.db.commit()

    def flush(self) -> None:
        for server, (ts, rows) in list(self._minute.items()):
            self._write(server, ts, rows)
        self._minute.clear()

    def series(self, server: str, since: float, until: float | None = None, points: int = 600) -> list[tuple]:
        """[(ts, cpu, ram, disk, load)] – bei langen Zeiträumen zusammengefasst auf höchstens ``points`` Werte."""
        until = time.time() if until is None else until
        step = max(60, int((until - since) / points) // 60 * 60)
        rows = self.db.execute(
            "SELECT (ts / ?) * ? AS t, AVG(cpu), AVG(ram), AVG(disk), AVG(load) FROM samples "
            "WHERE server = ? AND ts >= ? AND ts <= ? GROUP BY t ORDER BY t", (step, step, server, int(since), int(until))).fetchall()
        ts, live = self._minute.get(server, (0, []))
        if live and since <= ts <= until and (not rows or rows[-1][0] < ts // step * step):
            avg = [sum(n) / len(n) if (n := [r[f] for r in live if r.get(f) is not None]) else None for f in FIELDS]
            rows.append((ts, *avg))
        return rows

    def rename(self, old: str, new: str) -> None:
        self.db.execute("UPDATE OR REPLACE samples SET server = ? WHERE server = ?", (new, old))
        self.db.commit()

    def remove(self, server: str) -> None:
        self._minute.pop(server, None)
        self.db.execute("DELETE FROM samples WHERE server = ?", (server,))
        self.db.commit()

    def close(self) -> None:
        self.flush()
        self.db.close()


def forecast(rows: list[tuple], limit: float = 100.0) -> float | None:
    """Tage, bis die Platte voll ist, wenn es so weitergeht (Ausgleichsgerade über den Zeitraum) – sonst None."""
    pts = [(r[0], r[3]) for r in rows if r[3] is not None]
    if len(pts) < 10 or pts[-1][0] - pts[0][0] < 2 * 86400:
        return None
    mx, my = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
    var = sum((p[0] - mx) ** 2 for p in pts)
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / var if var else 0
    if slope * 86400 < 0.05:                          # weniger als 0,05 Prozentpunkte am Tag: kein Trend
        return None
    days = (limit - pts[-1][1]) / slope / 86400
    return days if days < 365 else None
