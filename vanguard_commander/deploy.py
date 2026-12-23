# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Automatische Bereitstellung des Daemons beim Verbinden (wenn Docker auf dem Server läuft).

Ablauf:
 1. Secret in ~/.vanguard/daemon.secret des SSH-Benutzers lesen oder neu erzeugen (0600).
 2. Läuft schon ein Daemon in passender Version auf dem Port? -> fertig.
 3. Sonst: Docker prüfen, Skript nach ~/.vanguard/ hochladen, Container "vanguard-node" (neu) starten.
 4. Warten, bis der Daemon antwortet.
Auf dem Server wird nichts gelöscht; alte Container mit gleichem Namen werden ersetzt.
"""

from __future__ import annotations

import os
import re
import shlex
import time
from typing import Callable

from .i18n import tr
from . import paths
from .backends import DaemonBackend
from .protocol import PROTOCOL

CONTAINER = "vanguard-node"
IMAGE = "python:3.12-slim"
REMOTE_DIR = ".vanguard"
DAEMON_RES = "vanguard_commander/server/vanguard_node_daemon.py"

Log = Callable[[str], None]


class DeployError(Exception):
    pass


class DockerUnavailable(DeployError):
    pass


class NeedSudo(DeployError):
    """Docker braucht sudo und es ist (noch) kein sudo-Passwort bekannt bzw. es war falsch."""


def bundled_daemon() -> tuple[bytes, str]:
    src = paths.resource_path(DAEMON_RES).read_bytes()
    m = re.search(rb'^VERSION = "([^"]+)"', src, re.M)
    return src, (m.group(1).decode() if m else "0")


def remote_dir(conn) -> str:
    return f"{conn.home.rstrip('/')}/{REMOTE_DIR}"


def get_or_create_secret(conn) -> bytes:
    rdir = remote_dir(conn)
    sftp = conn.open_sftp()
    try:
        try:
            sftp.stat(rdir)
        except FileNotFoundError:
            sftp.mkdir(rdir, 0o700)
        sftp.chmod(rdir, 0o700)
        path = f"{rdir}/daemon.secret"
        try:
            with sftp.open(path, "rb") as fh:
                secret = fh.read().strip()
        except FileNotFoundError:
            secret = b""
        if len(secret) < 32:
            secret = os.urandom(32).hex().encode("ascii")
            with sftp.open(path, "wb") as fh:
                fh.write(secret + b"\n")
        sftp.chmod(path, 0o600)
        return secret
    finally:
        sftp.close()


def try_ping(conn, port: int, secret: bytes) -> DaemonBackend | None:
    backend = DaemonBackend(conn, port, secret)
    try:
        backend.ping()
        return backend
    except Exception:
        return None


class DaemonOutdated(DeployError):
    """Es läuft ein Daemon, aber in einer anderen Version – aktualisiert wird er nur beim normalen Verbinden."""


def attach_daemon(conn, profile: dict) -> DaemonBackend | None:
    """Nur anhängen, nichts ändern (für Verbindungen im Hintergrund): läuft der passende Daemon schon, wird er
    benutzt. Ohne Daemon: None (dann reines SSH)."""
    port = int(profile.get("daemon_port", 50105))
    sftp = conn.open_sftp()
    try:
        with sftp.open(f"{remote_dir(conn)}/daemon.secret", "rb") as fh:
            secret = fh.read().strip()
    except OSError:
        return None
    finally:
        sftp.close()
    backend = try_ping(conn, port, secret) if len(secret) >= 32 else None
    if backend is None:
        return None
    if backend.info.get("version") != bundled_daemon()[1] or backend.info.get("protocol") != PROTOCOL:
        raise DaemonOutdated(tr("Der Daemon auf dem Server hat eine andere Version – bitte einmal normal verbinden, "
                                "dabei wird er aktualisiert."))
    return backend


def docker_prefix(conn, sudo_password: str) -> tuple[str, bytes | None]:
    probe = "info --format '{{.ServerVersion}}'"
    rc, out, err = conn.exec(f"docker {probe}", timeout=40)
    if rc == 0:
        return "docker", None
    low = (out + err).lower()
    if rc == 127 or "not found" in low:
        raise DockerUnavailable(tr("Docker ist auf dem Server nicht installiert."))
    if "permission denied" in low:
        if not sudo_password:
            raise NeedSudo(tr("Docker darf nur mit sudo benutzt werden."))
        rc, out, err = conn.exec(f"sudo -S -p '' docker {probe}", timeout=40,
                                 stdin_data=(sudo_password + "\n").encode())
        if rc == 0:
            return "sudo -S -p '' docker", (sudo_password + "\n").encode()
        if "incorrect password" in err.lower() or "sorry" in err.lower():
            raise NeedSudo(tr("Das sudo-Passwort wurde abgelehnt."))
        low = (out + err).lower()
    if "cannot connect" in low or "is the docker daemon running" in low:
        raise DockerUnavailable(tr("Docker ist installiert, läuft aber nicht."))
    raise DockerUnavailable(tr("Docker nicht nutzbar: {0}", (err or out).strip()[:300]))


def ensure_daemon(conn, profile: dict, sudo_password: str = "", log: Log = lambda m: None,
                  force: bool = False) -> DaemonBackend:
    port = int(profile.get("daemon_port", 50105))
    src, version = bundled_daemon()
    secret = get_or_create_secret(conn)

    backend = try_ping(conn, port, secret)
    if not force and backend and backend.info.get("version") == version and backend.info.get("protocol") == PROTOCOL:
        log(tr("Daemon v{0} läuft bereits auf Port {1}.", version, port))
        return backend
    if backend:
        log(tr("Daemon v{0} gefunden – aktualisiere auf v{1}.", backend.info.get('version'), version))

    prefix, stdin = docker_prefix(conn, sudo_password)

    def docker(args: str, timeout: int = 120) -> tuple[int, str, str]:
        return conn.exec(f"{prefix} {args}", timeout=timeout, stdin_data=stdin)

    rdir = remote_dir(conn)
    log(tr("Lade Daemon v{0} nach {1} hoch …", version, rdir))
    sftp = conn.open_sftp()
    try:
        with sftp.open(f"{rdir}/vanguard_node_daemon.py", "wb") as fh:
            fh.write(src)
        sftp.chmod(f"{rdir}/vanguard_node_daemon.py", 0o600)
    finally:
        sftp.close()

    docker(f"rm -f {CONTAINER}", timeout=60)
    run = (
        f"run -d --name {CONTAINER} --restart unless-stopped "
        f"--privileged --pid=host --network=host "
        f"--label vanguard.version={shlex.quote(version)} "
        f"-v {shlex.quote(rdir)}:/opt/vanguard_ssh:ro "
        f"-e VANGUARD_HOST_NS=1 -e VANGUARD_PORT={port} "
        f"-e VANGUARD_SECRET_FILE=/opt/vanguard_ssh/daemon.secret "
        f"{IMAGE} python3 -u /opt/vanguard_ssh/vanguard_node_daemon.py"
    )
    log(tr("Starte Container {0} ({1}; beim ersten Mal wird das Image geladen) …", CONTAINER, IMAGE))
    rc, out, err = docker(run, timeout=900)
    if rc != 0:
        raise DeployError(tr("Container konnte nicht gestartet werden:\n{0}", (err or out).strip()[:800]))

    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        backend = try_ping(conn, port, secret)
        if backend:
            log(tr("Daemon v{0} bereit (root auf {1}).", backend.info.get('version'), backend.info.get('hostname')))
            return backend
        time.sleep(1)

    _, logs, logs_err = docker(f"logs --tail 25 {CONTAINER}", timeout=30)
    hint = ""
    if "address already in use" in (logs + logs_err).lower():
        hint = (tr("\nPort {0} ist auf dem Server schon belegt (z. B. vom alten vanguard_daemon). "
                   "Im Profil einen anderen Daemon-Port wählen.", port))
    raise DeployError(tr("Der Daemon antwortet nicht.{0}\nLetzte Container-Meldungen:\n{1}", hint, (logs + logs_err).strip()[-1500:]))


def remove_daemon(conn, sudo_password: str = "") -> str:
    """Stoppt und entfernt nur den Container. Die Dateien in ~/.vanguard bleiben erhalten."""
    prefix, stdin = docker_prefix(conn, sudo_password)
    rc, out, err = conn.exec(f"{prefix} rm -f {CONTAINER}", timeout=60, stdin_data=stdin)
    if rc != 0:
        raise DeployError((err or out).strip())
    return tr("Container {0} entfernt (Dateien in ~/{1} bleiben erhalten).", CONTAINER, REMOTE_DIR)
