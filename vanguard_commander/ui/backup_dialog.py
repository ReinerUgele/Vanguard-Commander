# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sicherung anlegen/bearbeiten: PC oder Server → anderer Server (z. B. NAS). Bewusst nur das Nötige zum Einstellen –
Löschen gibt es bei einer Sicherung nicht."""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QVBoxLayout,
)

from ..i18n import tr
from .. import protocol
from ..config import KEEP_FOREVER, normalize_sync_pair, sync_overlap
from ..sync.excludes import default_group_ids
from .sync_dialog import RemoteFolderDialog, wait_for_backend
from .msgbox import QMessageBox
from .theme import GREEN, GREY, button

EVERY = [(6 * 60, tr("höchstens alle 6 Stunden")), (12 * 60, tr("höchstens alle 12 Stunden")), (24 * 60, tr("höchstens einmal am Tag")),
         (7 * 24 * 60, tr("höchstens einmal pro Woche"))]
KEEP = [(KEEP_FOREVER, tr("immer behalten")), (365, tr("1 Jahr")), (90, tr("90 Tage")), (30, tr("30 Tage"))]


def every_text(p: dict) -> str:
    """Spalte „Abgleich“ für eine Sicherung."""
    if p["trigger"] != "online":
        return tr("nur von Hand")
    h = p["interval_min"] / 60
    return tr("sobald erreichbar, ") + (tr("1× am Tag") if h == 24 else tr("1× pro Woche") if h == 168 else tr("alle {0:g} h", h))


class BackupDialog(QDialog):
    def __init__(self, tab, pair: dict | None):
        super().__init__(tab)
        self.tab, self.main, self.pair = tab, tab.main, pair
        p = pair or {}
        self.setWindowTitle(tr("Sicherung bearbeiten") if pair else tr("Neue Sicherung"))
        self.setMinimumWidth(720)
        v = QVBoxLayout(self)
        head = QLabel(tr("Sichert einen Ordner auf einen anderen Server – von selbst, sobald er eingeschaltet ist. Am Ziel "
                         "wird nie etwas gelöscht: An der Quelle Gelöschtes bleibt liegen, von geänderten Dateien bleibt "
                         "die alte Fassung erhalten. Jede Datei wird auf beiden Seiten per SHA-256 geprüft."))
        head.setWordWrap(True)
        head.setStyleSheet(f"color: {GREEN};")
        v.addWidget(head)
        form = QFormLayout()
        v.addLayout(form)
        self.f_name = QLineEdit(p.get("name", ""))
        self.f_name.setPlaceholderText(tr("z. B. Luna-Archiv auf die NAS"))
        form.addRow("Name:", self.f_name)
        names = list(self.main.config.profiles)

        self.f_src_prof = QComboBox()
        self.f_src_prof.addItem(tr("💻 Dieser PC"), "")
        for n in names:
            self.f_src_prof.addItem(f"🐧 {n}", n)
        self.f_src_prof.setCurrentIndex(max(0, self.f_src_prof.findData(p.get("source_profile", ""))))
        form.addRow(tr("Von:"), self.f_src_prof)
        self.f_src, row = self._path_row(p.get("local", ""), self._pick_source)
        form.addRow(tr("Ordner:"), row)

        self.f_dst_prof = QComboBox()
        for n in names:
            self.f_dst_prof.addItem(f"🐧 {n}", n)
        if p.get("profile"):
            self.f_dst_prof.setCurrentIndex(max(0, self.f_dst_prof.findData(p["profile"])))
        form.addRow(tr("Nach:"), self.f_dst_prof)
        self.f_dst, row = self._path_row(p.get("remote", ""), self._pick_target)
        self.f_dst.setPlaceholderText("/shares/Backup/archiv")
        form.addRow(tr("Ordner:"), row)

        self.f_every = QComboBox()
        for minutes, label in EVERY:
            self.f_every.addItem(tr("Sobald das Ziel erreichbar ist, ") + label, minutes)
        self.f_every.addItem(tr("Nur von Hand"), 0)
        want = 0 if p.get("trigger") == "manual" else p.get("interval_min", 12 * 60)
        self.f_every.setCurrentIndex(max(0, self.f_every.findData(want)))
        self.f_every.setToolTip(tr("Der Commander sieht regelmäßig nach, ob der Ziel-Server an ist, und fängt dann von selbst "
                                   "an.\nDafür muss er laufen – das Symbol neben der Uhr reicht."))
        form.addRow(tr("Wann:"), self.f_every)
        self.f_keep = QComboBox()
        for days, label in KEEP:
            self.f_keep.addItem(label, days)
        self.f_keep.setCurrentIndex(max(0, self.f_keep.findData(p.get("trash_days", KEEP_FOREVER))))
        self.f_keep.setToolTip(tr("Gilt nur für die alten Fassungen geänderter Dateien."))
        form.addRow(tr("Alte Fassungen:"), self.f_keep)

        groups = p.get("exclude_groups")
        self.f_junk = QCheckBox(tr("Caches, Systemreste und Geheimnisse (.env, Schlüssel) auslassen"))
        self.f_junk.setChecked(groups is None or "secrets" in groups)
        self.f_junk.setToolTip(tr("Was sich von selbst wieder anlegt (Caches, node_modules, venv …) und was nicht auf eine "
                                  "zweite Maschine gehört.\nVersionsverwaltung (.git) wird mitgesichert."))
        form.addRow(tr("Auslassen:"), self.f_junk)
        self.f_dbs = QCheckBox(tr("Datenbank-Dateien auslassen (*.db, *.sqlite …)"))
        self.f_dbs.setChecked(groups is None or "databases" in groups)
        self.f_dbs.setToolTip(tr("Eine laufende Datenbank als Datei zu kopieren, kann eine kaputte Kopie ergeben.\n"
                                 "Besser: vorher ein geprüftes Paket daraus machen und das sichern."))
        form.addRow("", self.f_dbs)
        self.f_ex = QPlainTextEdit("\n".join(p.get("excludes") or []))
        self.f_ex.setPlaceholderText(tr("Eigene Muster, eines pro Zeile – z. B. *.tmp oder /logs/"))
        self.f_ex.setFixedHeight(70)
        form.addRow("", self.f_ex)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {GREY};")
        v.addWidget(self.note)
        for c in (self.f_src_prof, self.f_dst_prof):
            c.currentIndexChanged.connect(lambda _i: self._update_note())
        self._update_note()
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.check_and_accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _path_row(self, text: str, pick):
        row = QHBoxLayout()
        edit = QLineEdit(text)
        row.addWidget(edit)
        b = button(tr("Durchsuchen …"), pick, bg="#2c313a", tip=tr("Ordner auswählen"))
        b.setAutoDefault(False)
        row.addWidget(b)
        return edit, row

    def _update_note(self):
        src, dst = self.f_src_prof.currentData(), self.f_dst_prof.currentData()
        if src and src == dst:
            text = tr("Quelle und Ziel liegen auf demselben Server – die Dateien werden direkt dort kopiert (z. B. auf eine " \
                      "zweite Platte).")
        elif src:
            text = tr("Von Server zu Server laufen die Daten paketweise über diesen PC (etwa 1 GB Zwischenlager; eine größere " \
                      "Einzeldatei braucht ihren Platz).")
        else:
            text = ""
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _pick_remote(self, profile: str, edit: QLineEdit):
        backend = wait_for_backend(self, self.tab.links, profile)
        if backend is None:
            return
        dlg = RemoteFolderDialog(self, backend, edit.text() or
                                 self.main.config.profile(profile).get("remote_workdir") or backend.conn.home or "/")
        if dlg.exec():
            edit.setText(dlg.selected())

    def _pick_source(self):
        prof = self.f_src_prof.currentData()
        if prof:
            return self._pick_remote(prof, self.f_src)
        d = QFileDialog.getExistingDirectory(self, tr("Ordner auf dem PC"), self.f_src.text() or str(Path.home()))
        if d:
            self.f_src.setText(str(Path(d)))

    def _pick_target(self):
        if self.f_dst_prof.currentData():
            self._pick_remote(self.f_dst_prof.currentData(), self.f_dst)

    def check_and_accept(self):
        def stop(text):
            QMessageBox.warning(self, tr("Sicherung"), text)

        src, dst = self.f_src.text().strip(), self.f_dst.text().strip()
        src_prof, dst_prof = self.f_src_prof.currentData(), self.f_dst_prof.currentData()
        if not dst_prof:
            return stop(tr("Bitte zuerst ein Server-Profil für das Ziel anlegen (Einstellungen → Profile)."))
        if src_prof:
            if not src.startswith("/"):
                return stop(tr("Der Quellordner auf dem Server muss ein absoluter Pfad sein (beginnt mit /)."))
            src = protocol.norm_remote(src)
            if src == "/":
                return stop(tr("Bitte einen bestimmten Ordner wählen, nicht den ganzen Server."))
        else:
            if not src or not Path(src).is_dir():
                return stop(tr("Bitte einen vorhandenen Ordner auf dem PC wählen."))
            src = str(Path(src))
        if not dst.startswith("/"):
            return stop(tr("Der Zielordner muss ein absoluter Pfad sein (beginnt mit /)."))
        dst = protocol.norm_remote(dst)
        problem = protocol.write_problem(posixpath.join(dst, "x")) or protocol.delete_problem(dst)
        if dst == "/" or problem:
            return stop(tr("{0} ist ein Systemordner und eignet sich nicht als Ziel. Bitte einen eigenen Ordner nehmen.", dst))
        groups = ([g for g in default_group_ids() if g not in ("databases", "vcs")] if self.f_junk.isChecked() else []) + \
            (["databases"] if self.f_dbs.isChecked() else [])
        minutes = self.f_every.currentData()
        name = self.f_name.text().strip() or f"{posixpath.basename(src.replace(os.sep, '/').rstrip('/'))} → {dst_prof}"
        pair = normalize_sync_pair({
            "id": (self.pair or {}).get("id") or os.urandom(4).hex(), "kind": "backup", "name": name, "local": src,
            "source_profile": src_prof, "profile": dst_prof, "remote": dst,
            "trigger": "online" if minutes else "manual", "interval_min": minutes or 12 * 60,
            "paused": (self.pair or {}).get("paused", False), "trash_days": self.f_keep.currentData(), "trash_max_mb": 0,
            "exclude_groups": groups, "use_gitignore": False, "repeat_max": 0,
            "excludes": [x.strip() for x in self.f_ex.toPlainText().splitlines() if x.strip()]})
        if pair is None:
            return stop(tr("Die Angaben sind unvollständig."))
        hit = sync_overlap(pair, self.tab.pairs(), self.main.config.profiles)
        if hit:
            if hit[0] is pair:
                return stop(tr("Quelle und Ziel liegen ineinander. Bitte einen Zielordner außerhalb der Quelle wählen."))
            return stop(tr("„{0}“ schreibt schon in denselben Ordner (oder einen Ober-/Unterordner) auf dem "
                           "Ziel. Bitte einen eigenen Zielordner nehmen.", hit[0]['name']))
        self.result_pair = pair
        self.accept()
