# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Meldungsfenster und Texte, die Namen vom Server nie als HTML deuten.

Qt errät bei Beschriftungen selbst, ob ein Text HTML ist. Eine Datei auf dem Server darf aber
``<img src="\\\\rechner\\freigabe\\x.png">`` heißen: Qt würde das Bild laden, und Windows meldete sich dafür mit dem
Kennwort-Hash des Benutzers beim fremden Rechner an. Deshalb: überall nur Text, HTML nur wo es ausdrücklich
eingeschaltet wird (``setTextFormat``).
"""

from __future__ import annotations

import html

from PyQt6 import QtWidgets
from PyQt6.QtCore import Qt

_B = QtWidgets.QMessageBox.StandardButton


def plain(text: str) -> str:
    """Für Stellen ohne Schalter (Tooltips, QInputDialog): Text, den Qt für HTML hielte, wird maskiert."""
    if not Qt.mightBeRichText(text):
        return text
    return "<qt>" + html.escape(text).replace("\n", "<br>") + "</qt>"


class QMessageBox(QtWidgets.QMessageBox):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def setInformativeText(self, text: str) -> None:
        super().setInformativeText(plain(text))

    @classmethod
    def _show(cls, icon, parent, title, text, buttons, default):
        box = cls(icon, title, "", buttons, parent)     # Text erst setzen, wenn das Format feststeht
        box.setText(text)
        if default != _B.NoButton:
            box.setDefaultButton(default)
        return _B(box.exec())

    @classmethod
    def information(cls, parent, title, text, buttons=_B.Ok, defaultButton=_B.NoButton):
        return cls._show(cls.Icon.Information, parent, title, text, buttons, defaultButton)

    @classmethod
    def warning(cls, parent, title, text, buttons=_B.Ok, defaultButton=_B.NoButton):
        return cls._show(cls.Icon.Warning, parent, title, text, buttons, defaultButton)

    @classmethod
    def critical(cls, parent, title, text, buttons=_B.Ok, defaultButton=_B.NoButton):
        return cls._show(cls.Icon.Critical, parent, title, text, buttons, defaultButton)

    @classmethod
    def question(cls, parent, title, text, buttons=_B.Yes | _B.No, defaultButton=_B.NoButton):
        return cls._show(cls.Icon.Question, parent, title, text, buttons, defaultButton)
