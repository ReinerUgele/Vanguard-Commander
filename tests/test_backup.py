# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sicherung von Server zu Server: nie löschen, alte Fassungen behalten, Prüfsummen auf beiden Servern."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from test_sync import Task, trash, tree  # noqa: E402

from vanguard_commander.config import KEEP_FOREVER, normalize_sync_pair, rename_profile_in_pairs, sync_overlap  # noqa: E402
from vanguard_commander.sync import LocalSide, PairConfig, RelaySource, RelayTarget, RemoteSide, StateDB, SyncEngine  # noqa: E402
from vanguard_commander.sync import relay  # noqa: E402

PROFILES = {"minipc": {"host": "10.0.0.2"}, "nas": {"host": "10.0.0.3"}, "minipc2": {"host": "10.0.0.2"}}


def pair(**kw):
    return normalize_sync_pair({"id": "x", "name": "n", "local": "/daten", "profile": "nas", "remote": "/shares/x",
                                "kind": "backup", "source_profile": "minipc", **kw})


class ConfigTest(unittest.TestCase):
    def test_backup_can_never_delete(self):
        p = pair(direction="both", propagate_deletes=True, conflict="remote", initial="remote", resend_missing=False,
                 trash_days=KEEP_FOREVER)
        self.assertEqual((p["direction"], p["propagate_deletes"], p["conflict"], p["initial"], p["resend_missing"]),
                         ("up", False, "source", "merge", True))
        self.assertEqual(p["trash_days"], KEEP_FOREVER)

    def test_source_server_only_for_backups(self):
        self.assertIsNone(pair(kind="sync"))
        self.assertIsNone(pair(local="C:\\daten"))
        self.assertEqual(pair(source_profile="", local="C:\\daten")["source_profile"], "")

    def test_overlap(self):
        a = pair()
        self.assertIsNone(sync_overlap(a, [], PROFILES))
        # dieselbe Quelle darf gleichzeitig synchronisiert werden, dasselbe Ziel nicht
        sync = normalize_sync_pair({"id": "s", "local": "/pc", "profile": "minipc", "remote": "/daten"})
        self.assertIsNone(sync_overlap(a, [sync], PROFILES))
        self.assertIsNone(sync_overlap(sync, [a], PROFILES))
        other = normalize_sync_pair({"id": "s", "local": "/pc", "profile": "nas", "remote": "/shares"})
        self.assertEqual(sync_overlap(a, [other], PROFILES)[1], "Server")
        # Quelle und Ziel ineinander auf demselben Server (auch über ein zweites Profil)
        self.assertIsNotNone(sync_overlap(pair(profile="minipc2", remote="/daten/sicherung"), [], PROFILES))
        self.assertIsNone(sync_overlap(pair(profile="minipc2", remote="/mnt/ssd2/daten"), [], PROFILES))
        # vom PC: derselbe PC-Ordner in Sync und Sicherung ist erlaubt, in zwei Syncs nicht
        b = pair(source_profile="", local="/pc")
        self.assertIsNone(sync_overlap(b, [sync], PROFILES))
        sync2 = normalize_sync_pair({"id": "t", "local": "/pc/unter", "profile": "nas", "remote": "/a"})
        self.assertEqual(sync_overlap(sync2, [sync], PROFILES)[1], "PC")

    def test_profile_rename_follows(self):
        ps = [pair(), pair(profile="minipc", source_profile="nas")]
        self.assertEqual(rename_profile_in_pairs(ps, "nas", "Regal"), 2)
        self.assertEqual((ps[0]["profile"], ps[1]["source_profile"]), ("Regal", "Regal"))


class RelayTest(unittest.TestCase):
    """Zwei Ordner stehen für zwei Server; Befehle und SFTP laufen echt über einen kleinen SSH-Server."""

    @classmethod
    def setUpClass(cls):
        if not sys.platform.startswith("linux") or not shutil.which("bash"):
            raise unittest.SkipTest("braucht Linux")
        from sftp_stub import StubServer
        cls.server = StubServer("/", allow_exec=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vg-backup-"))
        self.src, self.dst, self.spool = self.tmp / "quelle", self.tmp / "ziel", self.tmp / "zwischen"
        self.src.mkdir()
        self.db = StateDB(self.tmp / "s.sqlite")
        self.addCleanup(self.db.close)

    def backend(self):
        from vanguard_commander.backends import SshBackend
        from vanguard_commander.ssh import SshConnection
        import sftp_stub
        c = SshConnection({"host": "127.0.0.1", "ssh_port": self.server.port, "ssh_user": sftp_stub.USER,
                           "auth": "password"}, self.tmp / "known")
        from vanguard_commander.ssh import HostKeyUnknown
        try:
            c.connect(password=sftp_stub.PASSWORD)
        except HostKeyUnknown as e:
            c.connect(password=sftp_stub.PASSWORD, accept_fp=e.fingerprint)
        self.addCleanup(c.close)
        return SshBackend(c, "Test")

    def run_backup(self, same=False, task=None, allow=True, keep=KEEP_FOREVER, **kw):
        cfg = PairConfig("sicherung", str(self.src), str(self.dst), direction="up", propagate_deletes=False,
                         conflict="source", trash_days=keep, trash_max_mb=0, local_label="minipc", remote_label="nas", **kw)
        a, b = self.backend(), self.backend()
        return SyncEngine(cfg, RelaySource(a, str(self.src), "minipc"),
                          RelayTarget(b, str(self.dst), "nas", self.spool, same), self.db).run(task or Task(), allow)

    def fill(self):
        (self.src / "a b").mkdir()
        (self.src / "a b" / "übung 'x'.txt").write_bytes(b"eins")
        (self.src / "gross.bin").write_bytes(os.urandom(3 * 1024 * 1024))
        (self.src / "leer").write_bytes(b"")

    def check(self, same):
        self.fill()
        first = self.run_backup(same, allow=False)
        self.assertEqual(first["status"], "vorschau")            # erst zeigen, dann übertragen
        self.assertFalse((self.dst / "gross.bin").exists())
        res = self.run_backup(same)
        self.assertEqual(res["status"], "synchron", res["errors"])
        self.assertEqual(tree(self.src), tree(self.dst))
        self.assertEqual(int((self.src / "gross.bin").stat().st_mtime), int((self.dst / "gross.bin").stat().st_mtime))
        # geändert → alte Fassung bleibt; gelöscht → bleibt am Ziel
        (self.src / "a b" / "übung 'x'.txt").write_bytes(b"zwei!")
        (self.src / "leer").unlink()
        res = self.run_backup(same)
        self.assertEqual((res["status"], res["hochladen"], res["papierkorb_server"]), ("synchron", 1, 0))
        self.assertEqual((self.dst / "a b" / "übung 'x'.txt").read_bytes(), b"zwei!")
        self.assertTrue((self.dst / "leer").exists())
        self.assertEqual(trash(self.dst), {"a b/übung 'x'.txt": b"eins"})
        # nichts zu tun
        self.assertEqual(self.run_backup(same)["hochladen"], 0)
        # Quelle unangetastet, Zwischenordner leer
        self.assertFalse((self.src / ".vanguard-sync").exists())
        self.assertEqual(list(self.spool.iterdir()) if self.spool.exists() else [], [])

    def test_two_servers(self):
        self.check(same=False)

    def test_same_server_copies_there(self):
        self.check(same=True)
        self.assertFalse(self.spool.exists())

    def test_batches(self):
        for i in range(7):
            (self.src / f"f{i}").write_bytes(bytes([i]) * 1000)
        with mock.patch.object(relay, "BATCH_BYTES", 2500):
            res = self.run_backup()
        self.assertEqual(res["status"], "synchron", res["errors"])
        self.assertEqual(tree(self.src), tree(self.dst))

    def test_old_versions_are_kept_forever(self):
        self.fill()
        self.run_backup()
        old = self.dst / ".vanguard-sync" / "papierkorb" / "2001-01-01" / "10-00-00"
        old.mkdir(parents=True)
        (old / "alt.txt").write_bytes(b"alt")
        (self.src / "neu").write_bytes(b"neu")
        self.run_backup()
        self.assertTrue((old / "alt.txt").exists())
        (self.src / "neu2").write_bytes(b"neu")
        self.run_backup(keep=30)
        self.assertFalse((old / "alt.txt").exists())

    def test_no_space_on_pc(self):
        self.fill()
        with mock.patch.object(relay.shutil, "disk_usage", return_value=mock.Mock(free=1024)):
            res = self.run_backup()
        self.assertEqual(res["status"], "Fehler")
        self.assertIn("zu wenig Platz", next(iter(res["errors"].values())))
        self.assertEqual(tree(self.dst), {})

    def test_abort_resumes_without_fetching_again(self):
        self.fill()
        t = Task()
        stop = threading.Event()
        real = RemoteSide.receive

        def broken(side, items, stamp, task):          # NAS geht aus, nachdem alles geholt ist
            stop.set()
            return {it["rel"]: "Verbindung weg" for it in items}

        with mock.patch.object(RemoteSide, "receive", broken):
            res = self.run_backup(task=t)
        self.assertEqual(res["status"], "Fehler")
        self.assertTrue(stop.is_set())
        self.assertTrue(any(self.spool.iterdir()))
        with mock.patch.object(RemoteSide, "export", side_effect=AssertionError("noch einmal geholt")):
            res = self.run_backup()
        self.assertEqual(res["status"], "synchron", res["errors"])
        self.assertEqual(tree(self.src), tree(self.dst))
        self.assertIs(RemoteSide.receive, real)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_missing_source_changes_nothing(self):
        self.fill()
        self.run_backup()
        before = tree(self.dst)
        self.src.rename(self.tmp / "weg")
        with self.assertRaises(RuntimeError) as e:
            self.run_backup()
        self.assertIn("Quell-Server", str(e.exception))
        self.assertFalse(self.src.exists())
        self.assertEqual(tree(self.dst), before)

    def test_plain_local_source_still_works(self):
        self.fill()
        cfg = PairConfig("s", str(self.src), str(self.dst), direction="up", propagate_deletes=False, conflict="source")
        res = SyncEngine(cfg, LocalSide(self.src), RelayTarget(self.backend(), str(self.dst), "nas", self.spool),
                         self.db).run(Task(), True)
        self.assertEqual(res["status"], "synchron", res["errors"])
        self.assertEqual(tree(self.src), tree(self.dst))


if __name__ == "__main__":
    unittest.main()
