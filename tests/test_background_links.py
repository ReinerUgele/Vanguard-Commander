# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Verbindungen im Hintergrund: nie nachfragen, nie fremde Schlüssel annehmen, bei Ablehnung nicht weiter probieren."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]
os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

try:
    from PyQt6.QtCore import QCoreApplication, QObject
    import sftp_stub
    from vanguard_commander.config import AppConfig, new_profile
    from vanguard_commander.ui import links as links_mod
    from vanguard_commander.ui.workers import TaskPool
    MISSING = ""
except ImportError as exc:
    MISSING, QObject = str(exc), object

logging.getLogger("paramiko").setLevel(logging.CRITICAL)


class Vault:
    is_unlocked = False

    def __init__(self, there=False):
        self.there = there

    def exists(self):
        return self.there

    def get(self, _name, _field):
        return sftp_stub.PASSWORD

    def unlock(self, _pw):
        self.is_unlocked = True


class Main(QObject):
    def __init__(self, port):
        super().__init__()
        self.config = AppConfig(AppConfig._normalize({"profiles": {"nas": new_profile(
            host="127.0.0.1", ssh_port=port, ssh_user=sftp_stub.USER, auth="password", daemon_mode="off")}}))
        self.tasks, self.vault = TaskPool(self), Vault()
        self._session_secrets, self._connecting, self.backend, self.conn = {}, False, None, None
        self.logs = []

    def current_profile_name(self):
        return "anderer"

    def log(self, text, error=False):
        self.logs.append(text)


@unittest.skipIf(MISSING, MISSING)
class LinksTest(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        patch = mock.patch.dict(os.environ, {"VANGUARD_CONFIG_DIR": tempfile.mkdtemp()})
        patch.start()
        self.addCleanup(patch.stop)
        self.srv = sftp_stub.StubServer(tempfile.mkdtemp())
        self.addCleanup(self.srv.close)
        self.main = Main(self.srv.port)
        self.links = links_mod.Links(self.main)
        self.addCleanup(lambda: (self.links.forget(), self.main.tasks.wait_all()))

    def settle(self, now=False):
        self.links.want("nas", now)
        end = time.time() + 20
        while self.links._link("nas").state == "verbindet" and time.time() < end:
            self.app.processEvents()
            time.sleep(0.01)
        return self.links._link("nas")

    def trust(self):
        from vanguard_commander import paths
        from vanguard_commander.ssh import HostKeyUnknown, SshConnection
        c = SshConnection(dict(self.main.config.profile("nas")), paths.known_hosts_file())
        with self.assertRaises(HostKeyUnknown) as e:
            c.connect(password=sftp_stub.PASSWORD)
        c.connect(password=sftp_stub.PASSWORD, accept_fp=e.exception.fingerprint)
        c.close()

    def secret(self, value):
        self.main._session_secrets[("nas", "ssh_password")] = value

    def test_without_password_waits(self):
        self.assertEqual(self.settle().state, "wartet")
        self.assertEqual(len(self.srv.transports), 0)

    def test_unknown_server_is_never_accepted(self):
        self.secret(sftp_stub.PASSWORD)
        ln = self.settle()
        self.assertEqual((ln.state, ln.kind), ("wartet", "user"))
        self.assertIsNone(self.links.backend("nas"))

    def test_rejected_login_is_not_repeated(self):
        self.trust()
        self.secret("falsch")
        self.assertEqual(self.settle().state, "wartet")
        n = len(self.srv.transports)
        for _ in range(5):
            self.settle()
        self.assertEqual(len(self.srv.transports), n)
        self.links.clear_waiting("nas")                       # von Hand hat es geklappt
        self.secret(sftp_stub.PASSWORD)
        self.assertEqual(self.settle().state, "bereit")

    def test_offline_then_online(self):
        self.trust()
        self.secret(sftp_stub.PASSWORD)
        self.srv.refuse = True
        with mock.patch.object(links_mod, "RETRY_S", (0,)):
            self.assertEqual(self.settle().state, "offline")
            self.settle()
            self.assertEqual(sum("nicht erreichbar" in x for x in self.main.logs), 1)     # Protokoll nicht füllen
            self.srv.refuse = False
            self.assertEqual(self.settle().state, "bereit")
        self.assertIsNotNone(self.links.backend("nas"))

    def test_locked_vault(self):
        self.trust()
        self.main.vault = Vault(there=True)
        with mock.patch.object(links_mod.remember, "load", return_value=None):
            ln = self.settle()
            self.assertEqual((ln.state, ln.kind), ("wartet", "vault"))
            self.main.vault.is_unlocked = True                # inzwischen entsperrt → geht von selbst weiter
            self.assertEqual(self.settle().state, "bereit")

    def test_switched_off(self):
        self.main.config.data["sync_background"] = False
        self.secret(sftp_stub.PASSWORD)
        self.links.want("nas")
        self.assertEqual(self.links._links, {})


if __name__ == "__main__":
    unittest.main()
