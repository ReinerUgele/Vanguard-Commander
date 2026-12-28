# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sprungserver, Port-Weiterleitung, SSH-Konfiguration, Sicherung der Einstellungen und neue Teile der Oberfläche."""
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("VANGUARD_LANG", "de")
sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

import sftp_stub  # noqa: E402
from vanguard_commander import configbackup, paths, sshconfig  # noqa: E402
from vanguard_commander.backends import SshBackend  # noqa: E402
from vanguard_commander.config import AppConfig, new_profile, normalize_profile, with_jump  # noqa: E402
from vanguard_commander.forwards import Forward, ForwardError  # noqa: E402
from vanguard_commander.ssh import HostKeyUnknown, SshConnection, SshError  # noqa: E402

PW = {"password": sftp_stub.PASSWORD}


def profile(port, **kw):
    return new_profile(host="127.0.0.1", ssh_port=port, ssh_user=sftp_stub.USER, auth="password", **kw)


def connect(prof, known, **creds):
    """Verbinden und unbekannte Schlüssel wie im Dialog einzeln bestätigen. Rückgabe: (Verbindung, Zahl der Fragen)"""
    conn, fp = SshConnection(prof, known), None
    for asked in range(5):
        try:
            conn.connect(**creds, accept_fp=fp)
            return conn, asked
        except HostKeyUnknown as exc:
            fp = exc.fingerprint
    raise AssertionError("zu viele Fragen")


class Echo:
    def __init__(self):
        self.s = socket.create_server(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c, _a = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    @staticmethod
    def _serve(c):
        with c:
            while data := c.recv(65536):
                c.sendall(data.upper())


class Jump(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.a, self.b = sftp_stub.StubServer(str(self.dir)), sftp_stub.StubServer(str(self.dir))
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        self.profiles = {"tor": profile(self.a.port), "ziel": profile(self.b.port, jump="tor")}

    def test_through_the_jump_server(self):
        (self.dir / "x").write_bytes(b"0123456789" * 1000)
        conn, asked = connect(with_jump("ziel", self.profiles), self.dir / "kh", **PW, jump_creds={"tor": PW})
        self.assertEqual(asked, 2)                                  # beide Schlüssel werden einzeln bestätigt
        self.assertEqual(SshBackend(conn).read_range("/x", 5003, 10), b"3456789012")
        self.assertTrue(self.a.transports[-1].is_active())
        conn.client.close()
        conn.reconnect()                                            # auch das Neuverbinden geht über den Sprungserver
        self.assertTrue(conn.is_alive())
        jump = conn._jump
        conn.close()
        self.assertFalse(jump.is_alive())

    def test_never_directly_when_the_jump_is_unusable(self):
        n = len(self.b.transports)
        with self.assertRaises(SshError):
            SshConnection(self.profiles["ziel"], self.dir / "kh").connect(**PW)          # Profil ohne aufgelösten Sprungserver
        with self.assertRaises(SshError) as cm:
            connect(with_jump("ziel", self.profiles), self.dir / "kh", **PW, jump_creds={"tor": {"password": "falsch"}})
        self.assertIn("tor", str(cm.exception))
        gone = {**self.profiles, "tor": profile(1)}
        with self.assertRaises(SshError):
            connect(with_jump("ziel", gone), self.dir / "kh", **PW, jump_creds={"tor": PW})
        self.assertEqual(len(self.b.transports), n)

    def test_loops_and_missing_profiles(self):
        p = {"a": profile(1, jump="b"), "b": profile(1, jump="a"), "c": profile(1, jump="weg"), "d": profile(1, jump="d")}
        for name in p:
            with self.assertRaises(ValueError):
                with_jump(name, p)
        self.assertNotIn("_jump", normalize_profile(with_jump("ziel", self.profiles)))          # nie gespeichert


class Forwarding(unittest.TestCase):
    def test_roundtrip(self):
        d = Path(tempfile.mkdtemp())
        srv, echo = sftp_stub.StubServer(str(d)), Echo()
        self.addCleanup(srv.close)
        conn, _n = connect(profile(srv.port), d / "kh", **PW)
        f = Forward(conn, 0, "127.0.0.1", echo.port)
        f.start()
        self.assertEqual(f._sock.getsockname()[0], "127.0.0.1")     # nie für andere Geräte offen
        big = os.urandom(300_000).hex().encode()
        for data in (b"hallo", big):
            with socket.create_connection(("127.0.0.1", f.lport), 5) as s:
                threading.Thread(target=s.sendall, args=(data,), daemon=True).start()
                got = b""
                while len(got) < len(data):
                    part = s.recv(65536)
                    self.assertTrue(part)
                    got += part
            self.assertEqual(got, data.upper())
        with self.assertRaises(ForwardError):
            Forward(conn, f.lport, "127.0.0.1", 1).start()
        f.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", f.lport), 1)
        dead = Forward(conn, 0, "127.0.0.1", 1)                     # Ziel zu: Client wird getrennt, Grund steht da
        dead.start()
        with socket.create_connection(("127.0.0.1", dead.lport), 5) as s:
            self.assertEqual(s.recv(10), b"")
        self.assertTrue(dead.error)
        dead.stop()
        conn.close()


class SshConfig(unittest.TestCase):
    def read(self, text):
        p = Path(tempfile.mkdtemp()) / "config"
        p.write_text(text, encoding="utf-8")
        return sshconfig.read(p)

    def test_import(self):
        flag = Path(tempfile.mkdtemp()) / "ausgefuehrt"
        e = self.read(f"Host mini\n HostName 10.0.0.2\n ProxyJump tor\nHost tor\n HostName=tor.example\n Port 2222\nHost x\n ProxyJump a@b.example:2200\n"
                      f"Host y !z *.lan\n ProxyCommand nc %h %p\nMatch exec \"touch {flag}\"\n User boese\nHost *\n User luna\n")
        self.assertEqual([(x["alias"], x["host"], x["user"], x["port"], x["jump"]) for x in e],
                         [("mini", "10.0.0.2", "luna", 22, "tor"), ("tor", "tor.example", "luna", 2222, ""),
                          ("x", "x", "luna", 22, "a@b.example:2200"), ("y", "y", "luna", 22, "")])
        self.assertTrue(e[3]["note"])
        self.assertFalse(flag.exists())                             # es wird nie etwas ausgeführt
        new, notes = sshconfig.to_profiles(e[:3], {"tor": profile(1)}, "ich")
        self.assertEqual((new["mini"]["jump"], new["x"]["jump"], new["b.example"]["ssh_user"], new["b.example"]["ssh_port"], notes),
                         ("tor (2)", "b.example", "a", 2200, []))


class Settings(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        # auch die alte Datei von Version 5 gehört in den Testordner – sonst liest der Test die echte im Benutzerordner
        self.legacy = self.dir / "alt.json"
        for p in (mock.patch.dict(os.environ, {"VANGUARD_CONFIG_DIR": str(self.dir)}),
                  mock.patch.object(paths, "legacy_config_file", lambda: self.legacy)):
            p.start()
            self.addCleanup(p.stop)

    def config(self, *names):
        c = AppConfig.load()
        c.data["profiles"] = {n: profile(22) for n in names}
        c.data["sync_pairs"] = [{"id": "neu", "local": "/a", "remote": "/b", "profile": names[0]}]
        c.save()
        return c

    def test_damaged_file_is_repaired_from_the_daily_copy(self):
        self.config("a", "b")
        for bad in ("{kaputt", "[]", "", '{"profiles": [1]}'):
            paths.profiles_file().write_text(bad)
            c = AppConfig.load()
            self.assertEqual(list(c.profiles), ["a", "b"], bad)
            self.assertTrue(c.repaired)
            self.assertFalse(AppConfig.load().repaired)
        for p in configbackup.folder().glob("*"):
            p.unlink()
        paths.profiles_file().write_text("{kaputt")
        c = AppConfig.load()
        self.assertEqual(list(c.profiles), [])
        self.assertIn("startet leer", c.repaired)
        for p in configbackup.folder().glob("*"):
            p.unlink()
        self.legacy.write_text(json.dumps({"profiles": {"von früher": {"host": "alt.example", "ssh_user": "ich"}}}), encoding="utf-8")
        paths.profiles_file().write_text("{kaputt")
        c = AppConfig.load()
        self.assertEqual(list(c.profiles), ["von früher"])
        self.assertIn("Version 5", c.repaired)

    def test_daily_copies_are_limited(self):
        self.config("a")
        now = time.time()
        for d in range(30):
            configbackup.daily(now + d * 86400)
        self.assertEqual(len(list(configbackup.folder().glob("*_profiles.json"))), configbackup.KEEP_DAYS)

    def test_export_and_import(self):
        c = self.config("a", "b")
        paths.write_private(paths.vault_file(), b"geheim-verschluesselt")
        paths.write_private(paths.known_hosts_file(), b"h1 ssh-ed25519 ALT\nh2 ssh-ed25519 ZWEI\n")
        target = self.dir / "x.vcbackup"
        self.assertEqual(sorted(configbackup.export(target)), ["known_hosts", "profiles.json", "vault.bin"])
        c.data["profiles"] = {"c": profile(22)}
        c.save()
        paths.write_private(paths.known_hosts_file(), b"h1 ssh-ed25519 NEU\n")
        files = configbackup.read(target)
        self.assertEqual(configbackup.summary(files), (2, 1, 3))
        self.assertEqual(configbackup.restore(files), 1)            # hier nie abgeglichen → angehalten
        c.frozen = True
        c.save()
        new = AppConfig.load()
        self.assertEqual((list(new.profiles), new.data["sync_pairs"][0]["paused"]), (["a", "b"], True))
        kh = paths.known_hosts_file().read_text()
        self.assertIn("h1 ssh-ed25519 NEU", kh)                     # ein hier bestätigter Schlüssel bleibt
        self.assertNotIn("ALT", kh)
        self.assertIn("h2 ssh-ed25519 ZWEI", kh)
        self.assertTrue(list(configbackup.folder().glob("vor-import-*_profiles.json")))

    def test_foreign_files_are_rejected(self):
        import zipfile
        bad = self.dir / "b.zip"
        for content in (None, {"info.json": "{}"}, {"info.json": json.dumps({"kind": configbackup.MARK})},
                        {"info.json": json.dumps({"kind": configbackup.MARK}), "profiles.json": "[]"}):
            if content is None:
                bad.write_bytes(b"kein zip")
            else:
                with zipfile.ZipFile(bad, "w") as z:
                    for k, v in content.items():
                        z.writestr(k, v)
            with self.assertRaises(configbackup.BackupError):
                configbackup.read(bad)


class Ui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_light_theme_never_translates_twice(self):
        from vanguard_commander.ui import theme
        self.assertFalse(set(theme._LIGHT) & set(theme._LIGHT.values()))
        self.assertEqual(set(theme._SOFT), set(theme._SOFT_LIGHT))
        used = set(re.findall(r"#[0-9a-f]{6}\b", theme.APP_QSS))
        self.assertFalse(used - set(theme._LIGHT) - set(theme._LIGHT.values()))

    def test_paste_asks_only_when_lines_run_at_once(self):
        from PyQt6.QtGui import QGuiApplication
        from vanguard_commander.ui.terminal import MODE_BRACKETED_PASTE, TerminalWidget
        t, sent, asked = TerminalWidget(11), [], []
        t.send_bytes.connect(sent.append)
        answer = [False]
        t.confirm_paste = lambda text: asked.append(text) or answer[0]
        clip = QGuiApplication.clipboard()
        for text, n_asked, n_sent in (("ls", 0, 1), ("ls\n", 0, 2), ("a\nb\n", 1, 2)):
            clip.setText(text)
            t.paste()
            self.assertEqual((len(asked), len(sent)), (n_asked, n_sent), text)
        answer[0] = True
        t.paste()
        self.assertEqual((asked[-1], bytes(sent[-1])), ("a\nb\n", b"a\rb\r"))
        t.screen.mode.add(MODE_BRACKETED_PASTE)
        t.paste()
        self.assertEqual((len(asked), len(sent)), (2, 4))

    def test_vault_guard(self):
        from vanguard_commander.ui.watch import VaultGuard
        from PyQt6.QtCore import QObject

        class Main(QObject):
            config = mock.Mock(data={"vault_lock_min": 5})
            vault = mock.Mock(is_unlocked=True)
            _session_secrets = {("a", "b"): "x"}
            log = mock.Mock()
        m = Main()
        g = VaultGuard(m)
        g.tick()
        m.vault.lock.assert_not_called()
        g._last -= 301
        m.config.data["vault_lock_min"] = 0
        g.tick()
        m.vault.lock.assert_not_called()
        m.config.data["vault_lock_min"] = 5
        g.tick()
        m.vault.lock.assert_called_once()
        self.assertEqual(m._session_secrets, {})
        self.app.removeEventFilter(g)
        g.timer.stop()


if __name__ == "__main__":
    unittest.main()
