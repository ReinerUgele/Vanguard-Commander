# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Profile aus ~/.ssh/config übernehmen."""

from __future__ import annotations

import getpass
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .. import sshconfig
from ..i18n import tr
from .theme import GREY, YELLOW, button


class SshConfigDialog(QDialog):
    """Nach exec(): ``profiles`` = neue Profile (leer = nichts übernommen), ``notes`` = Hinweise."""

    def __init__(self, parent, existing: dict[str, dict]):
        super().__init__(parent)
        self.existing, self.entries = existing, []
        self.profiles: dict[str, dict] = {}
        self.notes: list[str] = []
        self.setWindowTitle(tr("Aus SSH-Konfiguration übernehmen"))
        self.resize(820, 420)
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.path = QLabel("")
        self.path.setTextFormat(Qt.TextFormat.PlainText)
        self.path.setStyleSheet(f"color: {GREY};")
        row.addWidget(self.path, 1)
        row.addWidget(button(tr("Andere Datei …"), self._browse, bg="#2c313a"))
        v.addLayout(row)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Name", "Host", tr("Benutzer"), tr("Sprungserver"), tr("Schlüssel"), tr("Hinweis")])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.table)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.load(sshconfig.default_path())

    def load(self, path: Path):
        self.path.setText(str(path) + ("" if path.exists() else tr("  – gibt es nicht")))
        self.entries = sshconfig.read(path)
        hosts = {(p.get("host"), p.get("ssh_user")) for p in self.existing.values()}
        self.table.setRowCount(len(self.entries))
        for r, e in enumerate(self.entries):
            known = (e["host"], e["user"] or getpass.getuser()) in hosts
            note = e["note"] or (tr("gibt es schon als Profil") if known else "")
            key = Path(e["key"]).name if e["key"] else ""
            for c, val in enumerate((e["alias"], f"{e['host']}:{e['port']}" if e["port"] != 22 else e["host"], e["user"], e["jump"], key, note)):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    it.setCheckState(Qt.CheckState.Unchecked if known or e["note"] else Qt.CheckState.Checked)
                if c == 5:
                    it.setForeground(QColor(YELLOW))
                self.table.setItem(r, c, it)

    def _browse(self):
        fn, _f = QFileDialog.getOpenFileName(self, tr("SSH-Konfiguration"), str(sshconfig.default_path().parent))
        if fn:
            self.load(Path(fn))

    def _ok(self):
        pick = [e for r, e in enumerate(self.entries) if self.table.item(r, 0).checkState() == Qt.CheckState.Checked]
        self.profiles, self.notes = sshconfig.to_profiles(pick, self.existing, getpass.getuser())
        self.accept()
