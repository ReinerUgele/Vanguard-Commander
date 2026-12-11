# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sync-Kern: Pflichttests aus der Übergabe (Abschnitt 8) – immer gegen Testordner, nie gegen echte Daten.

Zweimal ausgeführt: lokal ↔ lokal (läuft überall) und lokal ↔ Server über einen echten Daemon (Linux).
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

from vanguard_commander.sync import LocalSide, PairConfig, RemoteSide, StateDB, SyncEngine, conflict_name  # noqa: E402
from vanguard_commander.sync.sides import excluded  # noqa: E402

MB = 1024 * 1024
logging.getLogger("paramiko").setLevel(logging.CRITICAL)


class Sig:
    def __init__(self):
        self.seen = []

    def emit(self, v):
        self.seen.append(v)


class Task:
    def __init__(self, cancel_after_bytes=None):
        self.progress = Sig()
        self.limit = cancel_after_bytes

    def cancelled(self):
        if self.limit is None:
            return False
        return max([v[1] for v in self.progress.seen if v[0] == "bytes"] or [0]) >= self.limit


def tree(root: Path) -> dict[str, bytes]:
    out = {}
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        if p.is_file() and not rel.startswith(".vanguard-sync/"):
            out[rel] = p.read_bytes()
    return out


def trash(root: Path) -> dict[str, bytes]:
    base = root / ".vanguard-sync" / "papierkorb"
    if not base.exists():
        return {}
    # papierkorb/<Datum>/<Uhrzeit>/<Pfad>
    return {"/".join(p.relative_to(base).parts[2:]): p.read_bytes() for p in base.rglob("*") if p.is_file()}


class Base:
    """Gemeinsame Fälle; Unterklassen liefern die rechte Seite."""
    remote_side = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vg-sync-"))
        self.L = self.tmp / "links"
        self.Rdir = self.tmp / "rechts"
        self.L.mkdir()
        self.Rdir.mkdir()
        self.db = StateDB(self.tmp / "state.sqlite")
        self.cfg = PairConfig("test", str(self.L), str(self.Rdir), local_label="helheim", remote_label="regin")

    def tearDown(self):
        self.db.close()

    def engine(self, **kw):
        for k, v in kw.items():
            setattr(self.cfg, k, v)
        return SyncEngine(self.cfg, LocalSide(self.L, "helheim"), self.make_remote(), self.db)

    def run_sync(self, allow=False, task=None, **kw):
        return self.engine(**kw).run(task or Task(), allow_destructive=allow)

    def assertSame(self):
        self.assertEqual(tree(self.L), tree(self.Rdir))

    def touch(self, p: Path, data: bytes, mtime=None):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if mtime:
            os.utime(p, (mtime, mtime))

    # ---------------------------------------------------------------- Fälle
    def test_new_left_and_right(self):
        self.touch(self.L / "a.md", b"links")
        self.touch(self.Rdir / "unter" / "b.md", b"rechts")
        res = self.run_sync()
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertSame()
        self.assertEqual(tree(self.L)["unter/b.md"], b"rechts")
        again = self.run_sync()                       # zweiter Lauf: nichts mehr zu tun
        self.assertEqual((again["hochladen"], again["herunterladen"]), (0, 0))

    def test_change_one_side(self):
        self.touch(self.L / "a.md", b"v1")
        self.run_sync()
        time.sleep(0.05)
        self.touch(self.Rdir / "a.md", b"v2 vom server", time.time() + 5)
        res = self.run_sync()
        self.assertEqual(res["herunterladen"], 1)
        self.assertEqual((self.L / "a.md").read_bytes(), b"v2 vom server")
        self.assertEqual(trash(self.L)["a.md"], b"v1", "überschriebene Fassung muss im Papierkorb liegen")

    def test_conflict_keeps_both(self):
        self.touch(self.L / "bericht.md", b"basis")
        self.run_sync()
        self.touch(self.L / "bericht.md", b"links geaendert", time.time() + 10)
        self.touch(self.Rdir / "bericht.md", b"rechts geaendert!", time.time() + 20)
        res = self.run_sync()
        self.assertEqual(res["konflikte"], 1)
        t = tree(self.L)
        self.assertEqual(t["bericht.md"], b"rechts geaendert!")
        copies = [k for k in t if k.startswith("bericht (Konflikt helheim")]
        self.assertEqual(len(copies), 1, t.keys())
        self.assertEqual(t[copies[0]], b"links geaendert")
        self.assertSame()

    def test_delete_goes_to_trash(self):
        self.touch(self.L / "weg.txt", b"x")
        self.touch(self.L / "bleibt.txt", b"y")
        self.run_sync()
        (self.L / "weg.txt").unlink()
        res = self.run_sync()
        self.assertEqual(res["papierkorb_server"], 1)
        self.assertFalse((self.Rdir / "weg.txt").exists())
        self.assertEqual(trash(self.Rdir)["weg.txt"], b"x")
        self.assertSame()
        self.assertEqual(self.run_sync()["papierkorb_server"], 0)

    def test_delete_here_change_there(self):
        self.touch(self.L / "doc.md", b"alt")
        self.run_sync()
        (self.L / "doc.md").unlink()
        self.touch(self.Rdir / "doc.md", b"neu auf dem server", time.time() + 10)
        res = self.run_sync()
        self.assertEqual(res["papierkorb_server"], 0)
        self.assertEqual((self.L / "doc.md").read_bytes(), b"neu auf dem server")

    def test_rename(self):
        self.touch(self.L / "alt name.md", b"inhalt")
        self.run_sync()
        os.rename(self.L / "alt name.md", self.L / "neuer name.md")
        self.run_sync()
        self.assertSame()
        self.assertIn("alt name.md", trash(self.Rdir))

    def test_umlauts_and_spaces(self):
        self.touch(self.L / "Übergabe für Luna" / "Größe & Maß (v2).md", "ä ö ü ß €".encode())
        self.touch(self.Rdir / "Ordner mit Leerzeichen" / "datei 'mit' quotes.txt", b"q")
        res = self.run_sync()
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertSame()

    def test_binary_line_endings_kept(self):
        self.touch(self.L / "win.txt", b"a\r\nb\r\n")
        self.run_sync()
        self.assertEqual((self.Rdir / "win.txt").read_bytes(), b"a\r\nb\r\n")

    def test_clock_skew_harmless(self):
        self.touch(self.L / "x.md", b"1")
        self.touch(self.L / "y.md", b"2")
        self.run_sync()
        for p in self.Rdir.glob("*.md"):           # Server-Uhr „geht“ 3 Jahre vor
            os.utime(p, (time.time() + 3 * 365 * 86400,) * 2)
        res = self.run_sync()
        self.assertEqual((res["hochladen"], res["herunterladen"], res["konflikte"]), (0, 0, 0))
        self.touch(self.L / "x.md", b"1 geaendert", time.time() - 10 * 86400)   # lokale Zeit in der Vergangenheit
        res = self.run_sync()
        self.assertEqual(res["hochladen"], 1)
        self.assertEqual((self.Rdir / "x.md").read_bytes(), b"1 geaendert")

    def test_brake(self):
        for i in range(60):
            self.touch(self.L / f"f{i}.txt", str(i).encode())
        self.run_sync()
        for i in range(55):
            (self.L / f"f{i}.txt").unlink()
        res = self.run_sync()
        self.assertEqual(res["status"], "notbremse")
        self.assertEqual(len(list(self.Rdir.glob("f*.txt"))), 60, "Notbremse darf nichts löschen")
        res = self.run_sync(allow=True)
        self.assertEqual(res["papierkorb_server"], 55)
        self.assertSame()

    def test_excludes(self):
        self.touch(self.L / ".git" / "HEAD", b"ref")
        self.touch(self.L / "__pycache__" / "x.pyc", b"c")
        self.touch(self.L / "a.tmp", b"t")
        self.touch(self.L / "~$Bericht.docx", b"w")
        self.touch(self.L / "pruefkatalog" / "geheim.md", b"g")
        self.touch(self.L / "ok.md", b"ok")
        self.run_sync(excludes=["pruefkatalog/"])
        self.assertEqual(sorted(tree(self.Rdir)), ["ok.md"])

    def test_open_database_is_left_alone(self):
        """Eine Datenbank mit -wal/-shm daneben ist geöffnet: weder sie noch ihre Arbeitsdateien übertragen."""
        self.touch(self.Rdir / "Vault" / "luna.db", b"db-inhalt")
        self.touch(self.Rdir / "Vault" / "luna.db-wal", b"wal")
        self.touch(self.Rdir / "Vault" / "luna.db-shm", b"shm")
        self.touch(self.Rdir / "Vault" / "zu.db", b"geschlossen")
        self.touch(self.L / "Vault" / "luna.db", b"alte lokale fassung")
        res = self.run_sync()
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "Vault" / "luna.db").read_bytes(), b"db-inhalt", "offene DB nie überschreiben")
        self.assertEqual((self.L / "Vault" / "luna.db").read_bytes(), b"alte lokale fassung")
        self.assertFalse((self.L / "Vault" / "luna.db-wal").exists())
        self.assertFalse((self.L / "Vault" / "luna.db-shm").exists())
        self.assertEqual((self.L / "Vault" / "zu.db").read_bytes(), b"geschlossen", "geschlossene DB wird übertragen")
        self.assertEqual(res["übersprungen"], 1)
        # Datenbank geschlossen → jetzt normal abgleichen (beide neu und verschieden → Konfliktkopie)
        (self.Rdir / "Vault" / "luna.db-wal").unlink()
        (self.Rdir / "Vault" / "luna.db-shm").unlink()
        res = self.run_sync()
        self.assertEqual(res["konflikte"], 1)

    def test_vanished_during_run_is_not_sent_back(self):
        """Datei wird geholt und verschwindet währenddessen auf dem Server → beim nächsten Mal löschen, nicht
        zurückschicken (so kamen alte -wal-Dateien zurück auf den Server)."""
        self.touch(self.Rdir / "fluechtig.txt", b"kurz da")
        self.touch(self.Rdir / "bleibt.txt", b"b")
        eng = self.engine()
        real = eng.remote.list
        calls = []

        def listing(ex):
            calls.append(1)
            out = real(ex)
            if len(calls) == 2:                     # Liste nach dem Lauf: Datei ist auf dem Server weg
                (self.Rdir / "fluechtig.txt").unlink()
                out = real(ex)
            return out

        eng.remote.list = listing
        eng.run(Task())
        self.assertTrue((self.L / "fluechtig.txt").exists())
        res = self.run_sync()
        self.assertEqual(res["hochladen"], 0, "darf nicht zurück auf den Server")
        self.assertEqual(res["papierkorb_lokal"], 1)
        self.assertFalse((self.L / "fluechtig.txt").exists())

    def test_initial_server_is_original(self):
        """Erster Abgleich: Server ist das Original → PC wird angeglichen, danach normal beidseitig."""
        self.touch(self.Rdir / "gleich.md", b"g")
        self.touch(self.L / "gleich.md", b"g")
        self.touch(self.Rdir / "bericht.md", b"server-fassung")
        self.touch(self.L / "bericht.md", b"alte pc-fassung")
        self.touch(self.Rdir / "neu_auf_server.md", b"n")
        self.touch(self.L / "nur_pc.md", b"veraltet")
        first = self.run_sync(initial="remote")
        self.assertEqual(first["status"], "notbremse", "Angleichen muss immer erst fragen")
        self.assertIn("Server ist das Original", first["notbremse"])
        self.assertTrue((self.L / "nur_pc.md").exists(), "vor der Bestätigung nichts anfassen")
        res = self.run_sync(initial="remote", allow=True)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(tree(self.L), tree(self.Rdir))
        self.assertEqual((self.L / "bericht.md").read_bytes(), b"server-fassung")
        self.assertEqual(trash(self.L)["bericht.md"], b"alte pc-fassung")
        self.assertEqual(trash(self.L)["nur_pc.md"], b"veraltet")
        self.assertEqual(res["konflikte"], 0)
        # danach normal: Änderung am PC geht hoch, ohne zu fragen
        self.touch(self.L / "bericht.md", b"am pc weitergeschrieben", time.time() + 10)
        res = self.run_sync(initial="remote")
        self.assertEqual((res["status"], res["hochladen"]), ("synchron", 1))
        self.assertEqual((self.Rdir / "bericht.md").read_bytes(), b"am pc weitergeschrieben")

    def test_initial_pc_is_original(self):
        self.touch(self.L / "a.md", b"pc")
        self.touch(self.Rdir / "a.md", b"server alt")
        self.touch(self.Rdir / "nur_server.md", b"x")
        res = self.run_sync(initial="local", allow=True)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(tree(self.L), tree(self.Rdir))
        self.assertEqual((self.Rdir / "a.md").read_bytes(), b"pc")
        self.assertEqual(trash(self.Rdir)["nur_server.md"], b"x")

    def test_initial_identical_needs_no_question(self):
        self.touch(self.L / "a.md", b"1")
        self.touch(self.Rdir / "a.md", b"1")
        res = self.run_sync(initial="remote")
        self.assertEqual(res["status"], "synchron")

    def test_unreadable_file_is_skipped(self):
        """Gesperrte Datei (z. B. in Word geöffnet): keine Prüfsumme → überspringen statt abstürzen."""
        self.touch(self.L / "offen.docx", b"v1")
        self.touch(self.L / "frei.md", b"f")
        self.run_sync()
        self.touch(self.L / "offen.docx", b"v2 geaendert", time.time() + 10)
        self.touch(self.L / "neu_gesperrt.md", b"n")
        eng = self.engine()
        real = eng.local.sha
        eng.local.sha = lambda rels, c=lambda: False: {k: v for k, v in real(rels, c).items()
                                                        if k not in ("offen.docx", "neu_gesperrt.md")}
        res = eng.run(Task())
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(res["übersprungen"], 2)
        self.assertEqual((self.Rdir / "offen.docx").read_bytes(), b"v1")
        self.assertFalse((self.Rdir / "neu_gesperrt.md").exists())
        res = self.run_sync()                      # wieder lesbar → wird nachgeholt
        self.assertEqual(res["hochladen"], 2)
        self.assertSame()

    def test_cancel_while_planning_changes_nothing(self):
        self.touch(self.L / "a.md", b"a")
        self.touch(self.Rdir / "b.md", b"b")

        class Cancelled(Task):
            def cancelled(self):
                return True

        res = self.engine().run(Cancelled())
        self.assertEqual(res["status"], "abgebrochen")
        self.assertFalse((self.Rdir / "a.md").exists())
        self.assertFalse((self.L / "b.md").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"),
                         "braucht ein Dateisystem, das solche Namen erlaubt (wie der Linux-Server)")
    def test_names_impossible_on_this_pc_are_skipped(self):
        self.touch(self.Rdir / "Bericht.md", b"gross")
        self.touch(self.Rdir / "bericht.md", b"klein")
        self.touch(self.Rdir / "zeit 12:30.md", b"doppelpunkt")
        self.touch(self.Rdir / "ok.md", b"ok")
        eng = self.engine()
        eng.local.case_insensitive = True
        eng.local.windows_names = True
        res = eng.run(Task())
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(res["übersprungen"], 3)
        self.assertEqual(sorted(tree(self.L)), ["ok.md"])

    def test_one_way_backup_never_deletes(self):
        self.touch(self.L / "a.md", b"a")
        self.run_sync(direction="up", propagate_deletes=False)
        (self.L / "a.md").unlink()
        self.touch(self.Rdir / "nur_auf_ziel.md", b"z")
        self.run_sync(direction="up", propagate_deletes=False)
        self.assertEqual((self.Rdir / "a.md").read_bytes(), b"a")
        self.assertFalse((self.L / "nur_auf_ziel.md").exists())

    def test_one_way_keeps_target_edits(self):
        self.touch(self.L / "a.md", b"a")
        self.run_sync(direction="up")
        self.touch(self.L / "a.md", b"a2", time.time() + 10)
        self.touch(self.Rdir / "a.md", b"eigene fassung", time.time() + 20)
        res = self.run_sync(direction="up")
        self.assertEqual(res["konflikte"], 1)
        self.assertEqual((self.Rdir / "a.md").read_bytes(), b"a2")
        kopie = [p for p in self.Rdir.iterdir() if "Konflikt regin" in p.name]
        self.assertEqual(len(kopie), 1)
        self.assertEqual(kopie[0].read_bytes(), b"eigene fassung")

    def test_many_small_files(self):
        n = self.MANY
        for i in range(n):
            self.touch(self.L / f"d{i % 50}" / f"f{i}.txt", f"datei {i}".encode())
        first = self.run_sync(first_max_files=n // 2)
        self.assertEqual(first["status"], "notbremse", "erster Abgleich mit so vielen Dateien muss erst fragen")
        self.assertIn("Erster Abgleich", first["notbremse"])
        self.assertEqual(tree(self.Rdir), {}, "vor der Bestätigung darf nichts übertragen sein")
        t0 = time.monotonic()
        res = self.run_sync(allow=True)
        dt = time.monotonic() - t0
        self.assertEqual((res["status"], res["hochladen"]), ("synchron", n), res.get("errors"))
        t0 = time.monotonic()
        res = self.run_sync()
        dt2 = time.monotonic() - t0
        print(f"\n  {n} kleine Dateien ({type(self).__name__}): erster Abgleich {dt:.1f} s, "
              f"ohne Änderungen {dt2:.2f} s", file=sys.stderr)
        self.assertEqual(res["hochladen"], 0)


class LocalLocalTest(Base, unittest.TestCase):
    MANY = 10_000 if sys.platform.startswith("linux") else 2_000   # Windows/macOS legen Dateien langsamer an

    def make_remote(self):
        return LocalSide(self.Rdir, "regin")

    def test_tampered_source_detected(self):
        """Datei ändert sich zwischen Prüfsumme und Kopie → darf nicht als „synchron“ gelten."""
        self.touch(self.L / "a.md", b"original")
        eng = self.engine()
        plan = eng.plan(Task())
        (self.L / "a.md").write_bytes(b"verfaelscht")
        res = eng.run(Task(), plan=plan)
        self.assertIn("a.md", res["errors"])
        self.assertIn("Prüfsumme", res["errors"]["a.md"])
        self.assertFalse((self.Rdir / "a.md").exists(), "falsche Datei darf nicht am Zielort liegen")
        res = self.run_sync()                          # nächster Lauf holt es sauber nach
        self.assertSame()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(sys.platform.startswith("linux"), "Der Daemon läuft nur auf Linux-Servern")
class LocalServerTest(Base, unittest.TestCase):
    MANY = 1_000

    @classmethod
    def setUpClass(cls):
        from vanguard_commander.backends import DaemonBackend
        cls.dtmp = Path(tempfile.mkdtemp(prefix="vg-syncd-"))
        secret = os.urandom(32).hex().encode()
        (cls.dtmp / "s").write_bytes(secret + b"\n")
        cls.port = free_port()
        env = dict(os.environ, VANGUARD_PORT=str(cls.port), VANGUARD_SECRET_FILE=str(cls.dtmp / "s"),
                   VANGUARD_HOST_NS="0")
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "vanguard_commander/server/vanguard_node_daemon.py")],
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

        class Conn:
            profile = {"ssh_user": "t"}

            def open_daemon_channel(self, port, timeout=10):
                return socket.create_connection(("127.0.0.1", port), timeout=timeout)

            def is_alive(self):
                return True

        cls.backend = DaemonBackend(Conn(), cls.port, secret)
        cls.backend.ping()

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)

    def make_remote(self):
        return RemoteSide(self.backend, str(self.Rdir), "regin")

    def test_wrong_checksum_on_server_detected(self):
        self.touch(self.L / "a.md", b"echt")
        eng = self.engine()
        real = eng.remote.sha_abs
        eng.remote.sha_abs = lambda paths, cancelled=lambda: False: {p: "0" * 64 for p in real(paths)}
        res = eng.run(Task())
        self.assertIn("a.md", res["errors"])
        self.assertFalse((self.Rdir / "a.md").exists())
        self.assertEqual(list((self.Rdir / ".vanguard-sync" / "tmp").glob("*")), [], "Zwischendatei muss weg")
        res = self.run_sync()
        self.assertEqual(res["status"], "synchron")
        self.assertSame()

    def test_big_file_cancel_and_resume(self):
        data = os.urandom(24 * MB)
        self.touch(self.L / "video.mov", data)
        res = self.run_sync(task=Task(cancel_after_bytes=10 * MB))
        self.assertEqual(res["status"], "abgebrochen")
        self.assertFalse((self.Rdir / "video.mov").exists())
        time.sleep(0.5)
        parts = list((self.Rdir / ".vanguard-sync" / "tmp").glob(".*vcpart*"))
        self.assertEqual(len(parts), 1, "Teildatei für das Fortsetzen muss liegen bleiben")
        task = Task()
        res = self.run_sync(task=task)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "video.mov").read_bytes(), data)
        self.assertTrue(any(v[0] == "resumed" for v in task.progress.seen), "muss fortgesetzt haben")

    def test_big_download_resume(self):
        data = os.urandom(20 * MB)
        self.touch(self.Rdir / "gross.bin", data)
        res = self.run_sync(task=Task(cancel_after_bytes=9 * MB))
        self.assertEqual(res["status"], "abgebrochen")
        self.assertFalse((self.L / "gross.bin").exists())
        res = self.run_sync()
        self.assertEqual((self.L / "gross.bin").read_bytes(), data)


@unittest.skipUnless(sys.platform.startswith("linux"), "braucht bash als „Server“")
class LocalSshTest(Base, unittest.TestCase):
    """Wie bei der NAS: reines SSH (SFTP + Shell-Befehle), kein Daemon. Mit Verbindungsabbruch."""
    MANY = 300

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sftp_stub import StubServer
        cls.server = StubServer("/", allow_exec=True)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def make_remote(self):
        from vanguard_commander.backends import SshBackend
        server = self.server

        class Conn:
            profile = {"ssh_user": "tester"}

            def __init__(self):
                self.client = server.client()
                self.reconnects = 0

            def open_sftp(self):
                return self.client.open_sftp()

            @property
            def transport(self):
                return self.client.get_transport()

            def exec(self, command, timeout=120, stdin_data=None):
                _i, o, e = self.client.exec_command(command, timeout=timeout)
                out, err = o.read().decode("utf-8", "replace"), e.read().decode("utf-8", "replace")
                return o.channel.recv_exit_status(), out, err

            def is_alive(self):
                t = self.client.get_transport()
                return t is not None and t.is_active()

            def reconnect(self):
                self.client.close()
                self.client = server.client()
                self.reconnects += 1

        if not hasattr(self, "_conn"):
            self._conn = Conn()
        return RemoteSide(SshBackend(self._conn), str(self.Rdir), "regin")

    def test_connection_drop_mid_run(self):
        from vanguard_commander import transfer
        old = transfer.RECONNECT_WAITS
        transfer.RECONNECT_WAITS = (0.2, 0.2, 0.2)
        try:
            for i in range(40):
                self.touch(self.L / f"bild_{i:03d}.tif", os.urandom(300_000))
            task = Task()
            orig = task.progress.emit
            dropped = []

            def emit(v):
                orig(v)
                if not dropped and v[0] == "bytes" and v[1] > 4 * MB:
                    dropped.append(1)
                    for t in list(self.server.transports):
                        t.close()

            task.progress.emit = emit
            res = self.run_sync(task=task)
            self.assertTrue(dropped)
            self.assertGreaterEqual(self._conn.reconnects, 1)
            self.assertEqual(res["status"], "synchron", res.get("errors"))
            self.assertSame()
        finally:
            transfer.RECONNECT_WAITS = old


class HelperTest(unittest.TestCase):
    def test_conflict_name(self):
        n = conflict_name("docs/bericht.md", "helheim", time.mktime((2026, 12, 10, 19, 12, 0, 0, 0, -1)))
        self.assertEqual(n, "docs/bericht (Konflikt helheim 2026-12-10 19-12).md")
        self.assertEqual(conflict_name("Makefile", "x", 0).split(" (")[0], "Makefile")

    def test_excluded(self):
        ex = [".git/", "*.tmp", "~$*", "docs/zeugnisse/", "*.lock"]
        self.assertTrue(excluded("a/.git/HEAD", ex))
        self.assertTrue(excluded("x.TMP", ex))
        self.assertTrue(excluded("docs/zeugnisse/z1.md", ex))
        self.assertFalse(excluded("andere/zeugnisse/z1.md", ex))
        self.assertFalse(excluded("gitignore.md", ex))
        self.assertTrue(excluded("~$Bericht.docx", ex))
        luna = ["Vault/*.db", "*.db-wal", "*.db-shm", "logs/", "_archiv"]
        self.assertTrue(excluded("Vault/luna.db", luna))
        self.assertFalse(excluded("docs/luna.db", luna), "Vault/*.db gilt nur ab der Wurzel")
        self.assertTrue(excluded("Vault/luna.db-wal", luna))
        self.assertTrue(excluded("logs/master_system.log", luna))
        self.assertTrue(excluded("docs/_archiv/alt.md", luna), "_archiv ohne / muss auch den Ordner treffen")
        self.assertTrue(excluded("_archiv/x.md", luna))
        self.assertFalse(excluded("docs/archiv_neu.md", luna))

    def test_pause_survives_restart(self):
        p = Path(tempfile.mkdtemp()) / "s.sqlite"
        db = StateDB(p)
        db.put("paused", "1")
        db.close()
        db2 = StateDB(p)
        self.assertEqual(db2.get("paused"), "1")
        db2.close()


if __name__ == "__main__":
    unittest.main()
