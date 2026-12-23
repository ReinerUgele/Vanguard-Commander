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

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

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
        self.cfg.preview = False           # Vorschau hat eigene Tests (PreviewTests)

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
        self.after_receive(eng.local, lambda: (self.Rdir / "fluechtig.txt").unlink())
        eng.run(Task())
        self.assertTrue((self.L / "fluechtig.txt").exists())
        res = self.run_sync()
        self.assertEqual(res["hochladen"], 0, "darf nicht zurück auf den Server")
        self.assertEqual(res["papierkorb_lokal"], 1)
        self.assertFalse((self.L / "fluechtig.txt").exists())

    @staticmethod
    def after_receive(side, action):
        """``action`` genau dann ausführen, wenn ``side`` die Dateien gerade geschrieben hat."""
        real = side.receive

        def receive(*a, **kw):
            res = real(*a, **kw)
            action()
            return res
        side.receive = receive

    def test_change_right_after_download_is_not_missed(self):
        """Server-Datei ändert sich, während der Lauf noch arbeitet → der nächste Lauf muss die neue Fassung holen
        (bis 6.5.0 Beta 1 blieb der PC für immer auf der alten)."""
        self.touch(self.Rdir / "report.md", b"Fassung 1")
        eng = self.engine()
        self.after_receive(eng.local, lambda: self.touch(self.Rdir / "report.md", b"Fassung 2, laenger", time.time() + 5))
        self.assertEqual(eng.run(Task())["status"], "synchron")
        self.assertEqual((self.L / "report.md").read_bytes(), b"Fassung 1")
        self.assertEqual(self.run_sync()["herunterladen"], 1)
        self.assertEqual((self.L / "report.md").read_bytes(), b"Fassung 2, laenger")

    def test_change_right_after_upload_is_not_missed(self):
        self.touch(self.L / "auftrag.md", b"Fassung 1")
        eng = self.engine()
        self.after_receive(eng.remote, lambda: self.touch(self.L / "auftrag.md", b"Fassung 2, laenger", time.time() + 5))
        eng.run(Task())
        self.assertEqual(self.run_sync()["hochladen"], 1)
        self.assertEqual((self.Rdir / "auftrag.md").read_bytes(), b"Fassung 2, laenger")

    def test_missed_change_of_older_version_is_repaired_once(self):
        """Stand aus einer älteren Fassung: neue Zeit und Größe des Servers, aber alte Prüfsumme."""
        self.touch(self.Rdir / "report.md", b"alt")
        self.run_sync()
        self.touch(self.Rdir / "report.md", b"neu und laenger", time.time() + 50)
        b = self.db.base()["report.md"]
        st = (self.Rdir / "report.md").stat()
        b.r_size, b.r_mtime = st.st_size, float(int(st.st_mtime))
        self.db.set_base([b])
        self.assertEqual(self.run_sync()["herunterladen"], 0, "so sah der Fehler aus: unbemerkt")
        self.db.put("source_stat_ok", "")
        self.assertEqual(self.run_sync()["herunterladen"], 1)
        self.assertEqual((self.L / "report.md").read_bytes(), b"neu und laenger")
        self.assertEqual(self.db.get("source_stat_ok"), "1")

    def test_target_edited_during_run_is_not_overwritten(self):
        """Jemand speichert die PC-Datei zwischen Auflisten und Überschreiben → nicht überschreiben, dann Konflikt."""
        self.touch(self.L / "a.md", b"v1")
        self.run_sync()
        self.touch(self.Rdir / "a.md", b"vom server", time.time() + 10)
        eng = self.engine()
        plan = eng.plan(Task())
        self.touch(self.L / "a.md", b"gerade gespeichert", time.time() + 20)
        res = eng.run(Task(), plan=plan)
        self.assertEqual(res["später"], 1)
        self.assertEqual((self.L / "a.md").read_bytes(), b"gerade gespeichert")
        self.assertEqual(self.run_sync()["konflikte"], 1)

    def test_missing_pc_folder_changes_nothing(self):
        """PC-Ordner umbenannt oder Laufwerk weg: kein leerer Ordner, keine Löschungen – auch bei kleinen Paaren."""
        for i in range(4):
            self.touch(self.L / f"{i}.md", b"x")
        self.run_sync()
        self.L.rename(self.tmp / "umbenannt")
        with self.assertRaises(RuntimeError) as cm:
            self.run_sync()
        self.assertIn("nicht da", str(cm.exception))
        self.assertFalse(self.L.exists(), "keinen leeren Ordner anlegen")
        self.assertEqual(len(tree(self.Rdir)), 4)

    def test_missing_server_folder_changes_nothing(self):
        for i in range(4):
            self.touch(self.L / f"{i}.md", b"x")
        self.run_sync()
        self.Rdir.rename(self.tmp / "ausgehaengt")
        with self.assertRaises(RuntimeError) as cm:
            self.run_sync()
        self.assertIn("auf dem Server ist nicht da", str(cm.exception))
        self.assertFalse(self.Rdir.exists())
        self.assertEqual(len(tree(self.L)), 4)

    def test_empty_side_asks_even_for_small_pairs(self):
        """Nicht eingebundenes Laufwerk: Der Einhängepunkt ist da, aber leer."""
        for i in range(4):
            self.touch(self.L / f"{i}.md", b"x")
        self.run_sync()
        for f in self.Rdir.glob("*.md"):
            f.unlink()
        res = self.run_sync()
        self.assertEqual(res["status"], "notbremse")
        self.assertIn("leer", res["notbremse"])
        self.assertEqual(len(tree(self.L)), 4)

    def test_unreadable_folder_is_not_a_deletion(self):
        """Ein nicht lesbarer Ordner (Rechte, gesperrt) fehlt in der Liste – gelöscht ist deshalb nichts."""
        for i in range(30):
            self.touch(self.L / f"{i}.md", b"x")
        self.touch(self.L / "wichtig" / "a.md", b"a")
        self.touch(self.L / "wichtig" / "b.md", b"b")
        self.run_sync()
        self.touch(self.Rdir / "wichtig" / "a.md", b"neu auf dem server", time.time() + 10)
        eng = self.engine()
        real = eng.local.list

        def listing(rules):
            out = real(rules)
            eng.local.unreadable = {"wichtig"}
            return {k: v for k, v in out.items() if not k.startswith("wichtig/")}
        eng.local.list = listing
        res = eng.run(Task())
        self.assertEqual((res["status"], res["nicht_lesbar"], res["papierkorb_server"]), ("synchron", 1, 0))
        self.assertEqual((self.Rdir / "wichtig" / "b.md").read_bytes(), b"b")
        self.assertEqual((self.L / "wichtig" / "a.md").read_bytes(), b"a", "bis dahin bleibt alles, wie es ist")
        res = self.run_sync()                          # wieder lesbar: normal weiter
        self.assertEqual(res["herunterladen"], 1)
        self.assertSame()

    def test_idle_run_lists_each_side_once(self):
        self.touch(self.L / "a.md", b"a")
        self.run_sync()
        eng = self.engine()
        n = {"l": 0, "r": 0}
        for key, side in (("l", eng.local), ("r", eng.remote)):
            real = side.list
            side.list = lambda rules, real=real, key=key: (n.__setitem__(key, n[key] + 1), real(rules))[1]
        eng.run(Task())
        self.assertEqual(n, {"l": 1, "r": 1})

    def test_initial_server_is_original(self):
        """Erster Abgleich: Server ist das Original → PC wird angeglichen, danach normal beidseitig."""
        self.touch(self.Rdir / "gleich.md", b"g")
        self.touch(self.L / "gleich.md", b"g")
        self.touch(self.Rdir / "bericht.md", b"server-fassung")
        self.touch(self.L / "bericht.md", b"alte pc-fassung")
        self.touch(self.Rdir / "neu_auf_server.md", b"n")
        self.touch(self.L / "nur_pc.md", b"veraltet")
        first = self.run_sync(initial="remote")
        self.assertEqual(first["status"], "vorschau", "Angleichen muss immer erst fragen")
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

    # ---------------------------------------------------------------- Ausnahmen, Vorschau, Wächter (12.12.)
    def test_default_groups_and_content_markers(self):
        """Standard-Gruppen und Erkennung nach Inhalt – auf beiden Seiten (PC-Liste per os.walk, Server per Scan)."""
        for side in (self.L, self.Rdir):
            tag = "pc" if side == self.L else "srv"
            for rel in (".env", "proj/node_modules/x.js", "proj/meine_umgebung/pyvenv.cfg",
                        "proj/meine_umgebung/lib/a.py", "rust/target/debug/bin", "c1/CACHEDIR.TAG", "c1/blob",
                        "Thumbs.db", ".git/HEAD", "x/__pycache__/m.pyc", "notiz.md~"):
                self.touch(side / tag / rel, b"weg")
            for rel in ("rust/Cargo.toml", "other/target/keep.txt", "environment/notes.md", "doc.md", "build/out.txt"):
                self.touch(side / tag / rel, b"bleibt")
        res = self.run_sync()
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        want = sorted(f"{t}/{r}" for t in ("pc", "srv") for r in
                      ("rust/Cargo.toml", "other/target/keep.txt", "environment/notes.md", "doc.md", "build/out.txt"))
        # auf der jeweils anderen Seite darf nur das Erlaubte angekommen sein
        self.assertEqual(sorted(k for k in tree(self.Rdir) if k.startswith("pc/")), [w for w in want if w.startswith("pc/")])
        self.assertEqual(sorted(k for k in tree(self.L) if k.startswith("srv/")), [w for w in want if w.startswith("srv/")])

    def test_gitignore_of_source(self):
        self.touch(self.L / ".gitignore", b"# Kommentar\n*.log\n/build/\n!wichtig.log\n")
        for rel in ("a.log", "wichtig.log", "build/out.bin", "sub/build/bleibt.txt", "x.md"):
            self.touch(self.L / rel, b"1")
        res = self.run_sync(direction="up")
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(sorted(tree(self.Rdir)), [".gitignore", "sub/build/bleibt.txt", "x.md"])
        res = self.run_sync(direction="up", use_gitignore=False)
        self.assertEqual(sorted(tree(self.Rdir)), [".gitignore", "a.log", "build/out.bin", "sub/build/bleibt.txt",
                                                   "wichtig.log", "x.md"])

    def test_preview_first_run_and_changed_excludes(self):
        self.touch(self.L / "docs" / "a.md", b"a" * 100)
        self.touch(self.L / "Vault" / "luna.db", b"d" * 5000)
        self.touch(self.L / ".env", b"PASSWORT=x")
        first = self.run_sync(preview=True)
        self.assertEqual(first["status"], "vorschau")
        self.assertIn("Erster Abgleich", first["notbremse"])
        self.assertEqual(tree(self.Rdir), {}, "vor der Bestätigung nichts übertragen")
        plan = first["plan"]
        self.assertEqual({t for t, _n, _b in plan.preview}, {"docs", "Vault"})
        self.assertTrue(any("Datenbanken" in w for w in plan.warnings), plan.warnings)
        self.assertFalse(any("Geheimnisse" in w for w in plan.warnings), ".env ist ausgeschlossen")
        res = self.run_sync(preview=True, allow=True)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertNotIn(".env", tree(self.Rdir))
        self.touch(self.L / "docs" / "b.md", b"b")
        self.assertEqual(self.run_sync(preview=True)["status"], "synchron", "bestätigt: normaler Lauf ohne Vorschau")
        # Gruppe „Geheimnisse“ abgewählt → Ausnahmen geändert → erst Vorschau, mit Warnung
        groups = [g for g in __import__("vanguard_commander.sync.excludes", fromlist=["x"]).default_group_ids()
                  if g != "secrets"]
        res = self.run_sync(preview=True, groups=groups)
        self.assertEqual(res["status"], "vorschau")
        self.assertIn("Ausnahmen geändert", res["notbremse"])
        self.assertTrue(any("Geheimnisse" in w for w in res["plan"].warnings), res["plan"].warnings)
        self.assertNotIn(".env", tree(self.Rdir))

    def test_repeat_guard(self):
        self.touch(self.L / "live.db", b"0")
        self.touch(self.L / "ruhig.md", b"r")
        for i in range(1, 5):                               # 4 Übertragungen sind erlaubt, die 5. nicht
            self.touch(self.L / "live.db", str(i).encode() * 10, time.time() + i * 10)
            res = self.run_sync(repeat_max=4)
            self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.touch(self.L / "live.db", b"neu" * 10, time.time() + 100)
        res = self.run_sync(repeat_max=4)
        self.assertEqual(res["status"], "wiederholt")
        self.assertIn("live.db", res["notbremse"])
        self.assertNotEqual((self.Rdir / "live.db").read_bytes(), b"neu" * 10, "angehalten = nicht übertragen")
        self.db.put_list("repeat_ok", ["live.db"])          # „Datei ist gewollt live“
        res = self.run_sync(repeat_max=4)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "live.db").read_bytes(), b"neu" * 10)

    def test_trash_size_limit_and_large_files(self):
        kb600 = 600 * 1024
        self.touch(self.L / "a.bin", b"1" * kb600)
        self.touch(self.L / "gross.bin", b"g" * (2 * MB))
        self.run_sync()
        self.touch(self.L / "a.bin", b"2" * kb600, time.time() + 10)
        res = self.run_sync(trash_max_mb=1)
        self.assertEqual(trash(self.Rdir), {"a.bin": b"1" * kb600})
        time.sleep(1.1)                                     # neuer Papierkorb-Eintrag (Sekunden im Namen)
        self.touch(self.L / "a.bin", b"3" * kb600, time.time() + 20)
        res = self.run_sync(trash_max_mb=1)
        self.assertEqual(trash(self.Rdir), {"a.bin": b"2" * kb600}, "ältester Eintrag muss raus")
        self.assertEqual(res["papierkorb_aufgeräumt"], 1)
        self.assertTrue(0 < res["papierkorb_bytes"] <= MB, res["papierkorb_bytes"])
        log = self.db.run_log(res["run_id"])
        self.assertTrue(any(e["action"] == "papierkorb" and "Größengrenze" in e["detail"] for e in log), log)
        # Dateien über trash_skip_mb: nicht in den Papierkorb, nur protokolliert
        self.touch(self.L / "gross.bin", b"h" * (2 * MB), time.time() + 30)
        res = self.run_sync(trash_max_mb=0, trash_skip_mb=1)
        self.assertNotIn("gross.bin", trash(self.Rdir))
        self.assertTrue(any("nicht in den Papierkorb" in e["detail"] for e in self.db.run_log(res["run_id"])))

    def test_excluded_later_stays_or_goes_to_target_trash(self):
        for rel in ("a.md", "logs/x.log", "logs/y.log", "tmp/z.txt"):
            self.touch(self.L / rel, b"1")
        self.run_sync(direction="up")
        self.touch(self.Rdir / "logs" / "y.log", b"am ziel geaendert", time.time() + 50)
        # „liegen lassen“ (Standard): tmp/ ausgeschlossen, am Ziel bleibt alles
        res = self.run_sync(direction="up", excludes=["tmp/"])
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertTrue((self.Rdir / "tmp" / "z.txt").exists())
        # „am Ziel in den Papierkorb“: nur was der Sync dorthin gebracht hat und dort unverändert ist
        self.db.put("trash_excluded", "1")
        res = self.run_sync(direction="up", excludes=["tmp/", "logs/"])
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertFalse((self.Rdir / "logs" / "x.log").exists())
        self.assertEqual(trash(self.Rdir).get("logs/x.log"), b"1")
        self.assertEqual((self.Rdir / "logs" / "y.log").read_bytes(), b"am ziel geaendert", "am Ziel geändert → bleibt")
        self.assertTrue((self.Rdir / "tmp" / "z.txt").exists(), "schon vorher ausgeschlossen → bleibt")
        self.assertTrue((self.L / "logs" / "x.log").exists(), "an der Quelle wird nie etwas gelöscht")
        self.assertEqual(self.db.get("trash_excluded"), "")

    # ---------------------------------------------------------------- Konflikte beidseitig (12.12.)
    def _both_changed(self, name="k.md"):
        self.touch(self.L / name, b"basis")
        self.run_sync()
        self.touch(self.L / name, b"pc-fassung", time.time() + 20)
        self.touch(self.Rdir / name, b"server-fassung", time.time() + 40)

    def test_conflict_server_wins_and_undo(self):
        self._both_changed()
        res = self.run_sync(conflict="remote", trash_days=0)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.L / "k.md").read_bytes(), b"server-fassung")
        self.assertEqual(trash(self.L).get("k.md"), b"pc-fassung", "Verlierer immer im Papierkorb, auch wenn er aus ist")
        self.assertFalse([k for k in tree(self.L) if "Konflikt" in k], "keine Konfliktkopie")
        hist = self.db.get_json("conflict_history", [])
        self.assertEqual([(h["rel"], h["loser"], h["win"]) for h in hist], [("k.md", "l", "remote")])
        # Rückgängig: PC-Fassung zurück, der nächste Abgleich bringt sie auf den Server
        self.engine().undo_decision(hist[0])
        self.assertEqual((self.L / "k.md").read_bytes(), b"pc-fassung")
        self.assertEqual(self.db.get_json("conflict_history", []), [])
        res = self.run_sync(conflict="remote", trash_days=30)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "k.md").read_bytes(), b"pc-fassung")
        self.assertIn(b"server-fassung", trash(self.Rdir).values(), "die Server-Fassung bleibt im Papierkorb")

    def test_conflict_pc_wins(self):
        self._both_changed()
        res = self.run_sync(conflict="local")
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "k.md").read_bytes(), b"pc-fassung")
        self.assertEqual(trash(self.Rdir).get("k.md"), b"server-fassung")

    def test_conflict_ask_then_decide(self):
        self._both_changed()
        res = self.run_sync(conflict="ask")
        self.assertEqual(res["status"], "Entscheidung nötig")
        self.assertEqual((self.L / "k.md").read_bytes(), b"pc-fassung", "ohne Entscheidung bleibt alles, wie es ist")
        self.assertEqual((self.Rdir / "k.md").read_bytes(), b"server-fassung")
        ask = self.db.get_json("ask_pending", [])
        self.assertEqual(len(ask), 1)
        a = ask[0]
        self.assertEqual((a["rel"], a["l_size"], a["r_size"]), ("k.md", 10, 14))
        self.assertGreater(a["r_mtime"], a["l_mtime"], "Server-Fassung ist neuer")
        # veraltete Entscheidung (Datei inzwischen geändert) → wird nicht angewendet, sondern neu gefragt
        self.db.put_json("decisions", {"k.md": {"win": "local", "l": "falsch", "r": a["r_sha"]}})
        self.assertEqual(self.run_sync(conflict="ask")["status"], "Entscheidung nötig")
        self.db.put_json("decisions", {"k.md": {"win": "local", "l": a["l_sha"], "r": a["r_sha"]}})
        res = self.run_sync(conflict="ask")
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual((self.Rdir / "k.md").read_bytes(), b"pc-fassung")
        self.assertEqual(trash(self.Rdir).get("k.md"), b"server-fassung")
        self.assertEqual(self.db.get_json("decisions", {}), {})
        self.assertEqual(self.db.get_json("ask_pending", []), [])

    def test_conflict_ask_keep_both(self):
        self._both_changed()
        a = (self.run_sync(conflict="ask"), self.db.get_json("ask_pending", [])[0])[1]
        self.db.put_json("decisions", {"k.md": {"win": "copy", "l": a["l_sha"], "r": a["r_sha"]}})
        res = self.run_sync(conflict="ask")
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(len([k for k in tree(self.Rdir) if "Konflikt" in k]), 1)

    # ---------------------------------------------------------------- Pfade und Verknüpfungen (16.12.)
    @unittest.skipIf(os.name == "nt", "Verknüpfungen brauchen unter Windows Adminrechte")
    def test_symlink_on_pc_cannot_redirect_download(self):
        outside = Path(tempfile.mkdtemp())
        (self.L / "docs").symlink_to(outside, target_is_directory=True)
        self.touch(self.Rdir / "docs" / "neu.md", b"vom server")
        res = self.run_sync(direction="down")
        self.assertEqual(list(outside.iterdir()), [], "nie über eine Verknüpfung aus dem Sync-Ordner hinaus schreiben")
        self.assertTrue(res["errors"] or res["status"] != "synchron")

    @unittest.skipIf(os.name == "nt", "Verknüpfungen brauchen unter Windows Adminrechte")
    def test_symlink_on_server_cannot_redirect_upload(self):
        outside = Path(tempfile.mkdtemp())
        (self.Rdir / "docs").symlink_to(outside, target_is_directory=True)
        self.touch(self.L / "docs" / "neu.md", b"vom pc")
        self.touch(self.L / "ok.md", b"ok")
        res = self.run_sync(direction="up")
        self.assertEqual(list(outside.iterdir()), [], "auf dem Server nie über eine Verknüpfung hinaus schreiben")
        self.assertIn("docs/neu.md", res["errors"])
        self.assertEqual((self.Rdir / "ok.md").read_bytes(), b"ok", "der Rest läuft normal")

    def test_profile_reports_mirror(self):
        """Profil „Luna-Berichte“: nur Server → PC, Server gewinnt, keine Konfliktkopien, kein Papierkorb,
        auf dem Server wird nichts angelegt oder gelöscht."""
        kw = dict(direction="down", conflict="source", trash_days=0,
                  excludes=["*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite3*", "*.zst", "*.tar*", "*.zip",
                            "__pycache__/", "*.pyc", ".env", "*schluessel*", "* (Konflikt *"])
        self.touch(self.Rdir / "report_1.md", b"r1")
        self.touch(self.Rdir / "luna.db", b"db")
        self.touch(self.Rdir / "backup.tar.zst", b"t")
        self.touch(self.Rdir / "api_schluessel.txt", b"geheim")
        self.touch(self.Rdir / "alt (Konflikt Helheim 2026-12-10 22-41).md", b"k")
        self.touch(self.Rdir / ".env", b"PASSWORT=x")
        before = sorted(p.name for p in self.Rdir.rglob("*"))
        res = self.run_sync(**kw)
        self.assertEqual(res["status"], "synchron", res.get("errors"))
        self.assertEqual(sorted(tree(self.L)), ["report_1.md"])
        # PC und Server ändern dieselbe Datei → Server gewinnt, keine Kopie, kein Papierkorb
        self.touch(self.L / "report_1.md", b"am pc verkritzelt", time.time() + 5)
        self.touch(self.Rdir / "report_1.md", b"r1 neu", time.time() + 10)
        self.touch(self.L / "eigene_notiz.md", b"bleibt")
        res = self.run_sync(**kw)
        self.assertEqual((res["konflikte"], res["herunterladen"]), (0, 1))
        self.assertEqual((self.L / "report_1.md").read_bytes(), b"r1 neu")
        self.assertEqual(trash(self.L), {})
        # nur am PC geändert → wird wieder durch die Server-Fassung ersetzt
        self.touch(self.L / "report_1.md", b"nochmal am pc", time.time() + 20)
        self.run_sync(**kw)
        self.assertEqual((self.L / "report_1.md").read_bytes(), b"r1 neu")
        self.assertEqual((self.L / "eigene_notiz.md").read_bytes(), b"bleibt", "eigene Dateien am PC bleiben")
        # auf dem Server wurde nichts angelegt, geändert oder gelöscht
        self.assertEqual(sorted(p.name for p in self.Rdir.rglob("*")), before)
        self.assertFalse((self.Rdir / ".vanguard-sync").exists())
        # Server löscht einen Bericht → am PC weg (Papierkorb aus)
        (self.Rdir / "report_1.md").unlink()
        res = self.run_sync(**kw)
        self.assertFalse((self.L / "report_1.md").exists())

    def test_profile_inbox(self):
        """Profil „Luna-Eingang“: nur PC → Server, nie löschen; was der Server abholt, wird nicht erneut geschickt."""
        kw = dict(direction="up", propagate_deletes=False, resend_missing=False)
        self.touch(self.L / "auftrag_1.md", b"a1")
        self.touch(self.L / "bogen_2.csv", b"b2")
        self.run_sync(**kw)
        self.assertEqual(sorted(tree(self.Rdir)), ["auftrag_1.md", "bogen_2.csv"])
        (self.Rdir / "auftrag_1.md").unlink()          # Claude Code hat den Auftrag übernommen
        res = self.run_sync(**kw)
        self.assertEqual(res["hochladen"], 0, "abgeholte Datei nicht erneut schicken")
        self.assertFalse((self.Rdir / "auftrag_1.md").exists())
        self.touch(self.L / "auftrag_1.md", b"a1 korrigiert", time.time() + 10)
        res = self.run_sync(**kw)
        self.assertEqual(res["hochladen"], 1, "geänderte Datei wird wieder geschickt")
        (self.L / "bogen_2.csv").unlink()              # am PC gelöscht → am Server bleibt sie
        self.run_sync(**kw)
        self.assertTrue((self.Rdir / "bogen_2.csv").exists())
        self.assertFalse((self.L / ".vanguard-sync").exists(), "am PC wird nichts angelegt")

    def test_initial_must_match_direction(self):
        self.touch(self.L / "nur_pc.md", b"x")
        self.touch(self.Rdir / "server.md", b"s")
        res = self.run_sync(direction="down", initial="local")
        self.assertFalse((self.Rdir / "nur_pc.md").exists(), "„nur herunterladen“ lädt nie hoch")
        self.assertTrue((self.L / "server.md").exists())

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
        self.assertEqual(first["status"], "vorschau", "erster Abgleich mit so vielen Dateien muss erst fragen")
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
        self.touch(self.L / "b.md", b"original")
        eng = self.engine()
        plan = eng.plan(Task())
        (self.L / "a.md").write_bytes(b"verfaelscht")          # normale Änderung: kommt beim nächsten Mal dran
        st = (self.L / "b.md").stat()
        (self.L / "b.md").write_bytes(b"ORIGINAL")             # gleiche Größe und Zeit, anderer Inhalt: echter Fehler
        os.utime(self.L / "b.md", ns=(st.st_atime_ns, st.st_mtime_ns))
        res = eng.run(Task(), plan=plan)
        self.assertEqual(res["später"], 1)
        self.assertIn("Prüfsumme", res["errors"]["b.md"])
        self.assertEqual(tree(self.Rdir), {}, "falsche Datei darf nicht am Zielort liegen")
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
        eng.remote.sha_abs = lambda paths, cancelled=lambda: False, sizes=None: {p: "0" * 64 for p in real(paths)}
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

    def test_find_and_sftp_list_the_same(self):
        """Der schnelle Weg (ein find-Aufruf) muss genau dasselbe liefern wie SFTP Ordner für Ordner."""
        names = ["a.md", "mit leer zeichen.txt", "ümläut/ß.md", "tief/er/noch/x", "'quote\"$HOME`id`.md", "-rf",
                 "zeile\numbruch.txt", ".versteckt/y"]
        for n in names:
            self.touch(self.Rdir / n, b"x" * len(n), 1_700_000_000.9)
        (self.Rdir / "leer").mkdir()
        (self.Rdir / "link").symlink_to(self.Rdir / "a.md")
        b = self.make_remote().backend
        fast = b._find_scan(str(self.Rdir))
        self.assertIsNotNone(fast)
        files, dirs, bad = b._sftp_scan(str(self.Rdir), strict=True)
        key = lambda f: f["full"]  # noqa: E731
        self.assertEqual(sorted(fast[0], key=key), sorted(files, key=key))
        self.assertEqual(sorted(fast[1]), sorted(dirs))
        self.assertEqual((bad, len(files)), ([], len(names)))

    def test_without_gnu_find_sftp_takes_over(self):
        self.touch(self.Rdir / "a.md", b"a")
        b = self.make_remote().backend
        b._FIND = "exit 97"
        self.assertIsNone(b._find_scan(str(self.Rdir)))
        self.assertEqual([f["full"] for f in b.scan_tree(str(self.Rdir))[0]], [str(self.Rdir / "a.md")])

    def test_restat_matches_listing(self):
        side = self.make_remote()
        for n in ("a.md", "x y/ü'.md"):
            self.touch(self.Rdir / n, b"abc", 1_700_000_000.9)
        want = side.list([])
        self.assertEqual(side.restat(["a.md", "x y/ü'.md", "fehlt.md"]), want)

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
