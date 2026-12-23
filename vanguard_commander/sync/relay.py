# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sicherung von einem Server auf einen anderen (z. B. Mini PC → NAS).

Der normale Abgleich-Kern macht die Arbeit; nur die beiden Seiten sind Server. Die Daten laufen über einen
Zwischenordner auf diesem PC – in Paketen, damit nie das ganze Archiv hier liegen muss. Die Prüfsumme rechnet der
Quell-Server vor dem Holen und der Ziel-Server nach dem Ankommen: ein Fehler unterwegs fällt immer auf.
Liegen Quelle und Ziel auf demselben Server (zweite Platte), wird dort direkt kopiert.
"""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

from .sides import RemoteSide, file_sha, tmp_name

BATCH_BYTES = 1024 ** 3            # so viel liegt höchstens gleichzeitig im Zwischenordner (oder eine einzelne Datei)
BATCH_FILES = 200
FREE_RESERVE = 2 * 1024 ** 3       # so viel bleibt auf der Platte des PCs immer frei


class RelaySource(RemoteSide):
    """Quelle auf einem Server. Wird nur gelesen; ``export`` holt nichts, sondern merkt nur vor."""

    def ensure_root(self, create: bool = True) -> None:
        super().ensure_root(create=False)

    def export(self, items: list[dict], task, into=None) -> dict:
        return {it["rel"]: self for it in items}

    def fetch(self, items: list[dict], task, into: Path) -> dict:
        """Holt nach ``into``. Was ein abgebrochener Lauf schon vollständig geholt hat, wird nicht noch einmal geholt."""
        out, todo = {}, []
        for it in items:
            path = into / tmp_name(it["rel"], it["sha"])
            try:
                if path.stat().st_size == it["size"] and file_sha(path, task.cancelled) == it["sha"]:
                    out[it["rel"]] = path
                    continue
            except (OSError, InterruptedError):
                pass
            todo.append(it)
        if todo:
            out.update(RemoteSide.export(self, todo, task, into))
        return out


class RelayTarget(RemoteSide):
    """Ziel auf einem Server: holt die Dateien paketweise von der Quelle und legt sie geprüft ab."""

    def __init__(self, backend, root: str, label: str, spool: Path, same_server: bool = False):
        super().__init__(backend, root, label)
        self.spool = Path(spool)              # je Sicherung ein eigener Ordner (Fortsetzen nach einem Abbruch)
        self.same_server = same_server

    def receive(self, items: list[dict], stamp: str, task) -> dict[str, str]:
        if not items or not isinstance(items[0].get("src"), RelaySource):
            return super().receive(items, stamp, task)
        source: RelaySource = items[0]["src"]
        sizes = {rel: v[0] for rel, v in source.restat([it["rel"] for it in items]).items()}
        res: dict[str, str] = {}
        if self.same_server:
            for it in items:
                if task.cancelled():
                    break
                task.progress.emit(("text", f"Kopiere auf dem Server: {it['rel']}"))
                res[it["rel"]] = self._copy_on_server(source, it, stamp)
            return res
        self.spool.mkdir(parents=True, exist_ok=True)
        wanted = tuple(tmp_name(it["rel"], it["sha"]) for it in items)
        for old in self.spool.iterdir():                 # Reste, die niemand mehr braucht
            if old.is_file() and not old.name.startswith(wanted):
                old.unlink(missing_ok=True)
        done, total = 0, sum(sizes.get(it["rel"], 0) for it in items)
        for batch in self._batches(items, sizes):
            if task.cancelled():
                break
            need = sum(sizes.get(it["rel"], 0) for it in batch)
            free = shutil.disk_usage(self.spool).free
            if need + FREE_RESERVE > free:
                for it in batch:
                    res[it["rel"]] = (f"zu wenig Platz auf diesem PC zum Zwischenlagern (braucht "
                                      f"{need / 1024 ** 3:.1f} GB, frei sind {free / 1024 ** 3:.1f} GB)")
                continue
            step = _Step(task, done, total)
            got = source.fetch([{**it, "size": sizes.get(it["rel"], 0)} for it in batch], step.part(0), self.spool)
            ready = []
            for it in batch:
                path = got.get(it["rel"])
                if isinstance(path, Path):
                    ready.append({**it, "src": path})
                else:
                    res[it["rel"]] = str(path or "nicht geholt")
            sent = super().receive(ready, stamp, step.part(need))
            res.update(sent)
            for it in ready:                             # nur was sicher am Ziel liegt, hier wieder entfernen
                if sent.get(it["rel"]) == "":
                    it["src"].unlink(missing_ok=True)
            done += need
        return res

    @staticmethod
    def _batches(items: list[dict], sizes: dict[str, int]):
        cur: list[dict] = []
        size = 0
        for it in items:
            n = sizes.get(it["rel"], 0)
            if cur and (size + n > BATCH_BYTES or len(cur) >= BATCH_FILES):
                yield cur
                cur, size = [], 0
            cur.append(it)
            size += n
        if cur:
            yield cur

    def _copy_on_server(self, source: RelaySource, it: dict, stamp: str) -> str:
        """Gleicher Server: dort kopieren, Prüfsumme der Kopie vergleichen, dann an den Platz schieben."""
        q = shlex.quote
        tmp = f"{self.tmp_dir}/{tmp_name(it['rel'], it['sha'])}"
        out = self._sh(f"mkdir -p {q(self.tmp_dir)} && cp -p -- {q(source.abs(it['rel']))} {q(tmp)} && echo VCOK",
                       timeout=6 * 3600)
        if "VCOK" not in out:
            return "Kopieren auf dem Server fehlgeschlagen (Rechte? Platz?)"
        return self._place([{**it, "tmp": tmp}], stamp).get(it["rel"], "nicht übertragen")


class _Step:
    """Rechnet den Fortschritt eines Pakets auf die ganze Sicherung um (Holen und Schicken zählen je halb)."""

    def __init__(self, task, done: int, total: int):
        self.task, self.done, self.total = task, done, max(1, total)

    def part(self, offset: int):
        step = self

        class Progress:
            @staticmethod
            def emit(info):
                if info and info[0] == "bytes":
                    info = ("bytes", step.done + (offset + info[1]) // 2, step.total)
                elif info and info[0] == "resumed":
                    return
                step.task.progress.emit(info)

        class Part:
            progress = Progress
            cancelled = staticmethod(step.task.cancelled)

        return Part
