# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Verbindungen im Hintergrund: Sync-Paare laufen unabhängig davon, welcher Server gerade oben gewählt ist.

Regeln:
* Ist das Hauptfenster mit dem Server verbunden, wird dessen Verbindung benutzt – sonst eine eigene.
* Nie nachfragen: Passwörter kommen nur aus dem Tresor bzw. dieser Sitzung. Fehlt eines, wartet der Server mit einem
  verständlichen Hinweis, bis du ihn einmal von Hand verbindest.
* Unbekannte oder geänderte Server-Schlüssel werden im Hintergrund nie angenommen.
* Abgelehnte Anmeldung: kein zweiter Versuch (sonst sperrt fail2ban den PC aus).
* Server aus (NAS)? Leise immer wieder nachsehen, ohne das Protokoll zu füllen.
"""

from __future__ import annotations

import time

from PyQt6.QtCore import QObject, pyqtSignal

from ..i18n import tr
from .. import deploy, paths, remember
from ..backends import SshBackend
from ..config import with_jump
from ..ssh import AuthNeeded, AuthRejected, HostKeyChanged, HostKeyUnknown, SshConnection
from ..vault import VaultError
from .theme import BLUE, GREY, YELLOW

RETRY_S = (30, 60, 60, 120)        # nach dem 1., 2., … Fehlschlag; danach alle 2 Minuten (NAS wird bald bemerkt)
IDLE_CLOSE_S = 15 * 60             # unbenutzte Verbindungen wieder schließen


class Link:
    def __init__(self, name: str):
        self.name = name
        self.state = "aus"          # aus | verbindet | bereit | offline | wartet
        self.reason = ""
        self.kind = ""              # wartet: vault | user
        self.conn = None
        self.backend = None
        self.next_try = 0.0
        self.fails = 0
        self.last_used = 0.0


class Links(QObject):
    changed = pyqtSignal(str)       # Profilname

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self._links: dict[str, Link] = {}

    def _link(self, name: str) -> Link:
        return self._links.setdefault(name, Link(name))

    # ------------------------------------------------------------------ Abfragen
    def is_main(self, name: str) -> bool:
        m = self.main
        return m.backend is not None and m.conn is not None and m.current_profile_name() == name

    def backend(self, name: str):
        """Fertige Verbindung zu diesem Server oder None. Die des Hauptfensters hat Vorrang."""
        if self.is_main(name):
            return self.main.backend
        ln = self._links.get(name)
        if ln is None or ln.backend is None:
            return None
        if not ln.conn.is_alive():
            self._drop(ln)
            ln.next_try = 0
            return None
        ln.last_used = time.time()
        return ln.backend

    def state(self, name: str) -> str:
        """aus | verbindet | bereit | offline | wartet"""
        if self.backend(name) is not None:
            return "bereit"
        ln = self._links.get(name)
        return ln.state if ln is not None else "aus"

    def reason(self, name: str) -> str:
        ln = self._links.get(name)
        return ln.reason if ln is not None else ""

    def status(self, name: str) -> tuple[str, str]:
        """Kurzer Hinweis für die Statusspalte, wenn (noch) keine Verbindung da ist."""
        if name not in self.main.config.profiles:
            return tr("Profil „{0}“ gibt es nicht mehr – bitte Paar bearbeiten", name), YELLOW
        if self.backend(name) is not None:
            return tr("bereit"), BLUE
        if not self.main.config.data.get("sync_background", True):
            return tr("wartet auf Verbindung zu „{0}“", name), GREY
        ln = self._links.get(name)
        if ln is None or ln.state == "aus":
            return tr("wartet auf „{0}“", name), GREY
        if ln.state == "verbindet":
            return tr("verbindet mit „{0}“ …", name), GREY
        if ln.state == "offline":
            return tr("„{0}“ ist nicht erreichbar – startet von selbst, sobald er an ist", name), GREY
        return tr("„{0}“: {1}", name, ln.reason), YELLOW

    # ------------------------------------------------------------------ Verbinden
    def want(self, name: str, now: bool = False) -> None:
        """Verbindung wird gebraucht: aufbauen, falls erlaubt und nicht gerade erst gescheitert.
        ``now``: ausdrücklicher Wunsch des Benutzers – Wartezeit überspringen."""
        m = self.main
        if self.backend(name) is not None or name not in m.config.profiles:
            return
        if not now and not m.config.data.get("sync_background", True):
            return
        if m.current_profile_name() == name and m._connecting:
            return                                              # das Hauptfenster verbindet gerade selbst
        ln = self._link(name)
        if ln.state == "verbindet":
            return
        if ln.state == "wartet" and not now:
            if not (ln.kind == "vault" and self._vault_ready()):
                return
        elif time.time() < ln.next_try and not now:
            return
        try:
            prof = with_jump(name, m.config.profiles)
            creds = self._creds(name, prof)
            if prof.get("jump"):
                creds["jump_creds"] = self.jump_creds(prof)
        except (_Waiting, ValueError) as w:
            w = w if isinstance(w, _Waiting) else _Waiting(str(w))
            self._set(ln, "wartet", str(w), w.kind)
            return
        ln.state = "verbindet"
        self.changed.emit(name)
        conn = SshConnection(prof, paths.known_hosts_file())

        def job():
            conn.connect(**creds)
            try:
                backend = deploy.attach_daemon(conn, prof) if prof.get("daemon_mode") == "auto" else None
            except BaseException:
                conn.close()
                raise
            return backend or SshBackend(conn, tr("Verbindung im Hintergrund"))

        m.tasks.run(job, on_ok=lambda b: self._ready(ln, conn, b), on_fail=lambda e: self._failed(ln, e))

    def _vault_ready(self) -> bool:
        return self.main.vault.is_unlocked

    def _creds(self, name: str, prof: dict) -> dict:
        if prof.get("auth") == "password":
            pw = self.quiet_secret(name, "ssh_password")
            if not pw:
                raise _Waiting(tr("Passwort nicht gespeichert – bitte einmal von Hand verbinden (und im Tresor ablegen)"))
            return {"password": pw}
        try:
            kp = self.quiet_secret(name, "key_passphrase")
        except _Waiting:
            kp = ""                                             # oft reicht der Schlüssel oder der SSH-Agent
        return {"key_passphrase": kp} if kp else {}

    def jump_creds(self, prof: dict) -> dict[str, dict]:
        """Zugangsdaten aller Sprungserver auf dem Weg – ohne Rückfrage."""
        out = {}
        while prof.get("_jump"):
            name, prof = prof["_jump"]
            out[name] = self._creds(name, prof)
        return out

    def quiet_secret(self, name: str, field: str) -> str:
        """Gespeichertes Passwort ohne jede Rückfrage."""
        m = self.main
        if (name, field) in m._session_secrets:
            return m._session_secrets[(name, field)]
        if not m.vault.exists():
            return ""
        if not m.vault.is_unlocked:
            stored = remember.load() if remember.available() else None
            try:
                if not stored:
                    raise VaultError(tr("gesperrt"))
                m.vault.unlock(stored)
            except VaultError:
                raise _Waiting(tr("Tresor ist gesperrt – bitte einmal entsperren (Einstellungen → Tresor)"),
                               "vault") from None
        value = m.vault.get(name, field) or ""
        if value:
            m._session_secrets[(name, field)] = value
        return value

    def _ready(self, ln: Link, conn, backend) -> None:
        if self._links.get(ln.name) is not ln:                  # inzwischen getrennt oder Profil geändert
            conn.close()
            return
        ln.conn, ln.backend, ln.fails, ln.last_used = conn, backend, 0, time.time()
        self.main.log(tr("Im Hintergrund verbunden mit „{0}“ ({1})", ln.name, backend.label))
        self._set(ln, "bereit")

    def _failed(self, ln: Link, exc) -> None:
        if self._links.get(ln.name) is not ln:
            return
        if isinstance(exc, HostKeyUnknown):
            return self._set(ln, "wartet", tr("Server noch nicht bestätigt – bitte einmal von Hand verbinden"), "user")
        if isinstance(exc, (HostKeyChanged, AuthRejected, AuthNeeded, deploy.DaemonOutdated)):
            text = {HostKeyChanged: tr("Der Server-Schlüssel hat sich geändert – bitte prüfen und von Hand verbinden"),
                    AuthRejected: tr("Anmeldung abgelehnt – bitte von Hand verbinden"),
                    AuthNeeded: tr("Anmeldung braucht eine Eingabe – bitte einmal von Hand verbinden")}.get(type(exc), str(exc))
            self.main.log(tr("Hintergrund-Verbindung zu „{0}“: {1}", ln.name, exc), error=True)
            return self._set(ln, "wartet", text, "user")
        ln.next_try = time.time() + RETRY_S[min(ln.fails, len(RETRY_S) - 1)]
        ln.fails += 1
        if ln.fails == 1:                                       # nur einmal erwähnen, nicht bei jedem Versuch
            self.main.log(tr("„{0}“ ist gerade nicht erreichbar ({1}) – wird im Hintergrund weiter versucht", ln.name, exc))
        self._set(ln, "offline", str(exc))

    def _set(self, ln: Link, state: str, reason: str = "", kind: str = "") -> None:
        changed = (ln.state, ln.reason) != (state, reason)
        ln.state, ln.reason, ln.kind = state, reason, kind
        if changed:
            self.changed.emit(ln.name)

    # ------------------------------------------------------------------ Aufräumen
    def _drop(self, ln: Link) -> None:
        conn, ln.conn, ln.backend, ln.state = ln.conn, None, None, "aus"
        if conn is not None:
            conn.close()

    def forget(self, name: str | None = None) -> None:
        """Verbindung(en) schließen und Wartezustände vergessen (von Hand verbunden, Profil geändert, Ende)."""
        for key in [name] if name else list(self._links):
            ln = self._links.pop(key, None)
            if ln is not None:
                self._drop(ln)

    def clear_waiting(self, name: str) -> None:
        """Von Hand hat es geklappt – im Hintergrund darf es wieder versucht werden."""
        ln = self._links.get(name)
        if ln is not None and ln.state in ("wartet", "offline"):
            self._links.pop(name)

    def close_idle(self, in_use: set[str]) -> None:
        now = time.time()
        for ln in list(self._links.values()):
            if ln.backend is not None and ln.name not in in_use and now - ln.last_used > IDLE_CLOSE_S:
                self._drop(ln)
                self.changed.emit(ln.name)


class _Waiting(Exception):
    def __init__(self, text: str, kind: str = "user"):
        super().__init__(text)
        self.kind = kind
