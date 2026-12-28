# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Kleiner SFTP-Server auf localhost (paramiko) für Tests ohne echten SSH-Server.

Bildet die Dateioperationen auf einen lokalen Ordner ab; ``fail_after`` lässt Schreibvorgänge nach so vielen
Bytes scheitern (simulierter Verbindungsabbruch).
"""

from __future__ import annotations

import os
import select
import socket
import threading
import time

import paramiko
from paramiko import SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface
from paramiko.sftp import SFTP_FAILURE, SFTP_NO_SUCH_FILE, SFTP_OK, SFTP_PERMISSION_DENIED

USER, PASSWORD = "tester", "geheim"


def _err(exc: OSError) -> int:
    return SFTPServer.convert_errno(exc.errno)


class _Handle(SFTPHandle):
    def stat(self):
        try:
            return SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
        except OSError as e:
            return _err(e)

    def chattr(self, attr):
        return SFTP_OK


class _SFTP(SFTPServerInterface):
    root = ""
    allow_exec = False

    def _p(self, path: str) -> str:
        return os.path.join(self.root, self.canonicalize(path).lstrip("/"))

    def list_folder(self, path):
        try:
            out = []
            for name in os.listdir(self._p(path)):
                a = SFTPAttributes.from_stat(os.lstat(os.path.join(self._p(path), name)))
                a.filename = name
                out.append(a)
            return out
        except OSError as e:
            return _err(e)

    def stat(self, path):
        try:
            return SFTPAttributes.from_stat(os.stat(self._p(path)))
        except OSError as e:
            return _err(e)

    lstat = stat

    def open(self, path, flags, attr):
        p = self._p(path)
        try:
            fd = os.open(p, flags | getattr(os, "O_BINARY", 0), 0o644)
        except OSError as e:
            return _err(e)
        if flags & os.O_WRONLY:
            mode = "ab" if flags & os.O_APPEND else "wb"
        elif flags & os.O_RDWR:
            mode = "a+b" if flags & os.O_APPEND else "r+b"
        else:
            mode = "rb"
        try:
            f = os.fdopen(fd, mode)
        except OSError as e:
            return _err(e)
        h = _Handle(flags)
        h.filename = p
        h.readfile = f
        h.writefile = f
        return h

    def remove(self, path):
        try:
            os.remove(self._p(path))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def rename(self, old, new):
        if os.path.exists(self._p(new)):
            return SFTP_FAILURE
        try:
            os.rename(self._p(old), self._p(new))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def posix_rename(self, old, new):
        try:
            os.replace(self._p(old), self._p(new))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def mkdir(self, path, attr):
        try:
            os.mkdir(self._p(path))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def rmdir(self, path):
        try:
            os.rmdir(self._p(path))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def chattr(self, path, attr):
        p = self._p(path)
        try:
            if attr._flags & attr.FLAG_PERMISSIONS:
                os.chmod(p, attr.st_mode)
            if attr._flags & attr.FLAG_AMTIME:
                os.utime(p, (attr.st_atime, attr.st_mtime))
        except OSError as e:
            return _err(e)
        return SFTP_OK

    def readlink(self, path):
        return SFTP_NO_SUCH_FILE

    def symlink(self, target, path):
        return SFTP_PERMISSION_DENIED


class _Server(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == (USER, PASSWORD) else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        """Weiterleitungen und Sprungserver: wirklich zum Ziel verbinden und die Daten durchreichen."""
        try:
            sock = socket.create_connection(destination, timeout=5)
        except OSError:
            return paramiko.OPEN_FAILED_CONNECT_FAILED

        def run():
            for _ in range(100):
                chan = next((c for c in self.transport._channels.values() if c.get_id() == chanid), None)
                if chan is not None and chan.active:
                    break
                time.sleep(0.02)
            else:
                sock.close()
                return
            try:
                while True:
                    ready, _, _ = select.select([chan, sock], [], [], 1)
                    if chan in ready:
                        data = chan.recv(65536)
                        if not data:
                            break
                        sock.sendall(data)
                    if sock in ready:
                        data = sock.recv(65536)
                        if not data:
                            break
                        chan.sendall(data)
            except (OSError, EOFError):
                pass
            finally:
                sock.close()
                try:
                    chan.close()
                except (OSError, EOFError):
                    pass
        threading.Thread(target=run, daemon=True).start()
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        """Nur für Tests mit root="/": Befehle laufen echt in bash (wie auf einem Linux-Server)."""
        if not _SFTP.allow_exec:
            return False

        def run():
            import subprocess
            p = None
            try:
                p = subprocess.Popen(["bash", "-c", command.decode("utf-8", "surrogateescape")],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     start_new_session=True)

                def pump(src, send):                 # laufend senden – für Live-Protokolle
                    while data := os.read(src.fileno(), 65536):
                        send(data)

                def pump_safe(src, send):
                    try:
                        pump(src, send)
                    except Exception:  # noqa: BLE001 – Gegenseite hat geschlossen
                        pass

                ts = [threading.Thread(target=pump_safe, args=a, daemon=True)
                      for a in ((p.stdout, channel.sendall), (p.stderr, channel.sendall_stderr))]
                for t in ts:
                    t.start()
                while p.poll() is None:
                    if channel.closed:               # wie sshd: Kanal zu → Prozess beenden
                        os.killpg(p.pid, 15)
                        p.wait(5)
                        return
                    try:
                        p.wait(0.02)
                    except subprocess.TimeoutExpired:
                        pass
                for t in ts:
                    t.join(10)
                channel.send_exit_status(p.returncode)
            except Exception:  # noqa: BLE001
                try:
                    channel.send_exit_status(255)
                except Exception:  # noqa: BLE001
                    pass
            finally:
                channel.close()

        threading.Thread(target=run, daemon=True).start()
        return True


class StubServer:
    """Startet einen SFTP-Server für ``root`` und liefert verbundene paramiko-Clients."""

    def __init__(self, root: str, allow_exec: bool = False):
        _SFTP.root = root
        _SFTP.allow_exec = allow_exec
        self.key = paramiko.RSAKey.generate(2048)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(20)
        self.port = self.sock.getsockname()[1]
        self.transports: list[paramiko.Transport] = []
        self._stop = False
        self.refuse = False          # True: neue Verbindungen sofort schließen (Server „weg“)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if self.refuse:
                conn.close()
                continue
            t = paramiko.Transport(conn)
            t.add_server_key(self.key)
            t.set_subsystem_handler("sftp", SFTPServer, _SFTP)
            try:
                server = _Server()
                server.transport = t
                t.start_server(server=server)
            except Exception:  # noqa: BLE001 – Gegenseite hat gleich wieder aufgelegt
                continue
            self.transports.append(t)

    def client(self) -> paramiko.SSHClient:
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect("127.0.0.1", self.port, USER, PASSWORD, look_for_keys=False, allow_agent=False)
        return c

    def close(self):
        self._stop = True
        for t in self.transports:
            t.close()
        self.sock.close()
