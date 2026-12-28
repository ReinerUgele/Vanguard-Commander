# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Zwei Fassungen einer Datei nebeneinander: was ist verschieden? Nur Anzeige – geändert wird hier nichts."""

from __future__ import annotations

import difflib
import posixpath
from pathlib import Path

from PyQt6.QtGui import QColor, QFont, QTextBlockFormat, QTextCursor
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout

from ..i18n import tr
from .msgbox import QMessageBox
from .theme import GREEN, GREY, button, css, fmt_bytes

LIMIT = 2 * 1024 * 1024
MAX_LINES = 20000
ONLY, CHANGED, GAP = css("#1f3d2a"), css("#4a3b1a"), css("#22262e")


def decode(data: bytes) -> str | None:
    """Text oder None (Binärdatei)."""
    if b"\0" in data[:8192] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    for enc in ("utf-8-sig", "utf-16") if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def align(left: str, right: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[int], str]:
    """→ (linke Zeilen, rechte Zeilen, Beginn jedes Unterschieds, Hinweis). Zeile = (Text, Art): „=“ gleich,
    „~“ geändert, „+“ nur hier, „ “ Lücke. Beide Listen sind gleich lang, damit gleiche Zeilen nebeneinander stehen."""
    a, b = left.splitlines(), right.splitlines()
    la: list[tuple[str, str]] = []
    lb: list[tuple[str, str]] = []
    marks: list[int] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if op != "equal":
            marks.append(len(la))
        kind = {"equal": "=", "replace": "~"}.get(op, "+")
        n = max(i2 - i1, j2 - j1)
        la += [(x, kind) for x in a[i1:i2]] + [("", " ")] * (n - (i2 - i1))
        lb += [(x, kind) for x in b[j1:j2]] + [("", " ")] * (n - (j2 - j1))
    note = ""
    if not marks and left != right:
        note = tr("Der Text ist gleich – verschieden sind nur Zeilenenden, Kodierung oder die letzte Leerzeile.")
    return la, lb, marks, note


class DiffDialog(QDialog):
    def __init__(self, parent, title: str, heads: tuple[str, str], result, combo=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Vergleich – {0}", title))
        self.resize(1200, 720)
        la, lb, self.marks, note = result
        self.pos = -1
        v = QVBoxLayout(self)
        n_a = sum(k in "~+" for _t, k in la)
        n_b = sum(k in "~+" for _t, k in lb)
        self.info = QLabel(note or tr("{0} Stelle(n) verschieden · {1} Zeile(n) links, {2} rechts. "
                           "Gelb = geändert, Grün = gibt es nur hier.", len(self.marks), n_a, n_b))
        self.info.setWordWrap(True)
        v.addWidget(self.info)
        cols = QHBoxLayout()
        self.views = []
        for head, lines in zip(heads, (la, lb)):
            col = QVBoxLayout()
            lab = QLabel()
            lab.setTextFormat(Qt.TextFormat.PlainText)
            lab.setText(head)
            lab.setStyleSheet(f"color: {GREEN if '★' in head else GREY}; font-weight: 600;")
            col.addWidget(lab)
            view = QPlainTextEdit()
            view.setReadOnly(True)
            view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            view.setFont(QFont("Consolas", 10))
            view.setStyleSheet(css("background-color: #14161a;"))
            view.setPlainText("\n".join(t for t, _k in lines))
            self._paint(view, [k for _t, k in lines])
            col.addWidget(view)
            cols.addLayout(col)
            self.views.append(view)
        v.addLayout(cols)
        a, b = self.views
        for x, y in ((a, b), (b, a)):
            x.verticalScrollBar().valueChanged.connect(y.verticalScrollBar().setValue)
            x.horizontalScrollBar().valueChanged.connect(y.horizontalScrollBar().setValue)
        row = QHBoxLayout()
        row.addWidget(button(tr("⬆ Voriger Unterschied"), lambda: self.jump(-1), bg="#2c313a"))
        row.addWidget(button(tr("⬇ Nächster Unterschied"), lambda: self.jump(1), bg="#2c313a"))
        row.addStretch()
        if combo is not None:
            for key, label in (("local", tr("💻 PC-Fassung behalten")), ("remote", tr("🐧 Server-Fassung behalten")),
                               ("copy", tr("Beide behalten"))):
                row.addWidget(button(label, lambda k=key: self._choose(combo, k)))
        row.addWidget(button(tr("Schließen"), self.reject, bg="#2c313a"))
        v.addLayout(row)
        if self.marks:
            self.jump(1)

    @staticmethod
    def _paint(view: QPlainTextEdit, kinds: list[str]):
        colors = {"~": QColor(CHANGED), "+": QColor(ONLY), " ": QColor(GAP)}
        cur = QTextCursor(view.document())
        cur.beginEditBlock()
        for i, k in enumerate(kinds):
            if k in colors:
                cur.setPosition(view.document().findBlockByNumber(i).position())
                fmt = QTextBlockFormat()
                fmt.setBackground(colors[k])
                cur.setBlockFormat(fmt)
        cur.endEditBlock()

    def jump(self, step: int):
        if not self.marks:
            return
        self.pos = (self.pos + step) % len(self.marks)
        for view in self.views:
            cur = QTextCursor(view.document().findBlockByNumber(self.marks[self.pos]))
            view.setTextCursor(cur)
            view.centerCursor()

    def _choose(self, combo, key: str):
        combo.setCurrentIndex(combo.findData(key))
        self.accept()


def compare_versions(parent, links, pair: dict, item: dict, combo=None) -> None:
    """Beide Fassungen eines Konflikts laden und zeigen."""
    rel = item["rel"]
    big = max(item["l_size"], item["r_size"])
    if big > LIMIT:
        QMessageBox.information(parent, tr("Vergleichen"), tr("{0} ist mit {1} zu groß zum Vergleichen "
                                "(Grenze {2}).", rel, fmt_bytes(big), fmt_bytes(LIMIT)))
        return
    backend = links.backend(pair["profile"])
    if backend is None:
        links.want(pair["profile"], now=True)
        QMessageBox.information(parent, tr("Vergleichen"), tr("Verbindung zu „{0}“ wird aufgebaut – bitte gleich "
                                "noch einmal versuchen.", pair['profile']))
        return

    def job():
        left = decode((Path(pair["local"]) / rel).read_bytes()[:LIMIT + 1])
        right = decode(backend.pull_bytes(posixpath.join(pair["remote"], rel), LIMIT + 1))
        if left is None or right is None:
            return None
        if max(left.count("\n"), right.count("\n")) > MAX_LINES:
            raise ValueError(tr("Mehr als {0} Zeilen – zu viel zum Vergleichen.", MAX_LINES))
        return align(left, right)

    from .sync_dialog import _when, newer_side
    newer = {"local": "l", "remote": "r"}.get(newer_side(item), "")
    heads = tuple((tr("★ neuer · ") if newer == s else "") + f"{name} · {fmt_bytes(item[s + '_size'])} · {_when(item[s + '_mtime'])}"
                  for s, name in (("l", "💻 PC"), ("r", f"🐧 {pair['profile']}")))

    def ok(res):
        try:
            if not parent.isVisible():
                return
        except RuntimeError:                       # Dialog inzwischen geschlossen
            return
        if res is None:
            QMessageBox.information(parent, tr("Vergleichen"), tr("{0} ist keine Textdatei – hier zählen nur Größe und Datum.", rel))
            return
        DiffDialog(parent, rel, heads, res, combo).exec()

    def fail(exc):
        try:
            if parent.isVisible():
                QMessageBox.warning(parent, tr("Vergleichen"), str(exc))
        except RuntimeError:
            pass

    links.main.tasks.run(job, on_ok=ok, on_fail=fail)
