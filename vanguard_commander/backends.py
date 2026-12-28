# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Zwei Wege zum Server mit gleicher Schnittstelle:

* DaemonBackend – über den Vanguard-Daemon (läuft als root, signiert, schnell)
* SshBackend    – nur SSH/SFTP als angemeldeter Benutzer (Fallback ohne Docker); root-Befehle per sudo

Alle Methoden blockieren und laufen in Hintergrund-Threads der Oberfläche.
"""

from __future__ import annotations

import io
import os
import posixpath
import shlex
import socket
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .i18n import tr
from . import protocol
from .transfer import RESUME_MIN, local_part_name, remote_part_name, resume_key
from .protocol import DaemonError, build_request, check_signed, parse_frame, recv_exact, recv_signed, send_frame

OnBytes = Callable[..., None]   # on_bytes(n, counted=True); counted=False: lag schon da (Fortsetzen)
OnData = Callable[[bytes], None]
Cancelled = Callable[[], bool]

# Höchstzahl gleichzeitig offener SFTP-Leseanfragen (je 32 KiB) beim Herunterladen.
PREFETCH_REQUESTS = 256


def _quiet_prefetch_errors() -> None:
    """Nach einem Abbruch kappen wir den SFTP-Kanal hart. paramikos Vorauslese-Thread will dann noch eine
    Leseanfrage schicken und stirbt mit „Socket is closed“ – gewollt und harmlos, aber als Traceback auf der
    Konsole beunruhigend. Genau diesen einen Fall nicht ausgeben, alles andere unverändert."""
    previous = threading.excepthook

    def hook(args):
        tb = args.exc_traceback
        while tb is not None and tb.tb_next is not None:
            if tb.tb_frame.f_code.co_name == "_prefetch_thread":
                break
            tb = tb.tb_next
        in_prefetch = tb is not None and tb.tb_frame.f_code.co_name == "_prefetch_thread"
        if in_prefetch and isinstance(args.exc_value, (OSError, EOFError)):
            return
        previous(args)

    threading.excepthook = hook


_quiet_prefetch_errors()


def _close_sftp(sftp, fh=None, hard: bool = False) -> None:
    """SFTP-Sitzung schließen. hard=True (Abbruch/Fehler): Kanal sofort kappen, statt auf
    ausstehende Antworten des Servers zu warten – sonst hängt der Abbruch."""
    if hard:
        try:
            sftp.get_channel().close()
        except Exception:  # noqa: BLE001
            pass
        # paramikos Vorauslese-Thread wartet sonst ewig auf Antworten, die nie mehr kommen.
        extents = getattr(fh, "_prefetch_extents", None)
        if isinstance(extents, dict):
            extents.clear()
    if fh is not None:
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        sftp.close()
    except Exception:  # noqa: BLE001
        pass


@dataclass
class ExecResult:
    rc: int
    out: str
    err: str
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def text(self) -> str:
        parts = []
        if self.out.strip():
            parts.append(self.out.rstrip("\n"))
        if self.err.strip():
            parts.append(self.err.rstrip("\n"))
        if self.truncated:
            parts.append(tr("[Ausgabe gekürzt]"))
        if self.rc not in (0,):
            parts.append(tr("[Rückgabewert {0}]", self.rc))
        return "\n".join(parts) if parts else tr("(keine Ausgabe)")


def _rmdir_empty(backend, paths: list[str]) -> None:
    """Nur LEERE Ordner entfernen (rmdir verweigert alles andere) – tiefste zuerst, in Häppchen."""
    paths = [p for p in paths if p and not protocol.delete_problem(p)]
    for i in range(0, len(paths), 200):
        chunk = " ".join(shlex.quote(p) for p in paths[i:i + 200])
        backend.exec(f"rmdir -- {chunk} 2>/dev/null; true", timeout=120)


class _Changed(Exception):
    """Quelle hat sich seit der Teildatei geändert – ohne Fortsetzen neu beginnen."""


class BackendError(Exception):
    pass


class _BadSum(DaemonError):
    pass


class _Stop(Exception):
    """Interner Abbruch der Live-Ausgabe."""


def _no(*_a) -> bool:
    return False


RENAME_SCRIPT = ("if [ -e {dst} ] || [ -L {dst} ]; then echo \"$(basename {dst}) existiert bereits.\" >&2; exit 1; fi; "
                 "mv -T -- {src} {dst}")


def check_rename(src: str, dst: str) -> None:
    for p in (src, dst):
        if problem := protocol.write_problem(p):
            raise BackendError(problem)
    if problem := protocol.delete_problem(src):  # Systemordner nicht wegbenennen
        raise BackendError(problem.replace(tr("gelöscht"), tr("umbenannt")))


# =============================================================================== Daemon
class DaemonBackend:
    kind = "daemon"
    is_root = True

    def __init__(self, conn, port: int, secret: bytes):
        self.conn = conn
        self.port = int(port)
        self.secret = secret
        self.info: dict = {}

    @property
    def label(self) -> str:
        v = self.info.get("version", "?")
        return f"Daemon v{v} (root)"

    def _channel(self, timeout: float):
        ch = self.conn.open_daemon_channel(self.port)
        ch.settimeout(timeout)
        return ch

    def _call(self, action: str, params: dict, wait: float = 60) -> dict:
        hdr = build_request(self.secret, action, **params)
        ch = self._channel(wait)
        try:
            send_frame(ch, hdr)
            return recv_signed(ch, self.secret, hdr["nonce"])
        except (OSError, EOFError) as exc:
            raise DaemonError(tr("Daemon-Verbindung: {0}", exc or tr('Zeitüberschreitung'))) from exc
        finally:
            ch.close()

    def ping(self) -> dict:
        self.info = self._call("PING", {}, wait=10)
        return self.info

    def exec(self, cmd: str, timeout: int = 600, as_root: bool = False, sudo_password: str = "",
             cwd: str | None = None, quiet: bool = False) -> ExecResult:
        params = {"command": cmd, "timeout": int(timeout)}
        if cwd:
            params["cwd"] = cwd
        if quiet:
            params["quiet"] = True  # Hintergrundabfragen nicht ins Daemon-Protokoll schreiben
        p = self._call("EXEC", params, wait=timeout + 30)
        return ExecResult(int(p.get("rc", -1)), p.get("stdout", ""), p.get("stderr", ""), bool(p.get("truncated")))

    def list_dir(self, path: str, quiet: bool = False) -> list[dict]:
        params = {"path": path}
        if quiet:
            params["quiet"] = True      # automatisches Nachsehen nicht ins Daemon-Protokoll schreiben
        return self._call("LIST", params, wait=60)["entries"]

    def scan(self, path: str) -> tuple[list[dict], list[str]]:
        p = self._call("SCAN", {"path": path}, wait=300)
        return p["files"], p["dirs"]

    def scan_tree(self, path: str) -> tuple[list[dict], list[str]]:
        """Für den Sync: (Dateien, nicht lesbare Pfade)."""
        p = self._call("SCAN", {"path": path}, wait=300)
        return p["files"], list(p.get("unreadable") or [])

    def mkdir(self, path: str) -> None:
        self._call("MKDIR", {"path": path})

    def delete(self, paths: list[str]) -> None:
        for p in paths:
            if problem := protocol.delete_problem(p):
                raise BackendError(problem)
        self._call("DELETE", {"paths": paths}, wait=600)

    def stream(self, cmd: str, on_data: OnData, cancelled: Cancelled, as_root: bool = False,
               sudo_password: str = "", cwd: str | None = None) -> int | None:
        """Fortlaufende Ausgabe. Gibt den Rückgabewert zurück oder None, wenn abgebrochen."""
        params = {"command": cmd}
        if cwd:
            params["cwd"] = cwd
        hdr = build_request(self.secret, "STREAM", **params)
        ch = self._channel(30)
        try:
            send_frame(ch, hdr)
            recv_signed(ch, self.secret, hdr["nonce"])  # READY
            ch.settimeout(0.4)
            buf = bytearray()

            def need(n: int) -> bytes:
                while len(buf) < n:
                    if cancelled():
                        raise _Stop()
                    try:
                        chunk = ch.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        raise DaemonError(tr("Live-Ausgabe: Verbindung getrennt."))
                    buf.extend(chunk)
                out = bytes(buf[:n])
                del buf[:n]
                return out

            while True:
                size = int.from_bytes(need(4), "big")
                if size == 0:
                    break
                on_data(need(size))
            trailer = check_signed(parse_frame(need(int.from_bytes(need(4), "big"))), self.secret, hdr["nonce"])
            return int(trailer.get("rc", -1))
        except _Stop:
            return None
        finally:
            ch.close()

    def rename(self, src: str, dst: str) -> None:
        check_rename(src, dst)
        res = self.exec(RENAME_SCRIPT.format(src=shlex.quote(src), dst=shlex.quote(dst)), timeout=120)
        if not res.ok:
            raise BackendError(res.err.strip() or res.text())

    # --- Übertragung ---------------------------------------------------------------
    def _push_stream(self, reader: io.BufferedIOBase, size: int, sha: str, remote: str,
                     on_bytes: OnBytes, cancelled: Cancelled) -> None:
        if problem := protocol.write_problem(remote):
            raise BackendError(problem)
        hdr = build_request(self.secret, "PUSH", path=remote, size=size, sha256=sha)
        ch = self._channel(120)
        try:
            send_frame(ch, hdr)
            recv_signed(ch, self.secret, hdr["nonce"])  # READY
            left = size
            while left > 0:
                if cancelled():
                    raise DaemonError(tr("Abgebrochen."))
                chunk = reader.read(min(protocol.CHUNK, left))
                if not chunk:
                    raise DaemonError(tr("Lokale Datei wurde während des Uploads kürzer."))
                ch.sendall(chunk)
                left -= len(chunk)
                on_bytes(len(chunk))
            recv_signed(ch, self.secret, hdr["nonce"])
        finally:
            ch.close()

    def connection_alive(self) -> bool:
        alive = getattr(self.conn, "is_alive", None)
        return True if alive is None else bool(alive())

    def reconnect(self) -> None:
        self.conn.reconnect()

    def remove_file(self, path: str) -> None:
        if problem := protocol.delete_problem(path):
            raise BackendError(problem)
        self._call("DELETE", {"paths": [path]}, wait=120)

    def remove_empty_dirs(self, paths: list[str]) -> None:
        _rmdir_empty(self, paths)

    @property
    def can_resume(self) -> bool:
        return "resume" in (self.info.get("features") or [])

    def push_file(self, local: Path, remote: str, on_bytes: OnBytes = lambda n, counted=True: None,
                  cancelled: Cancelled = _no, mtime: float | None = None) -> bool:
        """Lädt hoch. Gibt True zurück, wenn eine angefangene Übertragung fortgesetzt wurde."""
        if not self.can_resume:
            sha = protocol.sha256_file(local, cancelled)
            with open(local, "rb") as fh:
                self._push_stream(fh, os.path.getsize(local), sha, remote, on_bytes, cancelled)
            return False
        import hashlib
        if problem := protocol.write_problem(remote):
            raise BackendError(problem)
        st = os.stat(local)
        size = st.st_size
        params = {"path": remote, "size": size, "resume_key": resume_key(str(local), size, st.st_mtime)}
        if mtime:
            params["mtime"] = int(mtime)
        hdr = build_request(self.secret, "PUSH", **params)
        ch = self._channel(120)
        try:
            send_frame(ch, hdr)
            ready = recv_signed(ch, self.secret, hdr["nonce"])
            offset = int(ready.get("offset", 0) or 0)
            if offset:
                on_bytes(offset, False)
            h = hashlib.sha256()
            with open(local, "rb") as fh:
                fh.seek(offset)
                left = size - offset
                while left > 0:
                    if cancelled():
                        raise DaemonError(tr("Abgebrochen."))
                    chunk = fh.read(min(protocol.CHUNK, left))
                    if not chunk:
                        raise DaemonError(tr("Lokale Datei wurde während des Uploads kürzer."))
                    ch.sendall(chunk)
                    h.update(chunk)
                    left -= len(chunk)
                    on_bytes(len(chunk))
            ch.sendall(h.hexdigest().encode("ascii"))
            recv_signed(ch, self.secret, hdr["nonce"])
            return offset > 0
        finally:
            ch.close()

    def push_bytes(self, data: bytes, remote: str) -> None:
        import hashlib
        self._push_stream(io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest(), remote, lambda n: None, _no)

    def _pull_stream(self, remote: str, writer, on_bytes: OnBytes, cancelled: Cancelled, limit: int = 0,
                     offset: int = 0, expect: tuple | None = None) -> dict:
        import hashlib
        params = {"path": remote}
        if offset:
            params["offset"] = int(offset)
        hdr = build_request(self.secret, "PULL", **params)
        ch = self._channel(120)
        try:
            send_frame(ch, hdr)
            meta = recv_signed(ch, self.secret, hdr["nonce"])
            size = int(meta["size"])
            if limit and size > limit:
                raise BackendError(tr("Datei ist zu groß für den Editor ({0} MB).", size // 1024 // 1024))
            got = int(meta.get("offset", 0) or 0)
            if offset and (got != offset or (expect and (size, int(meta.get("mtime", -1))) != expect)):
                raise _Changed()               # Datei auf dem Server hat sich geändert → neu beginnen
            if got:
                on_bytes(got, False)
            h = hashlib.sha256()
            left = size - got
            while left > 0:
                if cancelled():
                    raise DaemonError(tr("Abgebrochen."))
                chunk = recv_exact(ch, min(protocol.CHUNK, left))
                writer.write(chunk)
                h.update(chunk)
                left -= len(chunk)
                on_bytes(len(chunk))
            trailer = recv_signed(ch, self.secret, hdr["nonce"])
            if trailer.get("sha256") != h.hexdigest() or not trailer.get("complete", True):
                raise _BadSum(tr("Prüfsumme falsch – {0} wurde während der Übertragung verändert.", remote))
            return meta
        finally:
            ch.close()

    def pull_file(self, remote: str, local: Path, on_bytes: OnBytes = lambda n, counted=True: None,
                  cancelled: Cancelled = _no, size: int | None = None, mtime: float | None = None) -> bool:
        """Lädt herunter. Mit bekannter Größe/Zeit wird eine abgebrochene Datei fortgesetzt (Rückgabe True)."""
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        resumable = self.can_resume and size is not None and mtime is not None
        part = local_part_name(local, resume_key(remote, size, mtime)) if resumable \
            else local.with_name(local.name + ".vanguard-part")
        offset = part.stat().st_size if resumable and part.exists() else 0
        if size is not None and offset > size:
            offset = 0
        ok = False
        try:
            try:
                with open(part, "r+b" if offset else "wb") as fh:
                    fh.seek(offset)
                    fh.truncate()
                    meta = self._pull_stream(remote, fh, on_bytes, cancelled, offset=offset,
                                             expect=(int(size), int(mtime)) if resumable else None)
            except _Changed:
                part.unlink(missing_ok=True)
                return self.pull_file(remote, local, on_bytes, cancelled)
            os.replace(part, local)
            ok = True
            mt = meta.get("mtime") or mtime
            if mt:
                try:
                    os.utime(local, (float(mt), float(mt)))
                except OSError:
                    pass
            return offset > 0
        except _BadSum:
            part.unlink(missing_ok=True)
            raise
        finally:
            if not ok and part.exists() and (not resumable or part.stat().st_size < RESUME_MIN):
                part.unlink(missing_ok=True)

    def read_range(self, remote: str, offset: int, length: int, cancelled: Cancelled = _no) -> bytes:
        """Ausschnitt einer Datei (Bildvorschau). Über tail/head, damit wirklich nur dieses Stück durch die Leitung geht."""
        out = bytearray()
        rc = self.stream(f"tail -c +{int(offset) + 1} -- {shlex.quote(remote)} 2>/dev/null | head -c {int(length)}",
                         out.extend, cancelled)
        if rc is None:
            raise BackendError(tr("Abgebrochen."))
        return bytes(out[:length])

    def pull_bytes(self, remote: str, limit: int = 5 * 1024 * 1024) -> bytes:
        buf = io.BytesIO()
        self._pull_stream(remote, buf, lambda n, counted=True: None, _no, limit)
        return buf.getvalue()


# =============================================================================== SSH
class SshBackend:
    kind = "ssh"

    def __init__(self, conn, reason: str = ""):
        self.conn = conn
        self.reason = reason
        self.user = conn.profile.get("ssh_user", "")
        self.is_root = self.user == "root"
        self._tls = threading.local()

    def connection_alive(self) -> bool:
        alive = getattr(self.conn, "is_alive", None)
        return True if alive is None else bool(alive())

    def reconnect(self) -> None:
        self.conn.reconnect()

    def remove_file(self, path: str) -> None:
        if problem := protocol.delete_problem(path):
            raise BackendError(problem)
        sftp, owned = self._xfer_sftp()
        try:
            sftp.remove(path)
        finally:
            if owned:
                _close_sftp(sftp)

    def remove_empty_dirs(self, paths: list[str]) -> None:
        _rmdir_empty(self, paths)

    # --- Sammelsitzung: viele Dateien über EINE SFTP-Sitzung je Thread (spart den Aufbau pro Datei) ------
    def batch(self):
        return _SftpBatch(self)

    def _xfer_sftp(self):
        """(sftp, gehört_dem_Aufrufer). Innerhalb von batch() wird die Sitzung wiederverwendet –
        ist sie tot (z. B. nach einem Neuverbinden), wird für diesen Thread eine neue geöffnet."""
        tls = getattr(self, "_tls", None)
        batch = getattr(tls, "batch", None) if tls is not None else None
        if batch is None:
            return self.conn.open_sftp(), True
        sftp = batch.sftp
        if sftp is not None:
            try:
                ch = sftp.get_channel()
                dead = ch.closed or not ch.get_transport().is_active()
            except Exception:  # noqa: BLE001
                dead = True
            if dead:
                _close_sftp(sftp, hard=True)
                sftp = None
        if sftp is None:
            sftp = batch.sftp = self.conn.open_sftp()
        return sftp, False

    def _drop_batch_sftp(self, sftp) -> None:
        tls = getattr(self, "_tls", None)
        batch = getattr(tls, "batch", None) if tls is not None else None
        if batch is not None and batch.sftp is sftp:
            batch.sftp = None

    @property
    def label(self) -> str:
        return tr("Nur SSH ({0})", self.user)

    def exec(self, cmd: str, timeout: int = 600, as_root: bool = False, sudo_password: str = "",
             cwd: str | None = None, quiet: bool = False) -> ExecResult:
        if cwd:
            cmd = f"cd {shlex.quote(cwd)} && {cmd}"
        stdin = None
        if as_root and not self.is_root:
            if sudo_password:
                cmd = f"sudo -S -p '' bash -c {shlex.quote(cmd)}"
                stdin = (sudo_password + "\n").encode()
            else:
                cmd = f"sudo -n bash -c {shlex.quote(cmd)}"
        rc, out, err = self.conn.exec(cmd, timeout=timeout, stdin_data=stdin)
        if as_root and rc != 0 and ("a password is required" in err or "incorrect password" in err):
            err += tr("\n[Vanguard] sudo-Passwort fehlt oder ist falsch (Einstellungen → Tresor).")
        return ExecResult(rc, out, err)

    def stream(self, cmd: str, on_data: OnData, cancelled: Cancelled, as_root: bool = False,
               sudo_password: str = "", cwd: str | None = None) -> int | None:
        if cwd:
            cmd = f"cd {shlex.quote(cwd)} && {cmd}"
        if as_root and not self.is_root:
            cmd = f"sudo -S -p '' sh -c {shlex.quote(cmd)}" if sudo_password else f"sudo -n sh -c {shlex.quote(cmd)}"
        chan = self.conn.transport.open_session(timeout=15)
        try:
            chan.set_combine_stderr(True)
            chan.exec_command(cmd)
            if as_root and not self.is_root and sudo_password:
                chan.sendall((sudo_password + "\n").encode())
            chan.settimeout(0.4)
            while True:
                if cancelled():
                    return None
                try:
                    data = chan.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    break
                on_data(data)
            return chan.recv_exit_status()
        finally:
            chan.close()

    def list_dir(self, path: str, quiet: bool = False) -> list[dict]:
        sftp = self.conn.open_sftp()
        try:
            entries = []
            for a in sftp.listdir_attr(path):
                mode = a.st_mode or 0
                is_link = stat.S_ISLNK(mode)
                is_dir = stat.S_ISDIR(mode)
                target = ""
                full = posixpath.join(path, a.filename)
                if is_link:
                    try:
                        target = sftp.readlink(full) or ""
                        is_dir = stat.S_ISDIR(sftp.stat(full).st_mode or 0)
                    except OSError:
                        pass
                parts = (a.longname or "").split()
                owner = f"{parts[2]}:{parts[3]}" if len(parts) >= 4 else f"{a.st_uid}:{a.st_gid}"
                entries.append({
                    "name": a.filename, "dir": is_dir, "link": is_link, "target": target,
                    "size": a.st_size or 0, "mtime": int(a.st_mtime or 0),
                    "mode": stat.filemode(mode), "owner": owner,
                })
            return entries
        except PermissionError as exc:
            raise BackendError(tr("Keine Leserechte für {0} (im SSH-Modus läuft alles als {1}).", path, self.user)) from exc
        finally:
            sftp.close()

    # Alles auf einmal auflisten: SFTP braucht je Ordner mehrere Wege durchs Netz (Hunderte Ordner = viele
    # Sekunden), ein einziger find-Aufruf erledigt das auf dem Server. \0 trennt, damit jeder Name geht.
    _FIND = ("LC_ALL=C; export LC_ALL; p={p}; if find / -maxdepth 0 -printf '' >/dev/null 2>&1; then "
             "find -H \"$p\" \\( -type f -o -type d \\) -printf '%y %s %T@ %p\\0' 2>/dev/null; else exit 97; fi")

    def _find_scan(self, path: str) -> tuple[list[dict], list[str]] | None:
        """(Dateien, Ordner) über einen find-Aufruf – oder None, wenn das nicht vollständig klappt (kein GNU find
        wie auf manchen NAS, unlesbare Ordner, seltsame Namen): dann übernimmt der SFTP-Weg."""
        run = getattr(self.conn, "exec", None)
        if run is None:
            return None
        try:
            rc, out, _err = run(self._FIND.replace("{p}", shlex.quote(path)), timeout=300)
        except Exception:  # noqa: BLE001
            return None
        if rc != 0 or not out.endswith("\0") or "\ufffd" in out:
            return None
        base = posixpath.basename(path.rstrip("/")) or "root"
        prefix = path.rstrip("/") + "/"
        files, dirs = [], [base]
        for rec in out[:-1].split("\0"):
            parts = rec.split(" ", 3)
            if len(parts) != 4 or not parts[1].isdigit():
                return None
            kind, size, mtime, full = parts
            if full.rstrip("/") == path.rstrip("/"):
                continue
            if not full.startswith(prefix):
                return None
            rel = f"{base}/{full[len(prefix):]}"
            if kind == "d":
                dirs.append(rel)
            else:                                     # ganze Sekunden abgerundet – genau wie SFTP
                sec = mtime.split(".", 1)
                t = int(sec[0] or 0) - (1 if mtime.startswith("-") and len(sec) > 1 and sec[1].strip("0") else 0)
                files.append({"full": full, "rel": rel, "size": int(size), "mtime": t})
        return files, dirs

    def scan(self, path: str) -> tuple[list[dict], list[str]]:
        got = self._find_scan(path)
        if got is not None:
            return got
        files, dirs, _bad = self._sftp_scan(path, strict=True)
        return files, dirs

    def scan_tree(self, path: str) -> tuple[list[dict], list[str]]:
        """Für den Sync: (Dateien, nicht lesbare Pfade)."""
        got = self._find_scan(path)
        if got is not None:
            return got[0], []
        files, _dirs, bad = self._sftp_scan(path, strict=False)
        return files, bad

    def _sftp_scan(self, path: str, strict: bool) -> tuple[list[dict], list[str], list[str]]:
        sftp = self.conn.open_sftp()
        bad: list[str] = []
        try:
            base = posixpath.basename(path.rstrip("/")) or "root"
            files, dirs = [], [base]
            stack = [(path, base)]
            while stack:
                cur, rel = stack.pop()
                try:
                    entries = sftp.listdir_attr(cur)
                except FileNotFoundError:
                    if strict or cur == path:
                        raise
                    continue                          # gerade gelöscht
                except PermissionError:
                    if strict or cur == path:
                        raise
                    bad.append(cur)
                    continue
                for a in entries:
                    mode = a.st_mode or 0
                    full, r = posixpath.join(cur, a.filename), f"{rel}/{a.filename}"
                    if stat.S_ISDIR(mode):
                        dirs.append(r)
                        stack.append((full, r))
                    elif stat.S_ISREG(mode):
                        files.append({"full": full, "rel": r, "size": a.st_size or 0, "mtime": int(a.st_mtime or 0)})
            return files, dirs, bad
        finally:
            sftp.close()

    def mkdir(self, path: str) -> None:
        sftp = self.conn.open_sftp()
        try:
            missing, cur = [], path
            while cur not in ("", "/"):
                try:
                    sftp.stat(cur)
                    break
                except FileNotFoundError:
                    missing.append(cur)
                    cur = posixpath.dirname(cur)
            for d in reversed(missing):
                sftp.mkdir(d, 0o755)
        finally:
            sftp.close()

    def delete(self, paths: list[str]) -> None:
        for p in paths:
            if problem := protocol.delete_problem(p):
                raise BackendError(problem)
        res = self.exec("rm -rf -- " + " ".join(shlex.quote(p) for p in paths), timeout=600)
        if not res.ok:
            raise BackendError(res.text())

    def rename(self, src: str, dst: str) -> None:
        check_rename(src, dst)
        sftp = self.conn.open_sftp()
        try:
            try:
                sftp.lstat(dst)
                raise BackendError(tr("{0} existiert bereits.", posixpath.basename(dst)))
            except FileNotFoundError:
                pass
            sftp.posix_rename(src, dst)
        except PermissionError as exc:
            raise BackendError(tr("Keine Schreibrechte (im SSH-Modus läuft alles als {0}).", self.user)) from exc
        finally:
            sftp.close()

    def _push_reader(self, reader, remote: str, on_bytes: OnBytes, cancelled: Cancelled) -> None:
        if problem := protocol.write_problem(remote):
            raise BackendError(problem)
        sftp = self.conn.open_sftp()
        tmp = posixpath.join(posixpath.dirname(remote), f".vanguard-up-{os.urandom(4).hex()}")
        try:
            try:
                old_mode = stat.S_IMODE(sftp.stat(remote).st_mode or 0o644)
            except FileNotFoundError:
                old_mode = 0o644
            fh = sftp.open(tmp, "wb")
            fh.set_pipelined(True)
            try:
                while True:
                    if cancelled():
                        raise BackendError(tr("Abgebrochen."))
                    chunk = reader.read(protocol.CHUNK)
                    if not chunk:
                        break
                    fh.write(chunk)
                    on_bytes(len(chunk))
                fh.close()
            except BaseException:
                # Abbruch/Fehler: nicht auf die Bestätigung aller ausstehenden Schreibpakete warten,
                # sondern den Kanal kappen und die Reste über eine frische Sitzung entfernen.
                _close_sftp(sftp, fh, hard=True)
                self._remove_quietly(tmp)
                tmp = ""
                raise
            sftp.chmod(tmp, old_mode)
            sftp.posix_rename(tmp, remote)
            tmp = ""
        finally:
            if tmp:
                try:
                    sftp.remove(tmp)
                except OSError:
                    pass
            _close_sftp(sftp)

    def _remove_quietly(self, path: str) -> None:
        try:
            sftp = self.conn.open_sftp()
        except Exception:  # noqa: BLE001
            return
        try:
            sftp.remove(path)
        except Exception:  # noqa: BLE001
            pass
        finally:
            _close_sftp(sftp)

    def push_file(self, local: Path, remote: str, on_bytes: OnBytes = lambda n, counted=True: None,
                  cancelled: Cancelled = _no, mtime: float | None = None) -> bool:
        """Hochladen über eine Teildatei .<name>.vcpart-<key>. Nach einem Abbruch geht es dort weiter.
        Gibt True zurück, wenn fortgesetzt wurde."""
        if problem := protocol.write_problem(remote):
            raise BackendError(problem)
        st = os.stat(local)
        size = st.st_size
        part = remote_part_name(remote, resume_key(str(local), size, st.st_mtime))
        sftp, owned = self._xfer_sftp()
        fh = None
        ok = False
        written = 0
        try:
            try:
                old_mode = stat.S_IMODE(sftp.stat(remote).st_mode or 0o644)
            except FileNotFoundError:
                old_mode = 0o644
            try:
                offset = int(sftp.stat(part).st_size or 0)
            except (FileNotFoundError, OSError):
                offset = 0
            if offset > size:
                offset = 0
            fh = sftp.open(part, "r+b" if offset else "wb")
            if offset:
                fh.seek(offset)
                on_bytes(offset, False)
            fh.set_pipelined(True)
            written = offset
            with open(local, "rb") as src:
                src.seek(offset)
                while True:
                    if cancelled():
                        raise BackendError(tr("Abgebrochen."))
                    chunk = src.read(protocol.CHUNK)
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    on_bytes(len(chunk))
            fh.close()
            fh = None
            sftp.chmod(part, old_mode)
            if mtime:
                try:
                    sftp.utime(part, (int(mtime), int(mtime)))   # Zeitstempel der Quelle übernehmen
                except OSError:
                    pass
            try:
                sftp.posix_rename(part, remote)
            except OSError:
                # BusyBox/ältere Server ohne posix-rename: Ziel weg, dann umbenennen
                try:
                    sftp.remove(remote)
                except OSError:
                    pass
                sftp.rename(part, remote)
            ok = True
            return offset > 0
        finally:
            if not ok:
                # Abbruch/Fehler: Kanal sofort kappen (nicht auf ausstehende Schreibbestätigungen warten).
                _close_sftp(sftp, fh, hard=True)
                self._drop_batch_sftp(sftp)
                if written < RESUME_MIN:
                    self._remove_quietly(part)          # kleine Reste lohnen das Fortsetzen nicht
            elif owned:
                _close_sftp(sftp)

    def push_bytes(self, data: bytes, remote: str) -> None:
        self._push_reader(io.BytesIO(data), remote, lambda n, counted=True: None, _no)

    def pull_file(self, remote: str, local: Path, on_bytes: OnBytes = lambda n, counted=True: None,
                  cancelled: Cancelled = _no, size: int | None = None, mtime: float | None = None) -> bool:
        """Herunterladen über <name>.<key>.vanguard-part; nach einem Abbruch geht es dort weiter."""
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        sftp, owned = self._xfer_sftp()
        src = None
        ok = False
        part = None
        resumable = False
        try:
            if size is None or mtime is None:
                try:
                    rst = sftp.stat(remote)
                    size, mtime = int(rst.st_size or 0), int(rst.st_mtime or 0)
                except (OSError, AttributeError, TypeError):
                    size = mtime = None
            resumable = size is not None and mtime is not None
            part = local_part_name(local, resume_key(remote, size, mtime)) if resumable \
                else local.with_name(local.name + ".vanguard-part")
            offset = part.stat().st_size if resumable and part.exists() else 0
            if size is not None and offset > size:
                offset = 0
            src = sftp.open(remote, "rb")
            if offset:
                src.seek(offset)
                on_bytes(offset, False)
            # Vorauslesen begrenzen: ohne Grenze fordert paramiko die GANZE Datei auf einmal an.
            # Beim Abbrechen müsste dann erst der komplette Rest ankommen (bei 90 GB ein „Einfrieren“).
            try:
                src.prefetch(size if size is not None else None, max_concurrent_requests=PREFETCH_REQUESTS)
            except TypeError:  # paramiko < 3.3 kennt keine Grenze → lieber ohne Vorauslesen
                pass
            with open(part, "r+b" if offset else "wb") as dst:
                dst.seek(offset)
                dst.truncate()
                while True:
                    if cancelled():
                        raise BackendError(tr("Abgebrochen."))
                    chunk = src.read(protocol.CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)
                    on_bytes(len(chunk))
            if size is not None and part.stat().st_size != size:
                raise BackendError(tr("{0}: unvollständig übertragen (Datei auf dem Server verändert?).", remote))
            os.replace(part, local)
            if mtime:
                try:
                    os.utime(local, (float(mtime), float(mtime)))
                except OSError:
                    pass
            ok = True
            return offset > 0
        finally:
            if ok:
                if owned:
                    _close_sftp(sftp, src)
                elif src is not None:
                    try:
                        src.close()
                    except Exception:  # noqa: BLE001
                        pass
            else:
                _close_sftp(sftp, src, hard=True)
                self._drop_batch_sftp(sftp)
                if part is not None and part.exists() and (not resumable or part.stat().st_size < RESUME_MIN):
                    part.unlink(missing_ok=True)

    def read_range(self, remote: str, offset: int, length: int, cancelled: Cancelled = _no) -> bytes:
        """Ausschnitt einer Datei (Bildvorschau)."""
        sftp = self.conn.open_sftp()
        try:
            with sftp.open(remote, "rb") as fh:
                parts, step = [], 1024 * 1024
                for off in range(offset, offset + length, step):
                    if cancelled():
                        raise BackendError(tr("Abgebrochen."))
                    chunk = b"".join(fh.readv([(off, min(step, offset + length - off))]))
                    parts.append(chunk)
                    if not chunk:
                        break
                return b"".join(parts)
        finally:
            _close_sftp(sftp)

    def pull_bytes(self, remote: str, limit: int = 5 * 1024 * 1024) -> bytes:
        sftp = self.conn.open_sftp()
        try:
            if (sftp.stat(remote).st_size or 0) > limit:
                raise BackendError(tr("Datei ist zu groß für den Editor."))
            with sftp.open(remote, "rb") as fh:
                return fh.read()
        finally:
            sftp.close()


class _SftpBatch:
    """Kontext für upload/download-Jobs: eine SFTP-Sitzung pro Thread statt einer pro Datei."""

    def __init__(self, backend: SshBackend):
        self.backend = backend
        self.sftp = None

    def __enter__(self):
        self.backend._tls.batch = self        # Sitzung wird beim ersten Gebrauch geöffnet
        return self

    def __exit__(self, *exc):
        if getattr(self.backend._tls, "batch", None) is self:
            self.backend._tls.batch = None
        if self.sftp is not None:
            _close_sftp(self.sftp)
            self.sftp = None
        return False
