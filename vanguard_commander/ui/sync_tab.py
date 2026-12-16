# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reiter „Sync“: Ordnerpaare (PC ↔ Server) anlegen, überwachen und abgleichen.

Die Arbeit macht der Kern in :mod:`vanguard_commander.sync`, die Dialoge stehen in :mod:`.sync_dialog`.
Dieser Reiter plant nur:
* „Alle X Minuten“ (Voreinstellung 5) / „Nur von Hand“.
* „Bei Änderung“: der oberste PC-Ordner wird überwacht (kurz nach der letzten Änderung abgleichen, höchstens
  einmal pro Minute), der Server wird alle 5 Minuten mitgeprüft.
Es läuft immer nur ein Abgleich gleichzeitig. Ein Paar läuft, solange der Commander mit dem Server seines Profils
verbunden ist (später: Hintergrunddienst).
"""

from __future__ import annotations

import os
import posixpath
import socket
import time
from pathlib import Path

from PyQt6.QtCore import QFileSystemWatcher, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QProgressBar, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .. import paths
from ..config import sync_overlap
from ..sync import LocalSide, PairConfig, RemoteSide, StateDB, SyncEngine
from ..sync.sides import SYNC_DIR
from ..transfer import fmt_duration
from .sync_dialog import DIRECTIONS, TRIGGERS, ConflictDecisionDialog, PreviewDialog, SyncPairDialog, rules_of
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, fmt_bytes

REMOTE_CHECK_S = 300           # „bei Änderung“: so oft wird der Server mitgeprüft (Takt nicht unter 5 Minuten)
LOCAL_QUIET_S = 3              # so lange nach der letzten lokalen Änderung warten
CHANGE_GAP_S = 60              # „bei Änderung“: höchstens ein Abgleich pro Minute


def state_path(pair_id: str) -> Path:
    return paths.config_dir() / "sync" / f"{pair_id}.sqlite"


def short(path: str, n: int = 48) -> str:
    return path if len(path) <= n else "…" + path[-(n - 1):]


# ============================================================================ Protokoll / Konflikte
class SyncLogDialog(QDialog):
    def __init__(self, parent, pair: dict):
        super().__init__(parent)
        self.setWindowTitle(f"Protokoll – {pair['name']}")
        self.resize(980, 560)
        v = QVBoxLayout(self)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.runs = QListWidget()
        self.entries = QTableWidget(0, 4)
        self.entries.setHorizontalHeaderLabels(["Zeit", "Aktion", "Datei", "Ergebnis"])
        self.entries.verticalHeader().setVisible(False)
        self.entries.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.entries.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        split.addWidget(self.runs)
        split.addWidget(self.entries)
        split.setSizes([300, 680])
        v.addWidget(split)
        self.db = StateDB(state_path(pair["id"]))
        for r in self.db.runs(200):
            when = time.strftime("%d.%m. %H:%M:%S", time.localtime(r["started"]))
            s = r["summary"]
            what = f"↑{s.get('hochladen', 0)} ↓{s.get('herunterladen', 0)}"
            if s.get("konflikte"):
                what += f" ⚠{s['konflikte']}"
            it = QListWidgetItem(f"{when}  {r['status']}  {what}")
            it.setData(Qt.ItemDataRole.UserRole, r["id"])
            it.setForeground(Qt.GlobalColor.green if r["status"] == "synchron" else Qt.GlobalColor.yellow)
            self.runs.addItem(it)
        self.runs.currentItemChanged.connect(self.show_run)
        if self.runs.count():
            self.runs.setCurrentRow(0)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def show_run(self, item):
        if item is None:
            return
        rows = self.db.run_log(item.data(Qt.ItemDataRole.UserRole))
        self.entries.setRowCount(0)
        names = {"up": "↑ hoch", "down": "↓ runter", "del_l": "🗑 PC", "del_r": "🗑 Server",
                 "conflict": "⚠ Konflikt", "conflict_r": "⚠ Konflikt", "conflict_l": "⚠ Konflikt",
                 "record": "= gleich", "skip": "übersprungen", "notbremse": "⛔ Notbremse"}
        for r in rows:
            i = self.entries.rowCount()
            self.entries.insertRow(i)
            vals = [time.strftime("%H:%M:%S", time.localtime(r["ts"])), names.get(r["action"], r["action"]),
                    r["rel"], ("✔ " if r["ok"] else "✖ ") + (r["detail"] or "")]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if not r["ok"]:
                    it.setForeground(Qt.GlobalColor.red)
                if c == 3 and r["sha"]:
                    it.setToolTip(f"SHA-256: {r['sha']}")
                self.entries.setItem(i, c, it)
        self.entries.resizeColumnToContents(0)
        self.entries.resizeColumnToContents(1)

    def done(self, r):
        self.db.close()
        super().done(r)


# ============================================================================ Reiter
class SyncTab(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.label = socket.gethostname() or "pc"
        self._running: dict | None = None        # {"pair": id, "task": Task}
        self._asked: dict[str, tuple] = {}       # zuletzt gezeigte offene Konflikte je Paar (nicht alle 5 min neu)
        self._asking = False
        self._editing: str | None = None        # Paar, dessen Dialog gerade offen ist – läuft dann nicht los
        self._queue: list[tuple[str, bool]] = []  # (pair_id, allow_destructive)
        self._status: dict[str, tuple[str, str]] = {}   # id → (Text, Farbe)
        self._last_run: dict[str, float] = {}      # id → Zeitpunkt (diese Sitzung)
        self._dirty: dict[str, float] = {}         # id → letzte lokale Änderung
        self._brake: set[str] = set()
        self._watch = QFileSystemWatcher(self)
        self._watch.directoryChanged.connect(self._local_changed)
        self._watch_map: dict[str, str] = {}      # Ordner → Paar-ID
        self._build()
        self.refresh_table()
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        QTimer.singleShot(1500, self._rewatch)

    # --- Daten ---------------------------------------------------------------------------
    def pairs(self) -> list[dict]:
        return self.main.config.data.setdefault("sync_pairs", [])

    def pair(self, pid: str) -> dict | None:
        return next((p for p in self.pairs() if p["id"] == pid), None)

    def save(self):
        self.main.config.save()
        self.refresh_table()
        self._rewatch()

    # --- Aufbau --------------------------------------------------------------------------
    def _build(self):
        v = QVBoxLayout(self)
        intro = QLabel("Ordnerpaare PC ↔ Server werden automatisch abgeglichen, solange der Commander mit dem Server "
                       "des Paars verbunden ist. Jede Datei wird per SHA-256 geprüft; nichts wird still überschrieben "
                       "oder endgültig gelöscht. Anlegen auch per Rechtsklick im Dateien-Reiter.")
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {GREY};")
        v.addWidget(intro)
        from ..sync import core
        kern = QLabel(f"⚙️ Sync-Kern: {core.name()}" + ("" if core.rust() else f" – {core.why_python()}"))
        kern.setStyleSheet(f"color: {GREEN if core.rust() else YELLOW};")
        kern.setToolTip("Der Kern entscheidet über jeden Abgleich: Ausnahmen, Auflistung, SHA-256 und die Entscheidung "
                        "je Datei.\nRust ist schneller (Prüfsummen parallel) und streng typisiert; die Python-Fassung "
                        "liefert dieselben Ergebnisse und springt ein, wenn der Rust-Kern fehlt.")
        v.addWidget(kern)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["Name", "💻 PC", "🐧 Server", "Richtung", "Abgleich", "Status",
                                              "Zuletzt", "Papierkorb"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hh = self.table.horizontalHeader()
        for c in range(8):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.edit_pair())
        self.table.itemSelectionChanged.connect(self._update_buttons)
        v.addWidget(self.table)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setVisible(False)
        v.addWidget(self.bar)
        self.info = QLabel("")
        self.info.setStyleSheet(f"color: {GREY};")
        v.addWidget(self.info)
        row = QHBoxLayout()
        row.addWidget(button("➕ Neues Paar …", lambda: self.new_pair(), bg="#2e7d32", fg="#ffffff",
                             tip="Einen Ordner auf dem PC mit einem Ordner auf einem Server verbinden"))
        self.b_edit = button("✏️ Bearbeiten …", self.edit_pair, tip="Einstellungen des Paars (Doppelklick)")
        self.b_run = button("▶ Jetzt abgleichen", self.run_selected, tip="Sofort abgleichen")
        self.b_pause = button("⏸ Pausieren", self.toggle_pause,
                              tip="Paar anhalten – bleibt auch nach einem Neustart angehalten")
        self.b_log = button("📜 Protokoll", self.show_log, tip="Was wurde wann wohin übertragen (mit Prüfsummen)")
        self.b_conf = button("⚠️ Konflikte", self.show_conflicts,
                             tip="Offene Entscheidungen, entschiedene Konflikte (rückgängig machen) und Konfliktkopien")
        self.b_trash = button("🗑️ Papierkorb", self.show_trash,
                              tip="Sync-Papierkorb öffnen – Überschriebenes und Gelöschtes (Frist und Größe je Paar)")
        self.b_stop = button("⏹ Abbrechen", self.cancel_running, bg="#5a1e1e", tip="Laufenden Abgleich abbrechen")
        self.b_del = button("✖ Entfernen", self.remove_pair, bg="#5a1e1e",
                            tip="Paar entfernen – die Ordner und Dateien bleiben unverändert")
        for b in (self.b_edit, self.b_run, self.b_pause, self.b_log, self.b_conf, self.b_trash, self.b_stop):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.b_del)
        v.addLayout(row)
        self._update_buttons()

    def _selected_id(self) -> str | None:
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 else None
        return it.data(Qt.ItemDataRole.UserRole) if it is not None else None

    def _update_buttons(self):
        pid = self._selected_id()
        for b in (self.b_edit, self.b_run, self.b_pause, self.b_log, self.b_conf, self.b_trash, self.b_del):
            b.setEnabled(pid is not None)
        self.b_stop.setVisible(self._running is not None)
        p = self.pair(pid) if pid else None
        self.b_pause.setText("▶ Fortsetzen" if p and p["paused"] else "⏸ Pausieren")

    def refresh_table(self):
        keep = self._selected_id()
        t = self.table
        t.setRowCount(0)
        m = self.main.masker.text
        for p in self.pairs():
            r = t.rowCount()
            t.insertRow(r)
            hit = self._overlap(p)
            if hit:
                status, color = f"⚠ überschneidet sich mit „{hit[0]['name']}“ ({hit[1]}) – bitte ändern", RED
            elif p["paused"]:
                status, color = self._status.get(p["id"], ("⏸ pausiert", GREY))
                if not status.startswith("⏸"):
                    status, color = "⏸ pausiert", GREY
            else:
                status, color = self._status.get(p["id"], self._initial_status(p))
            last, trash_bytes = self._last_text(p)
            lim = p.get("trash_max_mb", 2048)
            trash_txt = (fmt_bytes(trash_bytes) if trash_bytes is not None else "–") + \
                (f" / {fmt_bytes(lim * 1024 * 1024)}" if lim else "")
            vals = [p["name"], m(short(p["local"])), m(f"{p['profile']}: {short(p['remote'], 36)}"),
                    dict(DIRECTIONS)[p["direction"]].split(" (")[0] + ("" if p["propagate_deletes"] else ", nie löschen"),
                    (f"alle {p['interval_min']} min" if p["trigger"] == "interval" else
                     dict(TRIGGERS)[p["trigger"]].split(" (")[0]),
                    status, last, trash_txt]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, p["id"])
                if c == 5:
                    it.setForeground(QColor(color))
                if c in (1, 2):
                    it.setToolTip(m(p["local"] if c == 1 else f"{p['profile']}: {p['remote']}"))
                if c == 7:
                    it.setToolTip("Größe des Sync-Papierkorbs auf der Zielseite nach dem letzten Abgleich / Grenze")
                t.setItem(r, c, it)
            if p["id"] == keep:
                t.selectRow(r)
        self._update_buttons()

    def _initial_status(self, p: dict) -> tuple[str, str]:
        if self.main.backend is None or self.main.current_profile_name() != p["profile"]:
            return f"wartet auf Verbindung zu „{p['profile']}“", GREY
        return "bereit", BLUE

    def _last_text(self, p: dict) -> tuple[str, int | None]:
        try:
            db = StateDB(state_path(p["id"]))
            runs = db.runs(20)
            db.close()
        except Exception:  # noqa: BLE001
            return "", None
        if not runs:
            return "noch nie", None
        r = runs[0]
        when = time.strftime("%d.%m. %H:%M", time.localtime(r["started"]))
        files = r["summary"].get("dateien")
        trash = next((x["summary"]["papierkorb_bytes"] for x in runs if "papierkorb_bytes" in x["summary"]), None)
        return f"{when} · {r['status']}" + (f" · {files} Dateien" if files is not None else ""), trash

    def _overlap(self, p: dict):
        return sync_overlap(p, self.pairs(), self.main.config.profiles)

    # --- Paare anlegen/bearbeiten --------------------------------------------------------
    def new_pair(self, local: str = "", remote: str = "", profile: str = ""):
        dlg = SyncPairDialog(self, None, local=local, remote=remote, profile=profile)
        if dlg.exec():
            p = dlg.result_pair
            self.pairs().append(p)
            self.save()
            self.main.log(f"Sync-Paar angelegt: „{p['name']}“ ({p['local']} ⇄ {p['profile']}:{p['remote']})")
            self.main.tabs.setCurrentWidget(self)
            self._select(p["id"])
            if self._can_run(p) and QMessageBox.question(
                    self, "Abgleichen", f"„{p['name']}“ jetzt zum ersten Mal abgleichen?\n\n"
                    "Zuerst kommt eine Vorschau, was übertragen würde – erst danach wird abgeglichen.") == QMessageBox.StandardButton.Yes:
                self.enqueue(p["id"])

    def edit_pair(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        if self._running and self._running["pair"] == pid:
            QMessageBox.information(self, "Sync", "Das Paar gleicht gerade ab – bitte warten oder abbrechen.")
            return
        dlg = SyncPairDialog(self, p)
        self._editing = pid
        try:
            accepted = dlg.exec()
        finally:
            self._editing = None
        if accepted:
            new = dlg.result_pair
            if (new["local"], new["remote"], new["profile"]) != (p["local"], p["remote"], p["profile"]):
                # andere Ordner → alter Stand passt nicht mehr: neu beginnen (erster Abgleich löscht nichts)
                try:
                    state_path(pid).unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                self._ask_newly_excluded(p, new)
            self._brake.discard(pid)
            p.clear()
            p.update(new)
            self.save()

    def _ask_newly_excluded(self, old: dict, new: dict) -> None:
        """Ausnahmen geändert: Was schon am Ziel liegt und jetzt ausgeschlossen ist – liegen lassen (Standard)
        oder am Ziel in den Sync-Papierkorb? An der Quelle wird nie etwas gelöscht."""
        try:
            db = StateDB(state_path(old["id"]))
        except Exception:  # noqa: BLE001
            return
        try:
            base = db.base()
            if not base:
                return
            dummy = {rel: (0, 0) for rel in base}
            newly = sorted(set(rules_of(old).apply(dummy)) - set(rules_of(new).apply(dummy)))
            if not newly:
                return
            ex = "\n".join("  " + r for r in newly[:8]) + (f"\n  … und {len(newly) - 8} weitere" if len(newly) > 8 else "")
            if new["direction"] not in ("up", "down"):
                QMessageBox.information(self, "Ausnahmen geändert",
                                        f"{len(newly)} schon abgeglichene Datei(en) sind jetzt ausgeschlossen:\n\n{ex}\n\n"
                                        "Sie werden nicht mehr abgeglichen und bleiben auf beiden Seiten liegen.")
                return
            target = "Server" if new["direction"] == "up" else "PC"
            box = QMessageBox(self)
            box.setTextFormat(Qt.TextFormat.PlainText)       # Dateinamen nie als HTML deuten
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Ausnahmen geändert")
            box.setText(f"{len(newly)} Datei(en) liegen schon auf dem {target} (Ziel) und sind jetzt ausgeschlossen:"
                        f"\n\n{ex}\n\nWas soll mit ihnen am Ziel passieren? An der Quelle wird nichts gelöscht.")
            keep = box.addButton("Am Ziel liegen lassen", QMessageBox.ButtonRole.AcceptRole)
            trash = box.addButton("Am Ziel in den Papierkorb", QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(keep)
            box.exec()
            if box.clickedButton() is trash:
                db.put("trash_excluded", "1")
                self.main.log(f"Sync „{new['name']}“: {len(newly)} jetzt ausgeschlossene Datei(en) kommen beim nächsten "
                              f"Abgleich auf dem {target} in den Sync-Papierkorb (nur unveränderte)")
        finally:
            db.close()

    def remove_pair(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        if QMessageBox.question(self, "Entfernen", f"Sync-Paar „{p['name']}“ entfernen?\n\nDie Ordner und Dateien "
                                "auf beiden Seiten bleiben unverändert.") != QMessageBox.StandardButton.Yes:
            return
        if self._running and self._running["pair"] == pid:
            self.cancel_running()
        self.pairs().remove(p)
        try:
            state_path(pid).unlink(missing_ok=True)
        except OSError:
            pass
        self.save()

    def toggle_pause(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if p:
            p["paused"] = not p["paused"]
            if p["paused"] and self._running and self._running["pair"] == pid:
                self.cancel_running()
            self._queue = [q for q in self._queue if q[0] != pid]
            self.save()
            self.main.log(f"Sync „{p['name']}“ {'pausiert' if p['paused'] else 'fortgesetzt'}")

    def _select(self, pid: str):
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0).data(Qt.ItemDataRole.UserRole) == pid:
                self.table.selectRow(r)

    # --- Planung -------------------------------------------------------------------------
    def _can_run(self, p: dict) -> bool:
        return (not p["paused"] and self.main.backend is not None and self.main.conn is not None
                and self.main.current_profile_name() == p["profile"] and not self._overlap(p)
                and p["id"] != self._editing)

    def on_connected(self):
        self._last_run.clear()            # nach dem Verbinden: alle Paare dieses Servers einmal abgleichen
        self._brake.clear()
        self.refresh_table()
        QTimer.singleShot(2000, self._tick)

    def on_disconnected(self):
        self.cancel_running()
        self._queue.clear()
        self._status.clear()
        self.refresh_table()

    def _tick(self):
        now = time.time()
        for p in self.pairs():
            if not self._can_run(p) or p["id"] in self._brake:
                continue
            if any(q[0] == p["id"] for q in self._queue) or (self._running and self._running["pair"] == p["id"]):
                continue
            last = self._last_run.get(p["id"])
            due = last is None and p["trigger"] != "manual"
            if p["trigger"] == "interval" and last is not None:
                due = now - last >= p["interval_min"] * 60
            elif p["trigger"] == "change" and last is not None:
                changed = self._dirty.get(p["id"], 0)
                due = (changed > last and now - changed >= LOCAL_QUIET_S and now - last >= CHANGE_GAP_S) or \
                    now - last >= REMOTE_CHECK_S
            if due:
                self.enqueue(p["id"], quiet=True)

    def enqueue(self, pid: str, allow: bool = False, quiet: bool = False):
        p = self.pair(pid)
        if not p:
            return
        if not self._can_run(p):
            if not quiet:
                hit = self._overlap(p)
                QMessageBox.information(self, "Sync", (
                    f"„{p['name']}“ überschneidet sich mit „{hit[0]['name']}“ ({hit[1]}) – bitte einen der beiden "
                    "Ordner ändern." if hit else f"„{p['name']}“ ist pausiert." if p["paused"] else
                    f"Für „{p['name']}“ bitte zuerst mit „{p['profile']}“ verbinden."))
            return
        if allow:
            self._brake.discard(pid)
        self._queue = [q for q in self._queue if q[0] != pid] + [(pid, allow)]
        self._next()

    def _next(self):
        if self._running is not None or not self._queue:
            return
        pid, allow = self._queue.pop(0)
        p = self.pair(pid)
        if not p or not self._can_run(p):
            return self._next()
        cfg = PairConfig(p["name"], p["local"], p["remote"], direction=p["direction"],
                         propagate_deletes=p["propagate_deletes"], excludes=p["excludes"],
                         groups=p.get("exclude_groups"), use_gitignore=p.get("use_gitignore", True),
                         local_label=self.label, remote_label=p["profile"], initial=p.get("initial", "merge"),
                         conflict=p.get("conflict", "copy"), trash_days=p.get("trash_days", 30),
                         resend_missing=p.get("resend_missing", True), trash_max_mb=p.get("trash_max_mb", 2048),
                         trash_skip_mb=p.get("trash_skip_mb", 0), repeat_max=p.get("repeat_max", 10))
        backend = self.main.backend
        quiet_run = not allow

        def job(task):
            db = StateDB(state_path(pid))
            try:
                eng = SyncEngine(cfg, LocalSide(p["local"], self.label), RemoteSide(backend, p["remote"],
                                                                                    p["profile"]), db)
                return eng.run(task, allow_destructive=allow)
            finally:
                db.close()

        self._status[pid] = ("🔄 gleicht ab …", BLUE)
        self.main.transfers_running = getattr(self.main, "transfers_running", 0) + 1
        task = self.main.tasks.run(job, with_task=True, on_ok=lambda res: self._done(pid, res, quiet_run),
                                   on_fail=lambda exc: self._failed(pid, exc), on_progress=lambda i: self._progress(pid, i))
        self._running = {"pair": pid, "task": task, "t0": time.time(), "total": 0, "resumed": 0}
        self.bar.setVisible(False)
        self.refresh_table()

    def _progress(self, pid: str, info):
        if not self._running or self._running["pair"] != pid:
            return
        p = self.pair(pid)
        kind = info[0]
        if kind == "text":
            self.info.setText(f"„{p['name']}“: {info[1]}")
        elif kind == "file":
            self.info.setText(f"„{p['name']}“: ({info[1]}/{info[2]}) {info[3]}")
        elif kind == "bytes":
            _, done, total = info
            if total > 1024 * 1024:
                self.bar.setVisible(True)
                self.bar.setValue(int(done * 1000 / max(1, total)))
                el = max(0.1, time.time() - self._running["t0"])
                speed = done / el
                rest = f" · noch ca. {fmt_duration((total - done) / speed)}" if speed > 0 and total > done else ""
                self.bar.setFormat(f"{fmt_bytes(done)} / {fmt_bytes(total)}{rest}")

    def _finish(self):
        self.main.transfers_running = max(0, getattr(self.main, "transfers_running", 1) - 1)
        self._running = None
        self.bar.setVisible(False)
        self.info.setText("")
        self.refresh_table()
        self._rewatch()                      # neu entstandene Ordner mit überwachen
        QTimer.singleShot(0, self._next)

    def _done(self, pid: str, res: dict, quiet: bool):
        p = self.pair(pid)
        self._last_run[pid] = time.time()
        name = p["name"] if p else pid
        st = res.get("status")
        if st == "vorschau":
            self._brake.add(pid)
            self._status[pid] = ("⏳ Vorschau – bitte bestätigen", YELLOW)
            self.main.log(f"Sync „{name}“: Vorschau – {res.get('notbremse')}")
            self._finish()
            if not p:
                return
            answer = PreviewDialog(self, p, res).exec()
            if answer == QDialog.DialogCode.Accepted:
                self.enqueue(pid, allow=True)
            elif answer == PreviewDialog.EDIT:
                self._select(pid)
                self.edit_pair()
            return
        if st == "wiederholt":
            self._status[pid] = ("⏸ angehalten – Datei ändert sich ständig", RED)
            self.main.log(f"Sync „{name}“ angehalten: {res.get('notbremse')}", error=True)
            if p:
                p["paused"] = True
                self.save()
            self._finish()
            if p:
                self._ask_repeat(p, res)
            return
        if st == "notbremse":
            self._brake.add(pid)
            self._status[pid] = ("⛔ Notbremse – bitte prüfen", RED)
            self.main.log(f"Sync „{name}“: Notbremse – {res.get('notbremse')}", error=True)
            self._finish()
            if QMessageBox.warning(
                    self, "Notbremse",
                    f"Sync „{name}“ angehalten:\n\n{res.get('notbremse')}.\n\n"
                    f"Hochladen {res.get('hochladen', 0)} · Herunterladen {res.get('herunterladen', 0)} · "
                    f"Papierkorb PC {res.get('papierkorb_lokal', 0)} · Papierkorb Server {res.get('papierkorb_server', 0)}"
                    "\n\nTrotzdem ausführen? (Gelöschtes und Überschriebenes landet im Sync-Papierkorb, sofern "
                    "eingeschaltet.)",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                self.enqueue(pid, allow=True)
            return
        moved = res.get("hochladen", 0) + res.get("herunterladen", 0) + res.get("papierkorb_lokal", 0) + \
            res.get("papierkorb_server", 0)
        conf = res.get("konflikte", 0)
        asks = res.get("fragen", 0)
        if st == "Entscheidung nötig":
            self._status[pid] = (f"⚖ {asks} Konflikt(e) – deine Entscheidung", YELLOW)
        elif st == "synchron":
            text = "✔ synchron" + (f" · {conf} Konflikt(e)" if conf else "")
            self._status[pid] = (text, YELLOW if conf else GREEN)
        elif st == "abgebrochen":
            self._status[pid] = ("abgebrochen – geht beim nächsten Mal weiter", YELLOW)
        else:
            self._status[pid] = (f"⚠ {len(res.get('errors', {}))} Fehler – siehe Protokoll", RED)
        if moved or conf or st not in ("synchron", "Entscheidung nötig"):
            detail = (f"↑{res.get('hochladen', 0)} ↓{res.get('herunterladen', 0)} "
                      f"🗑PC {res.get('papierkorb_lokal', 0)} 🗑Server {res.get('papierkorb_server', 0)}"
                      + (f" ⚠ {conf} Konflikt(e)" if conf else ""))
            errs = res.get("errors") or {}
            self.main.log(f"Sync „{name}“: {st} · {detail}" +
                          ("".join(f"\n  {k}: {v}" for k, v in list(errs.items())[:10]) if errs else ""),
                          error=bool(errs))
        self._finish()
        if asks and p:
            items = (res.get("plan").ask if res.get("plan") else []) or []
            key = tuple(sorted((i["rel"], i["l_sha"], i["r_sha"]) for i in items))
            if not quiet or self._asked.get(pid) != key:      # gleiche Frage nicht alle 5 Minuten wieder
                self._asked[pid] = key
                self.ask_conflicts(p, items)

    def ask_conflicts(self, p: dict, items: list[dict]) -> None:
        """Entscheidungsdialog: welche Fassung bleibt? Danach sofort abgleichen."""
        if not items or self._asking:
            return
        self._asking = True
        try:
            dlg = ConflictDecisionDialog(self, p, items)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            db = StateDB(state_path(p["id"]))
            try:
                dec = db.get_json("decisions", {})
                dec.update(dlg.decisions())
                db.put_json("decisions", dec)
            finally:
                db.close()
            self.main.log(f"Sync „{p['name']}“: {len(items)} Konflikt(e) entschieden – wird abgeglichen")
            self.enqueue(p["id"], quiet=True)
        finally:
            self._asking = False

    def _ask_repeat(self, p: dict, res: dict) -> None:
        """Wiederholt-Wächter: ausschließen und weiter – oder gewollt live – oder angehalten lassen."""
        plan = res.get("plan")
        rels = [r for r, _n in (plan.repeat if plan else [])]
        if not rels:
            return
        lst = "\n".join(f"  {r}  ({n}× in der letzten Stunde)" for r, n in plan.repeat[:8])
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)       # Dateinamen nie als HTML deuten
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(f"Sync „{p['name']}“ angehalten")
        box.setText(f"Diese Datei(en) ändern sich ständig und wurden immer wieder übertragen:\n\n{lst}\n\n"
                    "Typisch für Live-Datenbanken und Protokolle – die gehören nicht in den Sync. Ausschließen?")
        b_ex = box.addButton("Ausschließen und fortsetzen", QMessageBox.ButtonRole.AcceptRole)
        b_ok = box.addButton("Gewollt – weiter abgleichen", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Angehalten lassen", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(b_ex)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_ex:
            p["excludes"] = p["excludes"] + [f"/{r}" for r in rels if f"/{r}" not in p["excludes"]]
        elif clicked is b_ok:
            db = StateDB(state_path(p["id"]))
            try:
                db.put_list("repeat_ok", db.get_list("repeat_ok") + rels)
            finally:
                db.close()
        else:
            return
        p["paused"] = False
        self._status.pop(p["id"], None)
        self.save()
        self.main.log(f"Sync „{p['name']}“ fortgesetzt – " + ("ausgeschlossen: " if clicked is b_ex else "gewollt live: ")
                      + ", ".join(rels))
        self.enqueue(p["id"], quiet=True)

    def _failed(self, pid: str, exc):
        p = self.pair(pid)
        self._last_run[pid] = time.time()
        self._status[pid] = (f"⚠ {exc}", RED)
        self.main.log(f"Sync „{p['name'] if p else pid}“ fehlgeschlagen: {exc}", error=True)
        self._finish()

    def cancel_running(self):
        if self._running is not None:
            self._running["task"].cancel()
            self.info.setText("Breche ab …")

    def run_selected(self):
        pid = self._selected_id()
        if pid:
            self.enqueue(pid, allow=pid in self._brake)

    # --- lokale Änderungen -------------------------------------------------------------
    def _rewatch(self):
        """Nur den obersten Ordner jedes Paars beobachten. Unter Windows sperrt eine Beobachtung den Ordner
        gegen Umbenennen/Löschen – bei allen Unterordnern wäre im Explorer nichts mehr umzubenennen.
        Änderungen tiefer im Baum findet der regelmäßige Abgleich (spätestens nach REMOTE_CHECK_S)."""
        dirs = self._watch.directories()
        if dirs:
            self._watch.removePaths(dirs)
        self._watch_map = {}
        for p in self.pairs():
            if p["paused"] or p["trigger"] != "change" or not Path(p["local"]).is_dir():
                continue
            self._watch_map[os.path.normcase(os.path.normpath(p["local"]))] = p["id"]
        if self._watch_map:
            self._watch.addPaths([os.path.normpath(self.pair(pid)["local"]) for pid in self._watch_map.values()])

    def _local_changed(self, path: str):
        pid = self._watch_map.get(os.path.normcase(os.path.normpath(path)))
        if pid:
            self._dirty[pid] = time.time()

    # --- Protokoll, Konflikte, Papierkorb ------------------------------------------------
    def show_log(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if p:
            SyncLogDialog(self, p).exec()

    def show_conflicts(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        db = StateDB(state_path(p["id"]))
        try:
            pending = db.get_json("ask_pending", [])
            hist = list(reversed(db.get_json("conflict_history", [])))
        finally:
            db.close()
        copies = []
        rules = rules_of(p)
        for cur, dirs, files in os.walk(p["local"]):
            rel = os.path.relpath(cur, p["local"]).replace(os.sep, "/")
            dirs[:] = [d for d in dirs if not rules.excluded(d if rel == "." else f"{rel}/{d}", is_dir=True)]
            copies += [os.path.join(cur, f) for f in files if "(Konflikt " in f]

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Konflikte – {p['name']}")
        dlg.resize(820, 460)
        v = QVBoxLayout(dlg)
        from PyQt6.QtWidgets import QTabWidget
        tabs = QTabWidget()
        v.addWidget(tabs)

        # --- offen
        w1 = QWidget()
        l1 = QVBoxLayout(w1)
        info1 = QLabel(f"{len(pending)} Datei(en) warten auf deine Entscheidung (nur bei „Konflikte: fragen“). Bis "
                       "dahin bleiben beide Fassungen unverändert." if pending else "Keine offenen Entscheidungen.")
        info1.setWordWrap(True)
        l1.addWidget(info1)
        lst1 = QListWidget()
        for it in pending:
            lst1.addItem(it["rel"])
        l1.addWidget(lst1)
        b_dec = button("⚖ Entscheiden …", lambda: (dlg.accept(), self.ask_conflicts(p, pending)), bg=BLUE)
        b_dec.setEnabled(bool(pending))
        l1.addWidget(b_dec)
        tabs.addTab(w1, f"Offen ({len(pending)})")

        # --- entschieden (rückgängig)
        w2 = QWidget()
        l2 = QVBoxLayout(w2)
        info2 = QLabel("Entschiedene Konflikte. Die unterlegene Fassung liegt im Sync-Papierkorb ihrer Seite. "
                       "„Rückgängig“ holt sie zurück (die jetzige Fassung kommt dafür in den Papierkorb); der nächste "
                       "Abgleich überträgt sie auf die andere Seite. Geht, solange der Papierkorb-Eintrag noch da ist.")
        info2.setWordWrap(True)
        l2.addWidget(info2)
        lst2 = QListWidget()
        for h in hist:
            when = time.strftime("%d.%m. %H:%M", time.localtime(h.get("ts", 0)))
            won = "Server" if h["win"] == "remote" else "PC"
            lost = "PC" if h["loser"] == "l" else "Server"
            item = QListWidgetItem(f"{when} · {h['rel']} – {won}-Fassung behalten, {lost}-Fassung im Papierkorb")
            item.setData(Qt.ItemDataRole.UserRole, h)
            item.setToolTip(h.get("note", ""))
            lst2.addItem(item)
        l2.addWidget(lst2)
        b_undo = button("↶ Rückgängig", lambda: self._undo(p, lst2, dlg), bg="#2c313a",
                        tip="Die damals unterlegene Fassung zurückholen")
        b_undo.setEnabled(bool(hist))
        l2.addWidget(b_undo)
        tabs.addTab(w2, f"Entschieden ({len(hist)})")

        # --- Konfliktkopien
        w3 = QWidget()
        l3 = QVBoxLayout(w3)
        info3 = QLabel("Bei „beide behalten“ liegt die zweite Fassung als „… (Konflikt <Rechner> <Datum>)“ daneben. "
                       "Vergleichen, das Gewünschte behalten, die Kopie löschen – das wird auf beide Seiten übertragen.")
        info3.setWordWrap(True)
        l3.addWidget(info3)
        lst3 = QListWidget()
        for f in sorted(copies):
            it = QListWidgetItem(os.path.relpath(f, p["local"]))
            it.setData(Qt.ItemDataRole.UserRole, f)
            lst3.addItem(it)
        l3.addWidget(lst3)

        def reveal():
            it = lst3.currentItem()
            if it is None:
                return
            fm = self.main.files
            path = Path(it.data(Qt.ItemDataRole.UserRole))
            fm._pending_select[False] = path.name
            fm.goto_local(str(path.parent))
            self.main.tabs.setCurrentWidget(fm)
            dlg.accept()

        lst3.itemDoubleClicked.connect(lambda _i: reveal())
        b_show = button("Im Dateimanager zeigen", reveal, bg="#2c313a")
        b_show.setEnabled(bool(copies))
        l3.addWidget(b_show)
        tabs.addTab(w3, f"Konfliktkopien ({len(copies)})")
        tabs.setCurrentIndex(0 if pending else 1 if hist else 2)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)
        dlg.exec()

    def _undo(self, p: dict, lst: QListWidget, dlg: QDialog) -> None:
        it = lst.currentItem()
        if it is None:
            QMessageBox.information(dlg, "Rückgängig", "Bitte erst einen Eintrag wählen.")
            return
        h = it.data(Qt.ItemDataRole.UserRole)
        if self._running and self._running["pair"] == p["id"]:
            QMessageBox.information(dlg, "Rückgängig", "Gerade läuft ein Abgleich dieses Paars – bitte kurz warten.")
            return
        if h["loser"] == "r" and not self._can_run(p):
            QMessageBox.information(dlg, "Rückgängig", f"Dafür bitte mit „{p['profile']}“ verbinden.")
            return
        lost = "PC" if h["loser"] == "l" else "Server"
        if QMessageBox.question(dlg, "Rückgängig", f"„{h['rel']}“: die {lost}-Fassung aus dem Papierkorb "
                                "zurückholen? Die jetzige Fassung dort kommt dafür in den Papierkorb; der nächste "
                                "Abgleich überträgt die zurückgeholte auf die andere Seite.") != QMessageBox.StandardButton.Yes:
            return
        backend = self.main.backend

        def job():
            db = StateDB(state_path(p["id"]))
            try:
                remote = RemoteSide(backend, p["remote"], p["profile"]) if h["loser"] == "r" else None
                cfg = PairConfig(p["name"], p["local"], p["remote"])
                return SyncEngine(cfg, LocalSide(p["local"], self.label), remote, db).undo_decision(h)
            finally:
                db.close()

        def ok(_stamp):
            lst.takeItem(lst.row(it))
            self.main.log(f"Sync „{p['name']}“: Entscheidung für „{h['rel']}“ zurückgenommen – {lost}-Fassung "
                          "wiederhergestellt")
            self.enqueue(p["id"], quiet=True)

        self.main.tasks.run(job, on_ok=ok, on_fail=lambda e: QMessageBox.warning(dlg, "Rückgängig", str(e)))

    def show_trash(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        local_trash = Path(p["local"]) / SYNC_DIR / "papierkorb"
        remote_trash = posixpath.join(p["remote"], SYNC_DIR, "papierkorb")
        box = QMessageBox(self)
        box.setWindowTitle(f"Papierkorb – {p['name']}")
        days = p.get("trash_days", 30)
        limit = p.get("trash_max_mb", 2048)
        keep = (f"bleibt {days} Tag(e) erhalten" + (f" (höchstens {fmt_bytes(limit * 1024 * 1024)} je Seite, "
                                                     "älteste zuerst raus)" if limit else "")
                if days else "wird bei diesem Paar nicht aufbewahrt (Papierkorb aus)")
        box.setText(f"Überschriebenes und Gelöschtes {keep}, sortiert nach Datum und Uhrzeit:\n\n"
                    f"PC:      {self.main.masker.text(str(local_trash))}\n"
                    f"Server: {self.main.masker.text(remote_trash)}")
        b_pc = box.addButton("PC-Papierkorb öffnen", QMessageBox.ButtonRole.ActionRole)
        b_srv = box.addButton("Server-Papierkorb zeigen", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        b_pc.setEnabled(local_trash.is_dir())
        b_srv.setEnabled(self._can_run(p))
        box.exec()
        if box.clickedButton() is b_pc:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(local_trash)))
        elif box.clickedButton() is b_srv:
            self.main.files.jump_remote(remote_trash)
            self.main.tabs.setCurrentWidget(self.main.files)
