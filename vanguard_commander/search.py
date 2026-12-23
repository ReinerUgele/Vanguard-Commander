# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Dateisuche über Unterordner hinweg – lokal und auf dem Server.

Server: ein einziger ``find``-Aufruf, dessen Ausgabe live gelesen wird (abbrechbar). GNU find liefert Typ,
Größe und Datum gleich mit; BusyBox-Systeme (z. B. NAS von WD, Synology-Shell) bekommen eine Variante
ohne ``-printf``. Lokal: ``os.walk`` im Hintergrund-Thread, Fehler (keine Rechte) werden übersprungen.

Suchbegriff: ohne Platzhalter wird nach „enthält“ gesucht (``bild`` findet ``Urlaubsbild.jpg``), mit ``*``
oder ``?`` gilt das Muster genau (``*.py``). Enthält der Begriff ein ``/``, wird der Pfad ab dem
Startordner verglichen (``docs/*.md``). Groß-/Kleinschreibung spielt keine Rolle.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import shlex
import time
from typing import Callable

from .i18n import tr

DEFAULT_LIMIT = 2000
# Pseudo-Dateisysteme, die bei einer Suche ab / nur Zeit kosten und Unsinn liefern
REMOTE_PRUNE = ("/proc", "/sys", "/dev", "/run")


def pattern_for(query: str) -> str:
    q = query.strip()
    if not q:
        return ""
    return q if any(c in q for c in "*?[") else f"*{q}*"


def uses_path(query: str) -> bool:
    return "/" in query.strip()


# ============================================================================ Server
def remote_find_command(root: str, query: str, limit: int = DEFAULT_LIMIT) -> str:
    """Shell-Befehl, der je Treffer eine Zeile ``Typ<TAB>Größe<TAB>mtime<TAB>Pfad`` ausgibt."""
    pat = pattern_for(query)
    if not pat:
        raise ValueError(tr("Leerer Suchbegriff"))
    test = f"-ipath {shlex.quote('*/' + pat.lstrip('/'))}" if uses_path(query) else f"-iname {shlex.quote(pat)}"
    prune = "\\( " + " -o ".join(f"-path {p}" for p in REMOTE_PRUNE) + " \\) -prune -o"
    r = shlex.quote(root)
    gnu = f"find {r} {prune} {test} -printf '%y\\t%s\\t%T@\\t%p\\n'"
    busybox = (f"find {r} {prune} {test} -print | while IFS= read -r f; do "
               f"if [ -d \"$f\" ]; then t=d; elif [ -L \"$f\" ]; then t=l; else t=f; fi; "
               f"s=$(stat -c '%s\t%Y' \"$f\" 2>/dev/null || printf -- '-1\t0'); "
               f"printf '%s\\t%s\\t%s\\n' \"$t\" \"$s\" \"$f\"; done")
    return (f"( if find / -maxdepth 0 -printf '' >/dev/null 2>&1; then {gnu}; else {busybox}; fi ) "
            f"2>/dev/null | head -n {int(limit) + 1}")


def parse_find_line(line: str, root: str) -> dict | None:
    parts = line.split("\t", 3)
    if len(parts) != 4 or not parts[3]:
        return None
    kind, size, mtime, path = parts
    if path == root or path.rstrip("/") == root.rstrip("/"):
        return None  # der Startordner selbst
    try:
        size_i = int(float(size))
    except ValueError:
        size_i = -1
    try:
        mtime_f = float(mtime)
    except ValueError:
        mtime_f = 0.0
    is_dir = kind == "d"
    return {
        "name": posixpath.basename(path.rstrip("/")) or path,
        "full": path,
        "rel": rel_remote(path, root),
        "dir": is_dir,
        "link": kind == "l",
        "target": "",
        "size": -1 if is_dir else size_i,
        "mtime": mtime_f,
        "mode": "",
        "owner": "",
    }


def rel_remote(path: str, root: str) -> str:
    if root.rstrip("/") == "":
        return path.lstrip("/")
    base = root.rstrip("/") + "/"
    return path[len(base):] if path.startswith(base) else path


def remote_search(backend, root: str, query: str, cancelled: Callable[[], bool],
                  on_progress: Callable[[int], None] = lambda n: None, limit: int = DEFAULT_LIMIT) -> dict:
    """Sucht auf dem Server. Gibt auch bei Abbruch die bis dahin gefundenen Treffer zurück."""
    cmd = remote_find_command(root, query, limit)
    hits: list[dict] = []
    buf = bytearray()
    full = [False]
    last = [0.0]

    def on_data(chunk: bytes) -> None:
        buf.extend(chunk)
        while b"\n" in buf:
            i = buf.index(b"\n")
            raw = bytes(buf[:i])
            del buf[:i + 1]
            if len(hits) >= limit:
                full[0] = True
                continue
            hit = parse_find_line(raw.decode("utf-8", "replace"), root)
            if hit:
                hits.append(hit)
        now = time.monotonic()
        if now - last[0] > 0.25:
            last[0] = now
            on_progress(len(hits))

    rc = backend.stream(cmd, on_data, lambda: cancelled() or full[0])
    if buf and len(hits) < limit:
        hit = parse_find_line(bytes(buf).decode("utf-8", "replace"), root)
        if hit:
            hits.append(hit)
    return {"hits": hits, "truncated": full[0] or len(hits) >= limit, "cancelled": cancelled(), "rc": rc}


# ============================================================================ Lokal
def local_search(root: str, query: str, cancelled: Callable[[], bool],
                 on_progress: Callable[[int, str], None] = lambda n, d: None, limit: int = DEFAULT_LIMIT) -> dict:
    pat = pattern_for(query).lower()
    if not pat:
        raise ValueError(tr("Leerer Suchbegriff"))
    by_path = uses_path(query)
    hits: list[dict] = []
    truncated = False
    last = 0.0
    for cur, dirs, files in os.walk(root, onerror=lambda _e: None):
        if cancelled():
            break
        now = time.monotonic()
        if now - last > 0.25:
            last = now
            on_progress(len(hits), cur)
        rel_dir = os.path.relpath(cur, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for name, is_dir in [(d, True) for d in dirs] + [(f, False) for f in files]:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            subject = rel if by_path else name
            if not fnmatch.fnmatchcase(subject.lower(), pat if not by_path else "*" + pat.lstrip("*")):
                continue
            full = os.path.join(cur, name)
            try:
                st = os.stat(full)
                size, mtime = (-1 if is_dir else st.st_size), st.st_mtime
            except OSError:
                size, mtime = -1, 0.0
            hits.append({"name": name, "full": full, "rel": rel, "dir": is_dir, "size": size, "mtime": mtime})
            if len(hits) >= limit:
                truncated = True
                break
        if truncated:
            break
    return {"hits": hits, "truncated": truncated, "cancelled": cancelled()}


def drive_root(path: str) -> str:
    """Wurzel des Laufwerks: ``C:\\`` unter Windows, sonst ``/``."""
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    return (drive + os.sep) if drive else os.sep
