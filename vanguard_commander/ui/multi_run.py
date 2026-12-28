# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Einen Befehl auf mehreren Servern ausführen – über die Hintergrund-Verbindungen, ohne die aktuelle zu trennen."""

from __future__ import annotations

import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QSplitter,
    QVBoxLayout, QWidget,
)

from ..i18n import tr, tr_msg
from .links import _Waiting
from .msgbox import QMessageBox
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, css
from .workers import error_text

ROLE = Qt.ItemDataRole.UserRole
WAIT_S = 45


class MultiRunDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.results: dict[str, tuple[str, str]] = {}          # Server → (Zustand, Ausgabe)
        self._waiting: dict[str, float] = {}
        self._run_id = 0
        self._cmd = ("", False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle(tr("🖧 Befehl auf mehreren Servern"))
        self.setWindowFlag(Qt.WindowType.WindowMinMaxButtonsHint, True)
        self.resize(1000, 620)
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.f_cmd = QLineEdit()
        self.f_cmd.setPlaceholderText(tr("Befehl, z. B. df -h oder uptime"))
        self.f_cmd.returnPressed.connect(self.start)
        self.f_pick = QComboBox()
        self.f_pick.addItem(tr("Eigene Befehle …"), None)
        for c in main.config.custom_commands:
            self.f_pick.addItem(tr_msg(c["name"]), c)
        self.f_pick.activated.connect(self._picked)
        self.f_root = QCheckBox(tr("als root"))
        self.b_run = button(tr("▶️ Ausführen"), self.start, bg="#2e7d32")
        row.addWidget(self.f_cmd, 1)
        row.addWidget(self.f_pick)
        row.addWidget(self.f_root)
        row.addWidget(self.b_run)
        v.addLayout(row)
        split = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        for name in main.config.profiles:
            it = QListWidgetItem(main.masker.text(name))
            it.setData(ROLE, name)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.list.addItem(it)
        self.list.currentItemChanged.connect(lambda *_: self._show())
        lv.addWidget(self.list)
        bar = QHBoxLayout()
        bar.addWidget(button(tr("Alle"), lambda: self._check(True), bg="#2c313a"))
        bar.addWidget(button(tr("Keiner"), lambda: self._check(False), bg="#2c313a"))
        lv.addLayout(bar)
        split.addWidget(left)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.view.setStyleSheet(css("font-family: Consolas, 'DejaVu Sans Mono', monospace; background-color: #14161a;"))
        split.addWidget(self.view)
        split.setSizes([260, 740])
        v.addWidget(split, 1)
        note = QLabel(tr("Server ohne gespeicherte Zugangsdaten werden übersprungen – hier wird nie nach einem Passwort gefragt."))
        note.setStyleSheet(f"color: {GREY};")
        v.addWidget(note)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)

    def _picked(self, _i):
        c = self.f_pick.currentData()
        if c:
            self.f_cmd.setText(c["cmd"])
            self.f_root.setChecked(bool(c.get("root")))

    def _items(self) -> list[QListWidgetItem]:
        return [self.list.item(i) for i in range(self.list.count())]

    def _check(self, on: bool):
        for it in self._items():
            it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)

    def start(self):
        cmd, root = self.f_cmd.text().strip(), self.f_root.isChecked()
        names = [it.data(ROLE) for it in self._items() if it.checkState() == Qt.CheckState.Checked]
        if not cmd or not names:
            QMessageBox.information(self, tr("Mehrere Server"), tr("Bitte einen Befehl eingeben und mindestens einen Server ankreuzen."))
            return
        m = self.main.masker.text
        if QMessageBox.question(self, tr("Mehrere Server"), tr("Diesen Befehl{0} auf {1} Server(n) ausführen?\n\n{2}\n\n{3}",
                                                               tr(" als root") if root else "", len(names), m(cmd),
                                                               m(", ".join(names)))) != QMessageBox.StandardButton.Yes:
            return
        self._run_id += 1
        self._cmd = (cmd, root)
        self.results = {n: ("wait", "") for n in names}
        self._waiting = {n: time.monotonic() for n in names}
        self.main.log(tr("Befehl auf {0} Server(n): {1}", len(names), cmd))
        for n in names:
            self.main.sync_tab.links.want(n, now=True)
        self.b_run.setEnabled(False)
        self.timer.start()
        self._tick()

    def _tick(self):
        links = self.main.sync_tab.links
        for n in list(self._waiting):
            b = links.backend(n)
            if b is not None:
                del self._waiting[n]
                self._exec(n, b)
            elif links.state(n) in ("wartet", "offline"):
                del self._waiting[n]
                self._set(n, "skip", links.reason(n) or tr("nicht erreichbar"))
            elif time.monotonic() - self._waiting[n] > WAIT_S:
                del self._waiting[n]
                self._set(n, "skip", tr("keine Verbindung"))
        self._marks()
        if not self._waiting and not any(s in ("wait", "run") for s, _t in self.results.values()):
            self.timer.stop()
            self.b_run.setEnabled(True)

    def _exec(self, name: str, backend):
        (cmd, root), run = self._cmd, self._run_id
        pw = ""
        if root and not backend.is_root:
            try:
                pw = self.main.sync_tab.links.quiet_secret(name, "sudo_password")
            except _Waiting:
                pw = ""
        self.results[name] = ("run", "")

        def ok(res):
            if run == self._run_id:
                self._set(name, "ok" if res.ok else "err", res.text())

        def fail(exc):
            if run == self._run_id:
                self._set(name, "err", error_text(exc))

        self.main.tasks.run(backend.exec, cmd, timeout=1800, as_root=root, sudo_password=pw,
                            on_ok=lambda r: self._open() and ok(r), on_fail=lambda e: self._open() and fail(e))

    def _open(self) -> bool:
        return not getattr(self, "_closed", False)

    def _set(self, name: str, state: str, text: str):
        self.results[name] = (state, text)
        self._marks()
        cur = self.list.currentItem()
        if cur is None:
            self.list.setCurrentItem(next(it for it in self._items() if it.data(ROLE) == name))
        elif cur.data(ROLE) == name:
            self._show()

    def _marks(self):
        looks = {"wait": ("⏳", GREY), "run": ("▶", BLUE), "ok": ("✔", GREEN), "err": ("✖", RED), "skip": ("–", YELLOW)}
        for it in self._items():
            name = it.data(ROLE)
            mark, color = looks.get(self.results.get(name, ("", ""))[0], ("", css("#abb2bf")))
            it.setText(f"{mark} {self.main.masker.text(name)}".strip())
            it.setForeground(QColor(color))

    def _show(self):
        it = self.list.currentItem()
        if it is not None:
            state, text = self.results.get(it.data(ROLE), ("", ""))
            text = {"wait": tr("verbindet …"), "run": tr("läuft …")}.get(state, text)
            self.view.setPlainText(self.main.masker.text(text))

    def done(self, code):
        self._closed = True
        self.timer.stop()
        super().done(code)
