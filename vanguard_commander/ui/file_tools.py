# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Dialoge für Dateien auf dem Server: Rechte und Besitzer, Packen."""

from __future__ import annotations

import posixpath
import time

from PyQt6.QtCore import QRegularExpression, Qt
from PyQt6.QtGui import QRegularExpressionValidator
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QLabel, QLineEdit, QVBoxLayout,
)

from ..archive import FORMATS, dir_mode, parse_mode, perm_command
from ..i18n import tr
from .msgbox import QMessageBox
from .theme import GREY

USERS_CMD = "getent passwd 2>/dev/null | cut -d: -f1,3 || cut -d: -f1,3 /etc/passwd; echo --; getent group 2>/dev/null | cut -d: -f1,3 || cut -d: -f1,3 /etc/group"


def parse_names(out: str) -> tuple[list[str], list[str]]:
    """(Benutzer, Gruppen): erst root und echte Benutzer (ab 1000), dann die der Dienste."""
    res = []
    for block in (out.split("--\n", 1) + [""])[:2]:
        rows = [(n, int(i)) for n, _, i in (x.partition(":") for x in block.split()) if i.isdigit()]
        rows.sort(key=lambda r: (r[1] != 0, not 1000 <= r[1] < 60000, r[0]))
        res.append([r[0] for r in rows])
    return res[0], res[1]


class PermDialog(QDialog):
    """Rechte und Besitzer eines oder mehrerer Einträge auf dem Server."""

    def __init__(self, parent, main, entries: list[dict]):
        super().__init__(parent)
        self.main, self.entries, self.command = main, entries, ""
        self.setWindowTitle(tr("🔐 Rechte und Besitzer"))
        self.setMinimumWidth(480)
        v = QVBoxLayout(self)
        names = ", ".join(main.masker.text(e["name"]) for e in entries[:4]) + (" …" if len(entries) > 4 else "")
        head = QLabel()
        head.setTextFormat(Qt.TextFormat.PlainText)
        head.setText(names)
        head.setStyleSheet("font-weight: 600;")
        head.setWordWrap(True)
        v.addWidget(head)
        modes = {parse_mode(str(e.get("mode", ""))) for e in entries}
        self.old_mode = modes.pop() if len(modes) == 1 else None
        owners = {str(e.get("owner", "")) for e in entries}
        self.old_owner, _, self.old_group = (owners.pop() if len(owners) == 1 else "").partition(":")
        g = QGridLayout()
        for c, t in enumerate((tr("Lesen"), tr("Schreiben"), tr("Ausführen / Betreten"))):
            g.addWidget(QLabel(t), 0, c + 1)
        self.bits: dict[int, QCheckBox] = {}
        for r, t in enumerate((tr("Besitzer"), tr("Gruppe"), tr("Alle anderen"))):
            g.addWidget(QLabel(t), r + 1, 0)
            for c in range(3):
                box = QCheckBox()
                self.bits[1 << (8 - r * 3 - c)] = box
                g.addWidget(box, r + 1, c + 1)
        # Beides wird nur angewandt, wenn es angehakt ist (geschieht beim Ändern von selbst). Sonst setzte „auch alles darin“
        # für einen neuen Besitzer nebenbei alle Rechte auf die des Ordners – und umgekehrt.
        self.f_mode_on = QCheckBox(tr("Rechte ändern"))
        self.f_own_on = QCheckBox(tr("Besitzer ändern"))
        v.addWidget(self.f_mode_on)
        v.addLayout(g)
        form = QFormLayout()
        self.f_oct = QLineEdit()
        self.f_oct.setValidator(QRegularExpressionValidator(QRegularExpression("[0-7]{0,4}")))
        self.f_oct.setMaximumWidth(80)
        self.f_oct.setPlaceholderText(tr("gemischt"))
        self.f_oct.setToolTip(tr("Als Zahl, z. B. 644 (Datei), 755 (Ordner, Programm), 600 (nur Besitzer)."))
        form.addRow(tr("Zahl:"), self.f_oct)
        self.f_owner, self.f_group = QComboBox(), QComboBox()
        for box, old in ((self.f_owner, self.old_owner), (self.f_group, self.old_group)):
            box.setEditable(True)
            box.setEditText(old)
        form.addRow("", self.f_own_on)
        form.addRow(tr("Besitzer:"), self.f_owner)
        form.addRow(tr("Gruppe:"), self.f_group)
        self.f_rec = QCheckBox(tr("Auch alles darin (Unterordner und Dateien)"))
        self.f_rec.setVisible(any(e.get("dir") for e in entries))
        self.f_rec.setToolTip(tr("Die Rechte gelten für alle Dateien darin. Ordner bekommen zusätzlich „Betreten“ für jeden, der lesen darf –\n"
                                 "so werden Dateien nicht versehentlich ausführbar. Verknüpfungen werden nicht verfolgt."))
        form.addRow("", self.f_rec)
        v.addLayout(form)
        self.note = QLabel("")
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {GREY};")
        v.addWidget(self.note)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.f_oct.textChanged.connect(self._from_text)
        for box in self.bits.values():
            box.clicked.connect(self._from_boxes)
        self.f_rec.toggled.connect(lambda _on: self._recursive_changed())
        self.f_oct.textEdited.connect(lambda _t: self.f_mode_on.setChecked(True))
        self.f_mode_on.toggled.connect(lambda _on: self._hint())
        for box in (self.f_owner, self.f_group):
            box.lineEdit().textEdited.connect(lambda _t: self.f_own_on.setChecked(True))
            box.activated.connect(lambda _i: self.f_own_on.setChecked(True))
        if self.old_mode is not None:
            self.f_oct.setText(f"{self.old_mode:03o}")
        self._hint()
        if main.backend is not None:
            main.tasks.run(main.backend.exec, USERS_CMD, timeout=20, quiet=True, on_ok=self._names)

    def _names(self, res):
        try:
            users, groups = parse_names(res.out)
            for box, items in ((self.f_owner, users), (self.f_group, groups)):
                text = box.currentText()
                box.clear()
                box.addItems(items)
                box.setEditText(text)
        except RuntimeError:
            pass                                       # Fenster schon zu

    def _recursive_changed(self):
        # Beim Ordner steht 755 im Feld – für die Dateien darin wäre das falsch (alle ausführbar)
        m = self.mode()
        if m is not None and self.f_rec.isChecked() and all(e.get("dir") for e in self.entries):
            self.f_oct.setText(f"{m & ~0o111:03o}")
        self._hint()

    def mode(self) -> int | None:
        t = self.f_oct.text()
        return int(t, 8) if len(t) >= 3 else None

    def _from_text(self, _t=""):
        m = self.mode()
        for bit, box in self.bits.items():
            box.setChecked(bool(m is not None and m & bit))
        self._hint()

    def _from_boxes(self):
        self.f_mode_on.setChecked(True)
        special = (self.mode() or 0) & 0o7000
        self.f_oct.setText(f"{special | sum(b for b, box in self.bits.items() if box.isChecked()):03o}")

    def _hint(self):
        m, text = self.mode(), ""
        if m is not None and self.f_mode_on.isChecked():
            if self.f_rec.isChecked():
                text = tr("Dateien: {0} · Ordner: {1}", f"{m:03o}", f"{dir_mode(m):03o}")
            if m & 0o002:
                text += ("\n" if text else "") + tr("⚠️ Jeder Benutzer und jedes Programm auf dem Server darf hier schreiben.")
        self.note.setText(text)

    def _ok(self):
        m = self.mode()
        owner, group = self.f_owner.currentText().strip(), self.f_group.currentText().strip()
        rec = self.f_rec.isVisible() and self.f_rec.isChecked()
        if not self.f_mode_on.isChecked():
            m = None
        elif m is None:
            QMessageBox.information(self, tr("Rechte"), tr("Bitte die Rechte als Zahl angeben, z. B. 644."))
            return
        if not self.f_own_on.isChecked():
            owner = group = ""
        if group and not owner:
            QMessageBox.information(self, tr("Rechte"), tr("Bitte auch den Besitzer angeben."))
            return
        try:
            self.command = perm_command([e["full"] for e in self.entries], m, owner, group, rec)
        except ValueError as exc:
            QMessageBox.warning(self, tr("Rechte"), str(exc))
            return
        if self.command and rec and QMessageBox.question(
                self, tr("Rechte"), tr("Für den ganzen Inhalt ändern?\n\n{0}\n\nDas lässt sich nicht rückgängig machen.",
                                       self.main.masker.text(self.command))) != QMessageBox.StandardButton.Yes:
            return
        self.accept()


class PackDialog(QDialog):
    def __init__(self, parent, folder: str, names: list[str]):
        super().__init__(parent)
        self.folder = folder
        self.setWindowTitle(tr("🗜️ Packen"))
        self.setMinimumWidth(460)
        v = QVBoxLayout(self)
        form = QFormLayout()
        base = names[0] if len(names) == 1 else posixpath.basename(folder.rstrip("/")) or "archiv"
        self.f_name = QLineEdit(f"{base}_{time.strftime('%Y-%m-%d')}")
        self.f_fmt = QComboBox()
        self.f_fmt.addItems(list(FORMATS))
        self.f_fmt.setToolTip(tr("tar.gz: überall lesbar, behält Rechte und Besitzer\ntar.zst: schneller und kleiner, braucht zstd\n"
                                 "zip: für Windows, ohne Rechte und Besitzer"))
        form.addRow("Name:", self.f_name)
        form.addRow(tr("Format:"), self.f_fmt)
        v.addLayout(form)
        lab = QLabel()
        lab.setTextFormat(Qt.TextFormat.PlainText)
        lab.setText(tr("{0} Element(e) werden gepackt. Das Archiv entsteht im selben Ordner, die Originale bleiben.", len(names)))
        lab.setWordWrap(True)
        lab.setStyleSheet(f"color: {GREY};")
        v.addWidget(lab)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _ok(self):
        n = self.f_name.text().strip()
        if not n or "/" in n or n in (".", ".."):
            QMessageBox.information(self, tr("Packen"), tr("Bitte einen Namen ohne / angeben."))
            return
        self.accept()

    def target(self) -> tuple[str, str]:
        fmt = self.f_fmt.currentText()
        n = self.f_name.text().strip()
        return posixpath.join(self.folder, n if n.endswith("." + fmt) else f"{n}.{fmt}"), fmt
