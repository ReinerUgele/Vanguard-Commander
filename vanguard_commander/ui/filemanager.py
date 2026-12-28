# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Zwei-Fenster-Dateimanager: lokal ↔ Server.

Wichtig gegenüber v5:
* Kein chmod -R / chown -R mehr nach Uploads oder im Editor. Bestehende Dateien behalten Besitzer und
  Rechte, neue Dateien und Ordner erben den Besitzer des Zielordners (macht der Daemon).
* Ordnerinhalte kommen als JSON vom Daemon (keine ls-Auswertung) – Leerzeichen und Links funktionieren.
* Fehler bei einzelnen Dateien werden gesammelt und gemeldet statt verschluckt.
* Lokales Löschen geht in den Papierkorb.
* Suche über alle Unterordner (Enter im Filterfeld): Treffer erscheinen in der Liste, Esc kehrt zurück.
"""

from __future__ import annotations

import html
import json
import os
import posixpath
import sys
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import (
    QEvent, QFile, QFileSystemWatcher, QItemSelectionModel, QMimeData, QStandardPaths, QStorageInfo, Qt, QTimer, QUrl,
)
from PyQt6.QtGui import QColor, QDrag, QGuiApplication
from PyQt6.QtWidgets import (
    QApplication,
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu,
    QScrollArea, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..i18n import tr, tr_msg
from .. import protocol
from .. import search as fsearch
from ..servercopy import PasteError, check_paste, paste_job
from ..transfer import _connectionish, delete_local_job, download_job, fmt_duration, local_delete_problem, upload_job
from ..presets import groups_in_order
from .. import archive, dbdump, imagefile
from .dialogs import FileEditorDialog, TransferDialog
from .msgbox import QMessageBox, plain
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, css, fmt_bytes, icon_button, set_icon_button

ROLE = Qt.ItemDataRole.UserRole
MIME_REMOTE = "application/x-vanguard-remote"
MIME_LOCAL = "application/x-vanguard-local"
MID_W = 46  # schmaler Mittelstreifen mit den Pfeil-Knöpfen
MOD = "Cmd" if sys.platform == "darwin" else tr("Strg")
AUTO_REMOTE_MS = 5000      # so oft schaut die Server-Seite nach Änderungen (nur wenn sichtbar und frei)


class SortItem(QTableWidgetItem):
    """'..' bleibt immer oben; Größe und Datum sortieren numerisch."""

    def __init__(self, text: str, sort_val=None, parent_row: bool = False):
        super().__init__(text)
        self.sort_val = sort_val
        self.parent_row = parent_row

    def __lt__(self, other):
        if not isinstance(other, SortItem):
            return super().__lt__(other)
        tbl = self.tableWidget()
        desc = tbl is not None and tbl.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        if self.parent_row != other.parent_row:
            return (not desc) if self.parent_row else desc
        if self.sort_val is not None and other.sort_val is not None:
            return self.sort_val < other.sort_val
        return super().__lt__(other)


_PSEUDO_FS = {"tmpfs", "devtmpfs", "squashfs", "overlay", "proc", "sysfs", "cgroup", "cgroup2", "devpts",
              "securityfs", "pstore", "bpf", "tracefs", "debugfs", "fusectl", "configfs", "mqueue", "hugetlbfs",
              "autofs", "efivarfs", "nsfs", "ramfs", "binfmt_misc"}


class PlacesCombo(QComboBox):
    """Laufwerke und häufige Orte. Wird bei jedem Aufklappen neu eingelesen (USB-Sticks usw.)."""

    def __init__(self, on_pick):
        super().__init__()
        self.on_pick = on_pick
        self.setMinimumWidth(150)
        self.setToolTip(tr("Laufwerk oder Ort wählen (Alt+L)"))
        self.activated.connect(self._picked)
        self.refill()

    def showPopup(self):
        self.refill()
        super().showPopup()

    def refill(self):
        self.blockSignals(True)
        self.clear()
        self.addItem(tr("💽 Laufwerke / Orte"), "")
        places = [(tr("🏠 Benutzerordner"), str(Path.home()))]
        for label, loc in (("🖥️ Desktop", QStandardPaths.StandardLocation.DesktopLocation),
                           ("📥 Downloads", QStandardPaths.StandardLocation.DownloadLocation),
                           (tr("📄 Dokumente"), QStandardPaths.StandardLocation.DocumentsLocation)):
            p = QStandardPaths.writableLocation(loc)
            if p and Path(p).is_dir():
                places.append((label, p))
        for label, p in places:
            self.addItem(label, p)
        for vol in QStorageInfo.mountedVolumes():
            if not vol.isValid() or not vol.isReady():
                continue
            root = vol.rootPath()
            fs = bytes(vol.fileSystemType()).decode("ascii", "replace")
            if fs in _PSEUDO_FS or (root != "/" and root.startswith(("/sys", "/proc", "/dev", "/run", "/snap",
                                                                     "/boot", "/System/Volumes"))):
                continue
            name = vol.displayName()
            label = root if name in ("", root) else f"{root}  {name}"
            free, total = vol.bytesAvailable(), vol.bytesTotal()
            extra = tr("  ({0} frei von {1})", fmt_bytes(free), fmt_bytes(total)) if total > 0 else ""
            self.addItem(f"💽 {label}{extra}", root)
        self.setCurrentIndex(0)
        self.blockSignals(False)

    def _picked(self, idx: int):
        path = self.itemData(idx)
        self.setCurrentIndex(0)
        if path:
            self.on_pick(path)


def _ts(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


def save_if_unchanged(backend, path: str, base: bytes | None, data: bytes) -> bool:
    """Speichern, wenn die Datei auf dem Server noch die ist, die der Editor geladen hat (base=None: immer)."""
    if base is not None:
        try:
            now = backend.pull_bytes(path)
        except Exception as exc:  # noqa: BLE001 – gelöscht oder unlesbar geworden: nachfragen, außer die Leitung ist weg
            if _connectionish(exc):
                raise
            return False
        if now != base:
            return False
    backend.push_bytes(data, path)
    return True


def _decode_text(data: bytes) -> tuple[str, str] | None:
    """Gibt (Text, Zeilenende) zurück oder None, wenn es keine UTF-8-Textdatei ist."""
    if b"\x00" in data[:8192]:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    eol = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), eol


# ============================================================================ Hintergrund-Jobs
# upload_job / download_job liegen in transfer.py (ohne Qt testbar)


def remote_search_job(backend, root: str, query: str, task) -> dict:
    return fsearch.remote_search(backend, root, query, task.cancelled, lambda n: task.progress.emit((n, "")))


def local_search_job(root: str, query: str, task) -> dict:
    return fsearch.local_search(root, query, task.cancelled, lambda n, d: task.progress.emit((n, d)))


# Server ohne Docker (NAS, BusyBox): verständliche Meldung statt „docker: Kommando nicht gefunden“
NO_DOCKER_GUARD = (tr("PATH=\"$PATH:/usr/local/bin:/snap/bin\"; command -v docker >/dev/null 2>&1 || { echo 'Docker ist auf diesem Server nicht installiert – "
                      "es gibt hier keinen Daemon.'; echo 'Der Commander arbeitet im Nur-SSH-Modus: Dateien, Suche, Sync "
                      "und Terminal funktionieren normal (typisch für NAS-Geräte).'; exit 0; }; "))


SEARCH_TIP = (tr("Tippen filtert die angezeigte Liste – der Ordner bleibt, wo er ist.\n"
                 "Enter oder „Suchen“ durchsucht alle Unterordner; die Treffer erscheinen in einem eigenen Fenster,\n"
                 "dort führt „Im Ordner anzeigen“ (Doppelklick) zur Datei.\n\n"
                 "• bild → alles, was „bild“ im Namen hat\n"
                 "• *.py → genau dieses Muster (* und ? sind Platzhalter)\n"
                 "• docs/*.md → Pfadteile ab dem Startordner\n\n"
                 "Groß-/Kleinschreibung egal. Esc leert das Feld."))


class SearchResultsDialog(QDialog):
    """Treffer einer Suche in einem eigenen Fenster. Die Dateiliste dahinter bleibt unverändert; erst
    „Im Ordner anzeigen“ wechselt dorthin und markiert die Datei. Das Fenster bleibt offen."""

    def __init__(self, tab, remote: bool):
        super().__init__(tab)
        self.tab, self.remote = tab, remote
        self.task = None
        self.setWindowTitle(tr("🔎 Suchergebnisse – ") + ("Server" if remote else "PC"))
        self.setModal(False)
        self.resize(860, 500)
        v = QVBoxLayout(self)
        self.head = QLabel("")
        self.head.setTextFormat(Qt.TextFormat.PlainText)
        self.head.setWordWrap(True)
        self.head.setStyleSheet("font-weight: 600;")
        v.addWidget(self.head)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Name", tr("Ordner"), tr("Größe"), tr("Geändert")])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in (2, 3):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.resizeSection(0, 260)
        self.table.setSortingEnabled(True)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.reveal())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.itemSelectionChanged.connect(self._sel_changed)
        v.addWidget(self.table)
        self.status = QLabel("")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        row = QHBoxLayout()
        self.b_reveal = button(tr("📂 Im Ordner anzeigen"), self.reveal, bg=BLUE,
                               tip=tr("Zum Ordner der Datei wechseln und sie markieren (Doppelklick)"))
        self.b_open = button(tr("📝 Öffnen"), self.open_hit, bg="#2c313a", tip=tr("Datei im Editor öffnen"))
        self.b_copy = button(tr("📋 Pfad kopieren"), self.copy_path, bg="#2c313a")
        self.b_stop = button(tr("⏹ Stopp"), self.stop, bg=RED, tip=tr("Suche abbrechen – bisherige Treffer bleiben"))
        row.addWidget(self.b_reveal)
        row.addWidget(self.b_open)
        row.addWidget(self.b_copy)
        row.addStretch()
        row.addWidget(self.b_stop)
        row.addWidget(button(tr("Schließen"), self.close, bg="#2c313a"))
        v.addLayout(row)
        self._sel_changed()

    # --- Ablauf ------------------------------------------------------------------------------
    def begin(self, query: str, root: str, task):
        self.task = task
        self.query, self.root = query, root
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.head.setText(tr("„{0}“ in {1}", query, self.tab.main.masker.text(root) if self.remote else root))
        self.status.setStyleSheet("")
        self.status.setText(tr("🔎 Suche läuft …"))
        self.b_stop.setEnabled(True)
        self._sel_changed()

    def progress(self, n: int, cur: str):
        where = f" · {self.tab.main.masker.text(cur) if self.remote else cur}" if cur else ""
        self.status.setText(tr("🔎 Suche läuft … {0} Treffer{1}", n, where))

    def finish(self, res: dict):
        self.b_stop.setEnabled(False)
        masked = self.tab.main.masker.text if self.remote else (lambda x: x)
        t = self.table
        t.setSortingEnabled(False)
        t.setRowCount(0)
        join = posixpath if self.remote else os.path
        for h in res["hits"]:
            r = t.rowCount()
            t.insertRow(r)
            icon = "🔗" if h.get("link") else ("📁" if h["dir"] else "📄")
            name = h.get("name") or join.basename(h["full"].rstrip("/\\"))
            it = SortItem(masked(f"{icon} {name}"), (0 if h["dir"] else 1, name.lower()), False)
            it.setData(ROLE, h)
            if h["dir"]:
                it.setForeground(QColor(GREEN if self.remote else BLUE))
            t.setItem(r, 0, it)
            t.setItem(r, 1, SortItem(masked(join.dirname(h["full"].rstrip("/\\"))), None, False))
            t.setItem(r, 2, SortItem("" if h["size"] < 0 else fmt_bytes(h["size"]), h["size"], False))
            t.setItem(r, 3, SortItem(_ts(h["mtime"]), h["mtime"], False))
        t.setSortingEnabled(True)
        n = len(res["hits"])
        extra = ""
        if res.get("truncated"):
            extra += tr(" · nur die ersten {0} – Begriff genauer fassen", fsearch.DEFAULT_LIMIT)
        if res.get("cancelled"):
            extra += tr(" · abgebrochen")
        if self.remote and getattr(self.tab.main.backend, "kind", "") == "ssh":
            extra += tr(" · ohne root: geschützte Ordner übersprungen")
        self.status.setStyleSheet(f"color: {GREEN if n else YELLOW};")
        self.status.setText((tr("✔ {0} Treffer", n) if n else tr("Nichts gefunden – die Dateiliste bleibt, wo sie war.")) + extra)
        if n:
            t.selectRow(0)
        self._sel_changed()

    def failed(self, exc):
        self.b_stop.setEnabled(False)
        self.status.setStyleSheet(f"color: {RED};")
        self.status.setText(self.tab.main.masker.text(tr("⚠️ Suche fehlgeschlagen: {0}", exc)))

    def running(self) -> bool:
        return self.task is not None and self.task.isRunning()

    def stop(self):
        if self.running():
            self.task.cancel()
            self.status.setText(tr("Breche ab …"))

    def closeEvent(self, ev):
        self.stop()
        super().closeEvent(ev)

    # --- Treffer ------------------------------------------------------------------------------
    def hit(self) -> dict | None:
        rows = {i.row() for i in self.table.selectedIndexes()}
        if not rows:
            return None
        it = self.table.item(min(rows), 0)
        return it.data(ROLE) if it is not None else None

    def _sel_changed(self):
        h = self.hit()
        self.b_reveal.setEnabled(h is not None)
        self.b_copy.setEnabled(h is not None)
        self.b_open.setEnabled(h is not None and not h["dir"])

    def reveal(self):
        h = self.hit()
        if h is not None:
            self.tab.reveal(self.remote, h)

    def open_hit(self):
        h = self.hit()
        if h is not None and not h["dir"]:
            (self.tab.preview if imagefile.kind(h["name"]) else self.tab.edit_file)(self.remote, h)

    def copy_path(self):
        h = self.hit()
        if h is not None:
            QGuiApplication.clipboard().setText(h["full"])

    def _menu(self, pos):
        h = self.hit()
        if h is None:
            return
        m = QMenu(self)
        m.addAction(tr("📂 Im Ordner anzeigen"), self.reveal)
        if not h["dir"]:
            m.addAction(tr("📝 Öffnen"), self.open_hit)
        m.addAction(tr("📋 Pfad kopieren"), self.copy_path)
        m.exec(self.table.viewport().mapToGlobal(pos))


# ============================================================================ Oberfläche
class FileManagerTab(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.local_path = Path.home()
        self.remote_path = "/"
        self._remote_entries: dict[str, dict] = {}
        # Suche: Treffer in einem eigenen Fenster je Seite – die Dateiliste bleibt, wo sie ist
        self._search_dlg: dict[bool, SearchResultsDialog | None] = {False: None, True: None}
        self._pending_select: dict[bool, str] = {False: "", True: ""}         # nach dem Laden markieren
        self._clip: dict | None = None        # Server-Zwischenablage (Strg+X / Strg+C → Strg+V)
        # automatisch aktualisieren: lokal meldet das System Änderungen, auf dem Server wird nachgesehen
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._local_changed)
        self._local_timer = QTimer(self)
        self._local_timer.setSingleShot(True)
        self._local_timer.timeout.connect(self._auto_local)
        self._local_dirty = False
        self._remote_sig: tuple = ()
        self._remote_polling = False
        self._remote_tick = 0
        self._remote_timer = QTimer(self)
        self._remote_timer.setInterval(AUTO_REMOTE_MS)
        self._remote_timer.timeout.connect(self._auto_remote)
        self._build()
        self.refresh_local()
        self._remote_timer.start()

    # --- Aufbau ------------------------------------------------------------------------
    def _build(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        # links: lokal
        wl = QWidget()
        vl = QVBoxLayout(wl)
        vl.setContentsMargins(0, 0, 0, 0)
        nav = QHBoxLayout()
        nav.addWidget(QLabel(tr("<b style='color:{0};'>💻 Lokal:</b>", BLUE)))
        self.l_places = PlacesCombo(self.goto_local)
        nav.addWidget(self.l_places)
        self.l_path = QLineEdit(str(self.local_path))
        self.l_path.returnPressed.connect(self.nav_local)
        nav.addWidget(self.l_path)
        self.l_path.setToolTip(tr("Pfad eingeben und Enter ({0}+L)", MOD))
        nav.addWidget(icon_button("up", self.local_up, BLUE, tr("Eine Ebene höher (Rücktaste oder Alt+↑)")))
        nav.addWidget(icon_button("refresh", self.refresh_local, GREEN, tr("Neu laden (F5)")))
        self.l_auto = self._auto_button()
        nav.addWidget(self.l_auto)
        vl.addLayout(nav)
        vl.addLayout(self._search_row(False))
        self.l_table = self._table(["Name", tr("Größe"), tr("Geändert")], remote=False)
        vl.addWidget(self.l_table)
        bl = QHBoxLayout()
        bl.addWidget(button(tr("📄 Neue Datei"), lambda: self.create_file(False), tip=tr("Neue leere Datei anlegen und "
                            "im Editor öffnen (Umschalt+F4)")))
        bl.addWidget(button(tr("📁 Neuer Ordner"), lambda: self.make_dir(False), tip=tr("Neuen Ordner anlegen (F7)")))
        bl.addWidget(button(tr("🗑️ Papierkorb"), lambda: self.delete(False), tip=tr("Auswahl in den Papierkorb "
                            "verschieben (Entf oder F8)")))
        vl.addLayout(bl)
        self.l_status = QLabel("")
        self.l_status.setTextFormat(Qt.TextFormat.PlainText)
        self.l_status.setStyleSheet(f"color: {GREY};")
        vl.addWidget(self.l_status)
        self.splitter.addWidget(wl)

        # Mitte
        wm = QWidget()
        wm.setFixedWidth(MID_W)
        vm = QVBoxLayout(wm)
        vm.addStretch()
        vm.setContentsMargins(0, 0, 0, 0)
        up = button("➔", self.upload, fg=BLUE, tip=tr("Auswahl links hochladen ({0}+→ oder F6)", MOD))
        down = button("⬅", self.download, fg=BLUE, tip=tr("Auswahl rechts herunterladen ({0}+← oder F6)", MOD))
        for b in (up, down):
            b.setFixedSize(MID_W - 8, 34)
        vm.addWidget(up, alignment=Qt.AlignmentFlag.AlignHCenter)
        vm.addWidget(down, alignment=Qt.AlignmentFlag.AlignHCenter)
        vm.addStretch()
        self.splitter.addWidget(wm)

        # rechts: Server
        wr = QWidget()
        vr = QVBoxLayout(wr)
        vr.setContentsMargins(0, 0, 0, 0)
        nav = QHBoxLayout()
        nav.addWidget(QLabel(f"<b style='color:{GREEN};'>🐧 Server:</b>"))
        self.r_path = QLineEdit(self.remote_path)
        self.r_path.returnPressed.connect(lambda: self.jump_remote(self.r_path.text().strip()))
        nav.addWidget(self.r_path)
        self.r_path.setToolTip(tr("Pfad auf dem Server eingeben und Enter ({0}+L)", MOD))
        nav.addWidget(icon_button("up", self.remote_up, BLUE, tr("Eine Ebene höher (Rücktaste oder Alt+↑)")))
        nav.addWidget(icon_button("refresh", self.refresh_remote, GREEN, tr("Neu laden (F5)")))
        self.r_auto = self._auto_button()
        nav.addWidget(self.r_auto)
        vr.addLayout(nav)
        vr.addLayout(self._search_row(True))
        self.r_table = self._table(["Name", tr("Größe"), tr("Geändert"), tr("Rechte"), tr("Besitzer")], remote=True)
        vr.addWidget(self.r_table)
        self.r_clip = QLabel("")
        self.r_clip.setVisible(False)
        self.r_clip.setStyleSheet(f"color: {YELLOW}; padding: 2px 4px;")
        self.r_clip.setToolTip(tr("Server-Zwischenablage: im Zielordner Strg+V (oder Rechtsklick → Einfügen).\n"
                                  "Die Daten bleiben dabei auf dem Server – nichts läuft durchs Netz."))
        self.r_clip.linkActivated.connect(lambda _l: self.clear_clip())
        vr.addWidget(self.r_clip)
        br = QHBoxLayout()
        br.addWidget(button(tr("📄 Neue Datei"), lambda: self.create_file(True), tip=tr("Neue leere Datei auf dem Server "
                            "anlegen und im Editor öffnen (Umschalt+F4)")))
        br.addWidget(button(tr("📁 Neuer Ordner"), lambda: self.make_dir(True), tip=tr("Neuen Ordner auf dem Server "
                            "anlegen (F7)")))
        br.addWidget(button(tr("🗑️ Löschen"), lambda: self.delete(True), tip=tr("Auswahl endgültig löschen – auf dem "
                            "Server gibt es keinen Papierkorb (Entf oder F8)")))
        vr.addLayout(br)
        self.r_status = QLabel("")
        self.r_status.setTextFormat(Qt.TextFormat.PlainText)
        self.r_status.setStyleSheet(f"color: {GREY};")
        vr.addWidget(self.r_status)
        self.splitter.addWidget(wr)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setStretchFactor(2, 1)
        self.splitter.setChildrenCollapsible(False)
        self._equalized = False
        self._handles = [self.splitter.handle(i) for i in (1, 2)]
        for h in self._handles:
            h.installEventFilter(self)
            h.setToolTip(tr("Doppelklick: beide Seiten gleich breit"))
        layout.addWidget(self.splitter, stretch=5)

        # Seitenleiste
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(190)
        self.side = QWidget()
        self.side_layout = QVBoxLayout(self.side)
        self.side_layout.setContentsMargins(2, 0, 2, 0)
        self.side_layout.setSpacing(2)
        scroll.setWidget(self.side)
        layout.addWidget(scroll, stretch=0)
        for w in (self.l_path, self.r_path, self.l_filter, self.r_filter):
            w.installEventFilter(self)
        self.rebuild_sidebar()

    def _auto_button(self):
        from PyQt6.QtWidgets import QPushButton
        b = QPushButton("Auto")
        b.setCheckable(True)
        b.setChecked(self.auto_refresh_enabled())
        b.setToolTip(tr("Automatisch aktualisieren: neue, geänderte und gelöschte Dateien erscheinen von selbst.\n"
                        "Lokal sofort, auf dem Server spätestens nach {0} s. "
                        "Markierung und Position in der Liste bleiben erhalten.\nGilt für beide Seiten.", AUTO_REMOTE_MS // 1000))
        b.setStyleSheet(css("QPushButton { background-color: #242830; color: #7f848e; border: 1px solid #3a414c; "
                        "border-radius: 4px; padding: 3px 7px; font-weight: 600; }"
                        f"QPushButton:checked {{ background-color: #1d2a22; color: {GREEN}; border-color: #335f3b; }}"))
        b.setMinimumHeight(30)
        b.toggled.connect(self.set_auto_refresh)
        return b

    def auto_refresh_enabled(self) -> bool:
        return bool(self.main.config.data.get("auto_refresh", True))

    def set_auto_refresh(self, on: bool):
        self.main.config.data["auto_refresh"] = bool(on)
        try:
            self.main.config.save()
        except Exception:  # noqa: BLE001
            pass
        for b in (getattr(self, "l_auto", None), getattr(self, "r_auto", None)):
            if b is not None and b.isChecked() != on:
                b.blockSignals(True)
                b.setChecked(on)
                b.blockSignals(False)
        self._watch_local()
        if on:
            self.refresh_local()
            self.refresh_remote()

    # --- automatisch aktualisieren ------------------------------------------------------
    def _watch_local(self):
        dirs = self._watcher.directories()
        if dirs:
            self._watcher.removePaths(dirs)
        if self.auto_refresh_enabled() and self.local_path.is_dir():
            self._watcher.addPath(str(self.local_path))

    def _busy_ui(self) -> bool:
        """Nicht dazwischenfunken, während die Maus gedrückt ist (Ziehen, Markieren) oder ein Menü offen ist."""
        return QApplication.mouseButtons() != Qt.MouseButton.NoButton or QApplication.activePopupWidget() is not None

    def _hidden(self) -> bool:
        win = self.window()
        return not self.isVisible() or (win is not None and win.isMinimized())

    def _local_changed(self, path: str):
        if Path(path) != self.local_path:
            return
        if not self._local_timer.isActive():
            # bei laufender Übertragung in diesen Ordner nicht ständig neu zeichnen
            self._local_timer.start(3000 if getattr(self.main, "transfers_running", 0) else 600)

    def _auto_local(self):
        if not self.auto_refresh_enabled():
            return
        if self._hidden() or self._busy_ui():
            self._local_dirty = True
            self._local_timer.start(1500)
            return
        self._local_dirty = False
        self.refresh_local()

    def _auto_remote(self):
        b = self.main.backend
        if b is None or not self.auto_refresh_enabled() or self._remote_polling:
            return
        if self._hidden() or self._busy_ui():
            return
        self._remote_tick += 1
        many = len(self._remote_entries) > 3000
        if (many or getattr(self.main, "transfers_running", 0)) and self._remote_tick % 3:
            return                         # große Ordner / laufende Übertragung: nur alle 15 s
        path = self.remote_path
        self._remote_polling = True

        def ok(entries):
            self._remote_polling = False
            if path != self.remote_path or self._busy_ui():
                return
            if self._signature(entries) != self._remote_sig:
                self._fill_remote(path, entries)

        def fail(_exc):
            self._remote_polling = False   # still: das normale Aktualisieren meldet Fehler

        self.main.tasks.run(b.list_dir, path, quiet=True, on_ok=ok, on_fail=fail)

    @staticmethod
    def _signature(entries: list[dict]) -> tuple:
        return tuple(sorted((e["name"], e.get("size"), e.get("mtime"), e.get("mode"), e.get("owner"),
                             e.get("target")) for e in entries))

    def _keep_view(self, t: QTableWidget):
        """Markierung, aktuelle Zeile und Bildlaufposition merken – nach dem Neuzeichnen wiederherstellen."""
        sel = {t.item(i.row(), 0).data(ROLE).get("name") for i in t.selectedIndexes()
               if i.column() == 0 and t.item(i.row(), 0) is not None}
        cur = t.item(t.currentRow(), 0) if t.currentRow() >= 0 else None
        cur_name = cur.data(ROLE).get("name") if cur is not None else None
        scroll = t.verticalScrollBar().value()

        def restore():
            if not sel and cur_name is None:
                t.verticalScrollBar().setValue(scroll)
                return
            t.blockSignals(True)
            t.clearSelection()
            mode = t.selectionMode()
            t.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
            for r in range(t.rowCount()):
                it = t.item(r, 0)
                if it is None or it.data(ROLE).get("parent"):
                    continue
                name = it.data(ROLE).get("name")
                if name in sel:
                    t.selectRow(r)
                if name == cur_name:
                    t.setCurrentCell(r, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            t.setSelectionMode(mode)
            t.blockSignals(False)
            t.verticalScrollBar().setValue(scroll)
        return restore

    def _search_row(self, remote: bool) -> QHBoxLayout:
        row = QHBoxLayout()
        f = QLineEdit()
        f.setPlaceholderText(tr("🔍 Filtern …   Enter: in allen Unterordnern suchen (eigenes Fenster)"))
        f.setClearButtonEnabled(True)
        f.setToolTip(SEARCH_TIP)
        f.textChanged.connect(lambda q, r=remote: self._filter_changed(r, q))
        f.returnPressed.connect(lambda r=remote: self.start_search(r))
        scope = QComboBox()
        scope.addItem(tr("📂 Ab hier"), "here")
        scope.addItem(tr("🌍 Ganzer Server") if remote else tr("💽 Ganzes Laufwerk"), "all")
        scope.setToolTip(tr("Wo gesucht wird:\n• Ab hier: aktueller Ordner mit allen Unterordnern\n• ") +
                         (tr("Ganzer Server: ab / (ohne /proc, /sys, /dev, /run)") if remote else
                          tr("Ganzes Laufwerk: das ganze Laufwerk des aktuellen Ordners (kann dauern)")))
        btn = icon_button("search", lambda r=remote: self._search_clicked(r), YELLOW,
                          tr("In allen Unterordnern suchen (Enter im Filterfeld)"), text=tr("Suchen"))
        row.addWidget(f, 1)
        row.addWidget(scope)
        row.addWidget(btn)
        if remote:
            self.r_filter, self.r_scope, self.r_search_btn = f, scope, btn
        else:
            self.l_filter, self.l_scope, self.l_search_btn = f, scope, btn
        return row

    def _table(self, headers, remote: bool) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setSortingEnabled(True)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i in range(1, len(headers)):
            t.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        t.cellDoubleClicked.connect(lambda r, _c: self._activate(remote, r))
        t.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        t.customContextMenuRequested.connect(lambda pos: self._context(remote, pos))
        t.sortByColumn(0, Qt.SortOrder.AscendingOrder)

        def key_press(ev, tbl=t):
            k = ev.key()
            mods = ev.modifiers()
            ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
            shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
            alt = bool(mods & Qt.KeyboardModifier.AltModifier)
            K = Qt.Key
            if k == K.Key_Tab.value and not ctrl:
                self.focus_table(not remote)              # Tab: andere Seite
            elif k in (K.Key_Delete.value, K.Key_F8.value):
                self.delete(remote)
            elif k in (K.Key_Return.value, K.Key_Enter.value) and tbl.currentRow() >= 0:
                self._activate(remote, tbl.currentRow())
            elif k == K.Key_Backspace.value or (alt and k == K.Key_Up.value):
                self.remote_up() if remote else self.local_up()
            elif k == K.Key_F2.value:
                self.rename(remote)
            elif k in (K.Key_Space.value, K.Key_F3.value) and not ctrl and tbl.currentRow() >= 0 and \
                    imagefile.kind((d := tbl.item(tbl.currentRow(), 0).data(ROLE)).get("name", "")) and not d["dir"]:
                self.preview(remote, d)
            elif k == K.Key_F4.value and shift:
                self.create_file(remote)
            elif k == K.Key_F4.value:
                sel = self._selected(remote)
                if len(sel) == 1 and not sel[0]["dir"]:
                    self.edit_file(remote, sel[0])
            elif ctrl and k == K.Key_Right.value:
                self.upload()                             # Strg+→: links -> Server
            elif ctrl and k == K.Key_Left.value:
                self.download()                           # Strg+←: Server -> links
            elif k == K.Key_F6.value and shift:
                self.download(move=True) if remote else self.upload(move=True)   # Umschalt+F6: verschieben
            elif k == K.Key_F6.value:
                self.download() if remote else self.upload()
            elif k == K.Key_F7.value:
                self.make_dir(remote)
            elif ctrl and k == K.Key_L.value:
                (self.r_path if remote else self.l_path).setFocus()
                (self.r_path if remote else self.l_path).selectAll()
            elif ctrl and k == K.Key_F.value:
                (self.r_filter if remote else self.l_filter).setFocus()
            elif remote and ctrl and not shift and k == K.Key_X.value:
                self.clip_remote(move=True)
            elif remote and ctrl and not shift and k == K.Key_C.value:
                self.clip_remote(move=False)
            elif remote and ctrl and not shift and k == K.Key_V.value:
                self.paste_remote()
            elif ctrl and shift and k == K.Key_C.value:
                sel = self._selected(remote)
                if sel:
                    self._copy_path("\n".join(d["full"] for d in sel))
            elif not remote and alt and k == K.Key_L.value:
                self.l_places.showPopup()
            else:
                QTableWidget.keyPressEvent(tbl, ev)

        t.keyPressEvent = key_press
        self._enable_dnd(t, remote)
        return t

    # --- Drag & Drop ---------------------------------------------------------------------
    def _enable_dnd(self, t: QTableWidget, remote: bool):
        """Ziehen zwischen lokal und Server; auf die Server-Seite auch aus dem Explorer/Finder.
        Ablegen auf einer Ordnerzeile überträgt in diesen Ordner, sonst in den aktuell angezeigten."""
        t.setDragEnabled(True)
        t.setAcceptDrops(True)
        t.viewport().setAcceptDrops(True)
        t.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        t.setDefaultDropAction(Qt.DropAction.CopyAction)
        t.setDropIndicatorShown(False)

        def start_drag(_actions, tbl=t):
            sel = self._selected(remote)
            if not sel:
                return
            mime = QMimeData()
            if remote:
                mime.setData(MIME_REMOTE, json.dumps(sel).encode("utf-8"))
            else:
                mime.setUrls([QUrl.fromLocalFile(d["full"]) for d in sel])
                mime.setData(MIME_LOCAL, b"1")
            drag = QDrag(tbl)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.CopyAction)

        def accepts(mime) -> bool:
            if remote:
                return mime.hasUrls() and not mime.hasFormat(MIME_REMOTE) and any(u.isLocalFile() for u in mime.urls())
            return mime.hasFormat(MIME_REMOTE)

        def drag_enter(ev):
            if accepts(ev.mimeData()) and (not remote or self.main.backend is not None):
                ev.setDropAction(Qt.DropAction.CopyAction)
                ev.accept()
            else:
                ev.ignore()

        def drop(ev, tbl=t):
            mime = ev.mimeData()
            if not accepts(mime):
                ev.ignore()
                return
            ev.setDropAction(Qt.DropAction.CopyAction)
            ev.accept()
            row = tbl.rowAt(int(ev.position().y()))
            target = None
            if row >= 0 and tbl.item(row, 0) is not None:
                d = tbl.item(row, 0).data(ROLE)
                if d.get("dir") and not d.get("parent"):
                    target = d["full"]
            if remote:
                items = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
                # erst nach dem Ablegen weiterarbeiten – Dialoge während des Ziehens sind unter Windows heikel
                move = bool(QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
                QTimer.singleShot(0, lambda: self.upload(items, target, move=move))
            else:
                entries = json.loads(bytes(mime.data(MIME_REMOTE)).decode("utf-8"))
                move = bool(QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
                QTimer.singleShot(0, lambda: self.download(entries, Path(target) if target else None, move=move))

        t.startDrag = start_drag
        t.dragEnterEvent = drag_enter
        t.dragMoveEvent = drag_enter
        t.dropEvent = drop

    def rebuild_sidebar(self):
        lay = self.side_layout
        while lay.count():
            item = lay.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()

        def head(text):
            lbl = QLabel(f"<b>{text}</b>")
            lbl.setStyleSheet("margin-top: 6px;")
            lay.addWidget(lbl)

        prof = self.main.current_profile()
        head(tr("📌 Lesezeichen"))
        home = self.main.conn.home if self.main.conn else ""
        if home:
            lay.addWidget(button("🏠 Home", lambda: self.jump_remote(home), tip=tr("Zum Home-Ordner: {0}", home)))
        lay.addWidget(button("📁 /", lambda: self.jump_remote("/"), tip=tr("Zum obersten Ordner des Servers")))
        for bm in prof.get("bookmarks", []):
            b = button(f"📁 {bm['name']}", lambda p=bm["path"]: self.jump_remote(p),
                       tip=tr("{0}\n(Rechtsklick: Lesezeichen entfernen)", bm['path']))
            b.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            b.customContextMenuRequested.connect(lambda _pos, p=bm["path"]: self._remove_bookmark(p))
            lay.addWidget(b)
        lay.addWidget(button(tr("➕ Aktuellen Ordner merken"), self._add_bookmark, bg="#2c313a",
                             tip=tr("Den rechts angezeigten Server-Ordner als Lesezeichen speichern")))

        head(tr("🛠️ Wartung (root)"))
        lay.addWidget(button("📦 apt update", lambda: self.main.run_cmd(
            "apt-get update", as_root=True, timeout=1800, title="apt update"), bg="#223344", fg=BLUE,
            tip=tr("Paketlisten neu laden (apt-get update, als root)")))
        lay.addWidget(button("⬆️ apt upgrade", self._apt_upgrade, bg="#223344", fg=BLUE,
                             tip=tr("Alle Pakete aktualisieren (apt-get upgrade -y, als root, mit Rückfrage)")))
        lay.addWidget(button(tr("📡 Systemlog live"), lambda: self.main.open_live(
            tr("Systemlog"), "journalctl -f -n 100 --no-pager", as_root=True), bg="#223344", fg=YELLOW,
            tip=tr("Systemprotokoll live mitlesen (journalctl -f)")))

        lay.addWidget(button(tr("🖧 Auf mehreren Servern …"), self._multi_run, bg="#223344", fg=BLUE,
                             tip=tr("Einen Befehl auf mehreren Servern zugleich ausführen")))

        head(tr("👤 Rechte (Auswahl)"))
        lay.addWidget(button(tr("🔐 Rechte und Besitzer …"), self._perm_selected,
                             tip=tr("Lesen, Schreiben, Ausführen, Besitzer und Gruppe der Auswahl einzeln einstellen")))
        lay.addWidget(button(tr("🌐 Für alle lesbar (a+rX)"), lambda: self._perm("chmod -R a+rX {t}"),
                             tip=tr("Markierten Server-Eintrag samt Inhalt für alle lesbar machen (chmod -R a+rX)")))
        lay.addWidget(button(tr("👤 Besitzer: SSH-Benutzer"), lambda: self._perm("chown -R {u}:{u} {t}"),
                             tip=tr("Markierten Server-Eintrag samt Inhalt dem SSH-Benutzer übergeben (chown -R)")))
        lay.addWidget(button(tr("👑 Besitzer: root"), lambda: self._perm("chown -R root:root {t}"),
                             tip=tr("Markierten Server-Eintrag samt Inhalt root übergeben (chown -R root:root)")))

        for group, cmds in groups_in_order(self.main.config.custom_commands, self.main.current_profile_name()):
            head(f"⚡ {tr_msg(group)}")
            for c in cmds:
                tip = c["cmd"] + (tr("\n(als root)") if c.get("root") else "") + (tr("\n(mit Rückfrage)") if c.get("confirm") else "")
                lay.addWidget(button(f"{'⚠️' if c.get('confirm') else '⚡'} {tr_msg(c['name'])}",
                                     lambda c=c: self.run_custom(c), bg="#2b2d42", fg=YELLOW, tip=tip))

        head(tr("🛡️ Vanguard-Daemon"))
        lay.addWidget(button("🔍 Status", self.daemon_status, tip=tr("Zeigt, ob der Daemon-Container läuft – und in "
                             "welchem Modus der Commander gerade arbeitet")))
        lay.addWidget(button(tr("📡 Protokoll live"), lambda: self.main.open_live(
            tr("Vanguard-Daemon"), NO_DOCKER_GUARD + "docker logs -f --tail 100 vanguard-node", as_root=True), fg=YELLOW,
            tip=tr("Protokoll des Daemons live mitlesen")))
        lay.addWidget(button(tr("🔄 Neu bereitstellen"), self.main.redeploy_daemon, bg="#2e7d32", fg="#ffffff",
                             tip=tr("Daemon-Container neu starten bzw. aktualisieren")))
        lay.addWidget(button(tr("⏏️ Daemon entfernen"), self.main.remove_daemon, bg="#5a1e1e",
                             tip=tr("Daemon-Container vom Server entfernen – danach läuft alles nur über SSH")))
        lay.addStretch()

    def daemon_status(self):
        """Daemon-Status – auch auf Servern ohne Docker (NAS, BusyBox) mit einer verständlichen Antwort."""
        import shlex
        b = self.main.backend
        if b is None:
            QMessageBox.information(self, tr("Nicht verbunden"), tr("Bitte zuerst mit einem Server verbinden."))
            return
        mode = (tr("Verbunden über den Daemon (root, ohne sudo-Abfragen)") if b.kind == "daemon" else
                tr("Verbunden im Nur-SSH-Modus ({0})", getattr(b, 'reason', '') or tr('ohne Daemon')))
        cmd = (f"echo {shlex.quote(mode)}; echo; " + NO_DOCKER_GUARD +
               tr("if [ -z \"$(docker ps -aq --filter name=vanguard-node)\" ]; then "
                  "echo 'Kein Daemon-Container vorhanden – der Commander arbeitet hier über SSH.'; exit 0; fi; "
                  "docker ps -a --filter name=vanguard-node "
                  "--format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}\\t{{.Labels}}'"))
        self.main.run_cmd(cmd, as_root=b.kind != "daemon" and self._has_daemon_setting(), title=tr("Daemon-Status"))

    def _has_daemon_setting(self) -> bool:
        """Ohne Daemon im Profil (z. B. NAS-Vorlage) braucht der Status kein sudo – Docker gibt es dort meist nicht."""
        return self.main.current_profile().get("daemon_mode", "auto") != "off"

    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._equalized:
            self._equalized = True
            QTimer.singleShot(0, self.equalize_panes)

    def equalize_panes(self):
        """Lokal und Server gleich breit (auch per Doppelklick auf einen Trenner)."""
        total = self.splitter.width() - MID_W
        if total > 200:
            self.splitter.setSizes([total // 2, MID_W, total - total // 2])

    # --- Tastatur ------------------------------------------------------------------------
    def focus_table(self, remote: bool):
        t = self.r_table if remote else self.l_table
        t.setFocus()
        if t.currentRow() < 0 and t.rowCount():
            t.selectRow(0)

    def eventFilter(self, obj, ev):
        """Esc / Pfeil runter in Pfad- und Filterfeldern springt zurück in die Liste."""
        if ev.type() == QEvent.Type.MouseButtonDblClick and obj in getattr(self, "_handles", []):
            self.equalize_panes()
            return True
        if ev.type() == QEvent.Type.KeyPress and ev.key() in (Qt.Key.Key_Escape.value, Qt.Key.Key_Down.value):
            remote = obj in (self.r_path, self.r_filter)
            if ev.key() == Qt.Key.Key_Escape.value:
                if obj is self.l_filter or obj is self.r_filter:
                    obj.clear()                       # nur den Filter leeren – kein Ordnerwechsel
                elif obj is self.l_path:
                    obj.setText(str(self.local_path))
                else:
                    obj.setText(self.remote_path)
            self.focus_table(remote)
            return True
        return super().eventFilter(obj, ev)

    def run_custom(self, c: dict):
        if c.get("confirm") and QMessageBox.question(
                self, c["name"], tr("Diesen Befehl{0} ausführen?\n\n{1}", tr(' als root') if c.get('root') else '', c['cmd'])) \
                != QMessageBox.StandardButton.Yes:
            return
        self.main.run_cmd(c["cmd"], as_root=c.get("root", False), title=c["name"], timeout=1800, focus_log=True)

    # --- Lesezeichen ---------------------------------------------------------------------
    def _add_bookmark(self):
        name = self.main.current_profile_name()
        if not name or not self.main.conn:
            return
        label, ok = QInputDialog.getText(self, tr("Lesezeichen"), plain(tr("Name für {0}:", self.remote_path)),
                                         text=posixpath.basename(self.remote_path) or "/")
        if ok and label.strip():
            self.main.config.profiles[name]["bookmarks"].append({"name": label.strip(), "path": self.remote_path})
            self.main.config.save()
            self.rebuild_sidebar()

    def _remove_bookmark(self, path: str):
        name = self.main.current_profile_name()
        if QMessageBox.question(self, tr("Lesezeichen"), tr("Lesezeichen {0} entfernen?", path)) == QMessageBox.StandardButton.Yes:
            bms = self.main.config.profiles[name]["bookmarks"]
            self.main.config.profiles[name]["bookmarks"] = [b for b in bms if b["path"] != path]
            self.main.config.save()
            self.rebuild_sidebar()

    # --- Lokal ---------------------------------------------------------------------------
    def _cd_local(self, path: Path):
        self._leave_search(False)
        self.local_path = path
        self.refresh_local()

    def goto_local(self, path: str):
        p = Path(path)
        if p.is_dir():
            self._cd_local(p)
            self.focus_table(False)
        else:
            QMessageBox.information(self, tr("Lokal"), tr("{0} ist nicht erreichbar (Laufwerk leer?).", path))

    def nav_local(self):
        p = Path(self.l_path.text().strip()).expanduser()
        if p.is_dir():
            self._cd_local(p)

    def local_up(self):
        if self.local_path.parent != self.local_path:
            self._cd_local(self.local_path.parent)

    def refresh_local(self):
        t = self.l_table
        same = getattr(self, "_shown_local", None) == self.local_path
        restore = self._keep_view(t) if same else None
        if not same:
            self._shown_local = self.local_path
            self._watch_local()
        self.l_path.setText(str(self.local_path))
        t.setSortingEnabled(False)
        t.setRowCount(0)
        if self.local_path.parent != self.local_path:
            self._row(t, "..", {"full": str(self.local_path.parent), "dir": True, "parent": True}, -1, 0, BLUE)
        try:
            entries = list(self.local_path.iterdir())
        except OSError as exc:
            QMessageBox.warning(self, tr("Lokal"), tr("Ordner nicht lesbar: {0}", exc))
            entries = []
        for e in entries:
            try:
                is_dir = e.is_dir()
                st = e.stat()
                size, mtime = (-1 if is_dir else st.st_size), st.st_mtime
            except OSError:
                is_dir, size, mtime = False, -1, 0
            self._row(t, f"📁 {e.name}" if is_dir else f"📄 {e.name}",
                      {"full": str(e), "name": e.name, "dir": is_dir}, size, mtime, BLUE if is_dir else None)
        t.setSortingEnabled(True)
        self._filter(t, self.l_filter.text())
        try:
            from PyQt6.QtCore import QStorageInfo as _SI
            vol = _SI(str(self.local_path))
            free = tr(" · {0} frei", fmt_bytes(vol.bytesAvailable())) if vol.isValid() and vol.bytesTotal() > 0 else ""
        except Exception:  # noqa: BLE001
            free = ""
        self.l_status.setText(tr("{0} Einträge{1}", len(entries), free))
        if restore is not None:
            restore()
        self._apply_pending_select(False)

    # --- Server --------------------------------------------------------------------------
    def on_connected(self):
        prof = self.main.current_profile()
        start = prof.get("remote_workdir") or (self.main.conn.home if self.main.conn else "/")
        self.rebuild_sidebar()
        self.jump_remote(start)

    def on_disconnected(self):
        self._leave_search(True)
        self.end_search(True)                            # Server-Treffer passen zu keiner Verbindung mehr
        self.clear_clip()
        self.r_table.setRowCount(0)
        self.r_status.setText("")
        self.rebuild_sidebar()

    def jump_remote(self, path: str):
        if not path:
            return
        if not path.startswith("/"):
            path = posixpath.join(self.main.conn.home if self.main.conn else "/", path)
        self._leave_search(True)
        self.remote_path = protocol.norm_remote(path)
        self.r_path.setText(self.remote_path)
        self.refresh_remote()

    def remote_up(self):
        if self.remote_path != "/":
            self.jump_remote(posixpath.dirname(self.remote_path) or "/")

    def refresh_remote(self):
        b = self.main.backend
        if b is None:
            return
        path = self.remote_path
        self.r_status.setText(tr("Lade …"))
        self.main.tasks.run(b.list_dir, path, on_ok=lambda entries: self._fill_remote(path, entries),
                            on_fail=lambda exc: self._remote_error(path, exc))

    def _remote_error(self, path, exc):
        self.r_status.setText(self.main.masker.text(f"⚠️ {exc}"))
        self.main.log(f"{path}: {exc}", error=True)

    def _fill_remote(self, path: str, entries: list[dict]):
        if path != self.remote_path:
            return  # inzwischen woanders hin navigiert
        t = self.r_table
        same = getattr(self, "_shown_remote", None) == path
        restore = self._keep_view(t) if same else None
        self._shown_remote = path
        self._remote_sig = self._signature(entries)
        t.setSortingEnabled(False)
        t.setRowCount(0)
        self._remote_entries = {}
        if path != "/":
            self._row(t, "..", {"full": posixpath.dirname(path) or "/", "dir": True, "parent": True}, -1, 0, GREEN,
                      remote=True)
        for e in entries:
            e = dict(e, full=posixpath.join(path, e["name"]))
            self._remote_entries[e["name"]] = e
            icon = "🔗" if e["link"] else ("📁" if e["dir"] else "📄")
            label = f"{icon} {e['name']}" + (f"  → {e['target']}" if e["link"] and e.get("target") else "")
            label = self.main.masker.text(label)            # nur Anzeige – Daten bleiben unverändert
            self._row(t, label, e, -1 if e["dir"] else e["size"], e["mtime"], GREEN if e["dir"] else None,
                      remote=True, mode=e["mode"], owner=self.main.masker.text(e["owner"]))
        t.setSortingEnabled(True)
        self._filter(t, self.r_filter.text())
        self.r_status.setText(self.main.masker.text(
            tr("{0} Einträge · {1}", len(entries), self.main.backend.label if self.main.backend else '')))
        if restore is not None:
            restore()
        self._apply_pending_select(True)

    # --- Suche über Unterordner ----------------------------------------------------------
    def _filter_changed(self, remote: bool, query: str):
        """Tippen oder Leeren filtert nur die angezeigte Liste – kein Ordnerwechsel."""
        self._filter(self.r_table if remote else self.l_table, query)

    def _search_widgets(self, remote: bool):
        if remote:
            return self.r_filter, self.r_scope, self.r_search_btn, self.r_status, self.r_table
        return self.l_filter, self.l_scope, self.l_search_btn, self.l_status, self.l_table

    def _running(self, remote: bool) -> bool:
        dlg = self._search_dlg[remote]
        return dlg is not None and dlg.running()

    def _search_clicked(self, remote: bool):
        if self._running(remote):
            self._search_dlg[remote].stop()
        else:
            self.start_search(remote)

    def _set_search_btn(self, remote: bool, running: bool):
        btn = self._search_widgets(remote)[2]
        if running:
            set_icon_button(btn, "stop", RED, tr("Stopp"), tr("Suche abbrechen – bisherige Treffer bleiben stehen"))
        else:
            set_icon_button(btn, "search", YELLOW, tr("Suchen"), tr("In allen Unterordnern suchen (Enter im Filterfeld)"))

    def start_search(self, remote: bool, query: str | None = None, root: str | None = None):
        """Sucht in allen Unterordnern und zeigt die Treffer in einem eigenen Fenster. Die Dateiliste bleibt."""
        f, scope, _btn, _status, _t = self._search_widgets(remote)
        query = (f.text() if query is None else query).strip()
        if not query:
            return
        b = None
        if remote:
            b = self._need_backend()
            if not b:
                return
        if root is None:
            everywhere = scope.currentData() == "all"
            if remote:
                root = "/" if everywhere else self.remote_path
            else:
                root = fsearch.drive_root(str(self.local_path)) if everywhere else str(self.local_path)
        dlg = self._search_dlg[remote]
        if dlg is None:
            dlg = self._search_dlg[remote] = SearchResultsDialog(self, remote)
        dlg.stop()
        state = {"query": query, "root": root}
        self._set_search_btn(remote, True)

        def current() -> bool:
            return dlg.__dict__.get("_state") is state

        def progress(info):
            if current():
                dlg.progress(*info)

        def ok(res):
            if current():
                self._set_search_btn(remote, False)
                dlg.finish(res)

        def fail(exc):
            if current():
                self._set_search_btn(remote, False)
                self.main.log(tr("Suche „{0}“ in {1}: {2}", query, root, exc), error=True)
                dlg.failed(exc)

        if remote:
            task = self.main.tasks.run(remote_search_job, b, root, query, with_task=True,
                                       on_ok=ok, on_fail=fail, on_progress=progress)
        else:
            task = self.main.tasks.run(local_search_job, root, query, with_task=True,
                                       on_ok=ok, on_fail=fail, on_progress=progress)
        dlg._state = state
        dlg.begin(query, root, task)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _leave_search(self, remote: bool):
        """Beim Ordnerwechsel: nur die Ansicht neu aufbauen lassen. Das Suchfenster bleibt offen."""
        if remote:
            self._shown_remote = None
        else:
            self._shown_local = None

    def end_search(self, remote: bool, keep_text: bool = False):
        """Suche abbrechen und das Fenster schließen – die Dateiliste bleibt, wo sie ist."""
        dlg = self._search_dlg[remote]
        if dlg is not None:
            dlg.close()
        self._set_search_btn(remote, False)

    def reveal(self, remote: bool, d: dict):
        """Treffer im eigenen Ordner anzeigen und markieren."""
        f = self._search_widgets(remote)[0]
        f.blockSignals(True)
        f.clear()                                        # sonst blendet der Filter die Datei womöglich aus
        f.blockSignals(False)
        self._pending_select[remote] = d.get("name") or posixpath.basename(d["full"].rstrip("/"))
        if remote:
            self.jump_remote(posixpath.dirname(d["full"].rstrip("/")) or "/")
        else:
            self._cd_local(Path(d["full"]).parent)
        self.focus_table(remote)

    def _apply_pending_select(self, remote: bool):
        name = self._pending_select[remote]
        if not name:
            return
        self._pending_select[remote] = ""
        t = self.r_table if remote else self.l_table
        for r in range(t.rowCount()):
            it = t.item(r, 0)
            if it is not None and it.data(ROLE).get("name") == name and not it.data(ROLE).get("parent"):
                t.selectRow(r)
                t.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
                break

    # --- Tabellenzeilen ------------------------------------------------------------------
    def _row(self, t, name, data, size, mtime, color=None, remote=False, mode="", owner=""):
        r = t.rowCount()
        t.insertRow(r)
        parent = bool(data.get("parent"))
        it = SortItem(name, (0 if data.get("dir") else 1, name.lower()), parent)
        it.setData(ROLE, data)
        if color:
            it.setForeground(QColor(color))
        t.setItem(r, 0, it)
        t.setItem(r, 1, SortItem("" if size < 0 else fmt_bytes(size), size, parent))
        t.setItem(r, 2, SortItem(_ts(mtime) if not parent else "", mtime, parent))
        if remote:
            t.setItem(r, 3, SortItem(mode, None, parent))
            t.setItem(r, 4, SortItem(owner, None, parent))

    @staticmethod
    def _filter(t, query):
        q = query.strip().lower()
        for r in range(t.rowCount()):
            it = t.item(r, 0)
            if it is not None:
                t.setRowHidden(r, bool(q) and not it.data(ROLE).get("parent") and q not in it.text().lower())

    def _selected(self, remote: bool) -> list[dict]:
        t = self.r_table if remote else self.l_table
        rows = sorted({i.row() for i in t.selectedIndexes()})
        out = []
        for r in rows:
            it = t.item(r, 0)
            if it is not None and not it.data(ROLE).get("parent"):
                out.append(it.data(ROLE))
        return out

    def _activate(self, remote: bool, row: int):
        t = self.r_table if remote else self.l_table
        it = t.item(row, 0)
        if it is None:
            return
        d = it.data(ROLE)
        if d["dir"]:
            if remote:
                self.jump_remote(d["full"])
            else:
                self._cd_local(Path(d["full"]))
        elif imagefile.kind(d["name"]):
            self.preview(remote, d)
        elif remote and archive.ending(d["name"]):
            self.unpack(d)
        else:
            self.edit_file(remote, d)

    def _context(self, remote: bool, pos):
        t = self.r_table if remote else self.l_table
        sel = self._selected(remote)
        m = QMenu(self)
        if sel:
            if remote:
                m.addAction(tr("⬅️ Herunterladen ({0})\t{1}+←", len(sel), MOD), lambda: self.download())
                m.addAction(tr("⬅️ Verschieben nach lokal ({0})\tUmschalt+F6", len(sel)), lambda: self.download(move=True))
                m.addSeparator()
                m.addAction(tr("✂️ Ausschneiden ({0})\t{1}+X", len(sel), MOD), lambda: self.clip_remote(move=True))
                m.addAction(tr("📋 Kopieren ({0})\t{1}+C", len(sel), MOD), lambda: self.clip_remote(move=False))
            else:
                m.addAction(tr("➡️ Hochladen ({0})\t{1}+→", len(sel), MOD), lambda: self.upload())
                m.addAction(tr("➡️ Verschieben auf den Server ({0})\tUmschalt+F6", len(sel)), lambda: self.upload(move=True))
            if len(sel) == 1 and imagefile.kind(sel[0]["name"]) and not sel[0]["dir"]:
                m.addAction(tr("🖼️ Bildvorschau (Leertaste)"), lambda: self.preview(remote, sel[0]))
            if len(sel) == 1 and not sel[0]["dir"]:
                m.addAction(tr("📝 Im Editor öffnen"), lambda: self.edit_file(remote, sel[0]))
            if len(sel) == 1:
                m.addAction(tr("✏️ Umbenennen (F2)"), lambda: self.rename(remote))
                m.addAction(tr("📋 Pfad kopieren ({0}+Umschalt+C)", MOD), lambda: self._copy_path(sel[0]["full"]))
            if remote:
                m.addSeparator()
                m.addAction(tr("🔐 Rechte und Besitzer …"), lambda: self.permissions(sel))
                m.addAction(tr("🗜️ Packen … ({0})", len(sel)), lambda: self.pack(sel))
                if len(sel) == 1 and not sel[0]["dir"] and archive.ending(sel[0]["name"]):
                    m.addAction(tr("📦 Entpacken in eigenen Ordner"), lambda: self.unpack(sel[0]))
                    m.addAction(tr("📄 Inhalt des Archivs anzeigen"), lambda: self.main.open_live(
                        sel[0]["name"], archive.list_command(sel[0]["full"])))
                if len(sel) == 1 and not sel[0]["dir"] and dbdump.is_sqlite(sel[0]["name"]):
                    m.addAction(tr("🗄️ SQLite-Datenbank sicher kopieren …"), lambda: self.main.server_tab.databases.dump_sqlite(sel[0]["full"]))
            m.addSeparator()
            m.addAction(tr("🗑️ Löschen") if remote else tr("🗑️ In den Papierkorb"), lambda: self.delete(remote))
            m.addSeparator()
        # Synchronisation
        if not remote:
            src = sel[0]["full"] if len(sel) == 1 and sel[0]["dir"] else str(self.local_path)
            m.addAction(tr("🔁 Ordner synchronisieren mit … ({0})", Path(src).name or src),
                        lambda: self.main.sync_tab.new_pair(local=src))
        elif self.main.backend is not None:
            src = sel[0]["full"] if len(sel) == 1 and sel[0]["dir"] else self.remote_path
            m.addAction(tr("🔁 Ordner synchronisieren mit … ({0})", posixpath.basename(src) or src),
                        lambda: self.main.sync_tab.new_pair(remote=src, profile=self.main.current_profile_name()))
        if self.main.backend is not None:
            m.addAction(tr("🔁 Diese beiden Ordner synchron halten (links ⇄ rechts)"),
                        lambda: self.main.sync_tab.new_pair(local=str(self.local_path), remote=self.remote_path,
                                                            profile=self.main.current_profile_name()))
        m.addSeparator()
        if remote and self._clip:
            verb = tr("verschieben") if self._clip["move"] else tr("kopieren")
            m.addAction(tr("📥 Einfügen – {0} Element(e) hierher {1}\t{2}+V", len(self._clip['paths']), verb, MOD),
                        self.paste_remote)
            m.addSeparator()
        m.addAction(tr("📄 Neue Datei …"), lambda: self.create_file(remote))
        m.addAction(tr("📁 Neuer Ordner …"), lambda: self.make_dir(remote))
        m.addAction(tr("🔄 Aktualisieren (F5)"), self.refresh_remote if remote else self.refresh_local)
        m.exec(t.viewport().mapToGlobal(pos))

    # --- Bildvorschau, Rechte, Archive --------------------------------------------------------
    def preview(self, remote: bool, d: dict):
        """Bilder des Ordners in der angezeigten Reihenfolge (Sortierung und Filter) zum Durchblättern."""
        from .image_view import ImagePreview, images
        if remote and self._need_backend() is None:
            return
        t = self.r_table if remote else self.l_table
        rows = [t.item(r, 0).data(ROLE) for r in range(t.rowCount()) if t.item(r, 0) is not None and not t.isRowHidden(r)]
        pics = images(rows)
        idx = next((i for i, x in enumerate(pics) if x["full"] == d["full"]), None)
        if idx is None:                                  # z. B. ein Suchtreffer aus einem anderen Ordner
            pics, idx = [d], 0
        ImagePreview(self, remote, pics, idx).show()

    def permissions(self, sel: list[dict]):
        from .file_tools import PermDialog
        dlg = PermDialog(self, self.main, sel)
        if dlg.exec() and dlg.command:
            self.main.run_cmd(dlg.command, as_root=True, timeout=1800, on_done=self._tool_done(tr("Rechte ändern")))

    def pack(self, sel: list[dict]):
        from .file_tools import PackDialog
        names = [d["name"] for d in sel]
        dlg = PackDialog(self, self.remote_path, names)
        if dlg.exec():
            target, fmt = dlg.target()
            self.main.open_live(tr("Packen · {0}", posixpath.basename(target)),
                                archive.pack_command(self.remote_path, names, target, fmt),
                                on_finished=lambda _rc: self.refresh_remote())

    def unpack(self, d: dict):
        end = archive.ending(d["name"])
        folder = posixpath.dirname(d["full"])
        stem = d["name"][:-len(end)]
        taken = {e["name"] for e in self._remote_entries.values()} if folder == self.remote_path else set()
        name, i = stem, 2
        while name in taken:
            name, i = f"{stem} ({i})", i + 1
        if QMessageBox.question(self, tr("Entpacken"), tr("„{0}“ in den neuen Ordner „{1}“ entpacken?",
                                                          d["name"], name)) == QMessageBox.StandardButton.Yes:
            self.main.open_live(tr("Entpacken · {0}", d["name"]), archive.unpack_command(d["full"], posixpath.join(folder, name)),
                                on_finished=lambda _rc: self.refresh_remote())

    def _tool_done(self, title: str):
        def done(res, err):
            self.refresh_remote()
            if err or not res.ok:
                QMessageBox.warning(self, title, self.main.masker.text((err or res.text())[:1500]))
        return done

    @staticmethod
    def _copy_path(path: str):
        from PyQt6.QtGui import QGuiApplication
        QGuiApplication.clipboard().setText(path)

    # --- Aktionen ------------------------------------------------------------------------
    def _need_backend(self):
        if self.main.backend is None:
            QMessageBox.information(self, tr("Nicht verbunden"), tr("Bitte zuerst mit einem Server verbinden."))
            return None
        return self.main.backend

    def create_file(self, remote: bool):
        name, ok = QInputDialog.getText(self, tr("Neue Datei"), tr("Dateiname:"))
        name = name.strip()
        if not ok or not name or "/" in name or "\\" in name:
            return
        if remote:
            b = self._need_backend()
            if not b:
                return
            target = posixpath.join(self.remote_path, name)
            if name in self._remote_entries:
                QMessageBox.warning(self, tr("Neue Datei"), tr("Datei existiert bereits."))
                return
            self.main.tasks.run(b.push_bytes, b"", target,
                                on_ok=lambda _r: (self.refresh_remote(), self.edit_file(True, {"full": target, "name": name})),
                                on_fail=lambda e: QMessageBox.warning(self, tr("Neue Datei"), str(e)))
        else:
            p = self.local_path / name
            if p.exists():
                QMessageBox.warning(self, tr("Neue Datei"), tr("Datei existiert bereits."))
                return
            p.touch()
            self.refresh_local()
            self.edit_file(False, {"full": str(p), "name": name})

    def rename(self, remote: bool):
        sel = self._selected(remote)
        if len(sel) != 1:
            return
        d = sel[0]
        old = d.get("name") or (posixpath.basename(d["full"]) if remote else Path(d["full"]).name)
        new, ok = QInputDialog.getText(self, tr("Umbenennen"), plain(tr("Neuer Name für „{0}“:", old)), text=old)
        new = new.strip()
        if not ok or not new or new == old or "/" in new or "\\" in new:
            return
        if remote:
            b = self._need_backend()
            if not b:
                return
            src = d["full"]
            dst = posixpath.join(posixpath.dirname(src), new)
            self.main.tasks.run(b.rename, src, dst,
                                on_ok=lambda _r: (self.main.log(tr("Umbenannt: {0} → {1}", src, new)), self.refresh_remote()),
                                on_fail=lambda e: QMessageBox.warning(self, tr("Umbenennen"), str(e)))
        else:
            src = Path(d["full"])
            dst = src.with_name(new)
            if dst.exists():
                QMessageBox.warning(self, tr("Umbenennen"), tr("{0} existiert bereits.", new))
                return
            try:
                src.rename(dst)
            except OSError as exc:
                QMessageBox.warning(self, tr("Umbenennen"), str(exc))
            self.refresh_local()

    def make_dir(self, remote: bool):
        name, ok = QInputDialog.getText(self, tr("Neuer Ordner"), tr("Ordnername:"))
        name = name.strip()
        if not ok or not name or "/" in name or "\\" in name:
            return
        if remote:
            b = self._need_backend()
            if b:
                self.main.tasks.run(b.mkdir, posixpath.join(self.remote_path, name),
                                    on_ok=lambda _r: self.refresh_remote(),
                                    on_fail=lambda e: QMessageBox.warning(self, tr("Neuer Ordner"), str(e)))
        else:
            (self.local_path / name).mkdir(parents=True, exist_ok=True)
            self.refresh_local()

    def delete(self, remote: bool):
        sel = self._selected(remote)
        if not sel:
            return
        names = "\n".join(f"• {d['full']}" for d in sel[:8]) + (tr("\n… und {0} weitere", len(sel) - 8) if len(sel) > 8 else "")
        if remote:
            problems = [p for p in (protocol.delete_problem(d["full"]) for d in sel) if p]
            if problems:
                QMessageBox.warning(self, tr("Löschen gesperrt"), "\n".join(problems))
                return
            if QMessageBox.warning(self, tr("Endgültig löschen?"),
                                   tr("Auf dem Server gibt es keinen Papierkorb. Wirklich endgültig löschen?\n\n{0}", names),
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            b = self._need_backend()
            if b:
                paths = [d["full"] for d in sel]
                self.main.tasks.run(b.delete, paths,
                                    on_ok=lambda _r: (self.main.log(tr("Gelöscht: {0}", ', '.join(paths))), self.refresh_remote()),
                                    on_fail=lambda e: (QMessageBox.warning(self, tr("Löschen"), str(e)), self.refresh_remote()))
        else:
            if QMessageBox.question(self, tr("Papierkorb"), tr("In den Papierkorb verschieben?\n\n{0}", names)) \
                    != QMessageBox.StandardButton.Yes:
                return
            failed = []
            for d in sel:
                res = QFile.moveToTrash(d["full"])
                ok = res[0] if isinstance(res, tuple) else bool(res)
                if not ok:
                    failed.append(d["full"])
            self.refresh_local()
            if failed:
                self._delete_local_for_good(failed)

    def _delete_local_for_good(self, paths: list[str]):
        """Laufwerke ohne Papierkorb (USB-/externe Platten, Netzlaufwerke) oder zu große Ordner:
        nach ausdrücklicher Rückfrage endgültig löschen – im Hintergrund, abbrechbar."""
        problems = [p for p in (local_delete_problem(Path(x)) for x in paths) if p]
        if problems:
            QMessageBox.warning(self, tr("Löschen gesperrt"), "\n".join(problems))
            return
        lst = "\n".join(f"• {p}" for p in paths[:8]) + (tr("\n… und {0} weitere", len(paths) - 8) if len(paths) > 8 else "")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(tr("Kein Papierkorb"))
        box.setText(tr("Konnte nicht in den Papierkorb verschieben:\n\n{0}", lst))
        box.setInformativeText(tr("Häufige Gründe:\n"
                                  "• Der Ordner ist größer, als der Papierkorb dieses Laufwerks fassen darf "
                                  "(typisch bei großen Bilderserien)\n"
                                  "• Der Papierkorb ist für dieses Laufwerk ausgeschaltet\n"
                                  "• Eine Datei darin ist gerade in einem anderen Programm geöffnet\n"
                                  "• USB-, externe oder Netzlaufwerke haben oft keinen Papierkorb\n\n"
                                  "Endgültig löschen? Das lässt sich nicht rückgängig machen."))
        yes = box.addButton(tr("Endgültig löschen"), QMessageBox.ButtonRole.DestructiveRole)
        no = box.addButton(tr("Abbrechen"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        if box.clickedButton() is not yes:
            return
        dlg = TransferDialog(self, tr("Endgültig löschen"))
        dlg.bar.setRange(0, 0)
        dlg.btn_min.setVisible(False)

        def done(res):
            dlg.accept()
            self.refresh_local()
            msg = tr("Endgültig gelöscht: {0} Datei(en) in {1} Element(en)", res['files'], len(paths)) + \
                (tr(" – abgebrochen") if res["cancelled"] else "")
            if res["errors"]:
                self.main.log(msg + tr(", {0} Fehler:\n", len(res['errors'])) + "\n".join(res["errors"]), error=True)
                QMessageBox.warning(self, tr("Löschen"), tr("{0} Fehler:\n\n", len(res['errors'])) + "\n".join(res["errors"][:15]))
            else:
                self.main.log(msg + " ✔")

        def fail(exc):
            dlg.accept()
            self.refresh_local()
            QMessageBox.warning(self, tr("Löschen"), str(exc))

        task = self.main.tasks.run(delete_local_job, list(paths), with_task=True, on_ok=done, on_fail=fail,
                                   on_progress=dlg.on_progress)
        dlg.cancel_requested.connect(task.cancel)
        dlg.exec()

    def _apt_upgrade(self):
        if QMessageBox.question(self, "apt upgrade", tr("Alle Pakete auf dem Server aktualisieren (apt-get upgrade -y)?")) \
                == QMessageBox.StandardButton.Yes:
            self.main.run_cmd("apt-get update && apt-get upgrade -y", as_root=True, timeout=3600, title="apt upgrade")

    def _multi_run(self):
        from .multi_run import MultiRunDialog
        MultiRunDialog(self.main).show()

    def _perm_selected(self):
        sel = self._selected(True)
        if sel:
            self.permissions(sel)
        else:
            QMessageBox.information(self, tr("Rechte"), tr("Bitte zuerst auf der Server-Seite etwas auswählen."))

    def _perm(self, template: str):
        sel = self._selected(True)
        if len(sel) != 1:
            QMessageBox.information(self, tr("Rechte"), tr("Bitte genau einen Eintrag auf der Server-Seite auswählen."))
            return
        import shlex
        target = sel[0]["full"]
        if problem := protocol.delete_problem(target):
            QMessageBox.warning(self, tr("Rechte"), problem.replace(tr("gelöscht"), tr("rekursiv geändert")))
            return
        user = self.main.current_profile().get("ssh_user", "")
        cmd = template.format(t=shlex.quote(target), u=shlex.quote(user))
        if QMessageBox.question(self, tr("Rechte ändern"), tr("Diesen Befehl als root ausführen?\n\n{0}", cmd)) \
                == QMessageBox.StandardButton.Yes:
            self.main.run_cmd(cmd, as_root=True, on_done=lambda *_: self.refresh_remote())

    def upload(self, items: list[Path] | None = None, dest: str | None = None, move: bool = False):
        b = self._need_backend()
        if items is None:
            items = [Path(d["full"]) for d in self._selected(False)]
        items = [p for p in items if p.exists()]
        if not b or not items:
            return
        dest = dest or self.remote_path
        title = tr("Verschieben → Server") if move else tr("Hochladen")
        conflicts = [p.name for p in items if p.name in self._remote_entries] if dest == self.remote_path else []
        if conflicts or dest != self.remote_path:
            choice = self._ask_overwrite(title, dest, conflicts, count=len(items), move=move)
            if choice is None:
                return
            skip_same = choice
        else:
            skip_same = False
            if move and not self._confirm_move(len(items), dest, to_server=True):
                return
        self._transfer(title, upload_job, b, items, dest, skip_same=skip_same, move=move,
                       after=(lambda: (self.refresh_remote(), self.refresh_local())) if move else self.refresh_remote)

    def download(self, entries: list[dict] | None = None, dest: Path | None = None, move: bool = False):
        b = self._need_backend()
        if entries is None:
            entries = self._selected(True)
        if not b or not entries:
            return
        if move:
            problems = [p for p in (protocol.delete_problem(e["full"]) for e in entries) if p]
            if problems:
                QMessageBox.warning(self, tr("Verschieben gesperrt"), "\n".join(problems).replace(tr("gelöscht"), tr("verschoben")))
                return
        dest = Path(dest or self.local_path)
        title = tr("Verschieben → lokal") if move else tr("Herunterladen")
        conflicts = [e["name"] for e in entries if (dest / e["name"]).exists()]
        skip_same = False
        if conflicts:
            choice = self._ask_overwrite(title, str(dest), conflicts, move=move)
            if choice is None:
                return
            skip_same = choice
        elif move and not self._confirm_move(len(entries), str(dest), to_server=False):
            return
        self._transfer(title, download_job, b, entries, dest, skip_same=skip_same, move=move,
                       after=(lambda: (self.refresh_local(), self.refresh_remote())) if move else self.refresh_local)

    def _confirm_move(self, count: int, dest: str, to_server: bool) -> bool:
        where = tr("lokal (endgültig, nicht in den Papierkorb)") if to_server else tr("auf dem Server (endgültig)")
        return QMessageBox.question(
            self, tr("Verschieben"), tr("{0} Element(e) nach {1} verschieben?\n\n"
            "Jede Datei wird {2} gelöscht, sobald sie vollständig angekommen ist. Bricht etwas ab, "
            "bleibt die Quelle erhalten.", count, self.main.masker.text(dest), where)) == QMessageBox.StandardButton.Yes

    def _ask_overwrite(self, title: str, dest: str, conflicts: list[str], count: int = 0,
                       move: bool = False) -> bool | None:
        """True = nur neue/geänderte, False = alle ersetzen, None = abbrechen."""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Icon.Question)
        if conflicts:
            lst = "\n".join(f"• {c}" for c in conflicts[:8]) + (tr("\n… und {0} weitere", len(conflicts) - 8)
                                                                if len(conflicts) > 8 else "")
            box.setText(tr("Existiert schon in {0}:\n\n{1}", self.main.masker.text(dest), lst))
        else:
            box.setText(tr("{0} Element(e) nach {1} übertragen?", count, self.main.masker.text(dest)))
        info = (tr("„Nur neue und geänderte“ überspringt Dateien, die am Ziel schon gleich groß und nicht älter "
                   "sind – damit geht ein abgebrochener Ordner dort weiter, wo er war."))
        if move:
            info += (tr("\n\nVERSCHIEBEN: Jede übertragene Datei wird an der Quelle endgültig gelöscht, sobald sie "
                        "vollständig angekommen ist. Übersprungene Dateien bleiben an der Quelle liegen."))
        box.setInformativeText(info)
        smart = box.addButton(tr("Nur neue und geänderte"), QMessageBox.ButtonRole.AcceptRole)
        allb = box.addButton(tr("Alle ersetzen"), QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(tr("Abbrechen"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(smart)
        box.exec()
        clicked = box.clickedButton()
        if clicked is smart:
            return True
        if clicked is allb:
            return False
        return None

    # --- Server-Zwischenablage: Kopieren/Verschieben auf dem Server selbst ---------------------------------
    def clip_remote(self, move: bool):
        sel = self._selected(True)
        if not sel or self.main.backend is None:
            return
        if move:
            problems = [p for p in (protocol.delete_problem(d["full"]) for d in sel) if p]
            if problems:
                QMessageBox.warning(self, tr("Ausschneiden"), "\n".join(problems).replace(tr("gelöscht"), tr("verschoben")))
                return
        self._clip = {"move": move, "paths": [d["full"] for d in sel], "names": [d["name"] for d in sel],
                      "profile": self.main.current_profile_name()}
        self._show_clip()

    def clear_clip(self):
        self._clip = None
        self._show_clip()

    def _show_clip(self):
        c = self._clip
        if not c:
            self.r_clip.setVisible(False)
            return
        what = c["names"][0] if len(c["names"]) == 1 else tr("{0} Elemente", len(c['names']))
        icon, verb = ("✂️", tr("ausgeschnitten")) if c["move"] else ("📋", tr("kopiert"))
        self.r_clip.setText(html.escape(self.main.masker.text(tr("{0} {1} {2} – im Zielordner {3}+V ", icon, what, verb, MOD))) +
                            css(tr("· <a href='x' style='color:#5c6370;'>verwerfen</a>")))
        self.r_clip.setVisible(True)

    def paste_remote(self):
        c = self._clip
        if not c:
            QMessageBox.information(self, tr("Einfügen"), tr("Zuerst auf der Server-Seite Dateien mit {0}+X "
                                    "(verschieben) oder {1}+C (kopieren) merken.", MOD, MOD))
            return
        if c["profile"] != self.main.current_profile_name():
            QMessageBox.warning(self, tr("Einfügen"), tr("Die gemerkten Dateien gehören zu einem anderen Server. "
                                "Einfügen geht nur auf demselben Server."))
            return
        b = self._need_backend()
        if not b:
            return
        dest = self.remote_path
        try:
            check_paste(c["paths"], dest, c["move"])
        except PasteError as exc:
            QMessageBox.warning(self, tr("Einfügen"), self.main.masker.text(str(exc)))
            return
        conflicts = [n for n in c["names"] if n in self._remote_entries]
        overwrite = False
        if conflicts:
            lst = "\n".join(f"• {n}" for n in conflicts[:8]) + (tr("\n… und {0} weitere", len(conflicts) - 8)
                                                               if len(conflicts) > 8 else "")
            if QMessageBox.warning(self, tr("Ersetzen?"), self.main.masker.text(
                    tr("Existiert schon in {0}:\n\n{1}\n\nErsetzen? (Gleichnamige Dateien werden überschrieben, "
                       "Ordner zusammengeführt.)", dest, lst)),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            overwrite = True
        move = c["move"]
        title = tr("Verschieben auf dem Server") if move else tr("Kopieren auf dem Server")
        dlg = TransferDialog(self, title)
        dlg.bar.setRange(0, 0)                       # bis die Größe bekannt ist: „läuft“
        self.main.transfers_running = getattr(self.main, "transfers_running", 0) + 1
        paths = list(c["paths"])

        def finished():
            self.main.transfers_running = max(0, getattr(self.main, "transfers_running", 1) - 1)
            dlg.accept()
            self.refresh_remote()

        def done(res):
            finished()
            n = len(paths)
            if res.get("cancelled"):
                msg = tr("{0}: abgebrochen", title)
                if not move:
                    msg += tr(" – im Ziel {0} kann eine unvollständige Kopie liegen", dest)
                self.main.log(msg, error=True)
                QMessageBox.information(self, title, self.main.masker.text(msg + "."))
            elif res.get("ok"):
                how = tr(" (sofort – gleiche Platte)") if res.get("instant") else ""
                self.main.log(tr("{0}: {1} Element(e) → {2}{3} · Dauer {4} ✔", title, n, dest, how, fmt_duration(dlg.elapsed())))
                if move:
                    self.clear_clip()
            else:
                out = res.get("output") or tr("Rückgabewert {0}", res.get('rc'))
                self.main.log(tr("{0} fehlgeschlagen:\n{1}", title, out), error=True)
                QMessageBox.warning(self, title, self.main.masker.text(out[-2000:]))

        def fail(exc):
            finished()
            self.main.log(f"{title}: {exc}", error=True)
            QMessageBox.warning(self, title, self.main.masker.text(str(exc)))

        task = self.main.tasks.run(paste_job, b, paths, dest, with_task=True, move=move, overwrite=overwrite,
                                   on_ok=done, on_fail=fail, on_progress=dlg.on_progress)
        dlg.cancel_requested.connect(task.cancel)
        dlg.exec()

    def _transfer(self, title, job, *args, after, **kwargs):
        dlg = TransferDialog(self, title)
        self.main.transfers_running = getattr(self.main, "transfers_running", 0) + 1

        def finished():
            self.main.transfers_running = max(0, getattr(self.main, "transfers_running", 1) - 1)

        def done(res):
            finished()
            dlg.accept()
            extra = []
            if res.get("skipped"):
                extra.append(tr("{0} übersprungen (schon vorhanden)", res['skipped']))
            if res.get("resumed"):
                extra.append(tr("{0} fortgesetzt", res['resumed']))
            if res.get("moved"):
                extra.append(tr("{0} an der Quelle gelöscht", res['moved']))
            msg = tr("{0}: {1} Datei(en)", title, res['count']) + (f" · {', '.join(extra)}" if extra else "") + \
                tr(" · Dauer {0}", fmt_duration(dlg.elapsed())) + (tr(" – abgebrochen") if res["cancelled"] else "")
            if res["errors"]:
                self.main.log(msg + tr(", {0} Fehler:\n", len(res['errors'])) + "\n".join(res["errors"]), error=True)
                QMessageBox.warning(self, title, tr("{0} Fehler:\n\n", len(res['errors'])) + "\n".join(res["errors"][:15]))
            else:
                self.main.log(msg + " ✔")
            after()

        def fail(exc):
            finished()
            dlg.accept()
            self.main.log(f"{title}: {exc}", error=True)
            QMessageBox.warning(self, title, str(exc))
            after()

        task = self.main.tasks.run(job, *args, with_task=True, on_ok=done, on_fail=fail, on_progress=dlg.on_progress,
                                   **kwargs)
        dlg.cancel_requested.connect(task.cancel)
        dlg.exec()

    # --- Editor --------------------------------------------------------------------------
    def _overwrite_changed(self, path: str) -> bool:
        return QMessageBox.warning(
            self, tr("Datei wurde inzwischen geändert"),
            tr("{0}\n\nDie Datei wurde geändert oder gelöscht, während sie im Editor offen war. Trotzdem mit deiner "
               "Fassung überschreiben?\n\nBei „Nein“ bleibt die Datei, wie sie jetzt ist, und dein Text kommt in die "
               "Zwischenablage.", self.main.masker.text(path)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def _keep_text(self, text: str) -> None:
        QGuiApplication.clipboard().setText(text)
        self.main.log(tr("Nicht gespeichert – dein Text liegt in der Zwischenablage."))

    def edit_file(self, remote: bool, d: dict):
        if not remote:
            p = Path(d["full"])
            try:
                data = p.read_bytes()
            except OSError as exc:
                QMessageBox.warning(self, "Editor", str(exc))
                return
            dec = _decode_text(data)
            if dec is None:
                QMessageBox.information(self, "Editor", tr("Keine UTF-8-Textdatei – Bearbeiten wäre unsicher."))
                return
            text, eol = dec
            dlg = FileEditorDialog(self, p.name, text, str(p))
            if dlg.exec():
                try:
                    changed = p.read_bytes() != data
                except OSError:
                    changed = True
                if changed and not self._overwrite_changed(str(p)):
                    self._keep_text(dlg.content())
                    return
                p.write_bytes(dlg.content().replace("\n", eol).encode("utf-8"))
                self.refresh_local()
            return

        b = self._need_backend()
        if not b:
            return
        path = d["full"]
        if problem := protocol.write_problem(path):
            QMessageBox.warning(self, "Editor", problem)
            return

        def open_editor(text: str, eol: str, base: bytes):
            dlg = FileEditorDialog(self, posixpath.basename(path), text, f"{path} · {b.label}")
            if not dlg.exec():
                return
            edited = dlg.content()

            def save_failed(e):
                QMessageBox.critical(self, tr("Speichern fehlgeschlagen"), tr("{0}\n\n{1}\n\nDer Editor öffnet sich "
                                     "wieder mit deinem Text, damit nichts verloren geht.", path, e))
                open_editor(edited, eol, base)

            data = edited.replace("\n", eol).encode("utf-8")

            def saved(done):
                if done:
                    self.main.log(tr("Gespeichert: {0} (Besitzer und Rechte unverändert)", path))
                    self.refresh_remote()
                elif self._overwrite_changed(path):
                    self.main.tasks.run(save_if_unchanged, b, path, None, data, on_ok=saved, on_fail=save_failed)
                else:
                    self._keep_text(edited)

            self.main.tasks.run(save_if_unchanged, b, path, base, data, on_ok=saved, on_fail=save_failed)

        def loaded(data: bytes):
            dec = _decode_text(data)
            if dec is None:
                QMessageBox.information(self, "Editor", tr("Keine UTF-8-Textdatei – Bearbeiten wäre unsicher."))
                return
            open_editor(*dec, data)

        self.main.tasks.run(b.pull_bytes, path, on_ok=loaded,
                            on_fail=lambda e: QMessageBox.warning(self, "Editor", f"{path}\n\n{e}"))

