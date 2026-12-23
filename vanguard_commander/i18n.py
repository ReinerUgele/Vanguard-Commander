# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sprache der Oberfläche.

Die deutschen Texte stehen im Code und sind zugleich der Schlüssel: ``tr("Datei {0} fehlt", name)``. Andere Sprachen
liegen als Wörterbuch in ``lang/`` (``en.py`` …); fehlt dort ein Eintrag, erscheint der deutsche Text. Eine neue Sprache
ist eine neue Datei in ``lang/`` plus eine Zeile in ``LANGUAGES`` und ``_catalog``.

Der Sync-Kern (Python und Rust) und der Daemon auf dem Server schreiben ihre Meldungen immer auf Deutsch – sie stehen so
in Datenbank und Protokoll und werden dort wiedererkannt. ``tr_msg`` übersetzt solche fertigen Sätze erst beim Anzeigen.

Die Sprache steht fest, sobald der erste Text gebraucht wird; ein Wechsel gilt ab dem nächsten Start.
"""

from __future__ import annotations

import functools
import json
import locale
import os
import re
import sys

LANGUAGES = {"de": "Deutsch", "en": "English"}
_lang: str | None = None


def system_language() -> str:
    """Sprache des Systems, soweit es sie hier gibt – sonst Englisch."""
    names = [os.environ.get(k, "") for k in ("LC_ALL", "LC_MESSAGES", "LANG")]
    if sys.platform.startswith("win"):
        try:
            import ctypes
            names.insert(0, locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), ""))
        except (AttributeError, OSError):
            pass
    elif sys.platform == "darwin":
        try:
            import subprocess
            out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True, timeout=3)
            names.insert(0, (re.findall(r"[A-Za-z]{2,3}(?:-\w+)?", out.stdout) or [""])[0])
        except (OSError, subprocess.SubprocessError):
            pass
    code = next((n for n in names if n and n not in ("C", "POSIX") and not n.startswith("C.")), "")[:2].lower()
    return code if code in LANGUAGES else "en"


def _configured() -> str:
    from . import paths
    try:
        data = json.loads((paths.config_dir() / "profiles.json").read_text(encoding="utf-8"))
        value = data.get("language")
    except (OSError, ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) else ""


def language() -> str:
    global _lang
    if _lang is None:
        want = os.environ.get("VANGUARD_LANG", "").lower() or _configured()
        _lang = want if want in LANGUAGES else system_language()
    return _lang


def set_language(code: str | None) -> None:
    """Für Tests: Sprache festlegen (None = neu ermitteln)."""
    global _lang
    _lang = code
    tr_msg.cache_clear()
    _patterns.cache_clear()


def _catalog() -> dict[str, str]:
    if language() == "en":
        from .lang import en
        return en.TEXTS
    return {}


def tr(text: str, *args) -> str:
    """Text in der eingestellten Sprache. Mit ``args`` werden {0}, {1:.1f} … eingesetzt; Meldungen in Ausnahmen werden
    dabei mit übersetzt."""
    if language() != "de":
        text = _catalog().get(text, text)
        args = tuple(tr_msg(str(a)) if isinstance(a, BaseException) else a for a in args)
    return text.format(*args) if args else text


def decimal(number: str) -> str:
    """Dezimalzeichen der Sprache: 7.8 → 7,8 (deutsch)"""
    return number.replace(".", ",") if language() == "de" else number


@functools.lru_cache(maxsize=1)
def _patterns() -> list[tuple[re.Pattern, str, tuple]]:
    out = []
    for de, other in _catalog().items():
        parts = re.split(r"\{(\d)[^}]*\}", de)
        if len(parts) == 1:
            continue
        literal = "".join(parts[::2])
        if len(re.findall(r"[^\W\d_]", literal)) < 4:                # zu allgemein, würde alles Mögliche treffen
            continue
        rx, seen = "", set()
        for i, p in enumerate(parts):
            if i % 2 == 0:
                rx += re.escape(p.replace("{{", "{").replace("}}", "}"))
            elif p in seen:
                rx += f"(?P=a{p})"
            else:
                seen.add(p)
                rx += f"(?P<a{p}>.*?)"
        out.append((len(literal), re.compile(rx, re.S), re.sub(r"\{(\d)[^}]*\}", r"{\1}", other), _INNER.get(de, ())))
    # Zusammengesetzte Sätze zuerst, sonst schluckt die Lücke einer Teil-Vorlage den Anfang; dann die genaueste
    out.sort(key=lambda x: (not x[3], -x[0]))
    return [(rx, other, inner) for _n, rx, other, inner in out]


# Sätze, in denen eine Lücke selbst wieder ein Text des Programms ist – nur dort wird sie mit übersetzt. Alles andere
# (Dateinamen, Pfade, Profile) bleibt unangetastet, auch wenn eine Datei „Neuer Ordner“ heißt.
_INNER = {
    "Konflikt ({0}) – Server-Fassung gewinnt ({1}), PC-Fassung im Sync-Papierkorb": (0, 1),
    "Konflikt ({0}) – PC-Fassung gewinnt ({1}), Server-Fassung im Sync-Papierkorb": (0, 1),
    "Dateiname auf Windows nicht erlaubt ({0})": (0,),
    "Erster Abgleich – bitte prüfen: {0}": (0,),
    "Ausnahmen geändert – bitte prüfen: {0}": (0,),
    "in den Papierkorb – {0}": (0,),
    "gelöscht (Papierkorb aus) – {0}": (0,),
    "{0} × {1} dabei ({2}). {3}": (1, 3),
    "„{0}“{1} wurde in der letzten Stunde schon {2}-mal übertragen – die Datei ändert sich ständig. Ausschließen?": (1,),
    "Pfad „{0}“ abgelehnt: {1}": (1,),
    "{0} – {1} entfernt": (0,),
    "Aufräumen fehlgeschlagen: {0}": (0,),
    "Der Ordner {0} {1} ist nicht da – nichts geändert. Laufwerk nicht eingebunden oder Ordner umbenannt?": (1,),
    "Interner Fehler: {0}": (0,),
}


@functools.lru_cache(maxsize=4096)
def tr_msg(text: str) -> str:
    """Fertigen deutschen Satz (Sync-Kern, Daemon, Protokoll) übersetzen; Unbekanntes bleibt, wie es ist."""
    if not text or language() == "de":
        return text
    cat = _catalog()
    if text in cat:
        return cat[text]
    for rx, other, inner in _patterns():
        m = rx.fullmatch(text)
        if m:
            vals = {int(k[1:]): v or "" for k, v in m.groupdict().items()}
            args = [vals.get(i, "") for i in range(max(vals) + 1)]
            return other.format(*(tr_msg(a) if i in inner else a for i, a in enumerate(args)))
    return text


__all__ = ["LANGUAGES", "decimal", "language", "set_language", "system_language", "tr", "tr_msg"]
