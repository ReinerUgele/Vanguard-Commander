# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reiter „Sync“: Ordnerpaare (PC ↔ Server) anlegen, überwachen und abgleichen.

Die Arbeit macht der Kern in :mod:`vanguard_commander.sync`. Dieser Reiter plant nur:
* „Bei Änderung“: lokale Ordner werden überwacht (kurz nach der letzten Änderung abgleichen), der Server wird
  alle 30 s mitgeprüft (ein Abgleich ohne Änderungen kostet nur eine Auflistung).
* „Alle X Minuten“ / „Nur von Hand“.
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
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .. import paths, protocol
from ..config import normalize_sync_pair
from ..sync import LocalSide, PairConfig, RemoteSide, StateDB, SyncEngine
from ..sync.sides import DEFAULT_EXCLUDES, SYNC_DIR, excluded
from ..transfer import fmt_duration, local_delete_problem
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, fmt_bytes

DIRECTIONS = [("both", "⇄ Beidseitig"), ("up", "→ Nur hochladen (PC → Server)"),
              ("down", "← Nur herunterladen (Server → PC)")]
TRIGGERS = [("change", "Bei Änderung"), ("interval", "Alle X Minuten"), ("manual", "Nur von Hand")]
INITIALS = [("", "— bitte wählen —"),
            ("remote", "Server ist das Original → PC wird angeglichen (herunterladen)"),
            ("local", "PC ist das Original → Server wird angeglichen (hochladen)"),
            ("merge", "Zusammenführen → nichts löschen, Unterschiede als Konfliktkopien")]
REMOTE_CHECK_S = 30            # „bei Änderung“: so oft wird der Server mitgeprüft
LOCAL_QUIET_S = 3              # so lange nach der letzten lokalen Änderung warten


def state_path(pair_id: str) -> Path:
    return paths.config_dir() / "sync" / f"{pair_id}.sqlite"


def short(path: str, n: int = 48) -> str:
    return path if len(path) <= n else "…" + path[-(n - 1):]


# ============================================================================ Ordnerwahl auf dem Server
class RemoteFolderDialog(QDialog):
    def __init__(self, parent, backend, start: str):
        super().__init__(parent)
        self.setWindowTitle("Ordner auf dem Server wählen")
        self.resize(520, 460)
        self.backend = backend
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.path = QLineEdit(start or "/")
        self.path.returnPressed.connect(lambda: self.go(self.path.text().strip()))
        row.addWidget(self.path)
        row.addWidget(button("⬆", lambda: self.go(posixpath.dirname(self.cur.rstrip("/")) or "/"), bg="#2c313a",
                             tip="Eine Ebene höher"))
        row.addWidget(button("📁 Neu", self.new_dir, bg="#2c313a", tip="Neuen Ordner hier anlegen"))
        v.addLayout(row)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda it: self.go(it.data(Qt.ItemDataRole.UserRole)))
        v.addWidget(self.list)
        self.info = QLabel("")
        self.info.setStyleSheet(f"color: {GREY};")
        v.addWidget(self.info)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Diesen Ordner nehmen")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.cur = "/"
        self.go(start or "/")

    def go(self, path: str):
        path = protocol.norm_remote(path or "/")
        try:
            entries = self.backend.list_dir(path, quiet=True)
        except Exception as exc:  # noqa: BLE001
            self.info.setText(f"⚠️ {exc}")
            return
        self.cur = path
        self.path.setText(path)
        self.list.clear()
        for e in sorted((e for e in entries if e.get("dir")), key=lambda e: e["name"].lower()):
            it = QListWidgetItem(f"📁 {e['name']}")
            it.setData(Qt.ItemDataRole.UserRole, posixpath.join(path, e["name"]))
            self.list.addItem(it)
        self.info.setText("Doppelklick öffnet einen Ordner.")

    def new_dir(self):
        from PyQt6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(self, "Neuer Ordner", "Name:")
        if ok and name.strip() and "/" not in name:
            try:
                self.backend.mkdir(posixpath.join(self.cur, name.strip()))
                self.go(posixpath.join(self.cur, name.strip()))
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, "Neuer Ordner", str(exc))

    def selected(self) -> str:
        return self.cur


# ============================================================================ Paar anlegen / bearbeiten
class SyncPairDialog(QDialog):
    def __init__(self, tab: "SyncTab", pair: dict | None = None, local: str = "", remote: str = "",
                 profile: str = ""):
        super().__init__(tab)
        self.tab, self.main = tab, tab.main
        self.pair = pair
        self.setWindowTitle("Sync-Paar bearbeiten" if pair else "Ordner synchronisieren")
        self.setMinimumWidth(640)
        p = pair or {}
        v = QVBoxLayout(self)
        form = QFormLayout()
        self.f_name = QLineEdit(p.get("name", ""))
        self.f_name.setPlaceholderText("z. B. Luna docs")
        form.addRow("Name:", self.f_name)

        row = QHBoxLayout()
        self.f_local = QLineEdit(p.get("local", local))
        self.f_local.setPlaceholderText("Ordner auf diesem PC")
        row.addWidget(self.f_local)
        row.addWidget(button("Durchsuchen …", self.pick_local, bg="#2c313a"))
        form.addRow("💻 Ordner auf dem PC:", row)

        self.f_profile = QComboBox()
        names = list(self.main.config.profiles)
        self.f_profile.addItems(names)
        want = p.get("profile") or profile or self.main.current_profile_name()
        if want in names:
            self.f_profile.setCurrentText(want)
        form.addRow("🐧 Server (Profil):", self.f_profile)
        row = QHBoxLayout()
        self.f_remote = QLineEdit(p.get("remote", remote))
        self.f_remote.setPlaceholderText("/pfad/auf/dem/server")
        row.addWidget(self.f_remote)
        row.addWidget(button("Durchsuchen …", self.pick_remote, bg="#2c313a",
                             tip="Geht, wenn der Commander mit diesem Profil verbunden ist"))
        form.addRow("📂 Ordner auf dem Server:", row)

        self.f_init = QComboBox()
        for key, label in INITIALS:
            self.f_init.addItem(label, key)
        if pair:
            self.f_init.setCurrentIndex([k for k, _ in INITIALS].index(p.get("initial", "merge")))
        self.f_init.setToolTip("Welche Seite stimmt? Beim ersten Abgleich wird die andere Seite genau daran "
                               "angeglichen:\nAbweichende Dateien werden ersetzt, Dateien, die nur dort liegen, "
                               "kommen in den Sync-Papierkorb (30 Tage, wiederherstellbar).\nVorher zeigt der "
                               "Commander, was passieren würde, und fragt. Danach gilt die normale Richtung.")
        form.addRow("Erster Abgleich:", self.f_init)
        init_hint = QLabel("Gilt nur für den ersten Abgleich – und wieder, wenn du die Ordner des Paars änderst.")
        init_hint.setStyleSheet(f"color: {GREY};")
        form.addRow("", init_hint)

        self.f_dir = QComboBox()
        for key, label in DIRECTIONS:
            self.f_dir.addItem(label, key)
        self.f_dir.setCurrentIndex([k for k, _ in DIRECTIONS].index(p.get("direction", "both")))
        form.addRow("Richtung:", self.f_dir)
        self.f_del = QCheckBox("Löschungen übertragen")
        self.f_del.setChecked(p.get("propagate_deletes", True))
        self.f_del.setToolTip("An: Was auf einer Seite gelöscht wird, kommt auf der anderen in den Sync-Papierkorb "
                              "(30 Tage).\nAus: „nur hin, nie löschen“ – gut für Sicherungen.")
        form.addRow("", self.f_del)

        row = QHBoxLayout()
        self.f_trig = QComboBox()
        for key, label in TRIGGERS:
            self.f_trig.addItem(label, key)
        self.f_trig.setCurrentIndex([k for k, _ in TRIGGERS].index(p.get("trigger", "change")))
        self.f_min = QSpinBox()
        self.f_min.setRange(1, 24 * 60)
        self.f_min.setSuffix(" min")
        self.f_min.setValue(p.get("interval_min", 15))
        self.f_trig.currentIndexChanged.connect(lambda _i: self.f_min.setEnabled(self.f_trig.currentData() == "interval"))
        self.f_min.setEnabled(self.f_trig.currentData() == "interval")
        row.addWidget(self.f_trig)
        row.addWidget(self.f_min)
        row.addStretch()
        form.addRow("Abgleichen:", row)

        self.f_ex = QPlainTextEdit("\n".join(p.get("excludes", [])))
        self.f_ex.setPlaceholderText("Eigene Ausschlüsse, eins pro Zeile, z. B.\npruefkatalog/\nzeugnisse/\n*.bak")
        self.f_ex.setFixedHeight(80)
        self.f_ex.setToolTip("„name/“ = Ordner dieses Namens (überall) · „docs/zeugnisse/“ = genau dieser Ordner · "
                             "„*.bak“ = Dateien · Groß-/Kleinschreibung egal")
        form.addRow("Nie synchronisieren:", self.f_ex)
        std = QLabel("Immer ausgeschlossen: " + "  ".join(DEFAULT_EXCLUDES))
        std.setWordWrap(True)
        std.setStyleSheet(f"color: {GREY};")
        form.addRow("", std)
        v.addLayout(form)
        hint = QLabel("Sicher: Vor dem ersten Abgleich zeigt der Commander, was passieren würde, und fragt. "
                      "Überschriebenes und Gelöschtes landet im Sync-Papierkorb "
                      f"({SYNC_DIR}/papierkorb, 30 Tage). Jede Datei wird per SHA-256 geprüft; geöffnete Datenbanken "
                      "werden nie angefasst.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {GREEN};")
        v.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.check_and_accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        if not self.f_name.text() and self.f_local.text():
            self.f_name.setText(Path(self.f_local.text()).name)

    def pick_local(self):
        d = QFileDialog.getExistingDirectory(self, "Ordner auf dem PC", self.f_local.text() or str(Path.home()))
        if d:
            self.f_local.setText(str(Path(d)))
            if not self.f_name.text():
                self.f_name.setText(Path(d).name)

    def pick_remote(self):
        prof = self.f_profile.currentText()
        if self.main.backend is None or prof != self.main.current_profile_name():
            QMessageBox.information(self, "Server", f"Zum Durchsuchen bitte zuerst mit „{prof}“ verbinden – "
                                    "oder den Pfad eintippen.")
            return
        dlg = RemoteFolderDialog(self, self.main.backend, self.f_remote.text() or (self.main.conn.home or "/"))
        if dlg.exec():
            self.f_remote.setText(dlg.selected())

    def check_and_accept(self):
        local = self.f_local.text().strip()
        remote = self.f_remote.text().strip()
        if not local or not Path(local).is_dir():
            QMessageBox.warning(self, "Ordner", "Bitte einen vorhandenen Ordner auf dem PC wählen.")
            return
        if problem := local_delete_problem(Path(local)):
            QMessageBox.warning(self, "Ordner", problem.replace("wird nicht gelöscht", "eignet sich nicht zum Synchronisieren"))
            return
        if not remote.startswith("/"):
            QMessageBox.warning(self, "Ordner", "Der Server-Ordner muss ein absoluter Pfad sein (beginnt mit /).")
            return
        remote = protocol.norm_remote(remote)
        if remote == "/" or (problem := protocol.write_problem(posixpath.join(remote, "x"))) or \
                protocol.delete_problem(remote):
            QMessageBox.warning(self, "Ordner", problem or f"{remote} ist ein Systemordner und eignet sich nicht.")
            return
        prof = self.f_profile.currentText()
        if not prof:
            QMessageBox.warning(self, "Server", "Bitte ein Server-Profil wählen.")
            return
        if not self.f_init.currentData():
            QMessageBox.warning(self, "Erster Abgleich", "Bitte festlegen, welche Seite das Original ist – "
                                "oder „Zusammenführen“ wählen.")
            self.f_init.setFocus()
            return
        pid = (self.pair or {}).get("id") or os.urandom(4).hex()
        for other in self.tab.pairs():
            if other["id"] == pid:
                continue
            if other["profile"] == prof and other["remote"] == remote and \
                    os.path.normcase(other["local"]) == os.path.normcase(local):
                QMessageBox.warning(self, "Doppelt", f"Dieses Paar gibt es schon: „{other['name']}“.")
                return
        self.result_pair = normalize_sync_pair({
            "id": pid, "name": self.f_name.text().strip(), "local": str(Path(local)), "profile": prof,
            "remote": remote, "direction": self.f_dir.currentData(), "propagate_deletes": self.f_del.isChecked(),
            "excludes": [x.strip() for x in self.f_ex.toPlainText().splitlines() if x.strip()],
            "trigger": self.f_trig.currentData(), "interval_min": self.f_min.value(),
            "paused": (self.pair or {}).get("paused", False), "initial": self.f_init.currentData()})
        self.accept()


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
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["Name", "💻 PC", "🐧 Server", "Richtung", "Abgleich", "Status",
                                              "Zuletzt"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hh = self.table.horizontalHeader()
        for c in range(7):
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
                             tip="Konfliktkopien anzeigen: „… (Konflikt <Rechner> <Datum>)“")
        self.b_trash = button("🗑️ Papierkorb", self.show_trash,
                              tip="Sync-Papierkorb öffnen – Überschriebenes und Gelöschtes der letzten 30 Tage")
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
            if p["paused"]:
                status, color = "⏸ pausiert", GREY
            else:
                status, color = self._status.get(p["id"], self._initial_status(p))
            last = self._last_text(p)
            vals = [p["name"], m(short(p["local"])), m(f"{p['profile']}: {short(p['remote'], 36)}"),
                    dict(DIRECTIONS)[p["direction"]].split(" (")[0] + ("" if p["propagate_deletes"] else ", nie löschen"),
                    (f"alle {p['interval_min']} min" if p["trigger"] == "interval" else dict(TRIGGERS)[p["trigger"]]),
                    status, last]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, p["id"])
                if c == 5:
                    it.setForeground(QColor(color))
                if c in (1, 2):
                    it.setToolTip(m(p["local"] if c == 1 else f"{p['profile']}: {p['remote']}"))
                t.setItem(r, c, it)
            if p["id"] == keep:
                t.selectRow(r)
        self._update_buttons()

    def _initial_status(self, p: dict) -> tuple[str, str]:
        if self.main.backend is None or self.main.current_profile_name() != p["profile"]:
            return f"wartet auf Verbindung zu „{p['profile']}“", GREY
        return "bereit", BLUE

    def _last_text(self, p: dict) -> str:
        try:
            db = StateDB(state_path(p["id"]))
            runs = db.runs(1)
            db.close()
        except Exception:  # noqa: BLE001
            return ""
        if not runs:
            return "noch nie"
        r = runs[0]
        when = time.strftime("%d.%m. %H:%M", time.localtime(r["started"]))
        files = r["summary"].get("dateien")
        return f"{when} · {r['status']}" + (f" · {files} Dateien" if files is not None else "")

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
                    "Beim ersten Abgleich wird nichts gelöscht.") == QMessageBox.StandardButton.Yes:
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
        if dlg.exec():
            new = dlg.result_pair
            if (new["local"], new["remote"], new["profile"]) != (p["local"], p["remote"], p["profile"]):
                # andere Ordner → alter Stand passt nicht mehr: neu beginnen (erster Abgleich löscht nichts)
                try:
                    state_path(pid).unlink(missing_ok=True)
                except OSError:
                    pass
            p.clear()
            p.update(new)
            self.save()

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
                and self.main.current_profile_name() == p["profile"])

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
                due = (changed > last and now - changed >= LOCAL_QUIET_S) or now - last >= REMOTE_CHECK_S
            if due:
                self.enqueue(p["id"], quiet=True)

    def enqueue(self, pid: str, allow: bool = False, quiet: bool = False):
        p = self.pair(pid)
        if not p:
            return
        if not self._can_run(p):
            if not quiet:
                QMessageBox.information(self, "Sync", f"Für „{p['name']}“ bitte zuerst mit „{p['profile']}“ "
                                        "verbinden." if not p["paused"] else f"„{p['name']}“ ist pausiert.")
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
                         local_label=self.label, remote_label=p["profile"], initial=p.get("initial", "merge"))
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
        if st == "notbremse":
            self._brake.add(pid)
            first = str(res.get("notbremse", "")).startswith("Erster Abgleich")
            self._status[pid] = ("⏳ erster Abgleich – bitte bestätigen" if first else "⛔ Notbremse – bitte prüfen",
                                 YELLOW if first else RED)
            self.main.log(f"Sync „{name}“: {'Vorschau' if first else 'Notbremse'} – {res.get('notbremse')}",
                          error=not first)
            self._finish()
            if QMessageBox.warning(
                    self, "Erster Abgleich" if first else "Notbremse",
                    f"Sync „{name}“ {'– bitte bestätigen' if first else 'angehalten'}:\n\n{res.get('notbremse')}.\n\n"
                    f"Hochladen {res.get('hochladen', 0)} · Herunterladen {res.get('herunterladen', 0)} · "
                    f"Papierkorb PC {res.get('papierkorb_lokal', 0)} · Papierkorb Server {res.get('papierkorb_server', 0)}"
                    "\n\nTrotzdem ausführen? (Alles Gelöschte und Überschriebene landet im Sync-Papierkorb.)",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                self.enqueue(pid, allow=True)
            return
        moved = res.get("hochladen", 0) + res.get("herunterladen", 0) + res.get("papierkorb_lokal", 0) + \
            res.get("papierkorb_server", 0)
        conf = res.get("konflikte", 0)
        if st == "synchron":
            text = "✔ synchron" + (f" · {conf} Konflikt(e)" if conf else "")
            self._status[pid] = (text, YELLOW if conf else GREEN)
        elif st == "abgebrochen":
            self._status[pid] = ("abgebrochen – geht beim nächsten Mal weiter", YELLOW)
        else:
            self._status[pid] = (f"⚠ {len(res.get('errors', {}))} Fehler – siehe Protokoll", RED)
        if moved or conf or st != "synchron":
            detail = (f"↑{res.get('hochladen', 0)} ↓{res.get('herunterladen', 0)} "
                      f"🗑PC {res.get('papierkorb_lokal', 0)} 🗑Server {res.get('papierkorb_server', 0)}"
                      + (f" ⚠ {conf} Konflikt(e)" if conf else ""))
            errs = res.get("errors") or {}
            self.main.log(f"Sync „{name}“: {st} · {detail}" +
                          ("".join(f"\n  {k}: {v}" for k, v in list(errs.items())[:10]) if errs else ""),
                          error=bool(errs))
        self._finish()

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
        found = []
        ex = list(DEFAULT_EXCLUDES) + p["excludes"]
        for cur, dirs, files in os.walk(p["local"]):
            rel = os.path.relpath(cur, p["local"]).replace(os.sep, "/")
            dirs[:] = [d for d in dirs if not excluded((d if rel == "." else f"{rel}/{d}") + "/x", ex)]
            found += [os.path.join(cur, f) for f in files if "(Konflikt " in f]
        if not found:
            QMessageBox.information(self, "Konflikte", f"In „{p['name']}“ gibt es keine Konfliktkopien.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Konflikte – {p['name']}")
        dlg.resize(760, 420)
        v = QVBoxLayout(dlg)
        lbl = QLabel("Hier wurde dieselbe Datei auf beiden Seiten geändert. Beide Fassungen sind erhalten: die eine "
                     "unter dem normalen Namen, die andere als „… (Konflikt <Rechner> <Datum>)“. Vergleichen, das "
                     "Gewünschte behalten, die Kopie löschen – das wird dann auf beide Seiten übertragen.")
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        lst = QListWidget()
        for f in sorted(found):
            it = QListWidgetItem(os.path.relpath(f, p["local"]))
            it.setData(Qt.ItemDataRole.UserRole, f)
            lst.addItem(it)
        v.addWidget(lst)

        def reveal():
            it = lst.currentItem()
            if it is None:
                return
            fm = self.main.files
            path = Path(it.data(Qt.ItemDataRole.UserRole))
            fm._pending_select[False] = path.name
            fm.goto_local(str(path.parent))
            self.main.tabs.setCurrentWidget(fm)
            dlg.accept()

        lst.itemDoubleClicked.connect(lambda _i: reveal())
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        show = QPushButton("Im Dateimanager zeigen")
        bb.addButton(show, QDialogButtonBox.ButtonRole.ActionRole)
        show.clicked.connect(reveal)
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)
        dlg.exec()

    def show_trash(self):
        pid = self._selected_id()
        p = self.pair(pid) if pid else None
        if not p:
            return
        local_trash = Path(p["local"]) / SYNC_DIR / "papierkorb"
        remote_trash = posixpath.join(p["remote"], SYNC_DIR, "papierkorb")
        box = QMessageBox(self)
        box.setWindowTitle(f"Papierkorb – {p['name']}")
        box.setText(f"Überschriebenes und Gelöschtes bleibt 30 Tage erhalten, sortiert nach Datum und Uhrzeit:\n\n"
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
