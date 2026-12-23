# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Ordner-Synchronisation – der Kern, unabhängig von der Oberfläche.

Derselbe Kern soll später als Hintergrunddienst laufen (Tray/systemd) und als eigener Sync-Dienst. Er kennt
deshalb kein Qt: Fortschritt und Abbrechen laufen über ein schlichtes ``task``-Objekt (``progress.emit``,
``cancelled()``), wie bei den übrigen Übertragungen.

Bausteine:
* :mod:`.state`  – SQLite je Paar: Stand beim letzten Abgleich (Größe, Zeit, SHA-256 je Seite) + Protokoll
* :mod:`.excludes` – was nicht übertragen wird: Gruppen (default_excludes.json), eigene Muster, .gitignore
* :mod:`.sides`  – eine Seite: lokaler Ordner oder Ordner auf einem Server (über SSH/Daemon)
* :mod:`.relay`  – Sicherung von Server zu Server (über einen Zwischenordner auf dem PC)
* :mod:`.engine` – Drei-Wege-Vergleich, Plan, Notbremse, Ausführen mit Prüfsummen
"""

from .engine import PairConfig, SyncEngine, SyncPlan, conflict_name  # noqa: F401
from .excludes import Rules, load_groups  # noqa: F401
from .relay import RelaySource, RelayTarget  # noqa: F401
from .sides import LocalSide, RemoteSide  # noqa: F401
from .state import StateDB  # noqa: F401

__all__ = ["PairConfig", "SyncEngine", "SyncPlan", "conflict_name", "LocalSide", "RemoteSide", "RelaySource",
           "RelayTarget", "StateDB", "Rules", "load_groups"]
