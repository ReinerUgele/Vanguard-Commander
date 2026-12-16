# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Was ein Sync-Paar nicht überträgt: Standard-Gruppen, eigene Muster, .gitignore – und Erkennung nach Inhalt.

Grundsatz: Der Sync gleicht Arbeitsdateien ab, er ist kein Systembackup. Was Programme, Betriebssystem oder
Entwicklungsumgebungen von selbst anlegen, wird standardmäßig nicht übertragen. Die Gruppen stehen in
``default_excludes.json`` (ergänzbar ohne Code-Änderung, siehe dort).

Muster wie .gitignore, ohne Groß-/Kleinschreibung:
* ``name`` / ``*.tmp``  – Datei oder Ordner dieses Namens, überall
* ``name/``            – Ordner dieses Namens, überall
* ``/name/``, ``a/b/``  – genau dieser Ordner ab der Wurzel (so schreibt der Ordnerbaum seine Auswahl)
* ``Vault/*.db``       – Pfad ab der Wurzel; trifft das Muster einen Ordner, gilt es für alles darin
* ``**/a/b/``          – Ordner a/b in beliebiger Tiefe
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import paths
from . import core

# Im Quellcode neben dieser Datei, in der Exe über PyInstaller (build/vanguard_commander.spec → datas)
GROUPS_FILE = paths.resource_path("vanguard_commander/sync/default_excludes.json")
USER_GROUPS_NAME = "sync_excludes.json"


# ============================================================================ Mustervergleich
class _Matcher:
    """Viele Muster auf einmal: je Art ein zusammengesetzter regulärer Ausdruck (schnell auch bei 100 000 Dateien)."""

    def __init__(self, patterns: tuple[str, ...]):
        names, dirnames, anch, anch_dir, any_path, any_dir = [], [], [], [], [], []
        for raw in patterns:
            pat = raw.strip().replace("\\", "/").lower()
            if not pat or pat.startswith("#"):
                continue
            is_dir = pat.endswith("/")
            body = pat.rstrip("/")
            anywhere = body.startswith("**/")
            if anywhere:
                body = body[3:]
            anchored = body.startswith("/")
            body = body.strip("/")
            if not body:
                continue
            if anywhere:
                (any_dir if is_dir else any_path).append(body)
            elif anchored or "/" in body:
                (anch_dir if is_dir else anch).append(body)
            else:
                (dirnames if is_dir else names).append(body)

        def rx(pats):
            return re.compile("|".join(f"(?:{fnmatch.translate(p)})" for p in pats)) if pats else None

        self.names, self.dirnames = rx(names), rx(dirnames)
        self.anch, self.anch_dir = rx(anch), rx(anch_dir)
        self.any_path, self.any_dir = rx(any_path), rx(any_dir)

    def match(self, rel: str, is_dir: bool = False) -> bool:
        parts = rel.lower().strip("/").split("/")
        if is_dir:
            parts.append("\0")                       # Platzhalter: „etwas in diesem Ordner“
        n = len(parts)
        if self.names and any(self.names.match(p) for p in parts[: n - 1 if is_dir else n]):
            return True
        if self.dirnames and any(self.dirnames.match(p) for p in parts[:-1]):
            return True
        if self.anch or self.anch_dir:
            for i in range(1, n + 1):
                pre = "/".join(parts[:i])
                if i < n and self.anch_dir and self.anch_dir.match(pre):
                    return True
                if self.anch and (i < n or not is_dir) and self.anch.match(pre):
                    return True
        if self.any_path or self.any_dir:
            for s in range(n):
                for e in range(s + 1, n + 1):
                    seg = "/".join(parts[s:e])
                    if e < n and self.any_dir and self.any_dir.match(seg):
                        return True
                    if self.any_path and (e < n or not is_dir) and self.any_path.match(seg):
                        return True
        return False


class _RustMatcher:
    """Derselbe Vergleich im Rust-Kern."""

    def __init__(self, rm):
        self._rm = rm

    def match(self, rel: str, is_dir: bool = False) -> bool:
        return self._rm.is_match(rel, is_dir)


@functools.lru_cache(maxsize=256)
def _matcher(patterns: tuple[str, ...]):
    rm = core.rust_matcher(patterns)
    return _RustMatcher(rm) if rm is not None else _Matcher(patterns)


def excluded(rel: str, patterns: Iterable[str]) -> bool:
    """Trifft eines der Muster die Datei (oder einen Ordner auf ihrem Pfad)?"""
    return _matcher(tuple(patterns)).match(rel)


# ============================================================================ Gruppen
@dataclass
class Group:
    id: str
    name: str
    default: str = "on"                     # always | on | off
    patterns: list[str] = field(default_factory=list)
    markers: list[dict] = field(default_factory=list)
    hint: str = ""
    warn_off: str = ""                      # Rückfrage beim Abwählen
    warn_found: str = ""                    # Warnung in der Vorschau, wenn solche Dateien übertragen würden

    @property
    def always(self) -> bool:
        return self.default == "always"


def _read_groups(path: Path) -> list[Group]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for g in raw.get("groups") or []:
        if not isinstance(g, dict) or not g.get("id"):
            continue
        out.append(Group(str(g["id"]), str(g.get("name") or g["id"]),
                         g.get("default") if g.get("default") in ("always", "on", "off") else "on",
                         [str(p) for p in g.get("patterns") or [] if str(p).strip()],
                         [m for m in g.get("markers") or [] if isinstance(m, dict)],
                         str(g.get("hint") or ""), str(g.get("warn_off") or ""), str(g.get("warn_found") or "")))
    return out


@functools.lru_cache(maxsize=1)
def load_groups() -> tuple[Group, ...]:
    """Die Gruppen aus default_excludes.json, ergänzt/ersetzt durch sync_excludes.json im Einstellungsordner.
    Fehlt die Standarddatei, bricht der Sync lieber ab, als ohne Schutz (.env, Caches …) zu laufen."""
    try:
        groups = _read_groups(GROUPS_FILE)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Standard-Ausnahmen fehlen oder sind beschädigt ({GROUPS_FILE.name}): {exc}") from exc
    if not any(g.always for g in groups):
        raise RuntimeError(f"{GROUPS_FILE.name} enthält keine festen Ausnahmen – Sync abgebrochen")
    try:
        user = paths.config_dir() / USER_GROUPS_NAME
        if user.is_file():
            fixed = {g.id for g in groups if g.always}          # feste Gruppen lassen sich nicht ersetzen
            extra = {g.id: g for g in _read_groups(user) if g.id not in fixed}
            groups = [extra.pop(g.id, g) for g in groups] + list(extra.values())
    except Exception:  # noqa: BLE001 – eine kaputte Zusatzdatei darf den Sync nicht verhindern
        pass
    return tuple(groups)


def group(gid: str) -> Group | None:
    return next((g for g in load_groups() if g.id == gid), None)


def default_group_ids() -> list[str]:
    return [g.id for g in load_groups() if g.default == "on"]


# ============================================================================ .gitignore
def parse_gitignore(text: str) -> tuple[list[str], int]:
    """Muster einer .gitignore. Ausnahmen mit ``!`` werden nicht unterstützt (Rückgabe: wie viele es gab) –
    im Zweifel bleibt so eine Datei ausgeschlossen, nie umgekehrt."""
    pats, negations = [], 0
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line.endswith("\\ "):
            line = line[:-2] + " "
        else:
            line = line.rstrip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            negations += 1
            continue
        if line.startswith("\\#") or line.startswith("\\!"):
            line = line[1:]
        pats.append(line)
    return pats, negations


# ============================================================================ Regeln eines Paars
class Rules:
    """Alle Ausnahmen eines Paars: Muster (mit Herkunft für Hinweise) und Marker (Erkennung nach Inhalt)."""

    def __init__(self, patterns: Iterable[str] = (), markers: Iterable[dict] = (), labels: dict | None = None):
        self.patterns = [p for p in patterns if str(p).strip()]
        self.markers = list(markers)
        self.labels = dict(labels or {})
        self._m = _matcher(tuple(self.patterns))
        self._rust = None
        self._rust_done = False

    def rust(self):
        """Dieselben Regeln als Rust-Objekt (oder None, wenn der Rust-Kern fehlt)."""
        if not self._rust_done:
            self._rust, self._rust_done = core.rust_rules(self.patterns, self.markers), True
        return self._rust

    # --- Aufbau ------------------------------------------------------------------------------
    @classmethod
    def build(cls, groups: Iterable[str] | None = None, user: Iterable[str] = (),
              gitignore: Iterable[str] = ()) -> "Rules":
        """groups: aktive Gruppen (None = Voreinstellung). Feste Gruppen gelten immer."""
        enabled = set(default_group_ids() if groups is None else groups)
        pats, marks, labels = [], [], {}
        for g in load_groups():
            if g.always or g.id in enabled:
                for p in g.patterns:
                    pats.append(p)
                    labels.setdefault(p, g.name)
                marks += [{**m, "group": g.name} for m in g.markers]
        for src, extra in ((".gitignore", gitignore), ("eigenes Muster", user)):
            for p in extra:
                if str(p).strip():
                    pats.append(str(p).strip())
                    labels.setdefault(str(p).strip(), src)
        return cls(pats, marks, labels)

    @classmethod
    def minimal(cls) -> "Rules":
        """Nur die festen Gruppen (Sync-intern, offene Datenbanken)."""
        return cls.build(groups=[])

    @classmethod
    def of(cls, rules) -> "Rules":
        """Erlaubt auch eine einfache Musterliste (ältere Aufrufer, Tests): feste Gruppen kommen dazu."""
        if isinstance(rules, Rules):
            return rules
        base = cls.minimal()
        return cls(base.patterns + list(rules or []), base.markers, base.labels)

    def signature(self) -> str:
        data = json.dumps([sorted(p.strip().lower() for p in self.patterns),
                           sorted(json.dumps(m, sort_keys=True) for m in self.markers)])
        return hashlib.sha1(data.encode("utf-8")).hexdigest()[:16]

    # --- Prüfen --------------------------------------------------------------------------------
    def excluded(self, rel: str, is_dir: bool = False) -> bool:
        return self._m.match(rel, is_dir)

    def why(self, rel: str, is_dir: bool = False) -> str:
        """Welches Muster (und woher) schließt rel aus? Für Hinweise im Ordnerbaum."""
        for p in self.patterns:
            if _matcher((p,)).match(rel, is_dir):
                return f"{self.labels.get(p, 'Muster')}: {p}"
        return ""

    def marker_for(self, name: str, contains: Callable[[str], bool], parent_has: Callable[[str], bool]) -> str:
        """Ist der Ordner ``name`` nach seinem Inhalt auszuschließen? contains(x): liegt x im Ordner,
        parent_has(x): liegt x neben dem Ordner. Rückgabe: Bezeichnung oder ''."""
        low = name.lower()
        for m in self.markers:
            if m.get("dir_contains") and contains(m["dir_contains"]):
                return m.get("label") or m["group"]
            if m.get("dir_named") and low == str(m["dir_named"]).lower() and \
                    (not m.get("sibling") or parent_has(m["sibling"])):
                return m.get("label") or m["group"]
        return ""

    def marker_dirs(self, rels: Iterable[str]) -> dict[str, str]:
        """Aus einer vollständigen Dateiliste: Ordner, die nach Inhalt ausgeschlossen sind (Pfad → Bezeichnung)."""
        if not self.markers:
            return {}
        if self.rust() is not None:
            return dict(self.rust().marker_dirs(list(rels)))
        files = {r.lower(): r for r in rels}
        dirs: dict[str, str] = {}
        for low, orig in files.items():
            parts = orig.split("/")
            for i in range(1, len(parts)):
                dirs.setdefault("/".join(p.lower() for p in parts[:i]), "/".join(parts[:i]))
        out = {}
        for low_dir, d in dirs.items():
            parent = posixpath.dirname(low_dir)
            label = self.marker_for(
                posixpath.basename(d),
                lambda x, ld=low_dir: f"{ld}/{x.lower()}" in files,
                lambda x, p=parent: (f"{p}/{x.lower()}" if p else x.lower()) in files)
            if label:
                out[d] = label
        return out

    def apply(self, files: dict) -> dict:
        """Filtert eine vollständige Liste rel → Wert (Server-Seite: alles kommt aus einem einzigen Scan)."""
        if self.rust() is not None:
            items = list(files.items())
            return {k: v for (k, v), ok in zip(items, self.rust().keep([k for k, _v in items])) if ok}
        marked = {d.lower() for d in self.marker_dirs(files)}
        out = {}
        for rel, val in files.items():
            if self.excluded(rel):
                continue
            if marked:
                parts = rel.lower().split("/")
                if any("/".join(parts[:i]) in marked for i in range(1, len(parts))):
                    continue
            out[rel] = val
        return out

    def found(self, gid: str, rels: Iterable[str]) -> list[str]:
        """Welche der Dateien gehören zur Gruppe gid (für Warnungen: Datenbanken, Geheimnisse)?"""
        g = group(gid)
        if not g:
            return []
        m = _matcher(tuple(g.patterns))
        return [r for r in rels if m.match(r)]


__all__ = ["Rules", "Group", "load_groups", "group", "default_group_ids", "parse_gitignore", "excluded"]
