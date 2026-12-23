# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Der Sync-Kern: Rust (Paket ``vanguard_sync_core``), wenn vorhanden – sonst dieselbe Logik in Python.

Rust übernimmt, was über Richtig oder Falsch eines Abgleichs entscheidet: Ausnahmen (Muster und Erkennung nach
Inhalt), die Auflistung der PC-Seite, SHA-256 (parallel) und die Entscheidung je Datei mit allen Schutzregeln.
Beide Fassungen liefern dieselben Ergebnisse; das prüfen die Vergleichstests (tests/test_sync_core.py).

* ``VANGUARD_SYNC_CORE=python`` erzwingt die Python-Fassung (zum Vergleichen oder bei einem Problem).
* Der Rust-Kern wird nur genutzt, wenn seine Schnittstellen-Version (ABI) passt.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import decide_py

ABI = 2
_rs = None
_why = ""
if os.environ.get("VANGUARD_SYNC_CORE", "").strip().lower() == "python":
    _why = "per VANGUARD_SYNC_CORE=python abgeschaltet"
else:
    try:
        import vanguard_sync_core as _mod  # type: ignore[import-not-found]
        if getattr(_mod, "ABI", None) == ABI:
            _rs = _mod
        else:
            _why = f"Rust-Kern passt nicht (ABI {getattr(_mod, 'ABI', '?')}, erwartet {ABI})"
    except ImportError as exc:
        _why = f"Rust-Kern nicht installiert ({exc})"


def rust() -> bool:
    return _rs is not None


def name() -> str:
    """Für Protokoll und „Über“: welcher Kern arbeitet."""
    return f"Rust {_rs.__version__}" if _rs else "Python"


def why_python() -> str:
    return _why


# ----------------------------------------------------------------------------------------- Muster
def rust_matcher(patterns: tuple[str, ...]):
    return _rs.Matcher(list(patterns)) if _rs else None


def rust_rules(patterns: list[str], markers: list[dict]):
    """Muster + Marker als Rust-Objekt (oder None)."""
    if not _rs:
        return None
    ms = [(str(m.get("dir_contains") or ""), str(m.get("dir_named") or ""), str(m.get("sibling") or ""),
           str(m.get("label") or m.get("group") or "")) for m in markers]
    return _rs.Rules(list(patterns), ms)


# ----------------------------------------------------------------------------------------- PC-Seite
def list_local(root: Path, rules) -> tuple[dict, set, set] | None:
    """PC-Ordner auflisten (Rust). None = Python-Fassung benutzen."""
    rr = rules.rust() if _rs else None
    if rr is None:
        return None
    files, busy, unreadable = _rs.list_local(str(root), rr)
    return {rel: (size, mtime) for rel, size, mtime in files}, set(busy), set(unreadable)


SHA_CHUNK = 64        # zwischen den Paketen wird auf „Abbrechen“ geprüft


def sha256_files(root: Path, rels: list[str], cancelled) -> dict | None:
    """SHA-256 vieler Dateien parallel (Rust). None = Python-Fassung benutzen."""
    if not _rs:
        return None
    out: dict[str, str] = {}
    for i in range(0, len(rels), SHA_CHUNK):
        if cancelled():
            break
        out.update(_rs.sha256_files(str(root), rels[i:i + SHA_CHUNK]))
    return out


# ----------------------------------------------------------------------------------------- Entscheidung
def states(rels: list[str], cur: dict, base: dict, side_l: bool) -> dict:
    if _rs:
        return _rs.states(rels, cur, base, side_l)
    return decide_py.states(rels, cur, base, side_l)


def decide(**kw):
    """(Aktionen als Tupel, lsha, rsha) – Rust oder Python, gleiche Ergebnisse."""
    if _rs:
        return _rs.decide(**kw)
    return decide_py.decide(**kw)


def windows_name_problem(rel: str) -> str:
    return _rs.windows_name_problem(rel) if _rs else decide_py.windows_name_problem(rel)
