# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Übertragungen lokal ↔ Server: Überspringen, Fortsetzen, parallele Kleindateien, Zeitschätzung.

Ohne Qt – die Jobs laufen im Hintergrund-Thread und melden Fortschritt über ``task.progress.emit``:

* ``("text", str)``                       – Statuszeile
* ``("plan", files, total_bytes, skipped)`` – was übertragen wird (nach dem Vergleich)
* ``("file", idx, count, name)``           – gerade begonnene Datei
* ``("bytes", done, total)``               – übertragene Bytes (inkl. fortgesetzter Teile)
* ``("resumed", n)``                       – n Bytes lagen schon da (zählen nicht zur Geschwindigkeit)

Regeln:
* „Nur neue und geänderte“: eine Datei wird übersprungen, wenn das Ziel gleich groß ist und nicht älter
  als die Quelle (2 s Toleranz für FAT/SMB). Zeitstempel werden beim Übertragen übernommen, damit der
  Vergleich beim nächsten Mal genau passt.
* Fortsetzen: angefangene Dateien bleiben ab ``RESUME_MIN`` als versteckte Teildatei liegen. Ihr Name
  enthält einen Schlüssel aus Pfad, Größe und Änderungszeit der Quelle – ändert sich die Quelle, wird
  nicht fortgesetzt, sondern neu begonnen.
* Kleine Dateien (< ``SMALL_FILE``) laufen zu ``PARALLEL`` gleichzeitig, große nacheinander: parallele
  große Dateien würden eine Festplatte (NAS mit HDD) nur zum Springen zwingen.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from .i18n import tr, tr_msg

RESUME_MIN = 8 * 1024 * 1024        # kleinere Reste lohnen das Liegenlassen nicht
SMALL_FILE = 16 * 1024 * 1024
PARALLEL = 3
MTIME_SLACK = 2.0
RECONNECT_WAITS = (3, 10, 30)       # Sekunden vor dem 1./2./3. Neuverbinden nach einem Verbindungsabbruch


class MoveError(Exception):
    """Datei ist am Ziel, nur das Löschen der Quelle hat nicht geklappt – nicht erneut übertragen."""


def _connectionish(exc: BaseException) -> bool:
    """Sieht nach Verbindungsproblem aus (nicht nach „Datei fehlt“ oder „keine Rechte“)?"""
    if isinstance(exc, MoveError):
        return False
    if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
        return False
    if isinstance(exc, (EOFError, ConnectionError, TimeoutError, OSError)):
        return True
    names = {c.__name__ for c in type(exc).__mro__}
    if names & {"SSHException", "ChannelException", "SshError"}:
        return True
    return "Verbindung" in str(exc) or "connection" in str(exc).lower()


def resume_key(source: str, size: int, mtime: float) -> str:
    raw = f"{source}|{int(size)}|{int(mtime or 0)}".encode("utf-8", "surrogateescape")
    return hashlib.sha256(raw).hexdigest()[:16]


def remote_part_name(remote: str, key: str) -> str:
    return posixpath.join(posixpath.dirname(remote), f".{posixpath.basename(remote)}.vcpart-{key}")


def local_part_name(local: Path, key: str) -> Path:
    return local.with_name(f"{local.name}.{key}.vanguard-part")


def should_skip(src_size: int, src_mtime: float | None, dst_size: int | None, dst_mtime: float | None) -> bool:
    if dst_size is None or dst_mtime is None or src_mtime is None:
        return False
    return int(dst_size) == int(src_size) and float(dst_mtime) >= float(src_mtime) - MTIME_SLACK


def fmt_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        m, s = divmod(s, 60)
        return f"{m} min {s:02d} s" if m < 10 else f"{m} min"
    h, rest = divmod(s, 3600)
    return f"{h} h {rest // 60:02d} min"


# ============================================================================ gemeinsamer Ablauf
class _Progress:
    def __init__(self, task, total: int):
        self.task, self.total = task, total
        self.done = 0
        self.started = 0
        self.lock = threading.Lock()

    def on_bytes(self, n: int, counted: bool = True) -> None:
        with self.lock:
            self.done += n
            done = self.done
        if not counted:
            self.task.progress.emit(("resumed", n))
        self.task.progress.emit(("bytes", done, self.total))

    def begin(self, count: int, name: str) -> None:
        with self.lock:
            self.started += 1
            idx = self.started
        self.task.progress.emit(("file", idx, count, name))


def _run(files: list, task, total: int, transfer_one, batch_ctx, backend=None) -> tuple[list[str], int]:
    """Kleine Dateien parallel, große nacheinander. Gibt (Fehler, Anzahl fortgesetzt) zurück.

    Reißt die Verbindung ab, wird bis zu dreimal neu verbunden und die Datei wiederholt (dank Teildateien
    ohne Verlust). Klappt das nicht, hören ALLE Stränge sofort auf – statt jede restliche Datei einzeln
    scheitern zu lassen."""
    prog = _Progress(task, total)
    errors: list[str] = []
    resumed = [0]
    lock = threading.Lock()
    stop = threading.Event()
    reconnect_lock = threading.Lock()
    generation = [0]                       # zählt erfolgreiche Neuverbindungen
    count = len(files)

    def stopped() -> bool:
        return task.cancelled() or stop.is_set()

    def lost() -> bool:
        check = getattr(backend, "connection_alive", None)
        return check is not None and not check()

    def reconnect(seen_gen: int) -> bool:
        """True = Verbindung steht wieder. Nur ein Strang verbindet, die anderen warten darauf."""
        with reconnect_lock:
            if generation[0] != seen_gen and not lost():
                return True                # ein anderer Strang hat schon neu verbunden
            for attempt, wait in enumerate(RECONNECT_WAITS, 1):
                task.progress.emit(("text", tr("⚠️ Verbindung verloren – neuer Versuch {0}/"
                                               "{1} in {2} s …", attempt, len(RECONNECT_WAITS), wait)))
                end = time.monotonic() + wait
                while time.monotonic() < end:
                    if stopped():
                        return False
                    time.sleep(0.2)
                try:
                    backend.reconnect()
                    generation[0] += 1
                    task.progress.emit(("text", tr("✔ Wieder verbunden – mache weiter …")))
                    return True
                except Exception as exc:  # noqa: BLE001
                    last = exc
            with lock:
                errors.append(tr("Verbindung verloren und Neuverbinden fehlgeschlagen ({0}). "
                                 "Übertragung angehalten – nach dem Verbinden mit „Nur neue und geänderte“ "
                                 "geht es dort weiter.", last))
            stop.set()
            return False

    def one(item) -> None:
        if stopped():
            return
        prog.begin(count, item["label"])
        for attempt in range(len(RECONNECT_WAITS) + 1):
            gen = generation[0]
            try:
                if transfer_one(item, prog.on_bytes, stopped):
                    with lock:
                        resumed[0] += 1
                return
            except Exception as exc:  # noqa: BLE001
                if stopped():
                    return
                if backend is not None and attempt < len(RECONNECT_WAITS) and _connectionish(exc):
                    if not lost():
                        time.sleep(0.5)        # paramiko merkt den Abbruch oft erst einen Moment später
                    if lost():
                        if reconnect(gen):
                            continue           # Datei erneut – eine Teildatei wird fortgesetzt
                        return
                    if attempt == 0:
                        continue               # nur die Sitzung war kaputt: einmal mit frischer Sitzung
                with lock:
                    errors.append(f"{item['label']}: {exc}")
                return

    small = [f for f in files if f["size"] < SMALL_FILE]
    large = [f for f in files if f["size"] >= SMALL_FILE]
    if len(small) > 1:
        local = threading.local()
        contexts: list = []

        def worker(item):
            if not hasattr(local, "ctx"):
                local.ctx = batch_ctx()
                local.ctx.__enter__()
                with lock:
                    contexts.append(local.ctx)
            one(item)

        try:
            with ThreadPoolExecutor(max_workers=PARALLEL, thread_name_prefix="vc-xfer") as pool:
                list(pool.map(worker, small))
        finally:
            for ctx in contexts:
                try:
                    ctx.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
    else:
        large = small + large
    with batch_ctx():
        for item in large:
            if stopped():
                break
            one(item)
    return errors, resumed[0]


def _batch(backend):
    return getattr(backend, "batch", None) or nullcontext


# ============================================================================ Hochladen
def upload_job(backend, items: list[Path], rdest: str, task, skip_same: bool = False, move: bool = False) -> dict:
    """move=True: jede lokale Datei wird gelöscht, sobald sie vollständig auf dem Server ist; danach leere
    Quellordner. Übersprungene (schon vorhandene) Dateien bleiben liegen."""
    task.progress.emit(("text", tr("Lese lokale Dateien …")))
    dirs, files = [], []
    for p in items:
        if p.is_dir():
            base = posixpath.join(rdest, p.name)
            dirs.append(base)
            for sub in sorted(p.rglob("*")):
                r = posixpath.join(base, sub.relative_to(p).as_posix())
                if sub.is_dir():
                    dirs.append(r)
                elif sub.is_file():
                    st = sub.stat()
                    files.append({"local": sub, "remote": r, "size": st.st_size, "mtime": st.st_mtime,
                                  "label": f"{p.name}/{sub.relative_to(p).as_posix()}"})
        elif p.is_file():
            st = p.stat()
            files.append({"local": p, "remote": posixpath.join(rdest, p.name), "size": st.st_size,
                          "mtime": st.st_mtime, "label": p.name})
    skipped = 0
    if skip_same and files:
        task.progress.emit(("text", tr("Vergleiche mit dem Ziel …")))
        index = remote_index(backend, rdest, [p.name for p in items if p.is_dir()])
        keep = []
        for f in files:
            dst = index.get(f["remote"])
            if dst and should_skip(f["size"], f["mtime"], dst[0], dst[1]):
                skipped += 1
            else:
                keep.append(f)
        files = keep
    total = sum(f["size"] for f in files)
    task.progress.emit(("plan", len(files), total, skipped))
    errors: list[str] = []
    for d in dirs:
        if task.cancelled():
            break
        try:
            backend.mkdir(d)
        except Exception as exc:  # noqa: BLE001
            errors.append(tr("Ordner {0}: {1}", d, exc))

    moved = [0]
    mlock = threading.Lock()

    def one(f, on_bytes, cancelled) -> bool:
        resumed = bool(backend.push_file(f["local"], f["remote"], on_bytes, cancelled, mtime=f["mtime"]))
        if move:
            try:
                os.remove(f["local"])
            except OSError as exc:
                raise MoveError(tr("übertragen, aber Quelle nicht gelöscht: {0}", exc)) from exc
            with mlock:
                moved[0] += 1
        return resumed

    errs, resumed = _run(files, task, total, one, _batch(backend), backend)
    if move:
        local_dirs = []
        for p in items:
            if p.is_dir():
                local_dirs += [d for d in p.rglob("*") if d.is_dir()] + [p]
        for d in sorted(local_dirs, key=lambda x: len(x.parts), reverse=True):
            try:
                d.rmdir()                  # nur leere Ordner – übersprungene Dateien halten ihren Ordner
            except OSError:
                pass
    return {"count": len(files), "skipped": skipped, "resumed": resumed, "errors": errors + errs,
            "cancelled": task.cancelled(), "moved": moved[0]}


def remote_index(backend, rdest: str, dir_names: list[str]) -> dict[str, tuple[int, float | None]]:
    """Pfad → (Größe, mtime) für alles, was im Ziel schon liegt."""
    index: dict[str, tuple[int, float | None]] = {}
    try:
        entries = backend.list_dir(rdest)
    except Exception:  # noqa: BLE001 – Ziel gibt es (noch) nicht
        return index
    present_dirs = set()
    for e in entries:
        full = posixpath.join(rdest, e["name"])
        if e.get("dir"):
            present_dirs.add(e["name"])
        else:
            index[full] = (e.get("size", -1), e.get("mtime"))
    for name in dir_names:
        if name not in present_dirs:
            continue
        try:
            found, _dirs = backend.scan(posixpath.join(rdest, name))
        except Exception:  # noqa: BLE001
            continue
        for f in found:
            index[f["full"]] = (f.get("size", -1), f.get("mtime"))
    return index


# ============================================================================ Herunterladen
def _bad_name(rel: str) -> str:
    """Namen kommen vom Server. Einer wie „..\\..\\x“ ist unter Linux erlaubt, unter Windows aber ein Weg aus dem
    Zielordner heraus. Rückgabe: Grund oder ''."""
    from .sync.engine import windows_name_problem
    from .sync.sides import unsafe_rel
    return unsafe_rel(rel) or (windows_name_problem(rel) if os.name == "nt" else "")


def download_job(backend, entries: list[dict], local_dir: Path, task, skip_same: bool = False,
                 move: bool = False) -> dict:
    """move=True: jede Server-Datei wird gelöscht, sobald sie vollständig hier ist; danach leere Ordner."""
    files, dirs = [], []
    remote_dirs: list[str] = []
    for e in entries:
        if e["dir"]:
            task.progress.emit(("text", tr("Lese Ordner {0} …", e['full'])))
            f, d = backend.scan(e["full"])
            files += f
            dirs += d
            parent = posixpath.dirname(e["full"].rstrip("/"))
            remote_dirs += [posixpath.join(parent, rel) for rel in d]
        else:
            files.append({"full": e["full"], "rel": e["name"], "size": e.get("size", 0), "mtime": e.get("mtime")})
    refused: list[str] = []
    for d in dirs:
        if why := _bad_name(d):
            refused.append(tr("Ordner {0}: {1}", d, tr("Name hier nicht möglich ({0}) – nicht übertragen", tr_msg(why))))
            continue
        (local_dir / d).mkdir(parents=True, exist_ok=True)
    skipped = 0
    plan = []
    for f in files:
        if why := _bad_name(f["rel"]):
            refused.append(f"{f['rel']}: " + tr("Name hier nicht möglich ({0}) – nicht übertragen", tr_msg(why)))
            continue
        target = local_dir / f["rel"]
        size = max(0, int(f.get("size") or 0))
        if skip_same:
            try:
                st = target.stat()
                if should_skip(size, f.get("mtime"), st.st_size, st.st_mtime):
                    skipped += 1
                    continue
            except OSError:
                pass
        plan.append({"remote": f["full"], "local": target, "size": size, "mtime": f.get("mtime"),
                     "label": f["rel"]})
    total = sum(f["size"] for f in plan)
    task.progress.emit(("plan", len(plan), total, skipped))

    moved = [0]
    mlock = threading.Lock()

    def one(f, on_bytes, cancelled) -> bool:
        resumed = bool(backend.pull_file(f["remote"], f["local"], on_bytes, cancelled,
                                         size=f["size"], mtime=f["mtime"]))
        if move:
            try:
                backend.remove_file(f["remote"])
            except Exception as exc:  # noqa: BLE001
                raise MoveError(tr("übertragen, aber auf dem Server nicht gelöscht: {0}", exc)) from exc
            with mlock:
                moved[0] += 1
        return resumed

    errors, resumed = _run(plan, task, total, one, _batch(backend), backend)
    errors = refused + errors
    if move and remote_dirs:
        try:
            backend.remove_empty_dirs(sorted(set(remote_dirs), key=lambda d: d.count("/"), reverse=True))
        except Exception as exc:  # noqa: BLE001
            errors.append(tr("Leere Ordner auf dem Server nicht entfernt: {0}", exc))
    return {"count": len(plan), "skipped": skipped, "resumed": resumed, "errors": errors,
            "cancelled": task.cancelled(), "moved": moved[0]}


# ============================================================================ Lokal endgültig löschen
def local_delete_problem(path: Path) -> str:
    """Sperre für offensichtlich fatale Ziele (Laufwerkswurzel, Benutzerordner)."""
    p = Path(path).resolve()
    if p == Path(p.anchor) or str(p) == p.anchor:
        return tr("{0} ist eine Laufwerkswurzel – wird nicht gelöscht.", p)
    if p == Path.home().resolve():
        return tr("{0} ist dein Benutzerordner – wird nicht gelöscht.", p)
    return ""


def delete_local_job(paths: list[str], task) -> dict:
    """Endgültig löschen (für Laufwerke ohne Papierkorb, z. B. USB-Platten). Schreibgeschützte Dateien
    werden vorher beschreibbar gemacht. Gibt gelöschte Dateien und Fehler zurück."""
    import shutil
    import stat as _stat

    errors: list[str] = []
    done = [0]
    last = [0.0]

    def tick(name: str) -> None:
        done[0] += 1
        now = time.monotonic()
        if now - last[0] > 0.2:
            last[0] = now
            task.progress.emit(("text", tr("Lösche … {0} Dateien · {1}", done[0], name)))

    def on_error(func, p, exc_info=None):
        try:
            os.chmod(p, _stat.S_IWRITE | _stat.S_IREAD)      # Windows: Schreibschutz-Attribut
            func(p)
        except OSError as exc:
            errors.append(f"{p}: {exc}")

    for raw in paths:
        if task.cancelled():
            break
        p = Path(raw)
        if problem := local_delete_problem(p):
            errors.append(problem)
            continue
        try:
            if p.is_dir() and not p.is_symlink():
                for cur, _dirs, files in os.walk(p, topdown=False):
                    if task.cancelled():
                        break
                    for f in files:
                        fp = os.path.join(cur, f)
                        try:
                            os.remove(fp)
                        except OSError:
                            on_error(os.remove, fp)
                        tick(f)
                    try:
                        os.rmdir(cur)
                    except OSError:
                        on_error(os.rmdir, cur)
                if p.exists() and not task.cancelled():
                    shutil.rmtree(p, onerror=on_error)
            else:
                try:
                    os.remove(p)
                except OSError:
                    on_error(os.remove, str(p))
                tick(p.name)
        except OSError as exc:
            errors.append(f"{p}: {exc}")
    return {"files": done[0], "errors": errors, "cancelled": task.cancelled()}
