# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Gibt es auf GitHub eine neuere Version? Es wird nur nachgesehen – nie etwas heruntergeladen oder installiert.

Übertragen wird nichts außer der Anfrage selbst (keine Kennung, keine Daten). Abschaltbar unter
Einstellungen → Allgemein.
"""

from __future__ import annotations

import json
import re
import urllib.request

from . import RELEASE, VERSION

REPO = "ReinerUgele/Vanguard-Commander"
API = f"https://api.github.com/repos/{REPO}/releases?per_page=20"
PAGE = f"https://github.com/{REPO}/releases"
EVERY_S = 24 * 3600
_STAGE = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2}


def parse_version(text: str) -> tuple | None:
    """„v6.5.0-beta2“, „6.5.0 Beta 2“ → (6, 5, 0, 1, 2); eine fertige Version steht über jeder Beta."""
    m = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?[\s._-]*(?:(alpha|beta|rc|a|b)[\s._-]*(\d*))?\s*$", text or "", re.I)
    if not m:
        return None
    stage = _STAGE[m[4].lower()] if m[4] else 9
    return int(m[1]), int(m[2]), int(m[3] or 0), stage, int(m[5] or 0)


def current() -> tuple:
    return parse_version(f"{VERSION} {RELEASE}".strip()) or (0, 0, 0, 0, 0)


def newest(releases: list, than: tuple) -> dict | None:
    """Neueste Veröffentlichung, die über ``than`` liegt: {tag, name, url} oder None (Entwürfe zählen nicht)."""
    best = None
    for r in releases if isinstance(releases, list) else []:
        if not isinstance(r, dict) or r.get("draft"):
            continue
        tag = str(r.get("tag_name") or "")
        v = parse_version(tag)
        if v and v > than and (best is None or v > best[0]):
            best = (v, tag, str(r.get("name") or tag))
    if best is None:
        return None
    # Adresse selbst zusammensetzen statt eine aus der Antwort zu öffnen
    return {"tag": best[1], "name": best[2][:80], "url": f"{PAGE}/tag/{best[1].strip()}"}


def check(timeout: float = 10) -> dict | None:
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "VanguardCommander"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 – feste https-Adresse
        return newest(json.loads(resp.read(2 * 1024 * 1024)), current())
