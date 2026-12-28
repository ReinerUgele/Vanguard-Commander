# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Farben und Knöpfe. Alle Farben im Code sind die des dunklen Designs; im hellen übersetzt ``css()`` sie.

Das Design steht beim Start fest (Einstellungen → Allgemein), ein Wechsel gilt nach dem Neustart."""

from __future__ import annotations

import json
import os
import re

# dunkel → hell. Kein Ergebnis darf selbst als Schlüssel vorkommen, sonst würde doppelt übersetzt (Test wacht darüber).
_LIGHT = {
    "#1e1e24": "#f4f5f8", "#14161a": "#fefefe", "#21252b": "#fdfdfe", "#282c34": "#e4e8ef", "#2c313a": "#d9dee6",
    "#3e4451": "#bcc6d6", "#abb2bf": "#24292f", "#d7dae0": "#1b1f24", "#c5cad3": "#2a3038", "#ffffff": "#101317",
    "#5c6370": "#69717d", "#7f848e": "#59616c", "#61afef": "#0b62b8", "#98c379": "#2c7a34", "#e06c75": "#c0282f",
    "#e5c07b": "#8a5a00", "#c678dd": "#8a2da5", "#2e7d32": "#8fd19a", "#242830": "#eceff4", "#3a414c": "#c2cad6",
    "#1d2a22": "#ddf3e0", "#335f3b": "#8cc695", "#1f3d2a": "#d3f3da", "#4a3b1a": "#fff0bf", "#22262e": "#edeff3",
}


def _configured() -> str:
    from .. import paths
    try:
        value = json.loads((paths.config_dir() / "profiles.json").read_text(encoding="utf-8")).get("theme")
    except (OSError, ValueError, AttributeError):
        return "dark"
    return value if value in ("dark", "light") else "dark"


LIGHT = (os.environ.get("VANGUARD_THEME") or _configured()) == "light"


def css(text: str) -> str:
    """Farben eines Stils an das gewählte Design anpassen."""
    return re.sub(r"#[0-9a-f]{6}\b", lambda m: _LIGHT.get(m[0], m[0]), text) if LIGHT else text


APP_QSS = css("""
QWidget { background-color: #1e1e24; color: #abb2bf; font-size: 11px; }
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QTextEdit {
    background-color: #21252b; color: #abb2bf; border: 1px solid #3e4451; padding: 3px 5px; border-radius: 3px; }
QPushButton { background-color: #2c313a; color: #abb2bf; border: 1px solid #3e4451; border-radius: 3px; padding: 4px 10px; }
QPushButton:hover { background-color: #3e4451; }
QPushButton:disabled { color: #5c6370; }
QTableWidget, QListWidget { background-color: #14161a; gridline-color: #2c313a; border: 1px solid #3e4451;
    selection-background-color: #3e4451; selection-color: #ffffff; }
QHeaderView::section { background-color: #282c34; color: #61afef; font-weight: bold; padding: 5px; border: none; }
QTabWidget::pane { border: 1px solid #3e4451; background: #1e1e24; }
QTabBar::tab { background: #282c34; color: #abb2bf; padding: 7px 16px; font-weight: bold; }
QTabBar::tab:selected { background: #3e4451; color: #61afef; }
QMenu { background-color: #21252b; color: #abb2bf; border: 1px solid #3e4451; }
QMenu::item:selected { background-color: #3e4451; }
QGroupBox { border: 1px solid #3e4451; border-radius: 4px; margin-top: 10px; padding-top: 6px; }
QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; color: #61afef; }
QProgressBar { border: 1px solid #3e4451; border-radius: 4px; text-align: center; background-color: #14161a;
    color: #ffffff; font-weight: bold; }
QProgressBar::chunk { background-color: #2e7d32; border-radius: 3px; }
QToolTip { background-color: #282c34; color: #d7dae0; border: 1px solid #3e4451; }
""")

GREEN, RED, YELLOW, BLUE, GREY = (css(x) for x in ("#98c379", "#e06c75", "#e5c07b", "#61afef", "#5c6370"))


# Gedämpfte Knopf-Farben: dunkler Hintergrund, farbige gut lesbare Schrift, farbiger Rand.
# Schlüssel = die bisher im Code verwendeten kräftigen Farben, damit alle Aufrufe automatisch mitziehen.
_SOFT = {
    "#2e7d32": ("#1d2a22", "#8fd18a", "#335f3b"),   # grün: Verbinden, Speichern, Start
    "#8b1e1e": ("#2c1d20", "#f0939a", "#6b2f35"),   # rot: Trennen, gefährlich
    "#5a1e1e": ("#2c1d20", "#f0939a", "#6b2f35"),
    "#1f3a58": ("#1e2530", "#a8c8ec", "#30425a"),   # blau: Standard
    "#223344": ("#1e2530", "#8ec2f5", "#30425a"),
    "#2b2d42": ("#29261f", "#e9cb8c", "#56492f"),   # gelb: eigene Befehle
    "#2c313a": ("#242830", "#c5cad3", "#3a414c"),   # neutral
    "#3e4451": ("#242830", "#c5cad3", "#3a414c"),
}
# dieselben Schlüssel im hellen Design
_SOFT_LIGHT = {
    "#2e7d32": ("#dff2e2", "#1c6426", "#9fd0a8"), "#8b1e1e": ("#fbe4e5", "#a51f27", "#e4a9ad"),
    "#5a1e1e": ("#fbe4e5", "#a51f27", "#e4a9ad"), "#1f3a58": ("#e3edf8", "#174f8a", "#adc8e6"),
    "#223344": ("#e3edf8", "#174f8a", "#adc8e6"), "#2b2d42": ("#fbf1d9", "#7a5000", "#e0c98f"),
    "#2c313a": ("#eceff4", "#2a3038", "#c2cad6"), "#3e4451": ("#eceff4", "#2a3038", "#c2cad6"),
}
_DEFAULT_FG = ("#abb2bf", "#ffffff", "#1e2530", "")


def button_style(bg: str = "#1f3a58", fg: str = "") -> str:
    back, text, border = (_SOFT_LIGHT if LIGHT else _SOFT).get(bg.lower(), (bg, css("#c5cad3"), css("#3a414c")))
    if fg and fg.lower() not in _DEFAULT_FG:
        text = css(fg)  # ausdrücklich gewünschte Schriftfarbe (z. B. gelb für Live-Funktionen) behalten
    from PyQt6.QtGui import QColor
    hover = (QColor(back).darker(107) if LIGHT else QColor(back).lighter(135)).name()
    checked = ("#f1def7", "#7a2396", "#c79bd6") if LIGHT else ("#3a2c47", "#e3b5f5", "#c678dd")
    return (f"QPushButton {{ background-color: {back}; color: {text}; border: 1px solid {border}; "
            f"border-radius: 4px; padding: 4px 10px; font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {hover}; border-color: {text}; }}"
            f"QPushButton:pressed {{ background-color: {back}; }}"
            f"QPushButton:checked {{ background-color: {checked[0]}; color: {checked[1]}; border-color: {checked[2]}; }}"
            + css("QPushButton:disabled { color: #5c6370; border-color: #2c313a; }"))


def button(text: str, handler=None, bg: str = "#1f3a58", fg: str = "", tip: str = ""):
    from PyQt6.QtWidgets import QPushButton
    b = QPushButton(text)
    b.setStyleSheet(button_style(bg, fg))
    if tip:
        b.setToolTip(tip)
    if handler is not None:
        b.clicked.connect(lambda _=False: handler())
    return b


def fmt_bytes(b: float) -> str:
    if b < 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{int(b)} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"


# ============================================================================ gezeichnete Symbole
# Emojis wie ⬆️ und 🔄 sehen unter Windows fast gleich aus (blaue Kästchen) und sind auf dunklem Grund kaum
# zu erkennen. Diese Symbole werden selbst gezeichnet: gleich auf allen Systemen, scharf auch bei 150 %.
def nav_icon(kind: str, color: str, size: int = 20):
    from PyQt6.QtCore import QPointF, QRectF, Qt
    from PyQt6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

    scale = 3
    px = QPixmap(size * scale, size * scale)
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size * scale / 24.0, size * scale / 24.0)       # Zeichenfläche immer 24 × 24
    col = QColor(color)
    pen = QPen(col, 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    if kind == "up":            # Winkelpfeil nach oben (wie ↰): „eine Ebene höher“
        path = QPainterPath(QPointF(20, 19.5))
        path.lineTo(10, 19.5)
        path.lineTo(10, 5)
        p.drawPath(path)
        head = QPainterPath(QPointF(4.5, 10.5))
        head.lineTo(10, 4.5)
        head.lineTo(15.5, 10.5)
        p.drawPath(head)
    elif kind == "refresh":     # Kreispfeil
        p.drawArc(QRectF(4, 4, 16, 16), 60 * 16, 270 * 16)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        tri = QPainterPath(QPointF(13.0, 1.8))
        tri.lineTo(20.2, 4.6)
        tri.lineTo(14.2, 9.6)
        tri.closeSubpath()
        p.drawPath(tri)
    elif kind == "search":      # Lupe
        p.drawEllipse(QRectF(3.5, 3.5, 12, 12))
        p.drawLine(QPointF(14.2, 14.2), QPointF(20.5, 20.5))
    elif kind == "stop":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(col))
        p.drawRoundedRect(QRectF(5, 5, 14, 14), 2.5, 2.5)
    elif kind == "home":
        path = QPainterPath(QPointF(3.5, 11.5))
        path.lineTo(12, 4)
        path.lineTo(20.5, 11.5)
        p.drawPath(path)
        body = QPainterPath(QPointF(6, 10))
        body.lineTo(6, 20)
        body.lineTo(18, 20)
        body.lineTo(18, 10)
        p.drawPath(body)
    p.end()
    px.setDevicePixelRatio(scale)
    return QIcon(px)


def _icon_button_style(color: str, pad: int) -> str:
    from PyQt6.QtGui import QColor
    c = QColor(color)
    if LIGHT:
        back, hover, border = (QColor.fromHslF(max(c.hslHueF(), 0.0), c.hslSaturationF() * 0.7, x).name() for x in (0.95, 0.88, 0.72))
    else:
        back, hover, border = c.darker(420).name(), c.darker(260).name(), c.darker(170).name()
    return (f"QPushButton {{ background-color: {back}; color: {color}; border: 1px solid {border}; "
            f"border-radius: 4px; padding: 3px {pad}px; font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {hover}; border-color: {color}; }}"
            f"QPushButton:pressed {{ background-color: {back}; }}"
            + css("QPushButton:disabled { color: #5c6370; border-color: #2c313a; }"))


def icon_button(kind: str, handler, color: str, tip: str, text: str = "", size: int = 20):
    """Knopf mit gezeichnetem Symbol, farbigem Rand und Tooltip."""
    from PyQt6.QtCore import QSize
    from PyQt6.QtWidgets import QPushButton

    b = QPushButton(text)
    b.setIcon(nav_icon(kind, color, size))
    b.setIconSize(QSize(size, size))
    b.setToolTip(tip)
    b.setStyleSheet(_icon_button_style(color, 8 if text else 6))
    b.setMinimumHeight(size + 10)
    if not text:
        b.setFixedWidth(size + 18)
    if handler is not None:
        b.clicked.connect(lambda _=False: handler())
    return b


def set_icon_button(b, kind: str, color: str, text: str | None = None, tip: str | None = None, size: int = 20):
    """Symbol/Farbe eines icon_button nachträglich ändern (z. B. Suchen ↔ Stopp)."""
    b.setIcon(nav_icon(kind, color, size))
    if text is not None:
        b.setText(text)
    if tip is not None:
        b.setToolTip(tip)
    b.setStyleSheet(_icon_button_style(color, 8))
