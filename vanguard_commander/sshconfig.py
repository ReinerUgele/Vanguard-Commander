# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""~/.ssh/config lesen und daraus Profile vorschlagen.

Eigener kleiner Leser statt des von paramiko: ``Match exec`` und ``ProxyCommand`` würden dort Programme starten. Hier
wird nur gelesen – was der Commander nicht kann, steht als Hinweis dabei.
"""

from __future__ import annotations

import glob
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path

from .i18n import tr
from .config import new_profile

_WANT = {"hostname", "user", "port", "identityfile", "proxyjump", "proxycommand"}


def _lines(path: Path, depth: int = 0):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(\w+)\s*(?:=\s*|\s+)(.*)$", line)
        if not m:
            continue
        key, val = m[1].lower(), m[2].strip()
        if key == "include" and depth < 4:
            for pat in val.split():
                p = os.path.expanduser(pat)
                for f in sorted(glob.glob(p if os.path.isabs(p) else str(Path.home() / ".ssh" / p))):
                    yield from _lines(Path(f), depth + 1)
            continue
        yield key, val


def read(path: Path) -> list[dict]:
    """[{alias, host, user, port, key, jump, note}] – je Host-Eintrag ohne Platzhalter einer."""
    blocks: list[tuple[list[str], dict]] = [(["*"], {})]
    for key, val in _lines(Path(path)):
        if key == "host":
            blocks.append((val.replace('"', "").split(), {}))
        elif key == "match":
            blocks.append(([], {}))                      # Bedingungen werden nicht ausgewertet
        elif key in _WANT:
            blocks[-1][1].setdefault(key, val)
    aliases = list(dict.fromkeys(a for names, _o in blocks for a in names if not re.search(r"[*?!]", a)))
    out = []
    for a in aliases:
        opt: dict[str, str] = {}
        for names, o in blocks:
            if any(n.startswith("!") and fnmatchcase(a, n[1:]) for n in names):
                continue
            if any(fnmatchcase(a, n) for n in names if not n.startswith("!")):
                for k, v in o.items():
                    opt.setdefault(k, v)                 # wie bei ssh: der erste Treffer gilt
        key = ""
        if opt.get("identityfile"):
            raw = opt["identityfile"].strip('"').replace("%d", str(Path.home()))
            key = str(Path(raw).expanduser())
        jump = opt.get("proxyjump", "")
        note = ""
        if opt.get("proxycommand", "none").lower() != "none":
            note = tr("nutzt ProxyCommand – das kann der Commander nicht")
        out.append({"alias": a, "host": opt.get("hostname", a).replace("%h", a), "user": opt.get("user", ""),
                    "port": int(opt["port"]) if opt.get("port", "").isdigit() else 22, "key": key,
                    "jump": "" if jump.lower() == "none" else jump, "note": note})
    return out


def to_profiles(entries: list[dict], existing: dict[str, dict], user: str) -> tuple[dict[str, dict], list[str]]:
    """Ausgewählte Einträge → neue Profile. Sprungserver werden mit angelegt, falls es sie noch nicht gibt."""
    new: dict[str, dict] = {}
    notes: list[str] = []
    names = {e["alias"]: _free(e["alias"], existing, new) for e in entries}

    def jump_profile(spec: str) -> str:
        first, *more = [s.strip() for s in spec.split(",")]
        if more:
            notes.append(tr("{0}: mehrere Sprungserver hintereinander – bitte von Hand prüfen", spec))
        if first in names:
            return names[first]
        if first in existing:
            return first
        m = re.fullmatch(r"(?:ssh://)?(?:([^@]+)@)?(\[[^\]]+\]|[^:]+)(?::(\d+))?", first)
        if not m:
            return ""
        host = m[2].strip("[]")
        for n, p in {**existing, **new}.items():
            if p.get("host") == host and (not m[1] or p.get("ssh_user") == m[1]):
                return n
        n = _free(host, existing, new)
        new[n] = new_profile(host=host, ssh_user=m[1] or user, ssh_port=int(m[3] or 22), daemon_mode="off")
        return n

    for e in entries:
        new[names[e["alias"]]] = new_profile(host=e["host"], ssh_user=e["user"] or user, ssh_port=e["port"], ssh_key=e["key"])
    for e in entries:
        if e["jump"]:
            j = jump_profile(e["jump"])
            if j:
                new[names[e["alias"]]]["jump"] = j
            else:
                notes.append(tr("{0}: Sprungserver „{1}“ nicht verstanden", e["alias"], e["jump"]))
    return new, notes


def _free(name: str, *taken: dict) -> str:
    n, i = name, 2
    while any(n in t for t in taken):
        n, i = f"{name} ({i})", i + 1
    return n


def default_path() -> Path:
    return Path.home() / ".ssh" / "config"


__all__ = ["default_path", "read", "to_profiles"]
