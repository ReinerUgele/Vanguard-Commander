# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Die beiden Seiten eines Sync-Paars: ein lokaler Ordner oder ein Ordner auf einem Server.

Gemeinsame Regeln beider Seiten:
* Symlinks werden nicht verfolgt und nicht übertragen.
* Geschrieben wird erst unter einem Zwischennamen in ``.vanguard-sync/tmp``. Die SHA-256 wird **auf der
  Zielseite** nachgerechnet; nur wenn sie stimmt, wird die Datei an ihren Platz umbenannt (atomar).
  Am Zielort liegt nie eine halbe oder falsche Datei.
* Was überschrieben oder gelöscht wird, wandert in den Sync-Papierkorb der Seite:
  ``.vanguard-sync/papierkorb/<Datum>/<Uhrzeit>/<Pfad>``.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shlex
import shutil
import stat
import sys
import time
from pathlib import Path

from .. import protocol
from . import core
from .excludes import Rules, excluded  # noqa: F401 – excluded: für ältere Aufrufer

SYNC_DIR = ".vanguard-sync"
# Arbeitsdateien offener Datenbanken (SQLite): solange eine davon da ist, ist die Datenbank in Benutzung.
# Sie werden nie übertragen (feste Gruppe), und die Datenbank selbst wird in dieser Zeit nicht angefasst (busy).
BUSY_SUFFIXES = ("-wal", "-shm", "-journal")
GITIGNORE_MAX = 256 * 1024


def busy_of(rel: str) -> str | None:
    """'Vault/x.db-wal' → 'Vault/x.db' (die Datenbank ist gerade geöffnet)."""
    for suf in BUSY_SUFFIXES:
        if rel.endswith(suf) and len(rel) > len(suf):
            return rel[: -len(suf)]
    return None


def unsafe_rel(rel: str) -> str:
    """Taugt ein relativer Pfad (vom Server oder aus dem Stand) als Ziel im Sync-Ordner? Rückgabe: Grund oder ''.
    Schützt davor, dass ein manipulierter Server mit Namen wie „../../x“ außerhalb des Ordners schreiben lässt."""
    if not rel or rel.startswith("/") or "\x00" in rel:
        return "leer, absolut oder mit Nullzeichen"
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return "enthält „..“, „.“ oder doppelte /"
    if os.name == "nt":                               # unter Linux/macOS sind das gewöhnliche Zeichen
        if "\\" in rel:
            return "enthält „\\“ (unter Windows ein Pfadtrenner)"
        if re.match(r"^[A-Za-z]:", parts[0]):
            return "beginnt mit einem Laufwerksbuchstaben"
    return ""


class UnsafePath(PermissionError):          # ein OSError: zählt beim Abgleich als Fehler dieser Datei
    pass


def _check_rel(rel: str) -> None:
    if (why := unsafe_rel(rel)):
        raise UnsafePath(f"Pfad „{rel}“ abgelehnt: {why}")


_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}/[0-9-]+$")
ONLY_SYNC_DIR = Rules([f"{SYNC_DIR}/"])          # für den Ordnerbaum: alles außer den eigenen Arbeitsdateien


def tmp_name(rel: str, sha: str) -> str:
    """Stabiler Zwischenname (gleicher Inhalt + gleicher Pfad → gleicher Name): abgebrochene Übertragungen
    werden beim nächsten Lauf fortgesetzt."""
    return f"{sha[:32]}-{hashlib.sha1(rel.encode('utf-8', 'surrogateescape')).hexdigest()[:10]}"


def _long_path(p: Path) -> Path:
    r"""Windows: Pfade über 260 Zeichen gehen nur mit dem Präfix \?\ (Papierkorb-Pfade sind lang)."""
    if os.name != "nt":
        return p
    s = os.path.abspath(str(p))
    if s.startswith("\\\\?\\"):
        return Path(s)
    if s.startswith("\\\\"):                                  # \\server\share → \\?\UNC\server\share
        return Path("\\\\?\\UNC\\" + s[2:])
    return Path("\\\\?\\" + s)


def _hide_on_windows(path: Path) -> None:
    """.vanguard-sync im Explorer ausblenden (unter Linux/macOS ist es durch den Punkt ohnehin versteckt)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)   # FILE_ATTRIBUTE_HIDDEN
    except Exception:  # noqa: BLE001
        pass


SHA_CHUNK_BYTES = 2 * 1024 ** 3


def file_sha(path: str | Path, cancelled=lambda: False) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            if cancelled():
                raise InterruptedError("Abgebrochen")
            h.update(chunk)
    return h.hexdigest()


class Side:
    is_local = False
    label = ""
    busy: set = set()          # Datenbanken, die gerade geöffnet sind (nach list() gefüllt)
    # Ordner/Dateien, die sich nicht lesen ließen (nach list() gefüllt). Was darunter fehlt, gilt NICHT als gelöscht.
    unreadable: set = set()

    def list(self, rules) -> dict[str, tuple[int, float]]:
        raise NotImplementedError

    def scan_all(self) -> dict[str, tuple[int, float]]:
        """Alles außer .vanguard-sync – für Ordnerbaum und Vorschau."""
        return self.list(ONLY_SYNC_DIR)

    # --- Sync-Papierkorb ---------------------------------------------------------------------
    def trash_entries(self) -> list[tuple[str, int]]:
        """Einträge des Papierkorbs, älteste zuerst: ('2026-12-12/10-05-00', Bytes)."""
        raise NotImplementedError

    def remove_trash_entry(self, stamp: str) -> None:
        raise NotImplementedError

    def purge_trash(self, days: int, max_bytes: int = 0, keep: str = "") -> tuple[list[tuple[str, int, str]], int]:
        """Räumt den Papierkorb auf: älter als ``days`` Tage, dann – solange er größer als ``max_bytes`` ist – die
        ältesten Einträge zuerst. ``keep`` (der Eintrag des laufenden Abgleichs) bleibt immer stehen.
        Rückgabe: entfernte Einträge (stamp, Bytes, Grund) und die Größe danach."""
        entries = self.trash_entries()
        removed: list[tuple[str, int, str]] = []
        limit = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400)) if days > 0 else ""
        rest = []
        for st, size in entries:
            if limit and st[:10] < limit and st != keep:
                removed.append((st, size, f"älter als {days} Tag(e)"))
            else:
                rest.append((st, size))
        total = sum(sz for _s, sz in rest)
        if max_bytes > 0:
            for st, size in list(rest):
                if total <= max_bytes:
                    break
                if st == keep:
                    continue
                removed.append((st, size, "Papierkorb über der Größengrenze – ältester Eintrag zuerst"))
                total -= size
        for st, _size, _why in removed:
            self.remove_trash_entry(st)
        return removed, total


# ============================================================================ lokal
class LocalSide(Side):
    is_local = True

    def __init__(self, root: str | Path, label: str = "lokal"):
        self.root = _long_path(Path(root))
        self.label = label
        self.case_insensitive = os.name == "nt" or sys.platform == "darwin"
        self.windows_names = os.name == "nt"

    def abs(self, rel: str) -> Path:
        _check_rel(rel)
        return self.root.joinpath(*rel.split("/"))

    def _inside(self, path: Path) -> None:
        """Liegt der Ordner, in den geschrieben wird, wirklich im Sync-Ordner? Eine Verknüpfung (Symlink/Junction)
        im Pfad könnte sonst nach draußen führen."""
        real_root = os.path.realpath(self.root)
        real = os.path.realpath(path.parent)
        if os.path.normcase(real) != os.path.normcase(real_root) and \
                not os.path.normcase(real).startswith(os.path.normcase(real_root) + os.sep):
            raise UnsafePath(f"Ziel „{path}“ liegt über eine Verknüpfung außerhalb des Sync-Ordners – abgelehnt")

    @property
    def tmp_dir(self) -> Path:
        return self.root / SYNC_DIR / "tmp"

    def ensure_root(self, create: bool = True) -> None:
        if not create:
            if not self.root.is_dir():
                raise FileNotFoundError(f"Ordner {self.root} gibt es nicht")
            return
        self.root.mkdir(parents=True, exist_ok=True)
        meta = self.root / SYNC_DIR
        if not meta.exists():
            meta.mkdir()
            _hide_on_windows(meta)

    def list(self, rules) -> dict[str, tuple[int, float]]:
        rules = Rules.of(rules)
        got = core.list_local(self.root, rules)            # Rust-Kern (sonst unten die Python-Fassung)
        if got is not None:
            out, self.busy, self.unreadable = got
            self._check_listed()
            return out
        out: dict[str, tuple[int, float]] = {}
        self.busy: set[str] = set()
        self.unreadable: set[str] = set()
        root = str(self.root)

        def unread(exc: OSError) -> None:
            rel = os.path.relpath(exc.filename or root, root).replace(os.sep, "/")
            rel = "" if rel == "." else rel
            if not rel or not isinstance(exc, FileNotFoundError):
                self.unreadable.add(rel)

        for cur, dirs, files in os.walk(root, onerror=unread, followlinks=False):
            rel_dir = os.path.relpath(cur, root).replace(os.sep, "/")
            rel_dir = "" if rel_dir == "." else rel_dir
            low_files = {f.lower() for f in files}
            keep = []
            for d in dirs:
                rd = f"{rel_dir}/{d}" if rel_dir else d
                full = os.path.join(cur, d)
                if os.path.islink(full) or rules.excluded(rd, is_dir=True):
                    continue
                if rules.markers and rules.marker_for(d, lambda x, f=full: os.path.exists(os.path.join(f, x)),
                                                      lambda x: x.lower() in low_files):
                    continue                   # nach Inhalt erkannt: Python-Umgebung, Cache-Ordner …
                keep.append(d)
            dirs[:] = keep
            for f in files:
                full = os.path.join(cur, f)
                rel = f"{rel_dir}/{f}" if rel_dir else f
                if (db := busy_of(rel)) is not None:
                    self.busy.add(db)
                if rules.excluded(rel):
                    continue
                try:
                    st = os.lstat(full)
                except FileNotFoundError:
                    continue
                except OSError:
                    self.unreadable.add(rel)
                    continue
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                out[rel] = (st.st_size, st.st_mtime)
        self._check_listed()
        return out

    def _check_listed(self) -> None:
        if "" in self.unreadable:
            raise OSError(f"Ordner {self.root} lässt sich nicht lesen – nichts geändert")

    def restat(self, rels: list[str]) -> dict[str, tuple[int, float]]:
        out = {}
        for rel in rels:
            try:
                st = os.lstat(self.abs(rel))
                out[rel] = (st.st_size, st.st_mtime)
            except OSError:
                pass
        return out

    def read_text(self, rel: str, limit: int = GITIGNORE_MAX) -> str | None:
        try:
            with open(self.abs(rel), "rb") as fh:
                return fh.read(limit).decode("utf-8", "replace")
        except OSError:
            return None

    def sha(self, rels: list[str], cancelled=lambda: False) -> dict[str, str]:
        got = core.sha256_files(self.root, rels, cancelled)     # Rust-Kern: parallel
        if got is not None:
            return got
        out = {}
        for rel in rels:
            if cancelled():
                break
            try:
                path = self.abs(rel)
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    continue                          # Verknüpfung oder FIFO (Öffnen würde hängen) – nie
                out[rel] = file_sha(path, cancelled)
            except (OSError, InterruptedError, UnsafePath):
                pass
        return out

    def export(self, items: list[dict], task) -> dict[str, Path]:
        """Liegt schon hier – nichts zu kopieren."""
        return {it["rel"]: self.abs(it["rel"]) for it in items}

    def receive(self, items: list[dict], stamp: str, task) -> dict[str, str]:
        """items: rel, src (lokaler Pfad), sha, mtime. Rückgabe: rel → Fehlertext ('' = ok)."""
        res: dict[str, str] = {}
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for it in items:
            if task.cancelled():
                break
            rel = it["rel"]
            target = self.abs(rel)
            tmp = self.tmp_dir / tmp_name(rel, it["sha"])
            try:
                src = Path(it["src"])
                if src.resolve() != tmp.resolve():
                    shutil.copyfile(src, tmp)               # binär, Zeilenenden unverändert
                got = file_sha(tmp, task.cancelled)
                if got != it["sha"]:
                    tmp.unlink(missing_ok=True)
                    res[rel] = f"Prüfsumme falsch (erwartet {it['sha'][:12]}…, angekommen {got[:12]}…)"
                    continue
                if it.get("mtime"):
                    os.utime(tmp, (float(it["mtime"]), float(it["mtime"])))
                target.parent.mkdir(parents=True, exist_ok=True)
                self._inside(target)
                if target.exists() or target.is_symlink():
                    self._to_trash(rel, "" if it.get("no_trash") else stamp)
                os.replace(tmp, target)
                res[rel] = ""
            except (OSError, InterruptedError) as exc:
                res[rel] = str(exc)
        return res

    def _to_trash(self, rel: str, stamp: str) -> None:
        self._inside(self.abs(rel))
        if not stamp:                                # Papierkorb aus: endgültig
            os.remove(self.abs(rel))
            return
        dst = self.root / SYNC_DIR / "papierkorb" / Path(*stamp.split("/")) / Path(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        self._inside(dst)
        os.replace(self.abs(rel), dst)

    def trash(self, rels: list[str], stamp: str, no_trash=()) -> dict[str, str]:
        res = {}
        for rel in rels:
            try:
                self._to_trash(rel, "" if rel in no_trash else stamp)
                res[rel] = ""
            except OSError as exc:
                res[rel] = str(exc)
        return res

    def rename(self, rel: str, new_rel: str) -> None:
        dst = self.abs(new_rel)
        self._inside(self.abs(rel))
        self._inside(dst)
        if dst.exists():
            raise FileExistsError(f"{new_rel} existiert schon")
        os.rename(self.abs(rel), dst)

    @property
    def trash_dir(self) -> Path:
        return self.root / SYNC_DIR / "papierkorb"

    def trash_entries(self) -> list[tuple[str, int]]:
        base = self.trash_dir
        out: list[tuple[str, int]] = []
        if not base.is_dir():
            return out
        for d in sorted(base.iterdir()):
            if not (d.is_dir() and _DATE_DIR.match(d.name)):
                continue
            subs = sorted(x for x in d.iterdir() if x.is_dir())
            if not subs:
                out.append((d.name + "/", 0))          # leerer Datumsordner
            for x in subs:
                out.append((f"{d.name}/{x.name}", _du(x)))
        return out

    def exists(self, rel: str) -> bool:
        return os.path.lexists(self.abs(rel))

    def _trash_file(self, stamp: str, rel: str) -> Path:
        _check_rel(rel)
        return self.trash_dir / Path(*stamp.split("/")) / Path(*rel.split("/"))

    def trash_has(self, stamp: str, rel: str) -> bool:
        return _STAMP.match(stamp) is not None and self._trash_file(stamp, rel).is_file()

    def restore_trash(self, stamp: str, rel: str) -> None:
        """Fassung aus dem Papierkorb zurück an ihren Platz kopieren (die Kopie im Papierkorb bleibt)."""
        src = self._trash_file(stamp, rel)
        dst = self.abs(rel)
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        self._inside(Path(dst))
        tmp = Path(dst).with_name(f".{Path(dst).name}.vanguard-part")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)

    def remove_trash_entry(self, stamp: str) -> None:
        target = self.trash_dir / Path(*stamp.strip("/").split("/"))
        shutil.rmtree(target, ignore_errors=True)
        if target.parent != self.trash_dir:
            try:
                target.parent.rmdir()                   # Datumsordner, falls jetzt leer
            except OSError:
                pass


def _du(path: Path) -> int:
    total = 0
    for cur, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(cur, f)).st_size
            except OSError:
                pass
    return total


# ============================================================================ Server
class RemoteSide(Side):
    """Ordner auf einem Server – über ein Backend des Commanders (Daemon oder reines SSH, auch BusyBox/NAS)."""

    CHUNK = 40          # Dateien je Shell-Aufruf

    def __init__(self, backend, root: str, label: str = "server"):
        self.backend = backend
        self.root = root.rstrip("/") or "/"
        self.label = label
        self._sizes: dict[str, int] = {}         # aus der letzten Auflistung (Zeitgrenze der Prüfsummen)

    def abs(self, rel: str) -> str:
        _check_rel(rel)
        return posixpath.join(self.root, rel)

    @property
    def tmp_dir(self) -> str:
        return posixpath.join(self.root, SYNC_DIR, "tmp")

    def ensure_root(self, create: bool = True) -> None:
        if create:
            self.backend.mkdir(self.root)
        else:                                         # nur lesen: nichts anlegen, nur prüfen
            self.backend.list_dir(self.root, quiet=True)

    def _sh(self, script: str, timeout: int = 600) -> str:
        res = self.backend.exec(script, timeout=timeout, quiet=True)
        return res.out

    def list(self, rules) -> dict[str, tuple[int, float]]:
        rules = Rules.of(rules)
        prefix = self.root.rstrip("/") + "/"
        files, unreadable = self.backend.scan_tree(self.root) if hasattr(self.backend, "scan_tree") else \
            (self.backend.scan(self.root)[0], [])
        self.unreadable = {p[len(prefix):].strip("/") if p.startswith(prefix) else "" for p in unreadable}
        if "" in self.unreadable:
            raise OSError(f"Ordner {self.root} auf dem Server lässt sich nicht lesen – nichts geändert")
        raw = {}
        self.busy = set()
        self.unsafe: list[str] = []
        for f in files:
            full = str(f.get("full") or "")
            rel = full[len(prefix):] if full.startswith(prefix) else ""
            if not rel or unsafe_rel(rel):
                if full and full.rstrip("/") != prefix.rstrip("/"):
                    self.unsafe.append(full)        # manipulierte oder unmögliche Namen nie übernehmen
                continue
            if (db := busy_of(rel)) is not None:
                self.busy.add(db)
            raw[rel] = (int(f.get("size", 0)), float(f.get("mtime") or 0))
        self._sizes = {rel: v[0] for rel, v in raw.items()}
        return rules.apply(raw)              # Muster und Erkennung nach Inhalt (aus derselben Liste)

    def restat(self, rels: list[str]) -> dict[str, tuple[int, float]]:
        """Größe und Zeit nur dieser Dateien – ein Shell-Aufruf je Paket statt den ganzen Ordner aufzulisten."""
        out: dict[str, tuple[int, float]] = {}
        for i in range(0, len(rels), self.CHUNK * 4):
            chunk = rels[i:i + self.CHUNK * 4]
            lines = ["stat -c 'VCST %s %Y' / >/dev/null 2>&1 && echo VCSTAT"]       # GNU und BusyBox
            for n, rel in enumerate(chunk):
                p = shlex.quote(self.abs(rel))
                lines.append(f"[ -f {p} ] && [ ! -L {p} ] && stat -c '{n} %s %Y' -- {p}")
            lines.append("true")
            txt = self._sh("\n".join(lines)).splitlines()
            if "VCSTAT" not in txt:                                                  # kein brauchbares stat
                keep = (self.busy, self.unreadable)
                allf = self.scan_all()
                self.busy, self.unreadable = keep
                return {r: allf[r] for r in rels if r in allf}
            for line in txt:
                m = re.match(r"^(\d+) (\d+) (-?\d+)$", line.strip())
                if m and int(m[1]) < len(chunk):
                    out[chunk[int(m[1])]] = (int(m[2]), float(m[3]))
        return out

    def read_text(self, rel: str, limit: int = GITIGNORE_MAX) -> str | None:
        try:
            return self.backend.pull_bytes(self.abs(rel), limit).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _parse_sums(text: str) -> dict[str, str]:
        out = {}
        for line in text.splitlines():
            esc = line.startswith("\\")
            if esc:
                line = line[1:]
            if len(line) < 67 or line[64:66] not in ("  ", " *"):
                continue
            path = line[66:]
            if esc:
                path = path.replace("\\n", "\n").replace("\\\\", "\\")
            out[path] = line[:64].lower()
        return out

    def _sha_chunks(self, paths: list[str], sizes: dict[str, int]):
        """Pakete nach Anzahl und Größe: große Archive einzeln, damit Abbrechen zwischendurch greift."""
        cur: list[str] = []
        total = 0
        for p in paths:
            n = sizes.get(p, 0)
            if cur and (len(cur) >= self.CHUNK or total + n > SHA_CHUNK_BYTES):
                yield cur
                cur, total = [], 0
            cur.append(p)
            total += n
        if cur:
            yield cur

    def sha_abs(self, paths: list[str], cancelled=lambda: False, sizes: dict[str, int] | None = None) -> dict[str, str]:
        out = {}
        sizes = sizes or {}
        for chunk in self._sha_chunks(paths, sizes):
            if cancelled():
                break
            # Eine NAS schafft oft nur 50 MB/s – die Zeitgrenze wächst mit der Menge
            limit = 600 + sum(sizes.get(p, 0) for p in chunk) // (10 * 1024 * 1024)
            out.update(self._parse_sums(self._sh("sha256sum -- " + " ".join(shlex.quote(p) for p in chunk) +
                                                 " 2>/dev/null; true", limit)))
        return out

    def sha(self, rels: list[str], cancelled=lambda: False) -> dict[str, str]:
        got = self.sha_abs([self.abs(r) for r in rels], cancelled,
                           {self.abs(r): self._sizes[r] for r in rels if r in self._sizes})
        return {r: got[self.abs(r)] for r in rels if self.abs(r) in got}

    def _transfer(self, items: list[dict], task, one) -> dict[str, str]:
        """Überträgt mit den Bausteinen der normalen Übertragung: parallel, Fortsetzen, Neuverbinden."""
        from ..transfer import _batch, _run
        done: set[str] = set()

        def wrapped(item, on_bytes, cancelled):
            one(item, on_bytes, cancelled)
            done.add(item["label"])
            return False

        errors, _resumed = _run(items, task, sum(i["size"] for i in items), wrapped, _batch(self.backend),
                                self.backend)
        res = {}
        for it in items:
            if it["label"] in done:
                res[it["rel"]] = ""
            else:
                msg = next((e[len(it["label"]) + 2:] for e in errors if e.startswith(it["label"] + ": ")),
                           "abgebrochen" if task.cancelled() else "nicht übertragen")
                res[it["rel"]] = msg
        return res

    def export(self, items: list[dict], task, into: Path) -> dict[str, Path | str]:
        """Holt Dateien in den lokalen Zwischenordner ``into``. Rückgabe: rel → Pfad oder Fehlertext."""
        into.mkdir(parents=True, exist_ok=True)
        work = [{"rel": it["rel"], "label": it["rel"], "size": int(it.get("size") or 0), "mtime": it.get("mtime"),
                 "local": into / tmp_name(it["rel"], it["sha"])} for it in items]

        def one(w, on_bytes, cancelled):
            self.backend.pull_file(self.abs(w["rel"]), w["local"], on_bytes, cancelled,
                                   size=w["size"], mtime=w["mtime"])

        res = self._transfer(work, task, one)
        return {w["rel"]: (w["local"] if not res[w["rel"]] else res[w["rel"]]) for w in work}

    def receive(self, items: list[dict], stamp: str, task) -> dict[str, str]:
        if not items:
            return {}
        self.backend.mkdir(self.tmp_dir)
        work = [{"rel": it["rel"], "label": it["rel"], "size": os.path.getsize(it["src"]), "src": Path(it["src"]),
                 "sha": it["sha"], "mtime": it.get("mtime"), "no_trash": bool(it.get("no_trash")),
                 "tmp": posixpath.join(self.tmp_dir, tmp_name(it["rel"], it["sha"]))} for it in items]

        def one(w, on_bytes, cancelled):
            self.backend.push_file(w["src"], w["tmp"], on_bytes, cancelled, mtime=w["mtime"])

        res = self._transfer(work, task, one)
        res.update(self._place([w for w in work if not res[w["rel"]]], stamp, task))
        return res

    def _place(self, sent: list[dict], stamp: str, task=None) -> dict[str, str]:
        """Prüfsumme der angekommenen Dateien auf dem Server nachrechnen – erst dann an den Platz schieben."""
        res = {w["rel"]: "" for w in sent}
        sums = self.sha_abs([w["tmp"] for w in sent], task.cancelled if task else lambda: False,
                            {w["tmp"]: int(w.get("size") or 0) for w in sent})
        ok = []
        for w in sent:
            got = sums.get(w["tmp"])
            if got != w["sha"]:
                res[w["rel"]] = ("Prüfsumme auf dem Server falsch" if got else "Prüfsumme auf dem Server fehlt") + \
                    " – nicht übernommen"
                self._sh(f"rm -f -- {shlex.quote(w['tmp'])}", 60)
            else:
                ok.append(w)
        for i in range(0, len(ok), self.CHUNK):
            chunk = ok[i:i + self.CHUNK]
            q = shlex.quote
            # Zielordner (aufgelöst) muss im Sync-Ordner liegen – eine Verknüpfung dort könnte sonst nach draußen
            # führen (der Daemon schreibt als root)
            lines = self._inside_head()
            for n, w in enumerate(chunk):
                target = self.abs(w["rel"])
                trash = posixpath.join(self.root, SYNC_DIR, "papierkorb", stamp, w["rel"])
                tdir = posixpath.dirname(target)
                keep = (f"{{ mkdir -p {q(posixpath.dirname(trash))} && vcin {q(posixpath.dirname(trash))} && "
                        f"mv -f -- {q(target)} {q(trash)}; }}"
                        if stamp and not w.get("no_trash") else f"rm -f -- {q(target)}")
                lines.append(
                    f"if mkdir -p {q(tdir)} && vcin {q(tdir)} && "
                    f"{{ [ ! -e {q(target)} ] && [ ! -L {q(target)} ] || {keep}; }} && "
                    f"mv -f -- {q(w['tmp'])} {q(target)}; "
                    f"then echo 'VCOK {n}'; else echo 'VCERR {n}'; fi")
            out = self._sh("\n".join(lines))
            good = {int(m) for m in re.findall(r"^VCOK (\d+)$", out, re.M)}
            for n, w in enumerate(chunk):
                if n not in good:
                    res[w["rel"]] = "Umbenennen an den Zielort fehlgeschlagen"
        return res

    def _inside_head(self) -> list[str]:
        """Shell-Kopf: vcin <Ordner> prüft, ob der Ordner (Verknüpfungen aufgelöst) im Sync-Ordner liegt."""
        # absolute Pfade – „cd“ ohne „--“, damit auch ältere BusyBox-Shells (NAS) es verstehen
        return [f"vcroot=$(cd {shlex.quote(self.root)} && pwd -P) || exit 1",
                'vcin() { d=$(cd "$1" 2>/dev/null && pwd -P) || return 1; '
                'case "$d/" in "$vcroot"/*) return 0;; esac; return 1; }']

    def trash(self, rels: list[str], stamp: str, no_trash=()) -> dict[str, str]:
        res = {}
        for i in range(0, len(rels), self.CHUNK):
            chunk = rels[i:i + self.CHUNK]
            lines = self._inside_head()
            for n, rel in enumerate(chunk):
                src = self.abs(rel)
                if protocol.delete_problem(src):
                    res[rel] = protocol.delete_problem(src)
                    continue
                dst = posixpath.join(self.root, SYNC_DIR, "papierkorb", stamp, rel)
                q = shlex.quote
                guard = f"vcin {q(posixpath.dirname(src))}"
                cmd = (f"{guard} && mkdir -p {q(posixpath.dirname(dst))} && vcin {q(posixpath.dirname(dst))} && "
                       f"mv -f -- {q(src)} {q(dst)}") if stamp and rel not in no_trash else f"{guard} && rm -f -- {q(src)}"
                lines.append(f"if {cmd}; then echo 'VCOK {n}'; else echo 'VCERR {n}'; fi")
            out = self._sh("\n".join(lines)) if len(lines) > 2 else ""
            good = {int(m) for m in re.findall(r"^VCOK (\d+)$", out, re.M)}
            for n, rel in enumerate(chunk):
                if rel not in res:
                    res[rel] = "" if n in good else "Verschieben in den Papierkorb fehlgeschlagen"
        return res

    def rename(self, rel: str, new_rel: str) -> None:
        a, b = shlex.quote(self.abs(rel)), shlex.quote(self.abs(new_rel))
        da, db = shlex.quote(posixpath.dirname(self.abs(rel))), shlex.quote(posixpath.dirname(self.abs(new_rel)))
        out = self._sh("\n".join(self._inside_head()) +
                       f"\nif vcin {da} && vcin {db} && [ ! -e {b} ] && mv -- {a} {b}; then echo VCOK; fi", 60)
        if "VCOK" not in out:
            raise OSError(f"Umbenennen von {rel} fehlgeschlagen")

    @property
    def trash_dir(self) -> str:
        return posixpath.join(self.root, SYNC_DIR, "papierkorb")

    def trash_entries(self) -> list[tuple[str, int]]:
        q = shlex.quote(self.trash_dir)
        # BusyBox-tauglich: du -sk je Eintrag <Datum>/<Uhrzeit>/
        out = self._sh(f"if [ -d {q} ]; then cd {q} && for d in */*/; do [ -d \"$d\" ] && du -sk \"$d\"; done; "
                       f"for d in */; do [ -d \"$d\" ] && echo \"DIR $d\"; done; fi; true", 300)
        sizes: dict[str, int] = {}
        dates: set[str] = set()
        for line in out.splitlines():
            if line.startswith("DIR "):
                dates.add(line[4:].strip().rstrip("/"))
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                stamp = parts[1].strip().rstrip("/")
                if _STAMP.match(stamp):
                    sizes[stamp] = int(parts[0]) * 1024
        entries = sorted(sizes.items())
        used = {st[:10] for st in sizes}
        entries += [(d + "/", 0) for d in sorted(dates) if _DATE_DIR.match(d) and d not in used]
        return sorted(entries)

    def exists(self, rel: str) -> bool:
        return self._sh(f"[ -e {shlex.quote(self.abs(rel))} ] && echo ja; true", 60).strip() == "ja"

    def trash_has(self, stamp: str, rel: str) -> bool:
        if not _STAMP.match(stamp):
            return False
        path = posixpath.join(self.trash_dir, stamp, rel)
        return self._sh(f"[ -f {shlex.quote(path)} ] && echo ja; true", 60).strip() == "ja"

    def restore_trash(self, stamp: str, rel: str) -> None:
        """Fassung aus dem Papierkorb zurück an ihren Platz kopieren (die Kopie im Papierkorb bleibt)."""
        q = shlex.quote
        src = posixpath.join(self.trash_dir, stamp, rel)
        dst = self.abs(rel)
        tmp = posixpath.join(posixpath.dirname(dst), f".{posixpath.basename(dst)}.vanguard-part")
        res = self.backend.exec("\n".join(self._inside_head()) +
                                f"\nmkdir -p {q(posixpath.dirname(dst))} && vcin {q(posixpath.dirname(dst))} && "
                                f"cp -p -- {q(src)} {q(tmp)} && mv -f -- {q(tmp)} {q(dst)}", timeout=600, quiet=True)
        if getattr(res, "rc", 0) != 0:
            raise RuntimeError(f"Wiederherstellen fehlgeschlagen: {(getattr(res, 'err', '') or res.out).strip()}")

    def remove_trash_entry(self, stamp: str) -> None:
        stamp = stamp.strip("/")
        if not (_STAMP.match(stamp) or _DATE_DIR.match(stamp)):
            return
        target = posixpath.join(self.trash_dir, stamp)
        date_dir = posixpath.join(self.trash_dir, stamp[:10])
        self._sh(f"rm -rf -- {shlex.quote(target)}; rmdir -- {shlex.quote(date_dir)} 2>/dev/null; true", 600)
