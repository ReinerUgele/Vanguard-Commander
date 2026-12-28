# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Packen, Entpacken und Rechte auf dem Server: baut die Befehle, führt nichts aus."""

from __future__ import annotations

import posixpath
import re
import shlex

from .i18n import tr
from .protocol import delete_problem, write_problem

FORMATS = {"tar.gz": "-czf", "tar.zst": "--zstd -cf", "tar.xz": "-cJf", "tar": "-cf", "zip": ""}
_ENDS = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tbz", ".tar.zst", ".tzst", ".tar", ".zip", ".7z", ".rar",
         ".gz", ".xz", ".bz2", ".zst")
_SINGLE = {".gz": "gzip", ".xz": "xz", ".bz2": "bzip2", ".zst": "zstd"}


def ending(name: str) -> str:
    low = name.lower()
    return next((e for e in _ENDS if low.endswith(e) and len(low) > len(e)), "")


def pack_command(folder: str, names: list[str], target: str, fmt: str) -> str:
    """Erst in eine Zwischendatei, dann umbenennen – ein abgebrochenes Archiv sieht nie wie ein fertiges aus."""
    if fmt not in FORMATS:
        raise ValueError(fmt)
    t, items = shlex.quote(target), " ".join(shlex.quote("./" + n) for n in names)
    tmp = shlex.quote(posixpath.join(posixpath.dirname(target), "." + posixpath.basename(target) + ".vc-teil"))
    if fmt == "zip":
        need = tr("command -v zip >/dev/null || {{ echo 'zip ist auf dem Server nicht installiert (apt install zip).' >&2; exit 1; }}; ")
        need = need.replace("{{", "{").replace("}}", "}")
        run = f'zip -r -y "$T.zip" {items} && mv -f "$T.zip" "$T"'
    else:
        need, run = "", f'tar {FORMATS[fmt]} "$T" --exclude="*.vc-teil" -v -- {items}'
    exists = tr("echo 'Das Archiv gibt es schon.' >&2")
    return (f"[ -e {t} ] && {{ {exists}; exit 1; }}; {need}T={tmp}; cd {shlex.quote(folder)} && trap 'rm -f -- \"$T\" \"$T.zip\"' EXIT && {run} && "
            f"mv -n -- \"$T\" {t} && ls -lh -- {t}")


def unpack_command(path: str, target: str) -> str:
    """In einen neuen Ordner entpacken. Pfade nach draußen (../, absolut) lehnen tar und unzip selbst ab; vorhandene
    Dateien werden nie überschrieben, weil der Ordner neu sein muss. Besitzer wie der umgebende Ordner."""
    end, p, t = ending(path), shlex.quote(path), shlex.quote(target)
    need = ""
    if end in (".zip", ".7z", ".rar"):
        tool, pkg, run = {".zip": ("unzip", "unzip", f"unzip -n {p} -d {t}"), ".7z": ("7z", "p7zip-full", f"7z x -aos -o{t} {p}"),
                          ".rar": ("unrar", "unrar", f"unrar x -o- {p} {t}/")}[end]
        need = f"command -v {tool} >/dev/null || {{ echo " + shlex.quote(
            tr("{0} ist auf dem Server nicht installiert (apt install {1}).", tool, pkg)) + " >&2; exit 1; }; "
    elif end in _SINGLE:
        out = shlex.quote(posixpath.join(target, posixpath.basename(path)[:-len(end)]))
        run = f"{_SINGLE[end]} -dc -- {p} > {out} && ls -lh {out}"
    elif end:
        run = f"tar -xvf {p} -C {t} --no-same-owner"
    else:
        raise ValueError(tr("Dieses Format kann der Commander nicht entpacken."))
    exists = shlex.quote(tr("Den Ordner {0} gibt es schon – nichts entpackt.", target))
    return (f"{need}[ -e {t} ] && {{ echo {exists} >&2; exit 1; }}; mkdir -- {t} && {run}; rc=$?; "
            f"[ $(id -u) = 0 ] && chown -R -h --reference={shlex.quote(posixpath.dirname(target) or '/')} -- {t}; exit $rc")


def list_command(path: str) -> str:
    end, p = ending(path), shlex.quote(path)
    return {".zip": f"unzip -l {p}", ".7z": f"7z l {p}", ".rar": f"unrar l {p}"}.get(end, f"tar -tvf {p}")


# ============================================================================ Rechte
def parse_mode(text: str) -> int | None:
    """„-rwxr-sr-t“ → 0o3755; „755“ → 0o755"""
    if re.fullmatch(r"[0-7]{3,4}", text):
        return int(text, 8)
    if not re.fullmatch(r"[-dlbcpsD?][r-][w-][xsS-][r-][w-][xsS-][r-][w-][xtT-]", text or ""):
        return None
    mode, t = 0, text[1:]
    for i, ch in enumerate(t):
        if ch in "rwxst":
            mode |= 1 << (8 - i)
        if ch in "sS":
            mode |= 0o4000 if i == 2 else 0o2000
        elif ch in "tT":
            mode |= 0o1000
    return mode


def dir_mode(mode: int) -> int:
    """Ordner zum selben Dateirecht: Wer lesen darf, darf auch hinein."""
    return mode | ((mode & 0o444) >> 2)


def perm_command(paths: list[str], mode: int | None, owner: str, group: str, recursive: bool) -> str:
    """chmod/chown. Rekursiv: Dateien bekommen ``mode``, Ordner zusätzlich das Betreten-Recht. Links werden nie verfolgt."""
    for p in paths:
        why = delete_problem(p) if recursive else write_problem(p)
        if why:
            raise ValueError(why)
    for x in (owner, group):
        if x and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\$?", x):
            raise ValueError(tr("„{0}“ ist kein gültiger Name.", x))
    names, cmds = " ".join(shlex.quote(p) for p in paths), []
    who = owner + (f":{group}" if group else "")
    if who:                                              # zuerst der Besitzer: chown löscht setuid/setgid
        cmds.append(f"chown {'-R ' if recursive else ''}-h -- {shlex.quote(who)} {names}")
    if mode is not None:
        if recursive:
            cmds.append(f"find {names} -type d -exec chmod {dir_mode(mode):04o} {{}} +")
            cmds.append(f"find {names} -type f -exec chmod {mode:04o} {{}} +")
        else:
            cmds.append(f"find {names} -maxdepth 0 ! -type l -exec chmod {mode:04o} {{}} +")
    return " && ".join(cmds)
