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

import fnmatch
import hashlib
import os
import posixpath
import re
import shlex
import shutil
import sys
import time
from pathlib import Path

from .. import protocol

SYNC_DIR = ".vanguard-sync"
DEFAULT_EXCLUDES = [".git/", "__pycache__/", "*.lock", "*.tmp", "*.partial", "~$*", "Thumbs.db", ".DS_Store",
                    f"{SYNC_DIR}/", "*.vanguard-part", ".*.vcpart-*", "*-wal", "*-shm", "*-journal"]
# Arbeitsdateien offener Datenbanken (SQLite): solange eine davon da ist, ist die Datenbank in Benutzung.
# Sie werden nie übertragen, und die Datenbank selbst wird in dieser Zeit nicht angefasst (siehe busy).
BUSY_SUFFIXES = ("-wal", "-shm", "-journal")


def busy_of(rel: str) -> str | None:
    """'Vault/x.db-wal' → 'Vault/x.db' (die Datenbank ist gerade geöffnet)."""
    for suf in BUSY_SUFFIXES:
        if rel.endswith(suf) and len(rel) > len(suf):
            return rel[: -len(suf)]
    return None
_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def excluded(rel: str, patterns: list[str]) -> bool:
    """Muster wie in .gitignore, ohne Groß-/Kleinschreibung:
    ``name/`` = Ordner dieses Namens (überall), ``a/b/`` = genau dieser Ordner ab der Wurzel,
    ``name`` / ``*.tmp`` = Datei oder Ordner dieses Namens (überall), ``Vault/*.db`` = Pfad ab der Wurzel."""
    low = rel.lower()
    parts = low.split("/")
    for raw in patterns:
        pat = raw.strip().lower().replace("\\", "/")
        if not pat:
            continue
        if pat.endswith("/"):
            body = pat[:-1].strip("/")
            if "/" in body:
                if low.startswith(body + "/") or fnmatch.fnmatchcase(low, body + "/*"):
                    return True
            elif any(fnmatch.fnmatchcase(p, body) for p in parts[:-1]):
                return True
        elif "/" in pat:
            if fnmatch.fnmatchcase(low, pat.lstrip("/")):
                return True
        elif any(fnmatch.fnmatchcase(p, pat) for p in parts):
            return True                 # wie .gitignore: ohne / trifft der Name Dateien UND Ordner überall
    return False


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

    def list(self, excludes: list[str]) -> dict[str, tuple[int, float]]:
        raise NotImplementedError


# ============================================================================ lokal
class LocalSide(Side):
    is_local = True

    def __init__(self, root: str | Path, label: str = "lokal"):
        self.root = _long_path(Path(root))
        self.label = label
        self.case_insensitive = os.name == "nt" or sys.platform == "darwin"
        self.windows_names = os.name == "nt"

    def abs(self, rel: str) -> Path:
        return self.root.joinpath(*rel.split("/"))

    @property
    def tmp_dir(self) -> Path:
        return self.root / SYNC_DIR / "tmp"

    def ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        meta = self.root / SYNC_DIR
        if not meta.exists():
            meta.mkdir()
            _hide_on_windows(meta)

    def list(self, excludes: list[str]) -> dict[str, tuple[int, float]]:
        out: dict[str, tuple[int, float]] = {}
        self.busy: set[str] = set()
        root = str(self.root)
        for cur, dirs, files in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(cur, root).replace(os.sep, "/")
            rel_dir = "" if rel_dir == "." else rel_dir
            keep = []
            for d in dirs:
                rd = f"{rel_dir}/{d}" if rel_dir else d
                if os.path.islink(os.path.join(cur, d)) or excluded(rd + "/x", excludes):
                    continue
                keep.append(d)
            dirs[:] = keep
            for f in files:
                full = os.path.join(cur, f)
                rel = f"{rel_dir}/{f}" if rel_dir else f
                if (db := busy_of(rel)) is not None:
                    self.busy.add(db)
                if excluded(rel, excludes):
                    continue
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                out[rel] = (st.st_size, st.st_mtime)
        return out

    def sha(self, rels: list[str], cancelled=lambda: False) -> dict[str, str]:
        out = {}
        for rel in rels:
            if cancelled():
                break
            try:
                out[rel] = file_sha(self.abs(rel), cancelled)
            except (OSError, InterruptedError):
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
                if target.exists() or target.is_symlink():
                    self._to_trash(rel, stamp)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, target)
                res[rel] = ""
            except (OSError, InterruptedError) as exc:
                res[rel] = str(exc)
        return res

    def _to_trash(self, rel: str, stamp: str) -> None:
        dst = self.root / SYNC_DIR / "papierkorb" / Path(*stamp.split("/")) / Path(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.abs(rel), dst)

    def trash(self, rels: list[str], stamp: str) -> dict[str, str]:
        res = {}
        for rel in rels:
            try:
                self._to_trash(rel, stamp)
                res[rel] = ""
            except OSError as exc:
                res[rel] = str(exc)
        return res

    def rename(self, rel: str, new_rel: str) -> None:
        dst = self.abs(new_rel)
        if dst.exists():
            raise FileExistsError(f"{new_rel} existiert schon")
        os.rename(self.abs(rel), dst)

    def purge_trash(self, days: int) -> int:
        base = self.root / SYNC_DIR / "papierkorb"
        if days <= 0 or not base.is_dir():
            return 0
        limit = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        n = 0
        for d in base.iterdir():
            if d.is_dir() and _DATE_DIR.match(d.name) and d.name < limit:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        return n


# ============================================================================ Server
class RemoteSide(Side):
    """Ordner auf einem Server – über ein Backend des Commanders (Daemon oder reines SSH, auch BusyBox/NAS)."""

    CHUNK = 40          # Dateien je Shell-Aufruf

    def __init__(self, backend, root: str, label: str = "server"):
        self.backend = backend
        self.root = root.rstrip("/") or "/"
        self.label = label

    def abs(self, rel: str) -> str:
        return posixpath.join(self.root, rel)

    @property
    def tmp_dir(self) -> str:
        return posixpath.join(self.root, SYNC_DIR, "tmp")

    def ensure_root(self) -> None:
        self.backend.mkdir(self.root)

    def _sh(self, script: str, timeout: int = 600) -> str:
        res = self.backend.exec(script, timeout=timeout, quiet=True)
        return res.out

    def list(self, excludes: list[str]) -> dict[str, tuple[int, float]]:
        files, _dirs = self.backend.scan(self.root)
        cut = len(self.root.rstrip("/")) + 1
        out = {}
        self.busy = set()
        for f in files:
            rel = f["full"][cut:]
            if rel and (db := busy_of(rel)) is not None:
                self.busy.add(db)
            if rel and not excluded(rel, excludes):
                out[rel] = (int(f.get("size", 0)), float(f.get("mtime") or 0))
        return out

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

    def sha_abs(self, paths: list[str], cancelled=lambda: False) -> dict[str, str]:
        out = {}
        for i in range(0, len(paths), self.CHUNK):
            if cancelled():
                break
            chunk = paths[i:i + self.CHUNK]
            out.update(self._parse_sums(self._sh("sha256sum -- " + " ".join(shlex.quote(p) for p in chunk) +
                                                 " 2>/dev/null; true")))
        return out

    def sha(self, rels: list[str], cancelled=lambda: False) -> dict[str, str]:
        got = self.sha_abs([self.abs(r) for r in rels], cancelled)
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
                 "sha": it["sha"], "mtime": it.get("mtime"),
                 "tmp": posixpath.join(self.tmp_dir, tmp_name(it["rel"], it["sha"]))} for it in items]

        def one(w, on_bytes, cancelled):
            self.backend.push_file(w["src"], w["tmp"], on_bytes, cancelled, mtime=w["mtime"])

        res = self._transfer(work, task, one)
        sent = [w for w in work if not res[w["rel"]]]
        # Prüfsumme auf dem Server nachrechnen – erst dann an den Platz
        sums = self.sha_abs([w["tmp"] for w in sent], task.cancelled)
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
            lines = []
            for n, w in enumerate(chunk):
                target = self.abs(w["rel"])
                trash = posixpath.join(self.root, SYNC_DIR, "papierkorb", stamp, w["rel"])
                q = shlex.quote
                lines.append(
                    f"if {{ [ ! -e {q(target)} ] && [ ! -L {q(target)} ] || "
                    f"{{ mkdir -p {q(posixpath.dirname(trash))} && mv -f -- {q(target)} {q(trash)}; }}; }} && "
                    f"mkdir -p {q(posixpath.dirname(target))} && mv -f -- {q(w['tmp'])} {q(target)}; "
                    f"then echo 'VCOK {n}'; else echo 'VCERR {n}'; fi")
            out = self._sh("\n".join(lines))
            good = {int(m) for m in re.findall(r"^VCOK (\d+)$", out, re.M)}
            for n, w in enumerate(chunk):
                if n not in good:
                    res[w["rel"]] = "Umbenennen an den Zielort fehlgeschlagen"
        return res

    def trash(self, rels: list[str], stamp: str) -> dict[str, str]:
        res = {}
        for i in range(0, len(rels), self.CHUNK):
            chunk = rels[i:i + self.CHUNK]
            lines = []
            for n, rel in enumerate(chunk):
                src = self.abs(rel)
                if protocol.delete_problem(src):
                    res[rel] = protocol.delete_problem(src)
                    continue
                dst = posixpath.join(self.root, SYNC_DIR, "papierkorb", stamp, rel)
                q = shlex.quote
                lines.append(f"if mkdir -p {q(posixpath.dirname(dst))} && mv -f -- {q(src)} {q(dst)}; "
                             f"then echo 'VCOK {n}'; else echo 'VCERR {n}'; fi")
            out = self._sh("\n".join(lines)) if lines else ""
            good = {int(m) for m in re.findall(r"^VCOK (\d+)$", out, re.M)}
            for n, rel in enumerate(chunk):
                if rel not in res:
                    res[rel] = "" if n in good else "Verschieben in den Papierkorb fehlgeschlagen"
        return res

    def rename(self, rel: str, new_rel: str) -> None:
        a, b = shlex.quote(self.abs(rel)), shlex.quote(self.abs(new_rel))
        out = self._sh(f"if [ ! -e {b} ] && mv -- {a} {b}; then echo VCOK; fi", 60)
        if "VCOK" not in out:
            raise OSError(f"Umbenennen von {rel} fehlgeschlagen")

    def purge_trash(self, days: int) -> int:
        base = posixpath.join(self.root, SYNC_DIR, "papierkorb")
        if days <= 0:
            return 0
        try:
            entries = self.backend.list_dir(base, quiet=True)
        except Exception:  # noqa: BLE001 – noch kein Papierkorb
            return 0
        limit = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        old = [posixpath.join(base, e["name"]) for e in entries
               if e.get("dir") and _DATE_DIR.match(e["name"]) and e["name"] < limit]
        if old:
            self.backend.delete(old)
        return len(old)
