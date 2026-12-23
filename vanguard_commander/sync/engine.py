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
* Vorschau: vor dem ersten Abgleich und nach jeder Änderung der Ausnahmen zeigt der Plan, was übertragen würde
  (je Ordner, mit Warnungen bei Datenbanken, Geheimnissen, Live-Dateien und großen Mengen) – erst nach Bestätigung.
* Wiederholt-Wächter: Wird dieselbe Datei in einer Stunde zu oft übertragen, hält der Abgleich an und fragt.
* Konflikte beidseitig: beide behalten (Kopie), Server gewinnt, PC gewinnt – oder fragen (mit Hinweis, welche
  Fassung neuer ist). Die unterlegene Fassung kommt immer in den Sync-Papierkorb ihrer Seite; jede Entscheidung
  lässt sich rückgängig machen (:meth:`SyncEngine.undo_decision`).
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ..i18n import tr
from . import core
from .decide_py import ABSENT, CHANGED, CHECK, NEW, SAME  # noqa: F401 – Zustände (auch für Aufrufer)
from .excludes import Rules, group, parse_gitignore
from .sides import SYNC_DIR, Side
from .state import BaseEntry, StateDB

MB = 1024 * 1024
KEEP_FOREVER = 36500           # Papierkorb-Frist „immer behalten“
TIDY_EVERY_S = 6 * 3600        # Papierkorb und Protokoll ohne Anlass nur so oft aufräumen
TRANSFER_OPS = ("up", "down", "conflict", "conflict_r", "conflict_l")



@dataclass
class PairConfig:
    name: str
    local_root: str
    remote_root: str
    direction: str = "both"            # both | up (nur hochladen) | down (nur herunterladen)
    propagate_deletes: bool = True     # False: „nur hin, nie löschen“ (Sicherung)
    excludes: list[str] = field(default_factory=list)          # eigene Muster (auch die des Ordnerbaums)
    groups: list[str] | None = None    # aktive Ausnahme-Gruppen (None = Voreinstellung); feste gelten immer
    use_gitignore: bool = True         # Muster aus der .gitignore der Quelle übernehmen (falls vorhanden)
    brake_count: int = 50              # Notbremse: mehr als so viele Löschungen/Überschreibungen …
    brake_percent: float = 20.0        # … oder mehr als so viel Prozent (ab brake_min Stück)
    brake_min: int = 10
    # Vorschau (erster Abgleich, geänderte Ausnahmen): erst zeigen, dann nach Bestätigung übertragen
    preview: bool = True
    warn_files: int = 10_000           # Vorschau warnt ab so vielen Dateien …
    warn_bytes: int = 1024 ** 3        # … oder so vielen Bytes
    first_max_files: int = 1000        # ohne Vorschau: erster Abgleich mit mehr Dateien → erst fragen
    first_max_bytes: int = 2 * 1024 ** 3
    trash_days: int = 30               # 0 = kein Papierkorb: Überschriebenes/Gelöschtes ist sofort weg
    trash_max_mb: int = 2048           # Größengrenze des Papierkorbs je Seite (0 = keine); älteste Einträge zuerst raus
    trash_skip_mb: int = 0             # Dateien über so vielen MB nicht in den Papierkorb, nur protokollieren (0 = aus)
    repeat_max: int = 10               # Wiederholt-Wächter: dieselbe Datei öfter in einer Stunde → anhalten (0 = aus)
    # Nur bei einer Richtung: "copy" = Ziel-Fassung bleibt als Konfliktkopie, "source" = Quelle gewinnt
    # (das Ziel wird zum genauen Abbild der Quelle; eigene Änderungen am Ziel werden ersetzt)
    conflict: str = "copy"             # beidseitig: copy | remote | local | ask; eine Richtung: copy | source
    # Nur bei einer Richtung: Fehlt eine schon übertragene Datei am Ziel, wird sie erneut geschickt (Sicherung).
    # False = „Eingang“: das Ziel holt Dateien ab; nur neue oder geänderte Dateien werden geschickt.
    resend_missing: bool = True
    # Erster Abgleich: "merge" = zusammenführen (nichts löschen, Unterschiede → Konfliktkopien),
    # "remote" = Server ist das Original (PC wird angeglichen), "local" = PC ist das Original (Server angeglichen).
    # Danach gilt die normale Richtung. Angleichen heißt: Abweichendes wird ersetzt, was nur auf der anderen
    # Seite liegt, kommt in deren Sync-Papierkorb – alles wiederherstellbar, und der Lauf fragt vorher.
    initial: str = "merge"
    local_label: str = field(default_factory=lambda: socket.gethostname() or "lokal")
    remote_label: str = "server"

    def rules(self, gitignore=()) -> Rules:
        return Rules.build(self.groups, self.excludes, gitignore)

    def sources(self) -> tuple[str, ...]:
        """Quellseite(n): 'l' (PC) und/oder 'r' (Server)."""
        return {"up": ("l",), "down": ("r",)}.get(self.direction, ("l", "r"))


def windows_name_problem(rel: str) -> str:
    """Name, den Windows nicht erlaubt? Rückgabe: Grund oder ''."""
    return core.windows_name_problem(rel)


def conflict_name(rel: str, label: str, when: float | None = None) -> str:
    """bericht.md → bericht (Konflikt helheim 2026-12-10 19-12).md"""
    p = PurePosixPath(rel)
    stamp = time.strftime("%Y-%m-%d %H-%M", time.localtime(when or time.time()))
    suffix = "".join(p.suffixes[-1:]) if p.suffix and len(p.suffix) <= 8 else ""
    stem = p.name[: len(p.name) - len(suffix)] if suffix else p.name
    name = f"{stem} ({tr('Konflikt')} {label} {stamp}){suffix}"
    return str(p.with_name(name)) if str(p.parent) != "." else name


@dataclass
class Action:
    op: str            # up, down, del_l, del_r, conflict, conflict_r, conflict_l, record, touch, drop, skip
    rel: str
    sha: str = ""      # Inhalt, der übertragen/festgehalten wird
    sha2: str = ""     # bei Konflikten: Inhalt der anderen Seite
    overwrite: bool = False
    note: str = ""
    keep: str = ""     # Konflikt entschieden: unterlegene Fassung (Seite 'l'/'r') kommt immer in den Papierkorb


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
    initial: str = ""
    kind: str = ""                     # vorschau | notbremse | wiederholt (wenn brake)
    rules: Rules | None = None
    sig: str = ""                      # Fingerabdruck der Ausnahmen (Vorschau bestätigt?)
    preview: list = field(default_factory=list)      # [(Ordner, Dateien, Bytes)] – was übertragen würde
    warnings: list = field(default_factory=list)
    repeat: list = field(default_factory=list)       # [(Datei, Anzahl in der letzten Stunde)]
    excl_trash: bool = False           # jetzt Ausgeschlossenes am Ziel in den Papierkorb
    unreadable: list = field(default_factory=list)   # nicht lesbare Ordner/Dateien (dort passiert nichts)
    ask: list = field(default_factory=list)          # Konflikte, über die du entscheidest (Modus „fragen“)

    def count(self, *ops: str) -> int:
        return sum(1 for a in self.actions if a.op in ops)

    def summary(self) -> dict:
        return {"hochladen": self.count("up"), "herunterladen": self.count("down"),
                "papierkorb_lokal": self.count("del_l"), "papierkorb_server": self.count("del_r"),
                "konflikte": self.count("conflict", "conflict_r", "conflict_l"),
                "übersprungen": self.count("skip"), "dateien": self.total, "riskant": self.destructive,
                "art": self.kind if self.brake else "", "fragen": len(self.ask)}


class SyncEngine:
    def __init__(self, cfg: PairConfig, local: Side, remote: Side, db: StateDB):
        self.cfg, self.local, self.remote, self.db = cfg, local, remote, db

    # ------------------------------------------------------------------------------- Plan
    def _gitignore(self, L: dict, R: dict) -> tuple[list[str], int]:
        """Muster aus der .gitignore der Quelle(n) (nur die im obersten Ordner)."""
        pats: list[str] = []
        neg = 0
        if not self.cfg.use_gitignore:
            return pats, neg
        for key in self.cfg.sources():
            side, cur = (self.local, L) if key == "l" else (self.remote, R)
            if ".gitignore" not in cur:
                continue
            text = side.read_text(".gitignore")
            if text:
                got, n = parse_gitignore(text)
                pats += [x for x in got if x not in pats]
                neg += n
        return pats, neg

    def plan(self, task) -> SyncPlan:
        task.progress.emit(("text", "Lese beide Seiten …"))
        # nur herunterladen: auf dem Server nichts anlegen; nur hochladen: auf dem PC nichts anlegen
        # Gab es schon einen Abgleich, wird ein verschwundener Ordner nie neu (leer) angelegt: das sähe aus, als wären
        # alle Dateien gelöscht – dabei ist meist nur ein Laufwerk nicht eingebunden oder der Ordner umbenannt.
        B = {rel: b for rel, b in self.db.base().items()}
        for side, where, create in ((self.local, "auf dem PC" if self.local.is_local else "auf dem Quell-Server",
                                     self.cfg.direction != "up"),
                                    (self.remote, "auf dem Server", self.cfg.direction != "down")):
            try:
                side.ensure_root(create=create and not B)
            except Exception as exc:
                if B and (isinstance(exc, FileNotFoundError) or "Kein Ordner" in str(exc) or "No such f" in str(exc)):
                    raise RuntimeError(f"Der Ordner {side.root} {where} ist nicht da – nichts geändert. Laufwerk nicht "
                                       "eingebunden oder Ordner umbenannt?") from exc
                raise
        rules = self.cfg.rules()
        L = self.local.list(rules)
        R = self.remote.list(rules)
        gi, negations = self._gitignore(L, R)
        if gi:
            rules = self.cfg.rules(gi)
            L, R = rules.apply(L), rules.apply(R)
        busy = set(getattr(self.local, "busy", set())) | set(getattr(self.remote, "busy", set()))
        self.unsafe = list(getattr(self.remote, "unsafe", []))
        unreadable = set(self.local.unreadable) | set(self.remote.unreadable)
        self.decisions = self.db.get_json("decisions", {})

        # Ausnahmen geändert und „am Ziel in den Papierkorb“ gewählt: nur Dateien, die der Sync selbst dorthin
        # gebracht hat und die dort seitdem unverändert sind. An der Quelle wird nie etwas gelöscht.
        excl_del: dict[str, str] = {}
        excl_trash = self.db.get("trash_excluded") == "1" and self.cfg.direction in ("up", "down")
        if excl_trash:
            tgt_key = "r" if self.cfg.direction == "up" else "l"
            target = self.remote if tgt_key == "r" else self.local
            full = target.list(Rules.minimal())
            busy |= set(getattr(target, "busy", set()))
            kept = rules.apply(full)
            for rel in B:
                if rel in full and rel not in kept:
                    b = B[rel]
                    size, mtime = full[rel]
                    bs, bm = (b.r_size, b.r_mtime) if tgt_key == "r" else (b.l_size, b.l_mtime)
                    if size == bs and abs(mtime - bm) < 1.0:
                        excl_del[rel] = "del_r" if tgt_key == "r" else "del_l"

        base = {rel: (b.l_size, b.l_mtime, b.r_size, b.r_mtime, b.sha) for rel, b in B.items()}
        rels = sorted(set(L) | set(R) | set(B))
        if unreadable:
            # Unter einem nicht lesbaren Ordner fehlt alles in der Liste – das heißt nicht „gelöscht“. Bis er wieder
            # lesbar ist, bleibt dort auf beiden Seiten alles, wie es ist.
            def hidden(rel: str) -> bool:
                parts = rel.split("/")
                return any("/".join(parts[:i]) in unreadable for i in range(1, len(parts) + 1))
            rels = [r for r in rels if not hidden(r)]
        ls = core.states(rels, L, base, True)
        rs = core.states(rels, R, base, False)
        # Einmalig nach dem Update auf 6.5.0 Beta 2: frühere Fassungen konnten eine Änderung verpassen, die genau
        # während eines Laufs passierte. Alle je übertragenen Dateien einmal per Prüfsumme nachsehen.
        if self.db.get("source_stat_ok") != "1":
            for r in self.db.transferred():
                for st in (ls, rs):
                    if st.get(r) == SAME:
                        st[r] = CHECK
        need_l = [r for r in rels if ls[r] in (NEW, CHECK)]
        need_r = [r for r in rels if rs[r] in (NEW, CHECK)]
        task.progress.emit(("text", f"Prüfsummen: {len(need_l)} lokal, {len(need_r)} auf dem Server …"))
        lsha = self.local.sha(need_l, task.cancelled)
        rsha = self.remote.sha(need_r, task.cancelled)

        initial = self.cfg.initial if self.cfg.initial in ("local", "remote") and \
            self.db.get("initial_done") != "1" else ""
        # Original muss zur Richtung passen: bei „nur herunterladen“ wird nie hochgeladen und umgekehrt
        if (initial == "local" and self.cfg.direction == "down") or (initial == "remote" and self.cfg.direction == "up"):
            initial = ""
        # Entscheidung je Datei samt Schutzregeln (unlesbar, unmögliche Namen, geöffnete Datenbanken) – im Kern
        raw, lsha, rsha = core.decide(
            rels=rels, l=L, r=R, base=base, ls=ls, rs=rs, lsha=lsha, rsha=rsha, direction=self.cfg.direction,
            propagate_deletes=self.cfg.propagate_deletes, conflict=self.cfg.conflict,
            resend_missing=self.cfg.resend_missing, initial=initial,
            decisions={k: (str(v.get("win") or ""), str(v.get("l") or ""), str(v.get("r") or ""))
                       for k, v in self.decisions.items() if isinstance(v, dict)},
            excl_del=excl_del, busy=busy, case_insensitive=bool(getattr(self.local, "case_insensitive", False)),
            windows_names=bool(getattr(self.local, "windows_names", False)))
        acts = [Action(*a) for a in raw]
        destructive = sum(1 for a in acts if a.op in ("del_l", "del_r") or
                          (a.op in ("up", "down") and a.overwrite and not a.keep))   # Konflikt-Verlierer: Papierkorb
        total = max(len(B), len(L), len(R))
        sig = f"{rules.signature()}|{self.cfg.direction}"
        plan = SyncPlan(acts, L, R, lsha, rsha, total, destructive, False, "", initial, rules=rules, sig=sig,
                        excl_trash=bool(excl_del), unreadable=sorted(unreadable))
        plan.ask = [{"rel": a.rel, "why": a.note, "l_sha": a.sha2, "r_sha": a.sha,
                     "l_size": L[a.rel][0], "l_mtime": L[a.rel][1], "r_size": R[a.rel][0], "r_mtime": R[a.rel][1]}
                    for a in acts if a.op == "ask" and a.rel in L and a.rel in R]
        moving = [a for a in acts if a.op in TRANSFER_OPS]
        need_preview = self.cfg.preview and self.db.get("confirmed_sig") != sig and \
            bool(moving or plan.count("del_l", "del_r"))
        if need_preview or initial:
            self._preview(plan, moving, negations, task)

        brake, why, kind = False, "", ""
        if initial:
            n_up, n_down = sum(a.op == "up" for a in acts), sum(a.op == "down" for a in acts)
            n_over = sum(a.op in ("up", "down") and a.overwrite for a in acts)
            n_trash = sum(a.op in ("del_l", "del_r") for a in acts)
            if n_up or n_down or n_trash:
                orig = "Server" if initial == "remote" else "PC"
                other = "PC" if initial == "remote" else "Server"
                brake, kind, why = True, "vorschau", (
                    f"Erster Abgleich: {orig} ist das Original, {other} wird angeglichen – "
                    f"{n_down or n_up} Dateien übertragen (davon {n_over} ersetzt), "
                    f"{n_trash} nur auf dem {other} → Sync-Papierkorb")
        elif need_preview:
            brake, kind = True, "vorschau"
            n_bytes = sum(x[2] for x in plan.preview)
            what = f"{len(moving)} Dateien ({_gb(n_bytes)}) würden übertragen"
            if plan.count("del_l", "del_r"):
                what += f", {plan.count('del_l', 'del_r')} am Ziel in den Sync-Papierkorb"
            why = ("Erster Abgleich" if not B else "Ausnahmen geändert") + f" – bitte prüfen: {what}"
        elif not B and not self.cfg.preview:
            nbytes = sum(((L if a.op == "up" else R).get(a.rel) or (0, 0))[0] for a in moving)
            if len(moving) > self.cfg.first_max_files or nbytes > self.cfg.first_max_bytes:
                brake, kind, why = True, "vorschau", (f"Erster Abgleich würde {len(moving)} Dateien "
                                                      f"({nbytes / 1024 ** 3:.1f} GB) übertragen – stimmen die beiden "
                                                      "Ordner?")
        dbrake = ""
        if destructive > self.cfg.brake_count:
            dbrake = f"{destructive} Dateien würden gelöscht oder überschrieben (Grenze {self.cfg.brake_count})"
        elif total and destructive >= self.cfg.brake_min and destructive * 100.0 / total > self.cfg.brake_percent:
            dbrake = (f"{destructive} von {total} Dateien ({destructive * 100 // total} %) würden gelöscht "
                      f"oder überschrieben (Grenze {self.cfg.brake_percent:g} %)")
        # Eine Seite plötzlich ganz leer? Fast immer ein nicht eingebundenes Laufwerk – auch bei kleinen Paaren fragen
        if len(B) >= 2 and (n_del := plan.count("del_l", "del_r")):
            for cur, where in ((L, "auf dem PC"), (R, "auf dem Server")):
                if not cur:
                    dbrake = (f"Der Ordner {where} ist leer – {n_del} Dateien kämen auf der anderen Seite in den "
                              "Papierkorb. Laufwerk nicht eingebunden?")
        if dbrake and not brake:
            brake, kind, why = True, "notbremse", dbrake
        elif dbrake and kind == "vorschau" and not initial:
            plan.warnings.insert(0, "⛔ " + dbrake)
        # Wiederholt-Wächter: dieselbe Datei ändert sich ständig (Live-Datenbank, Protokoll …)
        if self.cfg.repeat_max > 0:
            counts = self.db.transfer_counts(time.time() - 3600)
            ok = set(self.db.get_list("repeat_ok"))
            plan.repeat = sorted(((a.rel, counts[a.rel]) for a in moving
                                  if counts.get(a.rel, 0) >= self.cfg.repeat_max and a.rel not in ok),
                                 key=lambda x: -x[1])
            if plan.repeat and not brake:
                rel, n = plan.repeat[0]
                more = f" (und {len(plan.repeat) - 1} weitere)" if len(plan.repeat) > 1 else ""
                brake, kind, why = True, "wiederholt", (f"„{rel}“{more} wurde in der letzten Stunde schon {n}-mal "
                                                        "übertragen – die Datei ändert sich ständig. Ausschließen?")
        plan.brake, plan.brake_reason, plan.kind = brake, why, kind
        return plan

    def _preview(self, plan: SyncPlan, moving: list, negations: int, task) -> None:
        """Was würde übertragen? Je Ordner der obersten Ebene, dazu Warnungen."""
        L, R = plan.local, plan.remote
        tops: dict[str, list] = {}
        for a in moving:
            src = R if a.op in ("down", "conflict_l") else L
            size = (src.get(a.rel) or (0, 0))[0]
            top = a.rel.split("/", 1)[0] if "/" in a.rel else "(Dateien im Hauptordner)"
            t = tops.setdefault(top, [0, 0])
            t[0] += 1
            t[1] += size
        plan.preview = sorted(((k, v[0], v[1]) for k, v in tops.items()), key=lambda x: -x[2])
        n_files, n_bytes = len(moving), sum(v[1] for v in tops.values())
        w = plan.warnings
        if n_files > self.cfg.warn_files or n_bytes > self.cfg.warn_bytes:
            w.append(f"Große Menge: {n_files} Dateien, {_gb(n_bytes)} – stimmen die Ordner und Ausnahmen?")
        names = [a.rel for a in moving]
        for gid in ("databases", "secrets"):
            g = group(gid)
            hits = plan.rules.found(gid, names) if g else []
            if hits:
                ex = ", ".join(hits[:3]) + (" …" if len(hits) > 3 else "")
                text = g.warn_found or "Bitte prüfen, ob die wirklich übertragen werden sollen."
                w.append(f"{len(hits)} × {g.name} dabei ({ex}). {text}")
        if negations:
            w.append(f"Die .gitignore enthält {negations} Ausnahme(n) mit „!“ – die werden nicht unterstützt, "
                     "solche Dateien bleiben ausgeschlossen.")
        # Live-Dateien: hat sich eine zu übertragende Datei schon während der Vorschau geändert?
        if moving and not task.cancelled():
            live = []
            for key in self.cfg.sources():
                side, before = (self.local, L) if key == "l" else (self.remote, R)
                mine = [a.rel for a in moving if (a.op in ("down", "conflict_l")) == (key == "r")]
                if not mine:
                    continue
                now = side.restat(mine)
                live += [r for r in mine if r in before and r in now and now[r] != before[r]]
            if live:
                ex = ", ".join(live[:3]) + (" …" if len(live) > 3 else "")
                w.append(f"Live-Datei(en) – ändern sich gerade und würden ständig neu übertragen: {ex}. "
                         "Lieber ausschließen.")

    # ------------------------------------------------------------------------------- Ausführen
    def run(self, task, allow_destructive: bool = False, plan: SyncPlan | None = None) -> dict:
        run_id = self.db.start_run()
        try:
            plan = plan or self.plan(task)
        except Exception as exc:
            self.db.finish_run(run_id, "Fehler", {"fehler": str(exc)})
            raise
        for rel in plan.unreadable[:50]:
            self.db.log(run_id, "nicht lesbar", rel, "nicht lesbar (Rechte, gesperrt?) – dort wird nichts geändert und "
                                                     "nichts als gelöscht gewertet", ok=False)
        for full in getattr(self, "unsafe", [])[:50]:
            self.db.log(run_id, "skip", full[-200:], "Name vom Server abgelehnt („..“, „\\“ oder außerhalb des "
                                                     "Ordners) – wird nie übernommen", ok=False)
        if task.cancelled():                       # schon beim Lesen/Prüfen abgebrochen → nichts anfassen
            self.db.finish_run(run_id, "abgebrochen", plan.summary())
            return {"status": "abgebrochen", "errors": {}, "plan": plan, "run_id": run_id, **plan.summary()}
        if plan.brake and not allow_destructive:
            summary = {**plan.summary(), "notbremse": plan.brake_reason}
            self.db.log(run_id, plan.kind or "notbremse", "", plan.brake_reason, ok=False)
            self.db.finish_run(run_id, {"vorschau": "Vorschau", "wiederholt": "angehalten"}.get(plan.kind, "Notbremse"),
                               summary)
            return {"status": plan.kind or "notbremse", "plan": plan, **summary}
        self.db.put("confirmed_sig", plan.sig)       # Vorschau gesehen bzw. nichts zu zeigen
        when = time.time()
        # Papierkorb aus → Überschriebenes ist sofort weg. Ausnahmen: das erste Angleichen und das Entfernen
        # jetzt ausgeschlossener Dateien am Ziel nutzen ihn immer.
        use_trash = self.cfg.trash_days > 0 or bool(plan.initial) or plan.excl_trash or \
            any(a.keep for a in plan.actions)            # Konflikt-Verlierer: immer aufheben (rückgängig machbar)
        stamp = time.strftime("%Y-%m-%d/%H-%M-%S", time.localtime(when)) if use_trash else ""
        # Sehr große Dateien nicht in den Papierkorb (nur protokollieren)
        no_trash: set[str] = set()
        if stamp and self.cfg.trash_skip_mb > 0:
            lim = self.cfg.trash_skip_mb * MB
            for a in plan.actions:
                tgt = plan.remote if a.op in ("up", "del_r") else plan.local if a.op in ("down", "del_l") else None
                if tgt is not None and not a.keep and (a.overwrite or a.op.startswith("del")) and \
                        (tgt.get(a.rel) or (0, 0))[0] > lim:
                    no_trash.add(a.rel)
        big = f" – über {self.cfg.trash_skip_mb} MB, nicht in den Papierkorb (endgültig)"
        errors: dict[str, str] = {}
        done: dict[str, Action] = {}
        L, R = plan.local, plan.remote
        acts = plan.actions
        lab_l, lab_r = self.cfg.local_label, self.cfg.remote_label

        def log(a: Action, msg: str = "", ok: bool = True, rel: str | None = None, sha: str | None = None):
            self.db.log(run_id, a.op, rel or a.rel, msg or a.note, a.sha if sha is None else sha, ok)

        # Wurde das Ziel seit dem Auflisten geändert (jemand speichert gerade)? Dann jetzt nicht überschreiben oder
        # löschen – der nächste Abgleich sieht beide Änderungen und behandelt sie als Konflikt.
        later: dict[str, str] = {}
        for side, cur, ops in ((self.remote, R, ("up", "del_r")), (self.local, L, ("down", "del_l"))):
            hit = [a.rel for a in acts if a.op in ops and a.rel in cur]
            if hit and not task.cancelled():
                now = side.restat(hit)
                for rel in hit:
                    if rel in now and not _same(now[rel], cur[rel]):
                        later[rel] = "wurde gerade geändert – kommt beim nächsten Abgleich dran"
        if later:
            for rel, why in later.items():
                self.db.log(run_id, "skip", rel, why)
            acts = [a for a in acts if a.rel not in later]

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
                for rel, err in side.trash(rels, stamp, no_trash).items():
                    a = next(x for x in acts if x.rel == rel and x.op == op)
                    if err:
                        errors[rel] = err
                        log(a, err, ok=False)
                    else:
                        done[rel] = a
                        log(a, ("gelöscht" + big) if rel in no_trash else
                            ("in den Papierkorb" if stamp else "gelöscht (Papierkorb aus)") +
                            (f" – {a.note}" if a.note else ""))

        # 3) Hochladen: lokal → Server (Zwischenname, Prüfsumme auf dem Server, dann umbenennen)
        if uploads and not task.cancelled():
            items = [{"rel": rel, "sha": sha} for rel, sha, _a in uploads]
            paths = self.local.export(items, task)
            recv = [{"rel": rel, "src": paths[rel], "sha": sha, "no_trash": rel in no_trash,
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
                    log(a, "hochgeladen, Prüfsumme auf dem Server bestätigt" + (big if rel in no_trash else ""),
                        rel=rel, sha=sha)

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
                    recv.append({"rel": rel, "src": got, "sha": sha, "mtime": (R.get(rel) or (0, 0))[1],
                                 "no_trash": rel in no_trash})
            for rel, err in self.local.receive(recv, stamp, task).items():
                a = next(x for r2, _s, x in downloads if r2 == rel)
                if err:
                    errors[rel] = err
                    log(a, err, ok=False, rel=rel)
                else:
                    sha = next(s for r2, s, _x in downloads if r2 == rel)
                    done[rel] = Action("down", rel, sha)
                    log(a, "heruntergeladen, Prüfsumme bestätigt" + (big if rel in no_trash else ""), rel=rel, sha=sha)

        # Quelle während der Übertragung geändert oder verschwunden → kein Fehler, nur zu früh: nächster Abgleich
        for side, cur, items in ((self.remote, R, downloads), (self.local, L, uploads)):
            failed = [rel for rel, _s, _a in items if rel in errors and rel in cur]
            if failed and not task.cancelled():
                try:
                    now = side.restat(failed)
                except Exception:  # noqa: BLE001 – z. B. Verbindung weg: dann bleibt es ein Fehler
                    continue
                for rel in failed:
                    if rel not in now or not _same(now[rel], cur[rel]):
                        errors.pop(rel)
                        later[rel] = "während der Übertragung geändert – kommt beim nächsten Abgleich dran"
                        self.db.log(run_id, "skip", rel, later[rel])

        # Entschiedene Konflikte merken: Wo liegt die unterlegene Fassung? (für „Rückgängig“)
        hist = self.db.get_json("conflict_history", [])
        decided = self.db.get_json("decisions", {})
        for a in acts:
            if a.keep and a.rel in done:
                hist.append({"rel": a.rel, "loser": a.keep, "stamp": stamp, "ts": when,
                             "win": "remote" if a.keep == "l" else "local", "note": a.note})
                decided.pop(a.rel, None)
        if hist:
            self.db.put_json("conflict_history", hist[-200:])
        self.db.put_json("decisions", decided)
        self.db.put_json("ask_pending", plan.ask)

        # 5) Stand festhalten – nur für Dateien, die jetzt wirklich auf beiden Seiten gleich sind
        #    Quelle: ihr Stand von VOR der Übertragung. Ändert sie sich währenddessen, passt der Stand beim nächsten
        #    Lauf nicht mehr und die neue Fassung wird geholt (mit dem Stand von danach bliebe sie für immer liegen).
        #    Ziel: der Stand danach – nur für die wirklich geschriebenen Dateien, ohne alles neu aufzulisten.
        L2 = self.local.restat([r for r, a in done.items() if a.op == "down"])
        R2 = self.remote.restat([r for r, a in done.items() if a.op == "up"])
        new_base: list[BaseEntry] = []
        drop: list[str] = []
        for a in acts:
            if a.rel in errors or a.rel in later:
                continue
            if a.op in ("record", "touch") and a.rel in L and a.rel in R:
                new_base.append(BaseEntry(a.rel, *L[a.rel], *R[a.rel], a.sha))
                if a.op == "record":
                    log(a, "auf beiden Seiten gleich")
            elif a.op == "drop" or (a.op in ("del_l", "del_r") and a.rel in done):
                drop.append(a.rel)
        for rel, a in done.items():
            if a.op not in ("up", "down"):
                continue
            # Ist die Quelle während des Laufs verschwunden, erkennt der nächste Lauf so eine Löschung – statt die
            # gerade übertragene Datei für „neu“ zu halten und zurückzuschicken.
            lst = L2.get(rel) if a.op == "down" else L.get(rel) or L.get(renamed_src(rel, renamed_l))
            rst = R2.get(rel) if a.op == "up" else R.get(rel)
            if lst and rst:
                new_base.append(BaseEntry(rel, *lst, *rst, a.sha))
        self.db.drop_base(drop)
        self.db.set_base(new_base)
        for a in acts:
            if a.op == "skip":
                log(a, a.note)
        purged, trash_bytes = 0, 0
        tidy = self._tidy_due(stamp, done, plan)
        # Papierkorb nur auf Seiten aufräumen, auf die dieses Paar schreibt – älter als die Frist, dann nach Größe
        days = 0 if self.cfg.trash_days >= KEEP_FOREVER else self.cfg.trash_days or 1       # 0 = keine Altersgrenze
        for side, written in ((self.local, self.cfg.direction != "up"), (self.remote, self.cfg.direction != "down")):
            if not written or not tidy:
                continue
            try:
                removed, size = side.purge_trash(days, self.cfg.trash_max_mb * MB, keep=stamp)
            except Exception as exc:  # noqa: BLE001
                self.db.log(run_id, "papierkorb", "", f"Aufräumen fehlgeschlagen: {exc}", ok=False)
                continue
            purged += len(removed)
            trash_bytes += size
            for st, nbytes, why in removed:
                self.db.log(run_id, "papierkorb", f"{side.label}: {st}", f"{why} – {_gb(nbytes)} entfernt")
        if tidy:
            self.db.put_json("trash_state", {"ts": time.time(), "bytes": trash_bytes})
            self.db.tidy()
        else:
            trash_bytes = int(self.db.get_json("trash_state", {}).get("bytes", 0))
        if plan.excl_trash or self.db.get("trash_excluded"):
            self.db.put("trash_excluded", "")
        if not task.cancelled() and not errors:
            self.db.put("source_stat_ok", "1")
        self.db.commit()
        status = "abgebrochen" if task.cancelled() else ("Fehler" if errors else
                                                           "Entscheidung nötig" if plan.ask else "synchron")
        summary = {**plan.summary(), "kern": core.name(), "fehler": len(errors), "papierkorb_aufgeräumt": purged,
                   "später": len(later), "nicht_lesbar": len(plan.unreadable),
                   "papierkorb_bytes": trash_bytes, "dateien": len(self.db.base())}
        if status in ("synchron", "Entscheidung nötig") and self.cfg.initial in ("local", "remote"):
            self.db.put("initial_done", "1")      # ab jetzt normaler Abgleich in der gewählten Richtung
        self.db.finish_run(run_id, status, summary)
        return {"status": status, "errors": errors, "plan": plan, "run_id": run_id, **summary}

    def _tidy_due(self, stamp: str, done: dict, plan: SyncPlan) -> bool:
        """Papierkorb nachsehen: nur wenn dieser Lauf etwas geändert hat, sonst alle 6 Stunden."""
        if done or plan.excl_trash:
            return True
        return time.time() - float(self.db.get_json("trash_state", {}).get("ts", 0)) > TIDY_EVERY_S

    # ------------------------------------------------------------------------------- Rückgängig
    def undo_decision(self, entry: dict) -> str:
        """Eine Konflikt-Entscheidung zurücknehmen: Die damals unterlegene Fassung kommt aus dem Sync-Papierkorb
        zurück an ihren Platz; die jetzige Fassung dort wandert vorher selbst in den Papierkorb. Der nächste
        Abgleich überträgt die zurückgeholte Fassung auf die andere Seite."""
        side = self.local if entry["loser"] == "l" else self.remote
        rel, stamp = entry["rel"], entry["stamp"]
        if not stamp or not side.trash_has(stamp, rel):
            raise RuntimeError(f"Die frühere Fassung von „{rel}“ ist nicht mehr im Sync-Papierkorb "
                               "(Frist oder Größengrenze abgelaufen).")
        now = time.strftime("%Y-%m-%d/%H-%M-%S")
        if now == stamp:                                  # gleiche Sekunde: eigener Eintrag, nichts überschreiben
            now += "-2"
        if side.exists(rel):
            err = side.trash([rel], now).get(rel)
            if err:
                raise RuntimeError(err)
        side.restore_trash(stamp, rel)
        hist = [h for h in self.db.get_json("conflict_history", []) if h != entry]
        self.db.put_json("conflict_history", hist)
        run_id = self.db.start_run()
        self.db.log(run_id, "rückgängig", rel, f"Entscheidung zurückgenommen – Fassung vom {stamp} wiederhergestellt "
                                               f"({side.label}); die bisherige liegt im Papierkorb unter {now}")
        self.db.finish_run(run_id, "rückgängig", {})
        return now


def _gb(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.1f} MB" if n >= MB else f"{n / 1024:.0f} KB"


def _same(a: tuple, b: tuple) -> bool:
    """Gleicher Stand (Größe, Zeit) – ganze Sekunden, weil der Server nur die liefert."""
    return a[0] == b[0] and abs(a[1] - b[1]) < 1.0


def renamed_src(rel: str, renamed: dict[str, str]) -> str:
    """Für umbenannte Konfliktkopien: ursprünglicher Pfad (für die Änderungszeit)."""
    for old, new in renamed.items():
        if new == rel:
            return old
    return rel


__all__ = ["PairConfig", "SyncEngine", "SyncPlan", "Action", "conflict_name", "SYNC_DIR"]
