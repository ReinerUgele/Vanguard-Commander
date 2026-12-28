# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Port-Weiterleitung (wie ssh -L): 127.0.0.1:lport auf diesem PC → host:rport vom Server aus.

Gelauscht wird ausschließlich auf 127.0.0.1 – andere Geräte im Netz kommen nicht über diesen PC auf den Server.
"""

from __future__ import annotations

import select
import socket
import threading

from .i18n import tr

MAX_CLIENTS = 64


class ForwardError(Exception):
    pass


class Forward:
    def __init__(self, conn, lport: int, host: str, rport: int):
        self.conn, self.lport, self.host, self.rport = conn, lport, host, rport
        self.error = ""
        self.clients = 0
        self.total = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._sock is not None and not self._stop.is_set()

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):       # Windows: niemand sonst darf denselben Port mitbenutzen
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.lport))
            s.listen(32)
        except OSError as exc:
            s.close()
            raise ForwardError(tr("Port {0} ist auf diesem PC schon belegt ({1}).", self.lport, exc)) from exc
        s.settimeout(0.5)
        self.lport = s.getsockname()[1]
        self._sock = s
        self._thread = threading.Thread(target=self._accept, name=f"vc-fwd-{self.lport}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)       # weckt das wartende accept() – sonst nähme es noch eine Verbindung an
            except OSError:
                pass
            s.close()
        if self._thread is not None:
            self._thread.join(1.0)

    def _accept(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                client, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if self._stop.is_set():
                client.close()
                return
            with self._lock:
                full = self.clients >= MAX_CLIENTS
                if not full:
                    self.clients += 1
                    self.total += 1
            if full:
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client, addr), daemon=True).start()

    def _serve(self, client: socket.socket, addr) -> None:
        chan = None
        try:
            client.setblocking(True)
            try:
                chan = self.conn.transport.open_channel("direct-tcpip", (self.host, self.rport), addr[:2], timeout=15)
                self.error = ""
            except Exception as exc:  # noqa: BLE001 – Ziel zu, Verbindung weg: Client trennen, Grund anzeigen
                self.error = tr("{0}:{1} nicht erreichbar ({2})", self.host, self.rport, getattr(exc, "text", "") or exc)
                return
            self._pump(client, chan)
        except OSError:
            pass
        finally:
            for x in (chan, client):
                if x is not None:
                    try:
                        x.close()
                    except Exception:  # noqa: BLE001
                        pass
            with self._lock:
                self.clients -= 1

    def _pump(self, client: socket.socket, chan) -> None:
        up = down = True
        while (up or down) and not self._stop.is_set():
            ready, _, _ = select.select([x for x, on in ((client, up), (chan, down)) if on], [], [], 1.0)
            if client in ready:
                data = client.recv(65536)
                if data:
                    chan.sendall(data)
                else:
                    up = False
                    chan.shutdown_write()
            if chan in ready:
                data = chan.recv(65536)
                if data:
                    client.sendall(data)
                else:
                    down = False
                    try:
                        client.shutdown(socket.SHUT_WR)
                    except OSError:
                        return
