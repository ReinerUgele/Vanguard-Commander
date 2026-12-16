# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Entscheidung je Datei in Python – Rückfall, wenn der Rust-Kern (vanguard_sync_core) fehlt.

Gleiche Schnittstelle und gleiche Ergebnisse wie ``vanguard_sync_core.decide`` (Vergleichstests in
tests/test_sync_core.py). Drei-Wege-Vergleich gegen den letzten gemeinsamen Stand (Basis): Jede Seite wird nur mit
ihrer eigenen Uhr verglichen; ob sich der Inhalt geändert hat, entscheidet SHA-256.
"""

from __future__ import annotations

from dataclasses import dataclass

ABSENT, SAME, CHANGED, NEW, CHECK = "fehlt", "gleich", "geändert", "neu", "prüfen"

_WIN_BAD = set('<>:"|?*\\')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def windows_name_problem(rel: str) -> str:
    for part in rel.split("/"):
        bad = sorted({c for c in part if c in _WIN_BAD or ord(c) < 32})
        if bad:
            return "Zeichen " + " ".join(repr(c) for c in bad)
        if part.endswith((".", " ")):
            return "endet mit Punkt oder Leerzeichen"
        if part.split(".")[0].upper() in _WIN_RESERVED:
            return f"reservierter Name {part.split('.')[0]}"
    return ""


@dataclass
class _B:
    l_size: int
    l_mtime: float
    r_size: int
    r_mtime: float
    sha: str


@dataclass
class _Cfg:
    direction: str
    propagate_deletes: bool
    conflict: str
    resend_missing: bool


def _A(op, rel, sha="", sha2="", overwrite=False, note="", keep=""):
    return [op, rel, sha, sha2, overwrite, note, keep]


def states(rels, cur, base, side_l: bool) -> dict:
    out = {}
    for rel in rels:
        if rel not in cur:
            out[rel] = ABSENT
            continue
        b = base.get(rel)
        if b is None:
            out[rel] = NEW
            continue
        size, mtime = cur[rel]
        bs, bm = (b[0], b[1]) if side_l else (b[2], b[3])
        out[rel] = SAME if (size == bs and abs(mtime - bm) < 1.0) else CHECK
    return out


class _Decider:
    def __init__(self, cfg: _Cfg, decisions: dict):
        self.cfg, self.decisions = cfg, decisions

    def _initial(self, r, orig, L, R, lsha, rsha) -> list:
        """Erster Abgleich mit Original: die andere Seite wird genau angeglichen."""
        if orig == "remote":
            if r in R:
                if r in L and lsha.get(r) and lsha.get(r) == rsha.get(r):
                    return [_A("record", r, rsha.get(r, ""))]
                return [_A("down", r, rsha.get(r, ""), overwrite=r in L, note="Server ist das Original")]
            return [_A("del_l", r, note="nur auf dem PC – Server ist das Original")]
        if r in L:
            if r in R and lsha.get(r) and lsha.get(r) == rsha.get(r):
                return [_A("record", r, lsha.get(r, ""))]
            return [_A("up", r, lsha.get(r, ""), overwrite=r in R, note="PC ist das Original")]
        return [_A("del_r", r, note="nur auf dem Server – PC ist das Original")]

    def _decide(self, r, l, rr, b, L, R, lsha, rsha) -> list:
        d = self.cfg.direction
        if d == "down":                       # Spiegelbild von „up“: Rollen tauschen
            acts = self._one_way(r, rr, l, b, rsha, lsha, R)
            swap = {"up": "down", "del_r": "del_l", "conflict_r": "conflict_l"}
            for a in acts:
                a[0] = swap.get(a[0], a[0])
            return acts
        if d == "up":
            return self._one_way(r, l, rr, b, lsha, rsha, L)
        # ---- beidseitig
        if l == ABSENT and rr == ABSENT:
            return [_A("drop", r)]
        if b is None:
            if l == NEW and rr == ABSENT:
                return [_A("up", r, lsha.get(r, ""))]
            if l == ABSENT and rr == NEW:
                return [_A("down", r, rsha.get(r, ""))]
            if lsha.get(r) and lsha.get(r) == rsha.get(r):
                return [_A("record", r, lsha.get(r, ""))]
            return self._conflict(r, "auf beiden Seiten neu, verschieden", L, R, lsha, rsha)
        if l == SAME and rr == SAME:
            if (r in L and (L[r][0], L[r][1]) != (b.l_size, b.l_mtime)) or \
                    (r in R and (R[r][0], R[r][1]) != (b.r_size, b.r_mtime)):
                return [_A("touch", r, b.sha)]
            return []
        if l == CHANGED and rr == SAME:
            return [_A("up", r, lsha.get(r, ""), overwrite=True)]
        if l == SAME and rr == CHANGED:
            return [_A("down", r, rsha.get(r, ""), overwrite=True)]
        if l == CHANGED and rr == CHANGED:
            if lsha.get(r) == rsha.get(r):
                return [_A("record", r, lsha.get(r, ""))]
            return self._conflict(r, "auf beiden Seiten geändert", L, R, lsha, rsha)
        if l == ABSENT and rr == SAME:
            if self.cfg.propagate_deletes:
                return [_A("del_r", r)]
            return [_A("down", r, rsha.get(r, b.sha), note="lokal gelöscht – wiederhergestellt")]
        if l == ABSENT and rr == CHANGED:
            return [_A("down", r, rsha.get(r, ""), note="lokal gelöscht, auf dem Server geändert – bleibt erhalten")]
        if l == SAME and rr == ABSENT:
            if self.cfg.propagate_deletes:
                return [_A("del_l", r)]
            return [_A("up", r, lsha.get(r, b.sha), note="auf dem Server gelöscht – wiederhergestellt")]
        if l == CHANGED and rr == ABSENT:
            return [_A("up", r, lsha.get(r, ""), note="auf dem Server gelöscht, lokal geändert – bleibt erhalten")]
        return [_A("skip", r, note=f"unklarer Zustand {l}/{rr}")]

    def _conflict(self, r, why, L, R, lsha, rsha) -> list:
        """Beidseitig, beide Fassungen verschieden. Je nach Einstellung (oder deiner Entscheidung)."""
        ls, rs = lsha.get(r, ""), rsha.get(r, "")
        mode = self.cfg.conflict if self.cfg.conflict in ("remote", "local", "ask") else "copy"
        how = "Einstellung"
        if mode == "ask":
            dec = self.decisions.get(r)
            if dec and dec[1] == ls and dec[2] == rs:
                mode, how = dec[0] or "copy", "deine Entscheidung"
            else:
                return [_A("ask", r, rs, ls, note=why)]
        if mode == "remote":
            return [_A("down", r, rs, overwrite=True, keep="l",
                           note=f"Konflikt ({why}) – Server-Fassung gewinnt ({how}), PC-Fassung im Sync-Papierkorb")]
        if mode == "local":
            return [_A("up", r, ls, overwrite=True, keep="r",
                           note=f"Konflikt ({why}) – PC-Fassung gewinnt ({how}), Server-Fassung im Sync-Papierkorb")]
        return [_A("conflict", r, rs, ls, note=why)]

    def _one_way(self, r, src, dst, b, ssha, dsha, S) -> list:
        """Richtung „nur hin“: die Quelle bestimmt, Änderungen am Ziel werden nie still überschrieben."""
        if src == ABSENT and dst == ABSENT:
            return [_A("drop", r)]
        if src == ABSENT:
            if dst == SAME and b is not None and self.cfg.propagate_deletes:
                return [_A("del_r", r)]
            return [_A("drop", r)] if b is not None else []          # Ziel behält seine Datei
        source_wins = self.cfg.conflict == "source"
        if dst == ABSENT:
            if b is not None and src == SAME and not self.cfg.resend_missing:
                return []                       # Eingang: Ziel hat die Datei abgeholt – nicht erneut schicken
            return [_A("up", r, ssha.get(r, b.sha if b else ""))]
        if src in (NEW, CHANGED) or (b is None):
            if ssha.get(r) and ssha.get(r) == dsha.get(r):
                return [_A("record", r, ssha.get(r, ""))]
            if (dst == SAME and b is not None) or source_wins:
                return [_A("up", r, ssha.get(r, ""), overwrite=True,
                               note="Quelle gewinnt" if dst != SAME else "")]
            # Ziel hat eine eigene, andere Fassung → bleibt als Konfliktkopie auf dem Ziel erhalten
            return [_A("conflict_r", r, ssha.get(r, ""), dsha.get(r, ""), note="Ziel hat eine eigene Fassung")]
        if dst == CHANGED:
            if source_wins:                     # Abbild der Quelle: eigene Änderung am Ziel wird ersetzt
                return [_A("up", r, ssha.get(r, b.sha if b else ""), overwrite=True,
                               note="am Ziel geändert – Quelle gewinnt")]
            return [_A("skip", r, note="nur auf dem Ziel geändert – wird bei „nur hin“ nicht zurückübertragen")]
        return []



def decide(rels, l, r, base, ls, rs, lsha, rsha, direction, propagate_deletes, conflict, resend_missing, initial,
           decisions, excl_del, busy, case_insensitive, windows_names):
    """Wie ``vanguard_sync_core.decide``: (Aktionen als Tupel, lsha, rsha)."""
    L, R = l, r
    B = {k: _B(*v) for k, v in base.items()}
    ls, rs, lsha, rsha = dict(ls), dict(rs), dict(lsha), dict(rsha)
    for x in rels:                                     # nur Zeit geändert, Inhalt gleich → „gleich“
        b = B.get(x)
        if ls.get(x) == CHECK:
            ls[x] = SAME if (b and lsha.get(x) == b.sha) else CHANGED
        if rs.get(x) == CHECK:
            rs[x] = SAME if (b and rsha.get(x) == b.sha) else CHANGED
        if b:                                          # Inhalt bekannt, auch ohne neu zu rechnen
            if ls.get(x) == SAME:
                lsha.setdefault(x, b.sha)
            if rs.get(x) == SAME:
                rsha.setdefault(x, b.sha)
    d = _Decider(_Cfg(direction, propagate_deletes, conflict, resend_missing), decisions)
    acts: list = []
    for x in rels:
        if x in excl_del:
            acts.append(_A(excl_del[x], x, note="jetzt ausgeschlossen – am Ziel in den Sync-Papierkorb"))
        elif initial and x not in B:
            acts += d._initial(x, initial, L, R, lsha, rsha)
        else:
            acts += d._decide(x, ls.get(x, ABSENT), rs.get(x, ABSENT), B.get(x), L, R, lsha, rsha)
    unreadable = ("Datei konnte nicht gelesen werden (gesperrt, keine Rechte oder gerade gelöscht) – nächster Versuch "
                  "beim nächsten Abgleich")
    for i, a in enumerate(acts):
        op, sha, sha2 = a[0], a[2], a[3]
        if (op in ("up", "down", "record", "touch") and not sha) or \
                (op in ("conflict", "conflict_r", "conflict_l", "ask") and not (sha and sha2)):
            acts[i] = _A("skip", a[1], note=unreadable)
    if case_insensitive or windows_names:
        by_lower: dict[str, int] = {}
        for x in rels:
            by_lower[x.lower()] = by_lower.get(x.lower(), 0) + 1
        for i, a in enumerate(acts):
            why = ""
            if case_insensitive and by_lower.get(a[1].lower(), 0) > 1:
                why = "Namen unterscheiden sich nur in Groß-/Kleinschreibung – auf diesem PC nicht möglich"
            elif windows_names and a[0] in ("down", "conflict", "conflict_l") and windows_name_problem(a[1]):
                why = f"Dateiname auf Windows nicht erlaubt ({windows_name_problem(a[1])})"
            if why and a[0] not in ("skip", "drop"):
                acts[i] = _A("skip", a[1], note=why)
    for i, a in enumerate(acts):
        if a[1] in busy and a[0] not in ("record", "touch", "drop", "skip"):
            acts[i] = _A("skip", a[1], note="Datenbank ist gerade geöffnet (-wal/-shm/-journal) – wird abgeglichen, "
                                             "sobald sie geschlossen ist")
    return [tuple(a) for a in acts], lsha, rsha
