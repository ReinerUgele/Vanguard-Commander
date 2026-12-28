# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""SSH-Verbindung über paramiko: Anmeldung, Host-Key-Prüfung, Befehle, SFTP, Kanäle zum Daemon.

Es wird kein externes ssh-Programm gebraucht – das macht die Exe auf allen Systemen gleich.
"""

from __future__ import annotations

import base64
import hashlib
import socket
import threading
import time
from pathlib import Path
from typing import Any

import paramiko

from .i18n import tr
from .config import clean_host, effective_key_path


MAX_OUTPUT = 256 * 1024 * 1024        # mehr Ausgabe eines Befehls behält der Commander nicht im Speicher


class SshError(Exception):
    pass


class HostKeyUnknown(SshError):
    def __init__(self, host: str, key_type: str, fp: str):
        super().__init__(tr("Unbekannter Server-Schlüssel für {0}", host))
        self.host, self.key_type, self.fingerprint = host, key_type, fp


class HostKeyChanged(SshError):
    pass


class AuthRejected(SshError):
    """Server hat Benutzer/Passwort abgelehnt (das Passwort ist also falsch oder veraltet)."""


class AuthNeeded(SshError):
    """kind = "password" | "key_passphrase" """
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def host_key_fingerprint(key: paramiko.PKey) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


class _AskPolicy(paramiko.MissingHostKeyPolicy):
    """Unbekannte Server werden nur nach ausdrücklicher Bestätigung (Fingerabdruck) aufgenommen."""

    def __init__(self, accept_fp: str | None, known_hosts: Path):
        self.accept_fp = accept_fp
        self.known_hosts = known_hosts

    def missing_host_key(self, client, hostname, key):
        fp = host_key_fingerprint(key)
        if self.accept_fp and fp == self.accept_fp:
            client.get_host_keys().add(hostname, key.get_name(), key)
            try:
                client.save_host_keys(str(self.known_hosts))
            except OSError:
                pass
            return
        raise HostKeyUnknown(hostname, key.get_name(), fp)


class SshConnection:
    def __init__(self, profile: dict[str, Any], known_hosts: Path):
        self.profile = profile
        self.known_hosts = known_hosts
        self.client: paramiko.SSHClient | None = None
        self.home = ""
        self._lock = threading.Lock()
        self._reconnect_lock = threading.Lock()
        self._creds: dict[str, Any] = {}
        self._jump: SshConnection | None = None        # Verbindung zum Sprungserver, falls das Profil einen hat
        self.reconnects = 0

    # --- Aufbau ----------------------------------------------------------------
    def connect(self, password: str = "", key_passphrase: str = "", accept_fp: str | None = None,
                force_password: bool = False, jump_creds: dict | None = None) -> None:
        """``jump_creds``: Zugangsdaten je Sprungserver, {Profilname: {"password" | "key_passphrase": …}}"""
        # für reconnect() im Speicher behalten (nie auf Platte); der Server-Schlüssel ist danach bekannt
        self._creds = {"password": password, "key_passphrase": key_passphrase, "force_password": force_password,
                       "jump_creds": jump_creds}
        host = clean_host(self.profile.get("host", ""))[0]
        user = self.profile.get("ssh_user", "").strip()
        if not host or not user:
            raise SshError(tr("Im Profil fehlen Host oder SSH-Benutzer."))
        port = int(self.profile.get("ssh_port", 22) or 22)

        client = paramiko.SSHClient()
        try:
            client.load_system_host_keys()
        except (OSError, paramiko.SSHException):
            pass
        self.known_hosts.parent.mkdir(parents=True, exist_ok=True)
        if not self.known_hosts.exists():
            self.known_hosts.touch()
        client.load_host_keys(str(self.known_hosts))
        client.set_missing_host_key_policy(_AskPolicy(accept_fp, self.known_hosts))

        kwargs: dict[str, Any] = dict(
            hostname=host, port=port, username=user, timeout=12,
            banner_timeout=20, auth_timeout=20, look_for_keys=False, allow_agent=True,
        )
        use_key = self.profile.get("auth", "key") == "key" and not force_password
        key_path = effective_key_path(self.profile)
        if use_key:
            if not key_path.exists():
                raise AuthNeeded("password", tr("Schlüssel {0} fehlt. Bitte in den Einstellungen "
                                                "erzeugen und auf dem Server hinterlegen – oder mit Passwort anmelden.", key_path))
            kwargs["key_filename"] = str(key_path)
            if key_passphrase:
                kwargs["passphrase"] = key_passphrase
        else:
            kwargs["allow_agent"] = False
        if password:
            kwargs["password"] = password
        if self.profile.get("jump"):
            kwargs["sock"] = self._through_jump(host, port, accept_fp, jump_creds or {})

        try:
            client.connect(**kwargs)
        except HostKeyUnknown:
            self._abort(client)
            raise
        except paramiko.BadHostKeyException as exc:
            self._abort(client)
            raise HostKeyChanged(
                tr("ACHTUNG: Der Server-Schlüssel von {0} hat sich geändert! Das kann ein Angriff sein "
                   "oder der Server wurde neu installiert. Verbindung abgebrochen.\n"
                   "Wenn die Änderung bekannt ist: Eintrag für {1} in {2} entfernen.", host, host, self.known_hosts)
            ) from exc
        except paramiko.PasswordRequiredException as exc:
            self._abort(client)
            raise AuthNeeded("key_passphrase", tr("Der Schlüssel {0} ist mit einer Passphrase geschützt.", key_path.name)) from exc
        except paramiko.AuthenticationException as exc:
            self._abort(client)
            if password:
                raise AuthRejected(tr("Anmeldung abgelehnt – Passwort oder Schlüssel stimmt nicht.")) from exc
            if use_key:
                raise AuthNeeded("password", tr("Der Server hat den Schlüssel nicht angenommen "
                                                "(noch nicht hinterlegt?).")) from exc
            raise AuthNeeded("password", tr("Für diese Anmeldung wird das SSH-Passwort benötigt.")) from exc
        except (socket.timeout, TimeoutError) as exc:
            self._abort(client)
            raise SshError(tr("Zeitüberschreitung beim Verbinden mit {0}:{1}.", host, port)) from exc
        except (OSError, paramiko.SSHException) as exc:
            self._abort(client)
            raise SshError(tr("Verbindung zu {0}:{1} fehlgeschlagen: {2}", host, port, exc)) from exc

        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(20)
            # Größeres Empfangsfenster für alle weiteren Kanäle (SFTP, Daemon): bei weiter entfernten Servern
            # bremst sonst das Warten auf Bestätigungen (Standard 2 MB). Gilt nur für neue Kanäle.
            transport.default_window_size = 16 * 1024 * 1024
        self.client = client
        try:
            sftp = client.open_sftp()
            self.home = sftp.normalize(".")
            sftp.close()
        except Exception:
            rc, out, _ = self.exec("printf %s \"$HOME\"", timeout=10)
            self.home = out.strip() if rc == 0 else f"/home/{user}"

    def _abort(self, client) -> None:
        client.close()
        self._close_jump()

    def _through_jump(self, host: str, port: int, accept_fp: str | None, creds: dict):
        """Kanal zum Ziel über den Sprungserver. Die Anmeldung am Ziel läuft verschlüsselt hindurch – der Sprungserver
        sieht weder Passwort noch Daten, und der Schlüssel des Ziels wird wie immer geprüft."""
        if not self.profile.get("_jump"):              # nie still am Sprungserver vorbei direkt verbinden
            raise SshError(tr("Der Sprungserver „{0}“ ist nicht verfügbar.", self.profile["jump"]))
        name, prof = self.profile["_jump"]
        self._close_jump()
        jump = SshConnection(prof, self.known_hosts)
        try:
            jump.connect(accept_fp=accept_fp, jump_creds=creds, **creds.get(name, {}))
            chan = jump.transport.open_channel("direct-tcpip", (host, port), ("127.0.0.1", 0), timeout=15)
        except (HostKeyUnknown, HostKeyChanged):
            jump.close()
            raise
        except AuthNeeded as exc:
            jump.close()
            raise SshError(tr("Sprungserver „{0}“: {1}\nBitte einmal direkt mit ihm verbinden und das Passwort im Tresor "
                              "speichern.", name, exc)) from exc
        except AuthRejected as exc:
            jump.close()
            raise SshError(tr("Sprungserver „{0}“: {1}", name, exc)) from exc
        except paramiko.ChannelException as exc:
            jump.close()
            raise SshError(tr("Der Sprungserver „{0}“ erreicht {1}:{2} nicht ({3}).", name, host, port, exc.text)) from exc
        except (OSError, SshError, paramiko.SSHException) as exc:
            jump.close()
            raise SshError(tr("Sprungserver „{0}“: {1}", name, exc)) from exc
        self._jump = jump
        return chan

    def _close_jump(self) -> None:
        jump, self._jump = self._jump, None
        if jump is not None:
            jump.close()

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None
        self._close_jump()

    @property
    def transport(self) -> paramiko.Transport:
        if self.client is None or self.client.get_transport() is None:
            raise SshError(tr("Keine SSH-Verbindung."))
        return self.client.get_transport()

    def is_alive(self) -> bool:
        try:
            return self.client is not None and self.transport.is_active()
        except SshError:
            return False

    def reconnect(self) -> None:
        """Nach einem Verbindungsabbruch mit denselben Zugangsdaten neu verbinden (für lange Übertragungen).
        Mehrere Threads gleichzeitig: nur einer verbindet, die anderen warten und nutzen das Ergebnis."""
        with self._reconnect_lock:
            if self.is_alive():
                return
            old, self.client = self.client, None
            if old is not None:
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    pass
            self.connect(**self._creds)
            self.reconnects += 1

    # --- Befehle -----------------------------------------------------------------
    def exec(self, command: str, timeout: float = 120, stdin_data: bytes | None = None) -> tuple[int, str, str]:
        """Führt einen Befehl aus. Liest stdout und stderr parallel (kein Hängenbleiben bei viel Ausgabe)."""
        chan = self.transport.open_session(timeout=15)
        try:
            chan.settimeout(timeout)
            chan.exec_command(command)
            if stdin_data:
                chan.sendall(stdin_data)
            chan.shutdown_write()
            out, err = bytearray(), bytearray()
            deadline = time.monotonic() + timeout
            while True:
                moved = False
                while chan.recv_ready():
                    out += chan.recv(65536)
                    moved = True
                while chan.recv_stderr_ready():
                    err += chan.recv_stderr(65536)
                    moved = True
                if len(out) + len(err) > MAX_OUTPUT:
                    raise SshError(tr("Mehr als {0} MB Ausgabe – abgebrochen: {1}", MAX_OUTPUT >> 20, command[:80]))
                if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                if not moved:
                    if time.monotonic() > deadline:
                        raise SshError(tr("Zeitüberschreitung nach {0} s: {1}", int(timeout), command[:80]))
                    time.sleep(0.02)
            rc = chan.recv_exit_status()
            return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        finally:
            chan.close()

    def open_sftp(self) -> paramiko.SFTPClient:
        if self.client is None:
            raise SshError(tr("Keine SSH-Verbindung."))
        return self.client.open_sftp()

    def open_daemon_channel(self, port: int, timeout: float = 10) -> paramiko.Channel:
        """Kanal direkt zum Daemon auf 127.0.0.1:port des Servers – ohne lokalen Port, ohne ssh.exe."""
        try:
            return self.transport.open_channel("direct-tcpip", ("127.0.0.1", int(port)), ("127.0.0.1", 0),
                                               timeout=timeout)
        except paramiko.ChannelException as exc:
            raise SshError(tr("Daemon auf Port {0} nicht erreichbar ({1}).", port, exc.text)) from exc

    def open_shell(self, cols: int, rows: int) -> paramiko.Channel:
        chan = self.transport.open_session(timeout=15)
        chan.get_pty(term="xterm-256color", width=cols, height=rows)
        chan.invoke_shell()
        return chan
