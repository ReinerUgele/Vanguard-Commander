# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Abgleich eines Ordnerpaars: Drei-Wege-Vergleich, Plan, Notbremse, Ausführen.

Drei-Wege-Vergleich: Für jede Datei werden verglichen
* der Stand jetzt links, * der Stand jetzt rechts, * der Stand beim letzten erfolgreichen Abgleich.
„Geändert“ heißt: Größe oder Zeit weicht vom letzten Stand **derselben Seite** ab UND die SHA-256 ist eine
andere. Uhren verschiedener Rechner werden nie miteinander verglichen – eine falsch gehende Uhr schadet nicht.

Sicherheitsregeln:
* Nie still überschreiben: beidseitig geändert → beide Fassungen bleiben („… (Konflikt helheim …)“).
* Nie endgültig löschen: Gelöschtes und Überschriebenes landet im Sync-Papierkorb der Seite.
* Eine Löschung wird nur übertragen, wenn die andere Seite seit dem letzten Abgleich unverändert ist.
* Notbremse: zu viele Löschungen/Überschreibungen in einem Lauf → anhalten und fragen.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .sides import DEFAULT_EXCLUDES, SYNC_DIR, Side
from .state import BaseEntry, StateDB

ABSENT, SAME, CHANGED, NEW = "fehlt", "gleich", "geändert", "neu"


@dataclass
class PairConfig:
    name: str
    local_root: str
    remote_root: str
    direction: str = "both"            # both | up (nur hochladen) | down (nur herunterladen)
    propagate_deletes: bool = True     # False: „nur hin, nie löschen“ (Sicherung)
    excludes: list[str] = field(default_factory=list)
    brake_count: int = 50              # Notbremse: mehr als so viele Löschungen/Überschreibungen …
    brake_percent: float = 20.0        # … oder mehr als so viel Prozent (ab brake_min Stück)
    brake_min: int = 10
    first_max_files: int = 1000        # erster Abgleich: mehr Dateien → erst fragen (stimmen die Ordner?)
    first_max_bytes: int = 2 * 1024 ** 3
    trash_days: int = 30
    # Erster Abgleich: "merge" = zusammenführen (nichts löschen, Unterschiede → Konfliktkopien),
    # "remote" = Server ist das Original (PC wird angeglichen), "local" = PC ist das Original (Server angeglichen).
    # Danach gilt die normale Richtung. Angleichen heißt: Abweichendes wird ersetzt, was nur auf der anderen
    # Seite liegt, kommt in deren Sync-Papierkorb – alles wiederherstellbar, und der Lauf fragt vorher.
    initial: str = "merge"
    local_label: str = field(default_factory=lambda: socket.gethostname() or "lokal")
    remote_label: str = "server"

    def all_excludes(self) -> list[str]:
        return list(DEFAULT_EXCLUDES) + [p for p in self.excludes if p.strip()]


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


def conflict_name(rel: str, label: str, when: float | None = None) -> str:
    """bericht.md → bericht (Konflikt helheim 2026-12-10 19-12).md"""
    p = PurePosixPath(rel)
    stamp = time.strftime("%Y-%m-%d %H-%M", time.localtime(when or time.time()))
    suffix = "".join(p.suffixes[-1:]) if p.suffix and len(p.suffix) <= 8 else ""
    stem = p.name[: len(p.name) - len(suffix)] if suffix else p.name
    name = f"{stem} (Konflikt {label} {stamp}){suffix}"
    return str(p.with_name(name)) if str(p.parent) != "." else name


@dataclass
class Action:
    op: str            # up, down, del_l, del_r, conflict, conflict_r, conflict_l, record, touch, drop, skip
    rel: str
    sha: str = ""      # Inhalt, der übertragen/festgehalten wird
    sha2: str = ""     # bei Konflikten: Inhalt der anderen Seite
    overwrite: bool = False
    note: str = ""


@dataclass
class SyncPlan:
    actions: list[Action]
    local: dict
    remote: dict
    lsha: dict
    rsha: dict
    total: int
    destructive: int
    brake: bool
    brake_reason: str = ""

    def count(self, *ops: str) -> int:
        return sum(1 for a in self.actions if a.op in ops)

    def summary(self) -> dict:
        return {"hochladen": self.count("up"), "herunterladen": self.count("down"),
                "papierkorb_lokal": self.count("del_l"), "papierkorb_server": self.count("del_r"),
                "konflikte": self.count("conflict", "conflict_r", "conflict_l"),
                "übersprungen": self.count("skip"), "dateien": self.total, "riskant": self.destructive}


class SyncEngine:
    def __init__(self, cfg: PairConfig, local: Side, remote: Side, db: StateDB):
        self.cfg, self.local, self.remote, self.db = cfg, local, remote, db

    # ------------------------------------------------------------------------------- Plan
    def plan(self, task) -> SyncPlan:
        ex = self.cfg.all_excludes()
        task.progress.emit(("text", "Lese beide Seiten …"))
        self.local.ensure_root()
        self.remote.ensure_root()
        L = self.local.list(ex)
        R = self.remote.list(ex)
        B = {rel: b for rel, b in self.db.base().items()}

        def state(rel, cur, side) -> str:
            if rel not in cur:
                return ABSENT
            b = B.get(rel)
            if b is None:
                return NEW
            size, mtime = cur[rel]
            bs, bm = (b.l_size, b.l_mtime) if side == "l" else (b.r_size, b.r_mtime)
            return SAME if (size == bs and abs(mtime - bm) < 1.0) else "prüfen"

        rels = sorted(set(L) | set(R) | set(B))
        ls = {r: state(r, L, "l") for r in rels}
        rs = {r: state(r, R, "r") for r in rels}
        need_l = [r for r in rels if ls[r] in (NEW, "prüfen")]
        need_r = [r for r in rels if rs[r] in (NEW, "prüfen")]
        task.progress.emit(("text", f"Prüfsummen: {len(need_l)} lokal, {len(need_r)} auf dem Server …"))
        lsha = self.local.sha(need_l, task.cancelled)
        rsha = self.remote.sha(need_r, task.cancelled)
        for r in rels:                                     # nur Zeit geändert, Inhalt gleich → „gleich“
            b = B.get(r)
            if ls[r] == "prüfen":
                ls[r] = SAME if (b and lsha.get(r) == b.sha) else CHANGED
            if rs[r] == "prüfen":
                rs[r] = SAME if (b and rsha.get(r) == b.sha) else CHANGED
            if b:                                          # Inhalt bekannt, auch ohne neu zu rechnen
                if ls[r] == SAME:
                    lsha.setdefault(r, b.sha)
                if rs[r] == SAME:
                    rsha.setdefault(r, b.sha)

        acts: list[Action] = []
        initial = self.cfg.initial if self.cfg.initial in ("local", "remote") and \
            self.db.get("initial_done") != "1" else ""
        for r in rels:
            if initial and r not in B:
                acts += self._initial(r, initial, L, R, lsha, rsha)
            else:
                acts += self._decide(r, ls[r], rs[r], B.get(r), L, R, lsha, rsha)
        # Datei konnte nicht gelesen werden (gesperrt, keine Rechte, gerade gelöscht) → ohne Prüfsumme nichts tun
        for i, a in enumerate(acts):
            need = {"up": (a.sha,), "down": (a.sha,), "record": (a.sha,), "touch": (a.sha,),
                    "conflict": (a.sha, a.sha2), "conflict_r": (a.sha, a.sha2), "conflict_l": (a.sha, a.sha2)}
            if a.op in need and not all(need[a.op]):
                acts[i] = Action("skip", a.rel, note="Datei konnte nicht gelesen werden (gesperrt, keine Rechte oder "
                                                     "gerade gelöscht) – nächster Versuch beim nächsten Abgleich")
        # Namen, die es auf diesem PC nicht geben kann (Windows: verbotene Zeichen/Namen; Windows/macOS:
        # nur Groß-/Kleinschreibung verschieden) → überspringen statt bei jedem Lauf zu scheitern
        if getattr(self.local, "case_insensitive", False) or getattr(self.local, "windows_names", False):
            by_lower: dict[str, set] = {}
            for r in rels:
                by_lower.setdefault(r.lower(), set()).add(r)
            for i, a in enumerate(acts):
                why = ""
                if getattr(self.local, "case_insensitive", False) and len(by_lower.get(a.rel.lower(), ())) > 1:
                    why = "Namen unterscheiden sich nur in Groß-/Kleinschreibung – auf diesem PC nicht möglich"
                elif getattr(self.local, "windows_names", False) and a.op in ("down", "conflict", "conflict_l") and \
                        windows_name_problem(a.rel):
                    why = f"Dateiname auf Windows nicht erlaubt ({windows_name_problem(a.rel)})"
                if why and a.op not in ("skip", "drop"):
                    acts[i] = Action("skip", a.rel, note=why)
        # Geöffnete Datenbanken (es liegt ein -wal/-shm/-journal daneben) nie anfassen – eine Kopie mitten im
        # Schreiben ist unbrauchbar, und Überschreiben unter einem laufenden Programm zerstört Daten.
        busy = set(getattr(self.local, "busy", set())) | set(getattr(self.remote, "busy", set()))
        for i, a in enumerate(acts):
            if a.rel in busy and a.op not in ("record", "touch", "drop", "skip"):
                acts[i] = Action("skip", a.rel, note="Datenbank ist gerade geöffnet (-wal/-shm/-journal) – "
                                                     "wird abgeglichen, sobald sie geschlossen ist")
        destructive = sum(1 for a in acts if a.op in ("del_l", "del_r") or (a.op in ("up", "down") and a.overwrite))
        total = max(len(B), len(L), len(R))
        brake, why = False, ""
        if initial:
            n_up, n_down = sum(a.op == "up" for a in acts), sum(a.op == "down" for a in acts)
            n_over = sum(a.op in ("up", "down") and a.overwrite for a in acts)
            n_trash = sum(a.op in ("del_l", "del_r") for a in acts)
            if n_up or n_down or n_trash:
                orig = "Server" if initial == "remote" else "PC"
                other = "PC" if initial == "remote" else "Server"
                brake, why = True, (f"Erster Abgleich: {orig} ist das Original, {other} wird angeglichen – "
                                    f"{n_down or n_up} Dateien übertragen (davon {n_over} ersetzt), "
                                    f"{n_trash} nur auf dem {other} → Sync-Papierkorb")
        elif not B:
            moving = [a for a in acts if a.op in ("up", "down")]
            nbytes = sum(((L if a.op == "up" else R).get(a.rel) or (0, 0))[0] for a in moving)
            if len(moving) > self.cfg.first_max_files or nbytes > self.cfg.first_max_bytes:
                brake, why = True, (f"Erster Abgleich würde {len(moving)} Dateien ({nbytes / 1024 ** 3:.1f} GB) "
                                    "übertragen – stimmen die beiden Ordner?")
        if brake:
            pass
        elif destructive > self.cfg.brake_count:
            brake, why = True, f"{destructive} Dateien würden gelöscht oder überschrieben (Grenze {self.cfg.brake_count})"
        elif total and destructive >= self.cfg.brake_min and destructive * 100.0 / total > self.cfg.brake_percent:
            brake, why = True, (f"{destructive} von {total} Dateien ({destructive * 100 // total} %) würden gelöscht "
                                f"oder überschrieben (Grenze {self.cfg.brake_percent:g} %)")
        return SyncPlan(acts, L, R, lsha, rsha, total, destructive, brake, why)

    def _initial(self, r, orig, L, R, lsha, rsha) -> list[Action]:
        """Erster Abgleich mit Original: die andere Seite wird genau angeglichen."""
        if orig == "remote":
            if r in R:
                if r in L and lsha.get(r) and lsha.get(r) == rsha.get(r):
                    return [Action("record", r, rsha.get(r, ""))]
                return [Action("down", r, rsha.get(r, ""), overwrite=r in L, note="Server ist das Original")]
            return [Action("del_l", r, note="nur auf dem PC – Server ist das Original")]
        if r in L:
            if r in R and lsha.get(r) and lsha.get(r) == rsha.get(r):
                return [Action("record", r, lsha.get(r, ""))]
            return [Action("up", r, lsha.get(r, ""), overwrite=r in R, note="PC ist das Original")]
        return [Action("del_r", r, note="nur auf dem Server – PC ist das Original")]

    def _decide(self, r, l, rr, b, L, R, lsha, rsha) -> list[Action]:
        d = self.cfg.direction
        if d == "down":                       # Spiegelbild von „up“: Rollen tauschen
            acts = self._one_way(r, rr, l, b, rsha, lsha, R)
            swap = {"up": "down", "del_r": "del_l", "conflict_r": "conflict_l"}
            for a in acts:
                a.op = swap.get(a.op, a.op)
            return acts
        if d == "up":
            return self._one_way(r, l, rr, b, lsha, rsha, L)
        # ---- beidseitig
        if l == ABSENT and rr == ABSENT:
            return [Action("drop", r)]
        if b is None:
            if l == NEW and rr == ABSENT:
                return [Action("up", r, lsha.get(r, ""))]
            if l == ABSENT and rr == NEW:
                return [Action("down", r, rsha.get(r, ""))]
            if lsha.get(r) and lsha.get(r) == rsha.get(r):
                return [Action("record", r, lsha.get(r, ""))]
            return [Action("conflict", r, rsha.get(r, ""), lsha.get(r, ""), note="auf beiden Seiten neu, verschieden")]
        if l == SAME and rr == SAME:
            if (r in L and (L[r][0], L[r][1]) != (b.l_size, b.l_mtime)) or \
                    (r in R and (R[r][0], R[r][1]) != (b.r_size, b.r_mtime)):
                return [Action("touch", r, b.sha)]
            return []
        if l == CHANGED and rr == SAME:
            return [Action("up", r, lsha.get(r, ""), overwrite=True)]
        if l == SAME and rr == CHANGED:
            return [Action("down", r, rsha.get(r, ""), overwrite=True)]
        if l == CHANGED and rr == CHANGED:
            if lsha.get(r) == rsha.get(r):
                return [Action("record", r, lsha.get(r, ""))]
            return [Action("conflict", r, rsha.get(r, ""), lsha.get(r, ""), note="auf beiden Seiten geändert")]
        if l == ABSENT and rr == SAME:
            if self.cfg.propagate_deletes:
                return [Action("del_r", r)]
            return [Action("down", r, rsha.get(r, b.sha), note="lokal gelöscht – wiederhergestellt")]
        if l == ABSENT and rr == CHANGED:
            return [Action("down", r, rsha.get(r, ""), note="lokal gelöscht, auf dem Server geändert – bleibt erhalten")]
        if l == SAME and rr == ABSENT:
            if self.cfg.propagate_deletes:
                return [Action("del_l", r)]
            return [Action("up", r, lsha.get(r, b.sha), note="auf dem Server gelöscht – wiederhergestellt")]
        if l == CHANGED and rr == ABSENT:
            return [Action("up", r, lsha.get(r, ""), note="auf dem Server gelöscht, lokal geändert – bleibt erhalten")]
        return [Action("skip", r, note=f"unklarer Zustand {l}/{rr}")]

    def _one_way(self, r, src, dst, b, ssha, dsha, S) -> list[Action]:
        """Richtung „nur hin“: die Quelle bestimmt, Änderungen am Ziel werden nie still überschrieben."""
        if src == ABSENT and dst == ABSENT:
            return [Action("drop", r)]
        if src == ABSENT:
            if dst == SAME and b is not None and self.cfg.propagate_deletes:
                return [Action("del_r", r)]
            return [Action("drop", r)] if b is not None else []          # Ziel behält seine Datei
        if dst == ABSENT:
            return [Action("up", r, ssha.get(r, b.sha if b else ""))]
        if src in (NEW, CHANGED) or (b is None):
            if ssha.get(r) and ssha.get(r) == dsha.get(r):
                return [Action("record", r, ssha.get(r, ""))]
            if dst == SAME and b is not None:
                return [Action("up", r, ssha.get(r, ""), overwrite=True)]
            # Ziel hat eine eigene, andere Fassung → bleibt als Konfliktkopie auf dem Ziel erhalten
            return [Action("conflict_r", r, ssha.get(r, ""), dsha.get(r, ""), note="Ziel hat eine eigene Fassung")]
        if dst == CHANGED:
            return [Action("skip", r, note="nur auf dem Ziel geändert – wird bei „nur hin“ nicht zurückübertragen")]
        return []

    # ------------------------------------------------------------------------------- Ausführen
    def run(self, task, allow_destructive: bool = False, plan: SyncPlan | None = None) -> dict:
        run_id = self.db.start_run()
        try:
            plan = plan or self.plan(task)
        except Exception as exc:
            self.db.finish_run(run_id, "Fehler", {"fehler": str(exc)})
            raise
        if task.cancelled():                       # schon beim Lesen/Prüfen abgebrochen → nichts anfassen
            self.db.finish_run(run_id, "abgebrochen", plan.summary())
            return {"status": "abgebrochen", "errors": {}, "plan": plan, "run_id": run_id, **plan.summary()}
        if plan.brake and not allow_destructive:
            summary = {**plan.summary(), "notbremse": plan.brake_reason}
            self.db.log(run_id, "notbremse", "", plan.brake_reason, ok=False)
            self.db.finish_run(run_id, "Notbremse", summary)
            return {"status": "notbremse", "plan": plan, **summary}
        when = time.time()
        stamp = time.strftime("%Y-%m-%d/%H-%M-%S", time.localtime(when))
        errors: dict[str, str] = {}
        done: dict[str, Action] = {}
        L, R = plan.local, plan.remote
        acts = plan.actions
        lab_l, lab_r = self.cfg.local_label, self.cfg.remote_label

        def log(a: Action, msg: str = "", ok: bool = True, rel: str | None = None, sha: str | None = None):
            self.db.log(run_id, a.op, rel or a.rel, msg or a.note, a.sha if sha is None else sha, ok)

        # 1) Konflikte: eine Fassung umbenennen, dann beide übertragen
        uploads: list[tuple[str, str, Action]] = []      # (rel, sha, Aktion)
        downloads: list[tuple[str, str, Action]] = []
        renamed_l: dict[str, str] = {}
        for a in acts:
            if task.cancelled():
                break
            try:
                if a.op == "conflict":                  # beidseitig: lokale Fassung wird zur Konfliktkopie
                    crel = conflict_name(a.rel, lab_l, when)
                    self.local.rename(a.rel, crel)
                    renamed_l[a.rel] = crel
                    uploads.append((crel, a.sha2, a))
                    downloads.append((a.rel, a.sha, a))
                    log(a, f"Konflikt → lokale Fassung als „{crel}“ behalten")
                elif a.op == "conflict_r":              # nur hoch: Server-Fassung bleibt als Kopie dort
                    crel = conflict_name(a.rel, lab_r, when)
                    self.remote.rename(a.rel, crel)
                    uploads.append((a.rel, a.sha, a))
                    done[crel] = Action("record", crel, a.sha2)
                    log(a, f"Konflikt → Server-Fassung als „{crel}“ behalten")
                elif a.op == "conflict_l":              # nur runter: lokale Fassung bleibt als Kopie
                    crel = conflict_name(a.rel, lab_l, when)
                    self.local.rename(a.rel, crel)
                    downloads.append((a.rel, a.sha, a))
                    done[crel] = Action("record", crel, a.sha2)
                    log(a, f"Konflikt → lokale Fassung als „{crel}“ behalten")
                elif a.op == "up":
                    uploads.append((a.rel, a.sha, a))
                elif a.op == "down":
                    downloads.append((a.rel, a.sha, a))
            except Exception as exc:  # noqa: BLE001
                errors[a.rel] = str(exc)
                log(a, str(exc), ok=False)

        # 2) Löschungen → Papierkorb der jeweiligen Seite
        for side, op in ((self.remote, "del_r"), (self.local, "del_l")):
            rels = [a.rel for a in acts if a.op == op]
            if rels and not task.cancelled():
                for rel, err in side.trash(rels, stamp).items():
                    a = next(x for x in acts if x.rel == rel and x.op == op)
                    if err:
                        errors[rel] = err
                        log(a, err, ok=False)
                    else:
                        done[rel] = a
                        log(a, "in den Papierkorb")

        # 3) Hochladen: lokal → Server (Zwischenname, Prüfsumme auf dem Server, dann umbenennen)
        if uploads and not task.cancelled():
            items = [{"rel": rel, "sha": sha} for rel, sha, _a in uploads]
            paths = self.local.export(items, task)
            recv = [{"rel": rel, "src": paths[rel], "sha": sha,
                     "mtime": (L.get(rel) or L.get(renamed_src(rel, renamed_l)) or (0, 0))[1]}
                    for rel, sha, _a in uploads]
            for rel, err in self.remote.receive(recv, stamp, task).items():
                a = next(x for r2, _s, x in uploads if r2 == rel)
                if err:
                    errors[rel] = err
                    log(a, err, ok=False, rel=rel)
                else:
                    sha = next(s for r2, s, _x in uploads if r2 == rel)
                    done[rel] = Action("up", rel, sha)
                    log(a, "hochgeladen, Prüfsumme auf dem Server bestätigt", rel=rel, sha=sha)

        # 4) Herunterladen: Server → lokaler Zwischenordner → Prüfsumme → umbenennen
        if downloads and not task.cancelled():
            items = [{"rel": rel, "sha": sha, "size": (R.get(rel) or (0, 0))[0], "mtime": (R.get(rel) or (0, 0))[1]}
                     for rel, sha, _a in downloads]
            fetched = self.remote.export(items, task, into=self.local.tmp_dir) if not self.remote.is_local \
                else self.remote.export(items, task)
            recv = []
            for rel, sha, a in downloads:
                got = fetched.get(rel)
                if isinstance(got, str) or got is None:
                    errors[rel] = got or "nicht geholt"
                    log(a, errors[rel], ok=False, rel=rel)
                else:
                    recv.append({"rel": rel, "src": got, "sha": sha, "mtime": (R.get(rel) or (0, 0))[1]})
            for rel, err in self.local.receive(recv, stamp, task).items():
                a = next(x for r2, _s, x in downloads if r2 == rel)
                if err:
                    errors[rel] = err
                    log(a, err, ok=False, rel=rel)
                else:
                    sha = next(s for r2, s, _x in downloads if r2 == rel)
                    done[rel] = Action("down", rel, sha)
                    log(a, "heruntergeladen, Prüfsumme bestätigt", rel=rel, sha=sha)

        # 5) Stand festhalten – nur für Dateien, die jetzt wirklich auf beiden Seiten gleich sind
        ex = self.cfg.all_excludes()
        L2 = self.local.list(ex)
        R2 = self.remote.list(ex)
        new_base: list[BaseEntry] = []
        drop: list[str] = []
        for a in acts:
            if a.rel in errors:
                continue
            if a.op in ("record", "touch") and a.rel in L2 and a.rel in R2:
                new_base.append(BaseEntry(a.rel, *L2[a.rel], *R2[a.rel], a.sha))
                if a.op == "record":
                    log(a, "auf beiden Seiten gleich")
            elif a.op == "drop" or (a.op in ("del_l", "del_r") and a.rel in done):
                drop.append(a.rel)
        for rel, a in done.items():
            if a.op not in ("up", "down", "record"):
                continue
            # Ist die Quelle während des Laufs verschwunden, gilt ihr Stand von vorher: dann erkennt der
            # nächste Lauf eine Löschung – statt die gerade übertragene Datei für „neu“ zu halten und zurückzuschicken.
            lst = L2.get(rel) or (L.get(rel) if a.op == "up" else None)
            rst = R2.get(rel) or (R.get(rel) if a.op == "down" else None)
            if lst and rst:
                new_base.append(BaseEntry(rel, *lst, *rst, a.sha))
        self.db.drop_base(drop)
        self.db.set_base(new_base)
        for a in acts:
            if a.op == "skip":
                log(a, a.note)
        purged = 0
        try:
            purged = self.local.purge_trash(self.cfg.trash_days) + self.remote.purge_trash(self.cfg.trash_days)
        except Exception:  # noqa: BLE001
            pass
        self.db.commit()
        status = "abgebrochen" if task.cancelled() else ("Fehler" if errors else "synchron")
        summary = {**plan.summary(), "fehler": len(errors), "papierkorb_aufgeräumt": purged,
                   "dateien": len(self.db.base())}
        if status == "synchron" and self.cfg.initial in ("local", "remote"):
            self.db.put("initial_done", "1")      # ab jetzt normaler Abgleich in der gewählten Richtung
        self.db.finish_run(run_id, status, summary)
        return {"status": status, "errors": errors, "plan": plan, "run_id": run_id, **summary}


def renamed_src(rel: str, renamed: dict[str, str]) -> str:
    """Für umbenannte Konfliktkopien: ursprünglicher Pfad (für die Änderungszeit)."""
    for old, new in renamed.items():
        if new == rel:
            return old
    return rel


__all__ = ["PairConfig", "SyncEngine", "SyncPlan", "Action", "conflict_name", "SYNC_DIR"]
