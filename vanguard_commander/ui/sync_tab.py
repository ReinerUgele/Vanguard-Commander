# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reiter „Sync“: Ordnerpaare (PC ↔ Server) anlegen, überwachen und abgleichen.

Die Arbeit macht der Kern in :mod:`vanguard_commander.sync`, die Dialoge stehen in :mod:`.sync_dialog`.
Dieser Reiter plant nur:
* „Alle X Minuten“ (Voreinstellung 5) / „Nur von Hand“.
* „Bei Änderung“: der oberste PC-Ordner wird überwacht (kurz nach der letzten Änderung abgleichen, höchstens
  einmal pro Minute), der Server wird alle 5 Minuten mitgeprüft.
* „Sobald erreichbar“ (Sicherungen): läuft, wenn der Server an ist und die letzte Sicherung lange genug her ist.
Je Server läuft höchstens ein Abgleich, dazu höchstens eine Sicherung. Die Verbindungen baut :mod:`.links` selbst auf –
egal, welcher Server oben gewählt ist. Rückfragen kommen nacheinander und nur, wenn das Fenster offen ist; sonst
meldet sich das Symbol neben der Uhr.
"""

from __future__ import annotations

import os
import posixpath
import shutil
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
from ..config import KEEP_FOREVER, clean_host, sync_overlap
from ..sync import LocalSide, PairConfig, RelaySource, RelayTarget, RemoteSide, StateDB, SyncEngine
from ..sync.sides import SYNC_DIR
from ..transfer import fmt_duration
from .backup_dialog import BackupDialog, every_text
from .links import Links
from .sync_dialog import DIRECTIONS, TRIGGERS, ConflictDecisionDialog, PreviewDialog, SyncPairDialog, rules_of
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, fmt_bytes

REMOTE_CHECK_S = 300           # „bei Änderung“: so oft wird der Server mitgeprüft (Takt nicht unter 5 Minuten)
LOCAL_QUIET_S = 3              # so lange nach der letzten lokalen Änderung warten
ONLINE_RETRY_S = 30 * 60       # Sicherung gescheitert: frühestens nach so vielen Sekunden der nächste Versuch
CHANGE_GAP_S = 60              # „bei Änderung“: höchstens ein Abgleich pro Minute


def state_path(pair_id: str) -> Path:
    return paths.config_dir() / "sync" / f"{pair_id}.sqlite"


def spool_path(pair_id: str) -> Path:
    """Zwischenlager einer Sicherung von Server zu Server."""
    return paths.config_dir() / "sync" / "zwischenlager" / pair_id


def is_backup(p: dict) -> bool:
    return p.get("kind") == "backup"


def needs(p: dict) -> list[str]:
    """Profile, zu denen dieses Paar eine Verbindung braucht."""
    return [n for n in dict.fromkeys((p.get("source_profile"), p["profile"])) if n]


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
        self.links = Links(main)
        self.links.changed.connect(self._link_changed)
        self._runs: dict[str, dict] = {}         # Paar → {"task", "t0", "main": nutzt die Verbindung des Fensters, …}
        self._questions: list = []               # Rückfragen, eine nach der anderen
        self._in_question = False
        self.halted = False                      # „Sync anhalten“ im Symbol neben der Uhr (gilt für diese Sitzung)
        self._noted: dict[str, str] = {}         # zuletzt gemeldetes Problem je Paar (nicht alle 5 min wieder)
        self._last_ok: dict[str, float] = {}     # letzte fertige Sicherung (aus der Datenbank)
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
        intro = QLabel("Ordnerpaare PC ↔ Server werden automatisch abgeglichen, solange der Commander läuft – egal, "
                       "welcher Server oben gewählt ist. Jede Datei wird per SHA-256 geprüft; nichts wird still überschrieben "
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
        self.table.setHorizontalHeaderLabels(["Name", "💻 PC / Quelle", "🐧 Server / Ziel", "Richtung", "Abgleich", "Status",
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
        row.addWidget(button("🛟 Neue Sicherung …", self.new_backup, bg="#1f3a58",
                             tip="Einen Ordner vom PC oder von einem Server auf einen anderen Server sichern – z. B. das "
                                 "Archiv vom Mini PC auf die NAS, sobald sie an ist.\nAm Ziel wird nie etwas gelöscht, "
                                 "alte Fassungen bleiben erhalten."))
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
        self.b_stop.setVisible(bool(self._runs))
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
            elif self.halted and p["id"] not in self._runs:
                status, color = "⏸ Sync angehalten (Symbol neben der Uhr → fortsetzen)", GREY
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
            src = f"{p['source_profile']}: {short(p['local'], 36)}" if p.get("source_profile") else short(p["local"])
            vals = [p["name"], m(src), m(f"{p['profile']}: {short(p['remote'], 36)}"),
                    "🛟 Sicherung, nie löschen" if is_backup(p) else
                    dict(DIRECTIONS)[p["direction"]].split(" (")[0] + ("" if p["propagate_deletes"] else ", nie löschen"),
                    (every_text(p) if is_backup(p) else f"alle {p['interval_min']} min" if p["trigger"] == "interval" else
                     dict(TRIGGERS)[p["trigger"]].split(" (")[0] if p["trigger"] in dict(TRIGGERS) else "sobald erreichbar"),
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
        self._update_tray()

    def _update_tray(self):
        tray = getattr(self.main, "tray", None)
        if tray is None or not self.pairs():
            return
        texts = [self._status.get(p["id"], ("", ""))[0] for p in self.pairs() if not p["paused"]]
        bad = sum(x.startswith(("⚠", "⛔", "⏳", "⚖")) for x in texts)
        tray.set_state("Sync angehalten" if self.halted else f"⚠ {bad} Sync-Paar(e) brauchen dich" if bad else
                       "Sync läuft gerade" if self._runs else f"{len(texts)} Sync-Paar(e) aktiv")

    def _initial_status(self, p: dict) -> tuple[str, str]:
        if p["trigger"] == "online" and time.time() - (ok := self._backup_ok(p)) < p["interval_min"] * 60:
            next_ = time.strftime("%d.%m. %H:%M", time.localtime(ok + p["interval_min"] * 60))
            return f"✔ gesichert – nächste Sicherung ab {next_}", GREEN
        for name in needs(p):
            if self.links.backend(name) is None:
                return self.links.status(name)
        return "bereit", BLUE

    def _backup_ok(self, p: dict) -> float:
        """Wann lief die letzte vollständige Sicherung? (übersteht einen Neustart)"""
        if p["id"] not in self._last_ok:
            ts = 0.0
            try:
                db = StateDB(state_path(p["id"]))
                ts = next((float(r["started"]) for r in db.runs(200) if r["status"] == "synchron"), 0.0)
                db.close()
            except Exception:  # noqa: BLE001
                pass
            self._last_ok[p["id"]] = ts
        return self._last_ok[p["id"]]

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
            if not p["paused"] and not self._overlap(p) and QMessageBox.question(
                    self, "Abgleichen", f"„{p['name']}“ jetzt zum ersten Mal abgleichen?\n\n"
                    "Zuerst kommt eine Vorschau, was übertragen würde – erst danach wird abgeglichen.") == QMessageBox.StandardButton.Yes:
                self.enqueue(p["id"])

    def new_backup(self):
        dlg = BackupDialog(self, None)
        if not dlg.exec():
            return
        p = dlg.result_pair
        self.pairs().append(p)
        self.save()
        self.main.log(f"Sicherung angelegt: „{p['name']}“ ({p['source_profile'] or 'PC'}:{p['local']} → "
                      f"{p['profile']}:{p['remote']})")
        self.main.tabs.setCurrentWidget(self)
        self._select(p["id"])
        self.enqueue(p["id"], quiet=True)             # zuerst kommt immer die Vorschau

    def _show_versions(self, p: dict):
        """Sicherung: Wo liegen die alten Fassungen?"""
        path = posixpath.join(p["remote"], SYNC_DIR, "papierkorb")
        days = p.get("trash_days", 30)
        box = QMessageBox(self)
        box.setWindowTitle(f"Alte Fassungen – {p['name']}")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText("Wird eine Datei an der Quelle geändert, bleibt die vorige Fassung auf dem Ziel – "
                    + ("für immer" if days >= KEEP_FOREVER else f"{days} Tag(e) lang") +
                    f", sortiert nach Datum und Uhrzeit:\n\n{self.main.masker.text(p['profile'] + ': ' + path)}\n\n"
                    "An der Quelle Gelöschtes bleibt am Ziel an seinem Platz.")
        b = box.addButton("Im Dateimanager zeigen", QMessageBox.ButtonRole.ActionRole)
        b.setEnabled(self.links.is_main(p["profile"]))
        if not b.isEnabled():
            b.setToolTip(f"Dafür oben mit „{p['profile']}“ verbinden")
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is b:
            self.main.files.jump_remote(path)
            self.main.tabs.setCurrentWidget(self.main.files)

    def edit_pair(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        if pid in self._runs:
            QMessageBox.information(self, "Sync", "Das Paar gleicht gerade ab – bitte warten oder abbrechen.")
            return
        dlg = BackupDialog(self, p) if is_backup(p) else SyncPairDialog(self, p)
        self._editing = pid
        try:
            accepted = dlg.exec()
        finally:
            self._editing = None
        if accepted:
            new = dlg.result_pair
            if any(new.get(k) != p.get(k) for k in ("local", "remote", "profile", "source_profile")):
                # andere Ordner → alter Stand passt nicht mehr: neu beginnen (erster Abgleich löscht nichts)
                try:
                    state_path(pid).unlink(missing_ok=True)
                except OSError:
                    pass
                self._last_ok.pop(pid, None)
            elif not is_backup(p):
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
        self.cancel(pid)
        self.pairs().remove(p)
        shutil.rmtree(spool_path(pid), ignore_errors=True)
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
            if p["paused"]:
                self.cancel(pid)
            self._queue = [q for q in self._queue if q[0] != pid]
            self.save()
            self.main.log(f"Sync „{p['name']}“ {'pausiert' if p['paused'] else 'fortgesetzt'}")

    def _select(self, pid: str):
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0).data(Qt.ItemDataRole.UserRole) == pid:
                self.table.selectRow(r)

    # --- Planung -------------------------------------------------------------------------
    def _can_run(self, p: dict) -> bool:
        return self._allowed(p) and all(self.links.backend(n) is not None for n in needs(p))

    def _allowed(self, p: dict) -> bool:
        return not p["paused"] and not self._overlap(p) and p["id"] != self._editing

    def on_connected(self):
        """Das Hauptfenster hat verbunden: Paare dieses Servers gleich abgleichen."""
        name = self.main.current_profile_name()
        self.links.clear_waiting(name)
        for p in self.pairs():
            if name in needs(p) and p["id"] not in self._runs:
                self._last_run.pop(p["id"], None)
                self._brake.discard(p["id"])
                self._status.pop(p["id"], None)
        self.refresh_table()
        QTimer.singleShot(2000, self._tick)

    def on_disconnected(self):
        """Das Hauptfenster trennt: nur Abgleiche abbrechen, die dessen Verbindung benutzen. Sie laufen gleich über
        eine eigene Verbindung weiter."""
        for pid, run in list(self._runs.items()):
            if run["main"]:
                run["task"].cancel()
                run["again"] = True
        for p in self.pairs():
            if p["id"] not in self._runs and p["id"] not in self._brake:
                self._status.pop(p["id"], None)
        self.refresh_table()

    def shutdown(self):
        """Programmende: alles abbrechen, Hintergrund-Verbindungen schließen."""
        self.timer.stop()
        self._queue.clear()
        self._questions.clear()
        for run in self._runs.values():
            run["task"].cancel()
        self.links.forget()

    def on_profiles_changed(self):
        """Einstellungen gespeichert: neue Adressen/Anmeldungen gelten sofort."""
        busy = {n for pid in self._runs if (p := self.pair(pid)) for n in needs(p)}
        for name in list(self.links._links):
            if name not in busy:
                self.links.forget(name)
        self._status.clear()
        self.refresh_table()
        QTimer.singleShot(500, self._tick)

    def run_all(self):
        """Alle nicht pausierten Paare jetzt abgleichen (Menü am Symbol neben der Uhr)."""
        if self.halted:
            self.set_halted(False)
        for p in self.pairs():
            if self._allowed(p) and p["id"] not in self._brake:
                for name in needs(p):
                    self.links.want(name, now=True)
                self.enqueue(p["id"], quiet=True)

    def set_halted(self, on: bool):
        self.halted = on
        if on:
            self._queue.clear()
            for pid in list(self._runs):
                self.cancel(pid)
        else:
            self._last_run.clear()
            QTimer.singleShot(0, self._tick)
        self.main.log("Sync angehalten – läuft erst nach „Sync fortsetzen“ weiter" if on else "Sync läuft weiter")
        self.refresh_table()

    def _link_changed(self, name: str):
        for p in self.pairs():
            if name in needs(p) and p["id"] not in self._runs and p["id"] not in self._brake and \
                    not self._status.get(p["id"], ("", ""))[0].startswith(("⚠", "⚖", "⏸")):
                self._status.pop(p["id"], None)
        self.refresh_table()
        if self.links.backend(name) is not None:
            QTimer.singleShot(0, self._tick)

    def _tick(self):
        now = time.time()
        self.links.close_idle({n for pid in self._runs if (p := self.pair(pid)) for n in needs(p)})
        if self.halted:
            return
        for p in self.pairs():
            if not self._allowed(p) or p["id"] in self._brake or p["id"] in self._runs:
                continue
            if any(q[0] == p["id"] for q in self._queue):
                continue
            last = self._last_run.get(p["id"])
            due = last is None and p["trigger"] != "manual"
            if p["trigger"] == "interval" and last is not None:
                due = now - last >= p["interval_min"] * 60
            elif p["trigger"] == "change" and last is not None:
                changed = self._dirty.get(p["id"], 0)
                due = (changed > last and now - changed >= LOCAL_QUIET_S and now - last >= CHANGE_GAP_S) or \
                    now - last >= REMOTE_CHECK_S
            elif p["trigger"] == "online":
                due = now - max(self._backup_ok(p), 0) >= p["interval_min"] * 60 and \
                    (last is None or now - last >= ONLINE_RETRY_S)
            if not due:
                continue
            if self._can_run(p):
                self.enqueue(p["id"], quiet=True)
            else:
                for name in needs(p):
                    self.links.want(name)

    def enqueue(self, pid: str, allow: bool = False, quiet: bool = False):
        p = self.pair(pid)
        if not p:
            return
        if not self._allowed(p):
            if not quiet:
                hit = self._overlap(p)
                QMessageBox.information(self, "Sync", (
                    f"„{p['name']}“ überschneidet sich mit „{hit[0]['name']}“ ({hit[1]}) – bitte einen der beiden "
                    "Ordner ändern." if hit else f"„{p['name']}“ ist pausiert."))
            return
        if allow:
            self._brake.discard(pid)
        old = next((q for q in self._queue if q[0] == pid), None)
        self._queue = [q for q in self._queue if q[0] != pid] + [(pid, allow or bool(old and old[1]))]
        if not self._can_run(p):                       # Verbindung kommt gleich – danach geht es von selbst los
            for name in needs(p):
                self.links.want(name, now=not quiet)
            if not quiet:
                missing = next((n for n in needs(p) if self.links.backend(n) is None), "")
                if missing and self.links._link(missing).state == "wartet":
                    self._queue = [q for q in self._queue if q[0] != pid]
                    QMessageBox.information(self, "Sync", f"„{p['name']}“ – {self.links.status(missing)[0]}")
            self.refresh_table()
            return
        self._next()

    def _slot(self, p: dict) -> str:
        """Je Server ein Abgleich, dazu eine Sicherung – eine lange Sicherung hält den Abgleich nicht auf."""
        return "sicherung" if is_backup(p) else p["profile"]

    def _next(self):
        busy = {self._slot(p) for pid in self._runs if (p := self.pair(pid))}
        for item in list(self._queue):
            pid, allow = item
            p = self.pair(pid)
            if not p or not self._allowed(p):
                self._queue.remove(item)
                continue
            if pid in self._runs or self._slot(p) in busy or not self._can_run(p):
                continue
            self._queue.remove(item)
            busy.add(self._slot(p))
            self._start(pid, p, allow)

    def _start(self, pid: str, p: dict, allow: bool):
        cfg = PairConfig(p["name"], p["local"], p["remote"], direction=p["direction"],
                         propagate_deletes=p["propagate_deletes"], excludes=p["excludes"],
                         groups=p.get("exclude_groups"), use_gitignore=p.get("use_gitignore", True),
                         local_label=p.get("source_profile") or self.label, remote_label=p["profile"], initial=p.get("initial", "merge"),
                         conflict=p.get("conflict", "copy"), trash_days=p.get("trash_days", 30),
                         resend_missing=p.get("resend_missing", True), trash_max_mb=p.get("trash_max_mb", 2048),
                         trash_skip_mb=p.get("trash_skip_mb", 0), repeat_max=p.get("repeat_max", 10))
        backend = self.links.backend(p["profile"])
        source = self.links.backend(p["source_profile"]) if p.get("source_profile") else None
        same = source is not None and self._same_server(p)
        quiet_run = not allow
        uses_main = self.main.backend is not None and self.main.backend in (backend, source)

        def job(task):
            db = StateDB(state_path(pid))
            try:
                if source is not None:
                    left = RelaySource(source, p["local"], p["source_profile"])
                    right = RelayTarget(backend, p["remote"], p["profile"], spool_path(pid), same)
                else:
                    left, right = LocalSide(p["local"], self.label), RemoteSide(backend, p["remote"], p["profile"])
                eng = SyncEngine(cfg, left, right, db)
                return eng.run(task, allow_destructive=allow)
            finally:
                db.close()

        self._status[pid] = ("🔄 sichert …" if is_backup(p) else "🔄 gleicht ab …", BLUE)
        if uses_main:
            self.main.transfers_running = getattr(self.main, "transfers_running", 0) + 1
        task = self.main.tasks.run(job, with_task=True, on_ok=lambda res: self._done(pid, res, quiet_run),
                                   on_fail=lambda exc: self._failed(pid, exc), on_progress=lambda i: self._progress(pid, i))
        self._runs[pid] = {"task": task, "t0": time.time(), "main": uses_main, "again": False}
        if len(self._runs) == 1:
            self.bar.setVisible(False)
        self.refresh_table()

    def _same_server(self, p: dict) -> bool:
        def key(name):
            prof = self.main.config.profile(name)
            return clean_host(prof.get("host", ""))[0].lower(), int(prof.get("ssh_port", 22) or 22)
        return key(p["source_profile"]) == key(p["profile"])

    def _shown(self) -> str | None:
        """Welcher Lauf in der Fortschrittszeile steht: der des markierten Paars, sonst der älteste."""
        sel = self._selected_id()
        return sel if sel in self._runs else next(iter(self._runs), None)

    def _progress(self, pid: str, info):
        p = self.pair(pid)
        if pid != self._shown() or not p:
            return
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
                el = max(0.1, time.time() - self._runs[pid]["t0"])
                speed = done / el
                rest = f" · noch ca. {fmt_duration((total - done) / speed)}" if speed > 0 and total > done else ""
                self.bar.setFormat(f"{fmt_bytes(done)} / {fmt_bytes(total)}{rest}")

    def _finish(self, pid: str):
        run = self._runs.pop(pid, None)
        if run and run["main"]:
            self.main.transfers_running = max(0, getattr(self.main, "transfers_running", 1) - 1)
        if run and run["again"]:                 # nur wegen des Trennens abgebrochen → gleich noch einmal
            self._last_run.pop(pid, None)
            self._status.pop(pid, None)
        if not self._runs:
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
            self._finish(pid)
            if p:
                self._ask(pid, lambda: self._ask_preview(p, res), f"„{name}“: Vorschau ist fertig – bitte bestätigen")
            return
        if st == "wiederholt":
            self._status[pid] = ("⏸ angehalten – Datei ändert sich ständig", RED)
            self.main.log(f"Sync „{name}“ angehalten: {res.get('notbremse')}", error=True)
            if p:
                p["paused"] = True
                self.save()
            self._finish(pid)
            if p:
                self._ask(pid, lambda: self._ask_repeat(p, res),
                          f"„{name}“ angehalten – eine Datei ändert sich ständig. Bitte entscheiden.")
            return
        if st == "notbremse":
            self._brake.add(pid)
            self._status[pid] = ("⛔ Notbremse – bitte prüfen", RED)
            self.main.log(f"Sync „{name}“: Notbremse – {res.get('notbremse')}", error=True)
            self._finish(pid)
            self._ask(pid, lambda: self._ask_brake(pid, name, res), f"„{name}“: Notbremse – {res.get('notbremse')}")
            return
        moved = res.get("hochladen", 0) + res.get("herunterladen", 0) + res.get("papierkorb_lokal", 0) + \
            res.get("papierkorb_server", 0)
        conf = res.get("konflikte", 0)
        asks = res.get("fragen", 0)
        if st == "Entscheidung nötig":
            self._status[pid] = (f"⚖ {asks} Konflikt(e) – deine Entscheidung", YELLOW)
        elif st == "synchron":
            unread, later = res.get("nicht_lesbar", 0), res.get("später", 0)
            text = "✔ synchron" + (f" · {conf} Konflikt(e)" if conf else "") + \
                (f" · {later} folgen beim nächsten Mal" if later else "") + \
                (f" · ⚠ {unread} Ordner/Dateien nicht lesbar – siehe Protokoll" if unread else "")
            self._status[pid] = (text, YELLOW if conf or unread else GREEN)
            if p and p["trigger"] == "online" and not (conf or unread or later):
                self._status.pop(pid)            # „gesichert – nächste Sicherung ab …“
        elif st == "abgebrochen":
            self._status[pid] = ("abgebrochen – geht beim nächsten Mal weiter", YELLOW)
        else:
            self._status[pid] = (f"⚠ {len(res.get('errors', {}))} Fehler – siehe Protokoll", RED)
        if st == "synchron" and p and is_backup(p):
            self._last_ok[pid] = time.time()
        self._notify_result(pid, p, res)
        if moved or conf or st not in ("synchron", "Entscheidung nötig"):
            detail = (f"↑{res.get('hochladen', 0)} ↓{res.get('herunterladen', 0)} "
                      f"🗑PC {res.get('papierkorb_lokal', 0)} 🗑Server {res.get('papierkorb_server', 0)}"
                      + (f" ⚠ {conf} Konflikt(e)" if conf else ""))
            errs = res.get("errors") or {}
            self.main.log(f"Sync „{name}“: {st} · {detail}" +
                          ("".join(f"\n  {k}: {v}" for k, v in list(errs.items())[:10]) if errs else ""),
                          error=bool(errs) and st != "abgebrochen")
        self._finish(pid)
        if asks and p:
            items = (res.get("plan").ask if res.get("plan") else []) or []
            key = tuple(sorted((i["rel"], i["l_sha"], i["r_sha"]) for i in items))
            if not quiet or self._asked.get(pid) != key:      # gleiche Frage nicht alle 5 Minuten wieder
                self._asked[pid] = key
                self._ask(pid, lambda: self.ask_conflicts(p, items),
                          f"„{name}“: {asks} Datei(en) auf beiden Seiten geändert – bitte entscheiden")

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
        name = p["name"] if p else pid
        again = self._runs.get(pid, {}).get("again")
        if not again:                                    # beim Trennen/Umschalten ist das kein Fehler
            self.main.log(f"Sync „{name}“ fehlgeschlagen: {exc}", error=True)
            self._note_problem(pid, f"„{name}“ fehlgeschlagen: {exc}")
        self._finish(pid)

    # --- Rückfragen und Meldungen -------------------------------------------------------------
    def _ask(self, pid: str, fn, text: str) -> None:
        """Rückfrage stellen – nacheinander, und nur bei offenem Fenster. Sonst meldet sich das Symbol neben der Uhr."""
        self._questions = [q for q in self._questions if q[0] != pid] + [(pid, fn)]
        if not self.main.is_open():
            self.main.notify("Sync braucht dich", text, urgent=True)
        QTimer.singleShot(0, self.show_questions)

    def show_questions(self) -> None:
        from PyQt6.QtWidgets import QApplication
        if self._in_question or not self._questions or not self.main.is_open():
            return
        if QApplication.activeModalWidget() is not None:       # erst den offenen Dialog zu Ende
            QTimer.singleShot(1500, self.show_questions)
            return
        pid, fn = self._questions.pop(0)
        self._in_question = True
        try:
            if self.pair(pid):
                fn()
        finally:
            self._in_question = False
        if self._questions:
            QTimer.singleShot(0, self.show_questions)

    def _ask_preview(self, p: dict, res: dict) -> None:
        answer = PreviewDialog(self, p, res).exec()
        if answer == QDialog.DialogCode.Accepted:
            self.enqueue(p["id"], allow=True)
        elif answer == PreviewDialog.EDIT:
            self._select(p["id"])
            self.edit_pair()

    def _ask_brake(self, pid: str, name: str, res: dict) -> None:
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

    def _note_problem(self, pid: str, text: str) -> None:
        if self._noted.get(pid) != text:                 # dasselbe Problem nicht bei jedem Lauf wieder melden
            self._noted[pid] = text
            self.main.notify("Sync", text, urgent=True)

    def _notify_result(self, pid: str, p: dict | None, res: dict) -> None:
        if not p or res.get("status") == "abgebrochen":
            return
        errs = res.get("errors") or {}
        if errs:
            rel, why = next(iter(errs.items()))
            self._note_problem(pid, f"„{p['name']}“: {len(errs)} Fehler – {rel}: {why}")
            return
        if res.get("status") != "synchron":
            return
        self._noted.pop(pid, None)
        if is_backup(p):
            if res.get("hochladen"):
                self.main.notify("Sicherung fertig", f"„{p['name']}“: {res['hochladen']} neue oder geänderte Datei(en) "
                                 f"auf „{p['profile']}“, Prüfsummen bestätigt.")
            return
        plan = res.get("plan")
        new = [a.rel for a in plan.actions if a.op == "down"] if plan else []
        if new:
            names = ", ".join(posixpath.basename(r) for r in new[:3]) + (f" und {len(new) - 3} weitere" if len(new) > 3 else "")
            self.main.notify(f"Neu von „{p['profile']}“", f"{names}  ({p['name']})")

    def cancel(self, pid: str) -> None:
        if pid in self._runs:
            self._runs[pid]["task"].cancel()

    def cancel_running(self):
        """Knopf „Abbrechen“: den markierten Lauf, sonst den angezeigten."""
        pid = self._shown()
        if pid:
            self.cancel(pid)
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
            if p["paused"] or p["trigger"] != "change" or p.get("source_profile") or not Path(p["local"]).is_dir():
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
        for cur, dirs, files in os.walk(p["local"]) if not is_backup(p) else ():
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
        if p["id"] in self._runs:
            QMessageBox.information(dlg, "Rückgängig", "Gerade läuft ein Abgleich dieses Paars – bitte kurz warten.")
            return
        if h["loser"] == "r" and self.links.backend(p["profile"]) is None:
            self.links.want(p["profile"], now=True)
            QMessageBox.information(dlg, "Rückgängig", f"Verbindung zu „{p['profile']}“ wird aufgebaut – bitte gleich "
                                    "noch einmal versuchen.")
            return
        lost = "PC" if h["loser"] == "l" else "Server"
        if QMessageBox.question(dlg, "Rückgängig", f"„{h['rel']}“: die {lost}-Fassung aus dem Papierkorb "
                                "zurückholen? Die jetzige Fassung dort kommt dafür in den Papierkorb; der nächste "
                                "Abgleich überträgt die zurückgeholte auf die andere Seite.") != QMessageBox.StandardButton.Yes:
            return
        backend = self.links.backend(p["profile"])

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
        if is_backup(p):
            return self._show_versions(p)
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
        b_srv.setEnabled(self.links.is_main(p["profile"]))
        box.exec()
        if box.clickedButton() is b_pc:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(local_trash)))
        elif box.clickedButton() is b_srv:
            self.main.files.jump_remote(remote_trash)
            self.main.tabs.setCurrentWidget(self.main.files)
