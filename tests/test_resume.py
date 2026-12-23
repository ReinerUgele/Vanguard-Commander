# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Fortsetzen abgebrochener Übertragungen, Überspringen gleicher Dateien, parallele Kleindateien.

SSH-Teil: echter SFTP-Server (paramiko) auf localhost. Daemon-Teil: echter Daemon-Prozess (nur Linux).
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander import transfer  # noqa: E402
from vanguard_commander.backends import BackendError, DaemonBackend, SshBackend  # noqa: E402
from vanguard_commander.protocol import DaemonError  # noqa: E402

MB = 1024 * 1024
logging.getLogger("paramiko").setLevel(logging.CRITICAL)   # gewollte Abbrüche nicht als Fehler loggen


class FakeSignal:
    def __init__(self):
        self.seen = []

    def emit(self, v):
        self.seen.append(v)


class FakeTask:
    def __init__(self, cancel_after_bytes: int | None = None):
        self.progress = FakeSignal()
        self.limit = cancel_after_bytes

    def cancelled(self) -> bool:
        if self.limit is None:
            return False
        done = max([v[1] for v in self.progress.seen if v[0] == "bytes"] or [0])
        return done >= self.limit


def stopper(limit: int):
    seen = [0]

    def on_bytes(n, counted=True):
        seen[0] += n

    return on_bytes, (lambda: seen[0] >= limit), seen


class HelperTest(unittest.TestCase):
    def test_fmt_duration(self):
        self.assertEqual(transfer.fmt_duration(42), "42 s")
        self.assertEqual(transfer.fmt_duration(61), "1 min 01 s")
        self.assertEqual(transfer.fmt_duration(754), "12 min")
        self.assertEqual(transfer.fmt_duration(3 * 3600 + 5 * 60), "3 h 05 min")

    def test_should_skip(self):
        self.assertTrue(transfer.should_skip(10, 1000, 10, 1000))
        self.assertTrue(transfer.should_skip(10, 1000, 10, 999))      # Toleranz
        self.assertTrue(transfer.should_skip(10, 1000, 10, 5000))     # Ziel neuer
        self.assertFalse(transfer.should_skip(10, 1000, 11, 5000))    # Größe anders
        self.assertFalse(transfer.should_skip(10, 1000, 10, 900))     # Ziel älter
        self.assertFalse(transfer.should_skip(10, 1000, 10, None))    # unbekannt → übertragen

    def test_key_changes_with_source(self):
        self.assertNotEqual(transfer.resume_key("/a", 5, 100), transfer.resume_key("/a", 5, 101))
        self.assertEqual(transfer.resume_key("/a", 5, 100.4), transfer.resume_key("/a", 5, 100.0))


class SshResumeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from sftp_stub import StubServer
        cls.tmp = Path(tempfile.mkdtemp(prefix="vg-ssh-"))
        cls.srv_root = cls.tmp / "server"
        cls.srv_root.mkdir()
        cls.server = StubServer(str(cls.srv_root))
        cls.client = cls.server.client()

        class Conn:
            profile = {"ssh_user": "tester"}
            open_sftp = cls.client.open_sftp

        cls.backend = SshBackend(Conn())
        cls.local = cls.tmp / "local"
        cls.local.mkdir()

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.close()

    def test_upload_resume(self):
        data = os.urandom(20 * MB + 123)
        src = self.local / "gross.bin"
        src.write_bytes(data)
        os.utime(src, (1_700_000_000, 1_700_000_000))
        on_bytes, stop, _ = stopper(11 * MB)
        with self.assertRaises(BackendError):
            self.backend.push_file(src, "/gross.bin", on_bytes, stop, mtime=src.stat().st_mtime)
        parts = list(self.srv_root.glob(".gross.bin.vcpart-*"))
        self.assertEqual(len(parts), 1, "Teildatei muss liegen bleiben")
        self.assertGreaterEqual(parts[0].stat().st_size, transfer.RESUME_MIN)
        self.assertFalse((self.srv_root / "gross.bin").exists())
        events = []
        resumed = self.backend.push_file(src, "/gross.bin", lambda n, counted=True: events.append((n, counted)),
                                         mtime=src.stat().st_mtime)
        self.assertTrue(resumed)
        self.assertFalse(events[0][1], "Vorhandener Teil zählt nicht zur Geschwindigkeit")
        self.assertEqual(sum(n for n, _ in events), len(data))
        self.assertEqual((self.srv_root / "gross.bin").read_bytes(), data)
        self.assertEqual(int((self.srv_root / "gross.bin").stat().st_mtime), 1_700_000_000)
        self.assertEqual(list(self.srv_root.glob(".gross.bin.vcpart-*")), [])

    def test_small_cancel_leaves_nothing(self):
        src = self.local / "klein.bin"
        src.write_bytes(os.urandom(4 * MB))
        on_bytes, stop, _ = stopper(2 * MB)
        with self.assertRaises(BackendError):
            self.backend.push_file(src, "/klein.bin", on_bytes, stop)
        time.sleep(0.2)
        self.assertEqual(list(self.srv_root.glob(".klein.bin.vcpart-*")), [])

    def test_changed_source_starts_over(self):
        src = self.local / "wechsel.bin"
        src.write_bytes(os.urandom(12 * MB))
        on_bytes, stop, _ = stopper(9 * MB)
        with self.assertRaises(BackendError):
            self.backend.push_file(src, "/wechsel.bin", on_bytes, stop)
        new = os.urandom(12 * MB)
        src.write_bytes(new)
        os.utime(src, (2_000_000_000, 2_000_000_000))
        self.assertFalse(self.backend.push_file(src, "/wechsel.bin"))
        self.assertEqual((self.srv_root / "wechsel.bin").read_bytes(), new)

    def test_download_resume(self):
        data = os.urandom(18 * MB + 7)
        (self.srv_root / "film.bin").write_bytes(data)
        os.utime(self.srv_root / "film.bin", (1_600_000_000, 1_600_000_000))
        dst = self.local / "film.bin"
        on_bytes, stop, _ = stopper(10 * MB)
        with self.assertRaises(BackendError):
            self.backend.pull_file("/film.bin", dst, on_bytes, stop, size=len(data), mtime=1_600_000_000)
        parts = list(self.local.glob("film.bin.*.vanguard-part"))
        self.assertEqual(len(parts), 1)
        self.assertTrue(self.backend.pull_file("/film.bin", dst, size=len(data), mtime=1_600_000_000))
        self.assertEqual(dst.read_bytes(), data)
        self.assertEqual(int(dst.stat().st_mtime), 1_600_000_000)
        self.assertEqual(list(self.local.glob("film.bin.*.vanguard-part")), [])

    def test_jobs_skip_parallel_and_batch(self):
        tree = self.local / "baum"
        (tree / "sub").mkdir(parents=True)
        for i in range(25):
            (tree / ("sub" if i % 2 else "") / f"f{i}.txt").write_bytes(os.urandom(1000 + i))
        (tree / "gross.bin").write_bytes(os.urandom(17 * MB))
        task = FakeTask()
        res = transfer.upload_job(self.backend, [tree], "/", task)
        self.assertEqual((res["count"], res["errors"]), (26, []))
        for p in tree.rglob("*"):
            if p.is_file():
                remote = self.srv_root / "baum" / p.relative_to(tree)
                self.assertEqual(remote.read_bytes(), p.read_bytes(), p)
        # zweiter Lauf: alles schon da → nichts übertragen
        res = transfer.upload_job(self.backend, [tree], "/", FakeTask(), skip_same=True)
        self.assertEqual((res["count"], res["skipped"]), (0, 26))
        # eine Datei ändern → nur diese
        time.sleep(1.1)
        (tree / "f0.txt").write_bytes(b"geaendert und laenger")
        res = transfer.upload_job(self.backend, [tree], "/", FakeTask(), skip_same=True)
        self.assertEqual((res["count"], res["skipped"]), (1, 25))
        # herunterladen + überspringen
        back = self.local / "zurueck"
        back.mkdir()
        entries = [{"full": "/baum", "name": "baum", "dir": True}]
        res = transfer.download_job(self.backend, entries, back, FakeTask())
        self.assertEqual((res["count"], res["errors"]), (26, []))
        self.assertEqual((back / "baum" / "f0.txt").read_bytes(), b"geaendert und laenger")
        res = transfer.download_job(self.backend, entries, back, FakeTask(), skip_same=True)
        self.assertEqual((res["count"], res["skipped"]), (0, 26))

    def test_job_cancel_then_resume(self):
        d = self.local / "abbruch"
        d.mkdir()
        big = os.urandom(30 * MB)
        (d / "a.bin").write_bytes(big)
        res = transfer.upload_job(self.backend, [d], "/", FakeTask(cancel_after_bytes=12 * MB))
        self.assertTrue(res["cancelled"])
        res = transfer.upload_job(self.backend, [d], "/", FakeTask(), skip_same=True)
        self.assertEqual((res["count"], res["resumed"], res["errors"]), (1, 1, []))
        self.assertEqual((self.srv_root / "abbruch" / "a.bin").read_bytes(), big)


class LocalDeleteTest(unittest.TestCase):
    def test_delete_for_good(self):
        tmp = Path(tempfile.mkdtemp(prefix="vg-del-"))
        d = tmp / "Mond27022026"
        (d / "a" / "b").mkdir(parents=True)
        for i in range(30):
            (d / ("a/b" if i % 2 else "a") / f"f{i}.tif").write_bytes(b"x" * 10)
        ro = d / "a" / "schreibgeschuetzt.txt"
        ro.write_text("x")
        os.chmod(ro, 0o444)
        res = transfer.delete_local_job([str(d)], FakeTask())
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["files"], 31)
        self.assertFalse(d.exists())

    def test_refuses_roots(self):
        self.assertTrue(transfer.local_delete_problem(Path(Path.home().anchor)))
        self.assertTrue(transfer.local_delete_problem(Path.home()))
        self.assertEqual(transfer.local_delete_problem(Path.home() / "irgendwas"), "")


class SshMoveTest(unittest.TestCase):
    def setUp(self):
        from sftp_stub import StubServer
        self.tmp = Path(tempfile.mkdtemp(prefix="vg-mv-"))
        self.srv = self.tmp / "server"
        self.srv.mkdir()
        self.server = StubServer(str(self.srv))
        client = self.server.client()
        self.cmds = []
        cmds = self.cmds

        class Conn:
            profile = {"ssh_user": "tester"}
            open_sftp = client.open_sftp

            def exec(self, cmd, timeout=120, stdin_data=None):
                cmds.append(cmd)
                return 0, "", ""

        self.client = client
        self.backend = SshBackend(Conn())

    def tearDown(self):
        self.client.close()
        self.server.close()

    def test_upload_move_deletes_sources_and_empty_dirs(self):
        src = self.tmp / "ordner"
        (src / "unter").mkdir(parents=True)
        for i in range(12):
            (src / ("unter" if i % 3 else "") / f"d{i}.bin").write_bytes(os.urandom(5000 + i))
        expected = {p.relative_to(src): p.read_bytes() for p in src.rglob("*") if p.is_file()}
        res = transfer.upload_job(self.backend, [src], "/", FakeTask(), move=True)
        self.assertEqual((res["errors"], res["moved"]), ([], 12))
        self.assertFalse(src.exists(), "leere Quellordner müssen weg sein")
        for rel, data in expected.items():
            self.assertEqual((self.srv / "ordner" / rel).read_bytes(), data)

    def test_upload_move_keeps_skipped(self):
        src = self.tmp / "teil"
        src.mkdir()
        (src / "schon_da.txt").write_text("gleich")
        (src / "neu.txt").write_text("neu")
        (self.srv / "teil").mkdir()
        transfer.upload_job(self.backend, [src / "schon_da.txt"], "/teil", FakeTask())   # liegt schon am Ziel
        res = transfer.upload_job(self.backend, [src], "/", FakeTask(), skip_same=True, move=True)
        self.assertEqual((res["skipped"], res["moved"]), (1, 1))
        self.assertTrue((src / "schon_da.txt").exists(), "übersprungene Quelle bleibt")
        self.assertFalse((src / "neu.txt").exists())

    def test_download_move(self):
        base = self.srv / "daten" / "fotos"
        (base / "a").mkdir(parents=True)
        for i in range(8):
            (base / ("a" if i % 2 else "") / f"b{i}.tif").write_bytes(os.urandom(3000))
        dst = self.tmp / "hier"
        dst.mkdir()
        res = transfer.download_job(self.backend, [{"full": "/daten/fotos", "name": "fotos", "dir": True}], dst,
                                    FakeTask(), move=True)
        self.assertEqual((res["errors"], res["moved"]), ([], 8))
        self.assertEqual(len(list((dst / "fotos").rglob("*.tif"))), 8)
        self.assertEqual(list(base.rglob("*.tif")), [])
        rm = [c for c in self.cmds if c.startswith("rmdir")]
        self.assertEqual(rm, ["rmdir -- /daten/fotos/a /daten/fotos 2>/dev/null; true"])

    def test_move_refuses_system_paths(self):
        with self.assertRaises(BackendError):
            self.backend.remove_file("/etc/passwd")


class DropTask(FakeTask):
    """Kappt nach ``after`` Bytes einmal alle Verbindungen des Test-Servers (simulierter Abbruch)."""

    def __init__(self, server, after, block_reconnect=False):
        super().__init__()
        self.server, self.after, self.block = server, after, block_reconnect
        self.dropped = False

    def emit_hook(self, v):
        if not self.dropped and v[0] == "bytes" and v[1] >= self.after:
            self.dropped = True
            if self.block:
                self.server.refuse = True
            for t in list(self.server.transports):
                t.close()


class ReconnectTest(unittest.TestCase):
    def setUp(self):
        from sftp_stub import StubServer
        self.tmp = Path(tempfile.mkdtemp(prefix="vg-rc-"))
        (self.tmp / "server").mkdir()
        self.server = StubServer(str(self.tmp / "server"))
        server = self.server

        class Conn:
            profile = {"ssh_user": "tester"}
            reconnects = 0

            def __init__(self):
                self.client = server.client()

            def open_sftp(self):
                return self.client.open_sftp()

            def is_alive(self):
                t = self.client.get_transport()
                return t is not None and t.is_active()

            def reconnect(self):
                self.client.close()
                self.client = server.client()
                self.reconnects += 1

        self.conn = Conn()
        self.backend = SshBackend(self.conn)
        self.old_waits = transfer.RECONNECT_WAITS
        transfer.RECONNECT_WAITS = (0.2, 0.2, 0.2)
        self.src = self.tmp / "fotos"
        self.src.mkdir()
        for i in range(300):
            (self.src / f"bild_{i:04d}.tif").write_bytes(os.urandom(40_000))
        (self.src / "video.mov").write_bytes(os.urandom(25 * MB))

    def tearDown(self):
        transfer.RECONNECT_WAITS = self.old_waits
        self.server.close()

    def _task(self, **kw):
        task = DropTask(self.server, **kw)
        orig = task.progress.emit

        def emit(v):
            orig(v)
            task.emit_hook(v)

        task.progress.emit = emit
        return task

    def test_drop_reconnects_and_completes(self):
        task = self._task(after=6 * MB)
        res = transfer.upload_job(self.backend, [self.src], "/", task)
        self.assertTrue(task.dropped)
        self.assertEqual(res["errors"], [])
        self.assertGreaterEqual(self.conn.reconnects, 1)
        for p in self.src.iterdir():
            self.assertEqual((self.tmp / "server" / "fotos" / p.name).read_bytes(), p.read_bytes(), p.name)

    def test_drop_without_reconnect_stops_quickly(self):
        task = self._task(after=6 * MB, block_reconnect=True)
        t0 = time.monotonic()
        res = transfer.upload_job(self.backend, [self.src], "/", task)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertLessEqual(len(res["errors"]), 3, res["errors"][:5])
        self.assertTrue(any("Neuverbinden fehlgeschlagen" in e for e in res["errors"]))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(sys.platform.startswith("linux"), "Der Daemon läuft nur auf Linux-Servern")
class DaemonResumeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="vg-dres-"))
        cls.secret = os.urandom(32).hex().encode()
        (cls.tmp / "daemon.secret").write_bytes(cls.secret + b"\n")
        cls.port = free_port()
        env = dict(os.environ, VANGUARD_PORT=str(cls.port), VANGUARD_SECRET_FILE=str(cls.tmp / "daemon.secret"),
                   VANGUARD_HOST_NS="0")
        daemon = ROOT / "vanguard_commander" / "server" / "vanguard_node_daemon.py"
        cls.proc = subprocess.Popen([sys.executable, "-u", str(daemon)], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

        class Conn:
            profile = {"ssh_user": "tester"}

            def open_daemon_channel(self, port, timeout=10):
                return socket.create_connection(("127.0.0.1", port), timeout=timeout)

        cls.backend = DaemonBackend(Conn(), cls.port, cls.secret)
        cls.backend.ping()
        cls.work = cls.tmp / "work"
        cls.work.mkdir()

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)

    def test_features(self):
        self.assertTrue(self.backend.can_resume)

    def test_upload_resume(self):
        data = os.urandom(20 * MB + 5)
        src = self.tmp / "up.bin"
        src.write_bytes(data)
        remote = str(self.work / "up.bin")
        on_bytes, stop, _ = stopper(11 * MB)
        with self.assertRaises((DaemonError, BackendError)):
            self.backend.push_file(src, remote, on_bytes, stop, mtime=1_650_000_000)
        time.sleep(0.5)                      # der Daemon merkt den Abbruch beim nächsten recv
        self.assertEqual(len(list(self.work.glob(".up.bin.vcpart-*"))), 1)
        self.assertTrue(self.backend.push_file(src, remote, mtime=1_650_000_000))
        self.assertEqual(Path(remote).read_bytes(), data)
        self.assertEqual(int(os.stat(remote).st_mtime), 1_650_000_000)
        self.assertEqual(list(self.work.glob(".up.bin.vcpart-*")), [])

    def test_download_resume_and_changed_source(self):
        data = os.urandom(19 * MB)
        remote = self.work / "down.bin"
        remote.write_bytes(data)
        os.utime(remote, (1_640_000_000, 1_640_000_000))
        dst = self.tmp / "down.bin"
        on_bytes, stop, _ = stopper(10 * MB)
        with self.assertRaises((DaemonError, BackendError)):
            self.backend.pull_file(str(remote), dst, on_bytes, stop, size=len(data), mtime=1_640_000_000)
        self.assertEqual(len(list(self.tmp.glob("down.bin.*.vanguard-part"))), 1)
        self.assertTrue(self.backend.pull_file(str(remote), dst, size=len(data), mtime=1_640_000_000))
        self.assertEqual(dst.read_bytes(), data)
        self.assertEqual(int(dst.stat().st_mtime), 1_640_000_000)
        # Server-Datei ändert sich nach einem Abbruch → kein Fortsetzen mit altem Teil
        on_bytes, stop, _ = stopper(10 * MB)
        dst2 = self.tmp / "down2.bin"
        with self.assertRaises((DaemonError, BackendError)):
            self.backend.pull_file(str(remote), dst2, on_bytes, stop, size=len(data), mtime=1_640_000_000)
        new = os.urandom(19 * MB)
        remote.write_bytes(new)
        st = remote.stat()
        self.assertFalse(self.backend.pull_file(str(remote), dst2, size=st.st_size, mtime=int(st.st_mtime)))
        self.assertEqual(dst2.read_bytes(), new)

    def test_server_copy_and_move(self):
        from vanguard_commander import servercopy
        src = self.work / "quelle"
        (src / "tief").mkdir(parents=True)
        (src / "tief" / "x.bin").write_bytes(os.urandom(3 * MB))
        (src / "y.txt").write_text("hallo")
        ziel = self.work / "ziel"
        ziel.mkdir()
        task = FakeTask()
        res = servercopy.paste_job(self.backend, [str(src)], str(ziel), task, move=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual((ziel / "quelle" / "tief" / "x.bin").read_bytes(), (src / "tief" / "x.bin").read_bytes())
        self.assertTrue(src.exists())
        self.assertTrue(any(v[0] == "plan" for v in task.progress.seen))
        # verschieben auf derselben Platte: sofort
        ziel2 = self.work / "ziel2"
        ziel2.mkdir()
        res = servercopy.paste_job(self.backend, [str(src)], str(ziel2), FakeTask(), move=True)
        self.assertTrue(res["ok"] and res["instant"], res)
        self.assertFalse(src.exists())
        self.assertEqual((ziel2 / "quelle" / "y.txt").read_text(), "hallo")
        # Unsinn wird abgewiesen
        for sources, dest in (([str(ziel2 / "quelle")], str(ziel2)),
                              ([str(ziel2)], str(ziel2 / "quelle")),
                              (["/etc"], str(ziel))):
            with self.assertRaises(servercopy.PasteError, msg=(sources, dest)):
                servercopy.check_paste(sources, dest, move=True)

    def test_server_copy_cancel_kills_process(self):
        from vanguard_commander import servercopy
        cmd = servercopy.paste_command(["/x y"], "/z", False, False, "/tmp/p.pid")
        self.assertIn("exec cp -a -- '/x y' /z/", cmd)
        self.assertIn("echo $$ > /tmp/p.pid", cmd)

    def test_scan_has_mtime(self):
        d = self.work / "scan"
        d.mkdir()
        (d / "x").write_text("1")
        files, _ = self.backend.scan(str(d))
        self.assertIn("mtime", files[0])


if __name__ == "__main__":
    unittest.main()
