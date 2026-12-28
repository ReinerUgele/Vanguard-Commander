# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Cronjobs lesen, erklären, ändern – ohne Qt.

Geändert wird immer nur die eine Zeile; Kommentare, Variablen und Reihenfolge bleiben. Vor dem Schreiben prüft der
Befehl auf dem Server, ob die crontab noch die gelesene ist.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shlex
from datetime import datetime, timedelta

from .i18n import tr

OFF = "#VC-AUS# "                         # so markiert der Commander ausgeschaltete Zeilen
LIST_CMD = ("for d in /var/spool/cron/crontabs /var/spool/cron; do [ -d \"$d\" ] || continue; for f in \"$d\"/*; do "
            "[ -f \"$f\" ] || continue; u=$(basename \"$f\"); echo \"VCCRON user $u\"; crontab -u \"$u\" -l 2>/dev/null; echo; done; break; done; "
            "for f in /etc/crontab /etc/cron.d/*; do [ -f \"$f\" ] || continue; echo \"VCCRON file $f\"; cat \"$f\"; echo; done")
LIST_OWN_CMD = "echo \"VCCRON user $(id -un)\"; crontab -l 2>/dev/null; echo"

_NAMES = {"@reboot": None, "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
          "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}
_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}


def parse(out: str) -> list[dict]:
    """[{kind: user|file, owner, text, jobs: [{line, schedule, user, command, on}]}]"""
    tabs: list[dict] = []
    for line in out.splitlines():
        m = re.fullmatch(r"VCCRON (user|file) (.+)", line)
        if m:
            tabs.append({"kind": m[1], "owner": m[2], "lines": []})
        elif tabs:
            tabs[-1]["lines"].append(line)
    for t in tabs:
        if t["lines"] and t["lines"][-1] == "":           # die vom Lesebefehl angehängte Leerzeile
            t["lines"].pop()
        t["jobs"] = [j for i, ln in enumerate(t["lines"]) if (j := _job(i, ln, t["kind"] == "file"))]
    return tabs


def _job(i: int, line: str, with_user: bool) -> dict | None:
    on = not line.startswith(OFF)
    text = (line if on else line[len(OFF):]).strip()
    if not text or text.startswith("#") or re.match(r"^\w+\s*=", text):
        return None
    if text.startswith("@"):
        cut = text.split(None, 2 if with_user else 1)
        sched, rest = cut[0], cut[1:]
        if sched not in _NAMES:
            return None
    else:
        cut = text.split(None, 6 if with_user else 5)
        sched, rest = " ".join(cut[:5]), cut[5:]
        if len(cut) < 6 or fields(sched) is None:
            return None
    user = rest.pop(0) if with_user and rest else ""
    return {"line": i, "schedule": sched, "user": user, "command": rest[0], "on": on} if rest else None


def _field(text: str, lo: int, hi: int, names: dict) -> set[int] | None:
    vals: set[int] = set()
    for part in text.lower().split(","):
        m = re.fullmatch(r"(\*|\w+)(?:-(\w+))?(?:/(\d+))?", part)
        if not m:
            return None

        def num(x):
            return names.get(x, int(x) if x.isdigit() else -1)
        a, b = (lo, hi) if m[1] == "*" else (num(m[1]), num(m[2]) if m[2] else num(m[1]))
        if m[3] and m[1] != "*" and not m[2]:
            b = hi
        step = int(m[3] or 1)
        if not lo <= a <= hi or not lo <= b <= hi or a > b or step < 1:
            return None
        vals |= set(range(a, b + 1, step))
    return vals


def fields(schedule: str) -> list[set[int]] | None:
    """Fünf Mengen (Minute, Stunde, Tag, Monat, Wochentag 0–6) oder None, wenn der Zeitplan ungültig ist."""
    schedule = _NAMES.get(schedule.strip(), schedule) or ""
    cut = schedule.split()
    if len(cut) != 5:
        return None
    out = []
    for i, (text, (lo, hi)) in enumerate(zip(cut, _RANGES)):
        vals = _field(text, lo, hi, _MONTHS if i == 3 else _DAYS if i == 4 else {})
        if not vals:
            return None
        out.append({v % 7 for v in vals} if i == 4 else vals)
    return out


def next_run(schedule: str, after: datetime) -> datetime | None:
    f = fields(schedule)
    if f is None:
        return None
    cut = (_NAMES.get(schedule.strip(), schedule) or "").split()
    dom_star, dow_star = cut[2].startswith("*"), cut[4].startswith("*")
    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 8 + 5):
        dom, dow = t.day in f[2], (t.weekday() + 1) % 7 in f[4]
        # Sind Tag UND Wochentag eingeschränkt, genügt bei cron eines von beiden
        day = (dom and dow) if dom_star or dow_star else (dom or dow)
        if t.month in f[3] and day:
            for h in sorted(x for x in f[1] if x >= t.hour):
                for m in sorted(f[0]):
                    if h > t.hour or m >= t.minute:
                        return t.replace(hour=h, minute=m)
        t = (t + timedelta(days=1)).replace(hour=0, minute=0)
    return None


def explain(schedule: str) -> str:
    """Zeitplan in Worten; was nicht einfach zu sagen ist, bleibt in cron-Schreibweise."""
    s = schedule.strip()
    if s == "@reboot":
        return tr("bei jedem Start des Servers")
    f = fields(s)
    if f is None:
        return tr("ungültig")
    mi, ho, dom, mon, dow = (_NAMES.get(s, s) or "").split()
    days = [tr("sonntags"), tr("montags"), tr("dienstags"), tr("mittwochs"), tr("donnerstags"), tr("freitags"), tr("samstags")]
    if [ho, dom, mon, dow] == ["*"] * 4:
        if mi == "*":
            return tr("jede Minute")
        if m := re.fullmatch(r"\*/(\d+)", mi):
            return tr("alle {0} Minuten", m[1])
        if mi.isdigit():
            return tr("stündlich zur Minute {0}", mi)
    if [dom, mon, dow] == ["*"] * 3 and mi.isdigit() and (m := re.fullmatch(r"\*/(\d+)", ho)):
        return tr("alle {0} Stunden (Minute {1})", m[1], mi)
    if mi.isdigit() and re.fullmatch(r"\d+(,\d+)*", ho) and mon == "*":
        at = ", ".join(f"{int(h):02d}:{int(mi):02d}" for h in ho.split(","))
        if dom == "*" and dow == "*":
            return tr("täglich um {0}", at)
        if dom == "*":
            if f[4] == {1, 2, 3, 4, 5}:
                return tr("montags bis freitags um {0}", at)
            return tr("{0} um {1}", ", ".join(days[d] for d in sorted(f[4], key=lambda x: (x + 6) % 7)), at)
        if dow == "*" and dom.isdigit():
            return tr("am {0}. jedes Monats um {1}", dom, at)
    return s


# ============================================================================ Ändern
def change(tab: dict, line: int | None, new: str | None) -> list[str]:
    """Neue Zeilen der crontab: line=None hängt an, new=None entfernt die Zeile."""
    lines = list(tab["lines"])
    if line is None:
        lines.append(new or "")
    elif new is None:
        del lines[line]
    else:
        lines[line] = new
    return lines


def job_line(schedule: str, command: str, on: bool = True) -> str:
    return ("" if on else OFF) + f"{schedule.strip()} {command.strip()}"


def problem(schedule: str, command: str) -> str:
    if schedule.strip() not in _NAMES and fields(schedule) is None:
        return tr("Der Zeitplan ist ungültig. Aufbau: Minute Stunde Tag Monat Wochentag, z. B. 30 3 * * *")
    if not command.strip() or "\n" in command or "\r" in command:
        return tr("Der Befehl muss in einer Zeile stehen.")
    if re.search(r"(?<!\\)%", command):
        return tr("Ein % hat in cron eine Sonderbedeutung (Zeilenumbruch) und muss als \\% geschrieben werden.")
    return ""


def write_command(tab: dict, lines: list[str], own: bool = False) -> str:
    """Schreibt die crontab eines Benutzers – nur, wenn sie noch dieselbe ist wie beim Lesen."""
    user = "" if own else f"-u {shlex.quote(tab['owner'])} "
    before = hashlib.sha256(_text(tab["lines"])).hexdigest()
    data = base64.b64encode(_text(lines)).decode()
    # crontab -l und die gelesene Datei unterscheiden sich höchstens im letzten Zeilenende
    return (f"set -e; cur=$(crontab {user}-l 2>/dev/null; echo x); cur=${{cur%x}}; "
            f"have=$(printf '%s' \"$cur\" | sed -e '$a\\' | sha256sum | cut -d' ' -f1); "
            f"if [ \"$have\" != {before} ]; then echo VCCHANGED; exit 3; fi; "
            f"printf %s {data} | base64 -d | crontab {user}-; echo VCOK")


def _text(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8", "surrogateescape") if lines else b""
