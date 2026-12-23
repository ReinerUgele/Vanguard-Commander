# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Kopieren und Verschieben direkt auf dem Server (Strg+X / Strg+C → Strg+V).

Die Daten laufen nicht durchs Netz: der Server macht ``cp -a`` bzw. ``mv`` selbst. Verschieben auf derselben
Platte ist dadurch sofort fertig, egal wie groß. Fortschritt beim Kopieren: vorher ``du -sk`` der Quellen,
währenddessen alle 2 s ``du -sk`` der Ziele. Läuft mit GNU- und BusyBox-Werkzeugen (z. B. NAS).
Abbrechen beendet den Server-Prozess über seine PID (auch im reinen SSH-Modus).
"""

from __future__ import annotations

import os
import posixpath
import shlex
import threading

from .i18n import tr
from . import protocol


class PasteError(Exception):
    pass


def check_paste(sources: list[str], dest: str, move: bool) -> None:
    """Wirft PasteError bei unsinnigen oder gefährlichen Aufträgen."""
    if not sources:
        raise PasteError(tr("Nichts zum Einfügen."))
    if problem := protocol.write_problem(posixpath.join(dest, "x")):
        raise PasteError(problem)
    d = dest.rstrip("/") or "/"
    for src in sources:
        s = src.rstrip("/") or "/"
        if posixpath.dirname(s) == d:
            raise PasteError(tr("„{0}“ liegt schon in {1}.", posixpath.basename(s), d))
        if d == s or d.startswith(s + "/"):
            raise PasteError(tr("„{0}“ kann nicht in sich selbst eingefügt werden.", posixpath.basename(s)))
        if move and (problem := protocol.delete_problem(s)):
            raise PasteError(problem.replace(tr("gelöscht"), tr("verschoben")))


def paste_command(sources: list[str], dest: str, move: bool, overwrite: bool, pidfile: str) -> str:
    srcs = " ".join(shlex.quote(s.rstrip("/") or "/") for s in sources)
    d = shlex.quote(dest.rstrip("/") + "/")
    # Konflikte prüft die Oberfläche vorher (Rückfrage „Ersetzen?“) – daher nur einfache, auch auf
    # BusyBox vorhandene Schalter
    tool = ("mv -f --" if overwrite else "mv --") if move else "cp -a --"
    # $$ ist die Shell; exec ersetzt sie durch cp/mv mit derselben PID → zum Abbrechen per kill
    return f"echo $$ > {shlex.quote(pidfile)}; exec {tool} {srcs} {d} 2>&1"


def _du_kb(backend, paths: list[str]) -> int:
    if not paths:
        return 0
    res = backend.exec("du -sk -- " + " ".join(shlex.quote(p) for p in paths) + " 2>/dev/null; true",
                       timeout=600, quiet=True)
    total = 0
    for line in res.out.splitlines():
        first = line.split("\t", 1)[0].split(" ", 1)[0]
        if first.isdigit():
            total += int(first)
    return total


def same_filesystem(backend, sources: list[str], dest: str) -> bool:
    """Liegen Quellen und Ziel auf demselben Dateisystem? Dann ist mv ein sofortiges Umbenennen."""
    paths = [s.rstrip("/") or "/" for s in sources] + [dest]
    res = backend.exec("for p in " + " ".join(shlex.quote(p) for p in paths) +
                       "; do stat -c %d \"$p\" 2>/dev/null || echo x; done", timeout=60, quiet=True)
    ids = res.out.split()
    return len(ids) == len(paths) and "x" not in ids and len(set(ids)) == 1


def paste_job(backend, sources: list[str], dest: str, task, move: bool = False, overwrite: bool = False) -> dict:
    check_paste(sources, dest, move)
    targets = [posixpath.join(dest, posixpath.basename(s.rstrip("/"))) for s in sources]
    instant = move and same_filesystem(backend, sources, dest)
    total_kb = 0
    if not instant:
        task.progress.emit(("text", tr("Ermittle die Größe …")))
        total_kb = _du_kb(backend, sources)
        # bei „ersetzen“ liegt im Ziel evtl. schon etwas – nur den Zuwachs zählen
        base_kb = _du_kb(backend, [t for t in targets]) if not move else 0
        task.progress.emit(("plan", len(sources), total_kb * 1024, 0))
    verb = tr("Verschiebe") if move else tr("Kopiere")
    task.progress.emit(("file", 1, 1, tr("{0} {1} Element(e) nach {2}", verb, len(sources), dest)))
    pidfile = f"/tmp/.vanguard-paste-{os.urandom(4).hex()}.pid"
    out: list[bytes] = []
    stop = threading.Event()

    def poll() -> None:
        while not stop.wait(2.0):
            try:
                done_kb = max(0, _du_kb(backend, targets) - base_kb)
            except Exception:  # noqa: BLE001
                continue
            task.progress.emit(("bytes", min(done_kb, total_kb) * 1024, total_kb * 1024))

    poller = None
    if not instant and total_kb:
        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
    try:
        rc = backend.stream(paste_command(sources, dest, move, overwrite, pidfile), out.append, task.cancelled)
    finally:
        stop.set()
        if poller is not None:
            poller.join(5)
    text = b"".join(out).decode("utf-8", "replace").strip()
    if rc is None:            # abgebrochen → Prozess auf dem Server beenden
        try:
            backend.exec(f"kill $(cat {shlex.quote(pidfile)}) 2>/dev/null; rm -f {shlex.quote(pidfile)}",
                         timeout=30, quiet=True)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "cancelled": True, "output": text, "instant": instant}
    try:
        backend.exec(f"rm -f {shlex.quote(pidfile)}", timeout=30, quiet=True)
    except Exception:  # noqa: BLE001
        pass
    if total_kb:
        task.progress.emit(("bytes", total_kb * 1024, total_kb * 1024))
    return {"ok": rc == 0, "cancelled": False, "output": text, "rc": rc, "instant": instant}

