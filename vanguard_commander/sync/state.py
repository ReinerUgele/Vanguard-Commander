# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Zustand je Sync-Paar: was beim letzten erfolgreichen Abgleich auf beiden Seiten lag – und ein Protokoll."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class BaseEntry:
    """Stand einer Datei beim letzten Abgleich. Zeiten sind die der jeweiligen Seite – verglichen wird
    immer nur eine Seite mit sich selbst, nie die Uhr des einen Rechners mit der des anderen."""
    rel: str
    l_size: int
    l_mtime: float
    r_size: int
    r_mtime: float
    sha: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS base (
    rel TEXT PRIMARY KEY, l_size INTEGER, l_mtime REAL, r_size INTEGER, r_mtime REAL, sha TEXT);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, finished REAL, status TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS log (
    run_id INTEGER, ts REAL, action TEXT, rel TEXT, detail TEXT, sha TEXT, ok INTEGER);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS log_ts ON log (ts);
"""


class StateDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # --- Stand beim letzten Abgleich ---------------------------------------------------------
    def base(self) -> dict[str, BaseEntry]:
        rows = self.db.execute("SELECT rel, l_size, l_mtime, r_size, r_mtime, sha FROM base").fetchall()
        return {r[0]: BaseEntry(*r) for r in rows}

    def set_base(self, entries: list[BaseEntry]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO base VALUES (?, ?, ?, ?, ?, ?)",
                            [(e.rel, e.l_size, e.l_mtime, e.r_size, e.r_mtime, e.sha) for e in entries])
        self.db.commit()

    def drop_base(self, rels: list[str]) -> None:
        self.db.executemany("DELETE FROM base WHERE rel = ?", [(r,) for r in rels])
        self.db.commit()

    # --- Einstellungen, die über Neustarts halten (z. B. Pause) ---------------------------------
    def get(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        self.db.commit()

    def get_list(self, key: str) -> list[str]:
        try:
            val = json.loads(self.get(key, "[]"))
            return [str(x) for x in val] if isinstance(val, list) else []
        except ValueError:
            return []

    def get_json(self, key: str, default):
        try:
            val = json.loads(self.get(key, ""))
            return val if isinstance(val, type(default)) else default
        except ValueError:
            return default

    def put_json(self, key: str, value) -> None:
        self.put(key, json.dumps(value, ensure_ascii=False))

    def put_list(self, key: str, values) -> None:
        self.put(key, json.dumps(sorted(set(values)), ensure_ascii=False))

    # --- Protokoll ------------------------------------------------------------------------------
    def start_run(self) -> int:
        # Rest eines Laufs, bei dem das Programm beendet wurde (je Paar läuft immer nur einer)
        self.db.execute("UPDATE runs SET status = 'abgebrochen', finished = started WHERE status = 'läuft'")
        cur = self.db.execute("INSERT INTO runs (started, status) VALUES (?, 'läuft')", (time.time(),))
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, summary: dict) -> None:
        self.db.execute("UPDATE runs SET finished = ?, status = ?, summary = ? WHERE id = ?",
                        (time.time(), status, json.dumps(summary, ensure_ascii=False), run_id))
        self.db.commit()

    def log(self, run_id: int, action: str, rel: str, detail: str = "", sha: str = "", ok: bool = True) -> None:
        self.db.execute("INSERT INTO log VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (run_id, time.time(), action, rel, detail, sha, 1 if ok else 0))

    def transfer_counts(self, since: float) -> dict[str, int]:
        """Wie oft wurde jede Datei seit ``since`` erfolgreich übertragen? (Wiederholt-Wächter)"""
        rows = self.db.execute(
            "SELECT rel, COUNT(*) FROM log WHERE ts >= ? AND ok = 1 AND "
            "(detail LIKE 'hochgeladen%' OR detail LIKE 'heruntergeladen%') GROUP BY rel", (since,)).fetchall()
        return {r[0]: int(r[1]) for r in rows}

    def transferred(self) -> list[str]:
        """Alle Dateien, die laut Protokoll je übertragen wurden."""
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT rel FROM log WHERE ok = 1 AND (detail LIKE 'hochgeladen%' OR detail LIKE 'heruntergeladen%')")]

    def tidy(self, idle_days: int = 7, log_days: int = 180) -> None:
        """Läufe ohne Ereignis nach einer Woche, alles nach einem halben Jahr entfernen – sonst wächst die Datei
        bei einem Abgleich alle 5 Minuten um rund 100 000 Einträge im Jahr."""
        now = time.time()
        self.db.execute("DELETE FROM runs WHERE started < ? AND status = 'synchron' AND id NOT IN "
                        "(SELECT DISTINCT run_id FROM log)", (now - idle_days * 86400,))
        self.db.execute("DELETE FROM log WHERE ts < ?", (now - log_days * 86400,))
        self.db.execute("DELETE FROM runs WHERE started < ?", (now - log_days * 86400,))
        self.db.commit()

    def commit(self) -> None:
        self.db.commit()

    def runs(self, limit: int = 50) -> list[dict]:
        rows = self.db.execute("SELECT id, started, finished, status, summary FROM runs ORDER BY id DESC LIMIT ?",
                               (limit,)).fetchall()
        return [{"id": r[0], "started": r[1], "finished": r[2], "status": r[3],
                 "summary": json.loads(r[4]) if r[4] else {}} for r in rows]

    def run_log(self, run_id: int) -> list[dict]:
        rows = self.db.execute("SELECT ts, action, rel, detail, sha, ok FROM log WHERE run_id = ? ORDER BY ts",
                               (run_id,)).fetchall()
        return [{"ts": r[0], "action": r[1], "rel": r[2], "detail": r[3], "sha": r[4], "ok": bool(r[5])}
                for r in rows]
