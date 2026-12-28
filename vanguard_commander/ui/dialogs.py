# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Kleine Dialoge: Passwort, Tresor, Host-Key, Editor, Transfer."""

from __future__ import annotations

import html
import time

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QKeySequence, QShortcut, QTextDocument
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from ..i18n import tr
from ..transfer import fmt_duration
from .msgbox import QMessageBox
from .theme import GREY, button_style, css, fmt_bytes


class PasswordDialog(QDialog):
    def __init__(self, parent, title: str, prompt: str, offer_store: bool = False, store_default: bool = True):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        lbl = QLabel(prompt)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.EchoMode.Password)
        lay.addWidget(self.edit)
        self.store = QCheckBox(tr("Im verschlüsselten Tresor speichern (Master-Passwort)"))
        self.store.setChecked(store_default)
        self.store.setVisible(offer_store)
        lay.addWidget(self.store)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.edit.setFocus()

    @classmethod
    def ask(cls, parent, title: str, prompt: str, offer_store: bool = False) -> tuple[str, bool] | None:
        dlg = cls(parent, title, prompt, offer_store)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.edit.text():
            return None
        return dlg.edit.text(), dlg.store.isVisible() and dlg.store.isChecked()


class MasterPasswordDialog(QDialog):
    def __init__(self, parent, create: bool, error: str = "", offer_remember: bool = True):
        super().__init__(parent)
        self.create = create
        self.setWindowTitle(tr("🔐 Tresor anlegen") if create else tr("🔐 Tresor entsperren"))
        self.setMinimumWidth(440)
        lay = QVBoxLayout(self)
        text = (
            tr("Passwörter (z. B. sudo) werden verschlüsselt gespeichert. Lege dafür ein Master-Passwort fest "
               "(mindestens 8 Zeichen). Es wird nirgends gespeichert – wenn du es vergisst, sind nur die "
               "gespeicherten Passwörter weg, nicht die Profile.")
            if create else
            tr("Master-Passwort für den Tresor eingeben. Der Tresor bleibt bis zum Programmende entsperrt.")
        )
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        form = QFormLayout()
        self.pw1 = QLineEdit()
        self.pw1.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow(tr("Master-Passwort:"), self.pw1)
        self.pw2 = QLineEdit()
        self.pw2.setEchoMode(QLineEdit.EchoMode.Password)
        if create:
            form.addRow(tr("Wiederholen:"), self.pw2)
        lay.addLayout(form)
        from .. import remember
        self.remember = QCheckBox(tr("Auf diesem Rechner merken – {0}", remember.method()))
        self.remember.setToolTip(tr("Der Tresor öffnet sich dann automatisch, solange du an diesem Rechner mit "
                                    "deinem Benutzerkonto angemeldet bist. Abschalten: Einstellungen → Tresor."))
        self.remember.setVisible(offer_remember and remember.available())
        lay.addWidget(self.remember)
        self.err = QLabel(error)
        self.err.setStyleSheet(css("color: #e06c75;"))
        lay.addWidget(self.err)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._check)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.pw1.setFocus()

    def _check(self):
        if self.create:
            if len(self.pw1.text()) < 8:
                self.err.setText(tr("Mindestens 8 Zeichen."))
                return
            if self.pw1.text() != self.pw2.text():
                self.err.setText(tr("Die beiden Eingaben stimmen nicht überein."))
                return
        if not self.pw1.text():
            return
        self.accept()

    def password(self) -> str:
        return self.pw1.text()

    def wants_remember(self) -> bool:
        return self.remember.isVisible() and self.remember.isChecked()


def confirm_host_key(parent, exc) -> bool:
    msg = (
        tr("Der Server <b>{0}</b> ist noch nicht bekannt.<br><br>"
           "Schlüsseltyp: {1}<br>"
           "Fingerabdruck: <code>{2}</code><br><br>"
           "Vergleiche den Fingerabdruck am besten direkt auf dem Server mit<br>"
           "<code>ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</code><br><br>"
           "Server vertrauen und Schlüssel merken?", html.escape(str(exc.host)), html.escape(exc.key_type), html.escape(exc.fingerprint))
    )
    box = QMessageBox(QMessageBox.Icon.Question, tr("Neuer Server"), msg,
                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, parent)
    box.setTextFormat(Qt.TextFormat.RichText)
    return box.exec() == QMessageBox.StandardButton.Yes


class FileEditorDialog(QDialog):
    def __init__(self, parent, filename: str, content: str, info_text: str = ""):
        super().__init__(parent)
        self.setWindowTitle(f"📝 Editor — {filename}")
        self.resize(980, 700)
        vbox = QVBoxLayout(self)
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel(css(tr("<b>Datei:</b> <span style='color:#61afef;'>{0}</span>", html.escape(filename)))))
        if info_text:
            hdr.addWidget(QLabel(f"<span style='color:{GREY};'>({html.escape(info_text)})</span>"))
        hdr.addStretch()
        for text, slot in ((tr("↩️ Rückgängig"), lambda: self.editor.undo()), (tr("↪️ Wiederholen"), lambda: self.editor.redo()),
                           (tr("🔍 Suchen (Strg+F)"), self._toggle_search)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, s=slot: s())
            hdr.addWidget(b)
        vbox.addLayout(hdr)

        self.search_bar = QWidget()
        s = QHBoxLayout(self.search_bar)
        s.setContentsMargins(0, 0, 0, 0)
        s.addWidget(QLabel(tr("Suchen:")))
        self.search_in = QLineEdit()
        self.search_in.returnPressed.connect(self._find_next)
        s.addWidget(self.search_in)
        for text, slot in ((tr("Weiter ➔"), self._find_next), (tr("⬅ Zurück"), self._find_prev)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, f=slot: f())
            s.addWidget(b)
        self.search_stat = QLabel("")
        self.search_stat.setStyleSheet(css("color: #e5c07b;"))
        s.addWidget(self.search_stat)
        s.addStretch()
        self.search_bar.setVisible(False)
        vbox.addWidget(self.search_bar)

        self.editor = QPlainTextEdit()
        self.editor.setFont(QFont("Consolas" if QFont("Consolas").exactMatch() else "Monospace", 10))
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setPlainText(content)
        self.editor.document().setModified(False)
        vbox.addWidget(self.editor)

        bar = QHBoxLayout()
        bar.addStretch()
        save = QPushButton(tr("💾 Speichern (Strg+S)"))
        save.setStyleSheet(button_style("#2e7d32"))
        save.clicked.connect(self.accept)
        cancel = QPushButton(tr("Abbrechen"))
        cancel.clicked.connect(self.reject)
        bar.addWidget(save)
        bar.addWidget(cancel)
        vbox.addLayout(bar)
        QShortcut(QKeySequence("Ctrl+S"), self).activated.connect(self.accept)
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self._toggle_search)

    def reject(self):
        if self.editor.document().isModified():
            if QMessageBox.question(self, tr("Änderungen verwerfen?"), tr("Die Änderungen wurden nicht gespeichert. Verwerfen?")) \
                    != QMessageBox.StandardButton.Yes:
                return
        super().reject()

    def _toggle_search(self):
        self.search_bar.setVisible(True)
        self.search_in.setFocus()
        self.search_in.selectAll()

    def _find(self, backward: bool):
        text = self.search_in.text()
        if not text:
            return
        flags = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
        if self.editor.find(text, flags):
            self.search_stat.setText("")
            return
        cur = self.editor.textCursor()
        cur.movePosition(cur.MoveOperation.End if backward else cur.MoveOperation.Start)
        self.editor.setTextCursor(cur)
        found = self.editor.find(text, flags)
        self.search_stat.setText(tr("Von vorne gesucht") if found else tr("Keine Treffer"))

    def _find_next(self):
        self._find(False)

    def _find_prev(self):
        self._find(True)

    def content(self) -> str:
        return self.editor.toPlainText()


class TransferDialog(QDialog):
    cancel_requested = pyqtSignal()

    def __init__(self, parent, title: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setFixedWidth(620)
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        v = QVBoxLayout(self)
        self.lbl = QLabel(tr("Bereite vor …"))
        self.lbl.setTextFormat(Qt.TextFormat.PlainText)       # Dateinamen nie als HTML deuten
        v.addWidget(self.lbl)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        v.addWidget(self.bar)
        self.stats = QLabel("")
        v.addWidget(self.stats)
        row = QHBoxLayout()
        self.btn_min = QPushButton(tr("🗕 Minimieren"))
        self.btn_min.setToolTip(tr("Den Commander in die Taskleiste legen – die Übertragung läuft weiter.\n"
                                   "Der Fortschritt steht im Titel des Taskleisten-Eintrags, am Ende blinkt er."))
        self.btn_min.clicked.connect(self.minimize_app)
        row.addWidget(self.btn_min)
        row.addStretch()
        self.btn_cancel = QPushButton(tr("Abbrechen"))
        self.btn_cancel.clicked.connect(self.request_cancel)
        row.addWidget(self.btn_cancel)
        v.addLayout(row)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self._top = parent.window() if parent is not None else None
        self._base_title = self._top.windowTitle() if self._top is not None else ""
        self._last_pct = -1
        self._t0 = time.monotonic()
        self._cancelling = False
        self._samples: list[tuple[float, int]] = []   # (Zeit, gezählte Bytes) für die Geschwindigkeit
        self._counted = 0
        self._resumed = 0
        self._plan = ""
        self._file = ""

    def request_cancel(self) -> None:
        """Abbruch anfordern. Das Fenster bleibt offen, bis die Übertragung wirklich steht."""
        if self._cancelling:
            return
        self._cancelling = True
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText(tr("Breche ab …"))
        self.lbl.setText(tr("Breche ab …"))
        self.cancel_requested.emit()

    def reject(self) -> None:
        # Esc schloss früher nur das Fenster, die Übertragung lief unsichtbar weiter.
        self.request_cancel()

    # --- Minimieren: das Hauptfenster ist während der Übertragung gesperrt (modaler Dialog), seine
    # Titelleisten-Knöpfe reagieren dann nicht. Deshalb minimiert dieser Dialog das ganze Programm.
    def minimize_app(self) -> None:
        if self._top is not None:
            self._top.showMinimized()
        else:
            self.showMinimized()

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() == QEvent.Type.WindowStateChange and self.isMinimized() and self._top is not None \
                and not self._top.isMinimized():
            # Minimieren-Knopf in der Titelleiste des Dialogs: ganzes Programm statt nur des kleinen Fensters
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
            QTimer.singleShot(0, self.minimize_app)

    def _title_progress(self, pct: int) -> None:
        if self._top is None or pct == self._last_pct:
            return
        self._last_pct = pct
        self._top.setWindowTitle(f"{pct} % · {self.windowTitle()} – {self._base_title}")

    def done(self, result: int) -> None:
        if self._top is not None:
            self._top.setWindowTitle(self._base_title)
            if self._top.isMinimized():
                QApplication.alert(self._top)      # Taskleisten-Eintrag blinkt: fertig
        super().done(result)

    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    def _speed(self, now: float) -> float:
        """Geschwindigkeit über die letzten 10 s – reagiert auf Wechsel (viele kleine ↔ große Dateien)."""
        self._samples.append((now, self._counted))
        while len(self._samples) > 2 and now - self._samples[0][0] > 10:
            self._samples.pop(0)
        t0, b0 = self._samples[0]
        dt = now - t0
        if dt < 1.5:                                 # am Anfang: Durchschnitt seit Start
            dt, b0 = max(now - self._t0, 0.001), 0
        return (self._counted - b0) / dt

    def on_progress(self, info):
        if self._cancelling:
            return
        kind = info[0]
        if kind == "plan":
            _, files, total, skipped = info
            if self.bar.maximum() == 0 and total > 0:
                self.bar.setRange(0, 1000)           # Größe bekannt: vom „läuft“-Balken auf Prozent
            self._plan = tr("{0} Datei(en), {1}", files, fmt_bytes(total))
            if skipped:
                self._plan += tr(" · {0} übersprungen (schon vorhanden)", skipped)
            self.lbl.setText(self._plan)
        elif kind == "file":
            _, idx, count, name = info
            self.lbl.setText(f"({idx}/{count}) {name}")
        elif kind == "resumed":
            self._resumed += info[1]
        elif kind == "bytes":
            _, done, total = info
            if total > 0:
                self.bar.setValue(int(done * 1000 / total))
                self._title_progress(int(done * 100 / total))
            now = time.monotonic()
            self._counted = done - self._resumed
            speed = self._speed(now)
            parts = [f"{fmt_bytes(done)} / {fmt_bytes(total)}", f"{fmt_bytes(speed)}/s"]
            if speed > 0 and total > done:
                parts.append(tr("noch ca. {0}", fmt_duration((total - done) / speed)))
            parts.append(tr("läuft seit {0}", fmt_duration(now - self._t0)))
            if self._resumed:
                parts.append(tr("{0} fortgesetzt", fmt_bytes(self._resumed)))
            self.stats.setText(" · ".join(parts))
            if self._plan:
                self.stats.setToolTip(self._plan)
        elif kind == "text":
            self.lbl.setText(info[1])