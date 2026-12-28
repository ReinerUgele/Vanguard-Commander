# SPDX-License-Identifier: GPL-3.0-or-later
"""Regressionstests für behobene Sicherheitslücken: jeder Test bildet den Angriff nach."""
import hashlib
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vanguard_commander import transfer, vault as vault_mod  # noqa: E402
from vanguard_commander.termfilter import MAX_SEQUENCE, AcsTranslator  # noqa: E402


class Task:
    progress = mock.Mock()

    @staticmethod
    def cancelled():
        return False


class DownloadNames(unittest.TestCase):
    """Namen vom Server dürfen nicht aus dem Zielordner führen."""

    def run_job(self, rels, dirs=("web",), entries=None):
        base = Path(tempfile.mkdtemp())
        dest = base / "Downloads"
        dest.mkdir()
        written = []

        class Backend:
            conn = None

            def scan(self, _p):
                return [{"full": "/srv/" + r, "rel": r, "size": 1, "mtime": 1} for r in rels], list(dirs)

            def pull_file(self, _r, local, *_a, **_k):
                written.append(Path(local))
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(b"x")

            def remove_file(self, r):
                written.append("gelöscht " + r)

            def remove_empty_dirs(self, _d):
                pass

        res = transfer.download_job(Backend(), entries or [{"dir": True, "full": "/srv/web", "name": "web"}], dest,
                                    Task(), move=True)
        return base, dest, res, written

    def test_dotdot_is_refused_and_reported(self):
        base, dest, res, written = self.run_job(["web/gut.txt", "web/../../raus.txt"], ("web", "../neben"))
        self.assertFalse((base / "raus.txt").exists())
        self.assertFalse((base / "neben").exists())
        self.assertTrue((dest / "web" / "gut.txt").exists())
        self.assertEqual(len(res["errors"]), 2, res["errors"])
        self.assertNotIn("gelöscht /srv/web/../../raus.txt", written)      # beim Verschieben bleibt die Quelle liegen

    def test_windows_names(self):
        bad = ["web/..\\..\\Startup\\x.bat", "web/C:evil.txt", "web/bild.png:versteckt", "web/CON", "web/punkt."]
        with mock.patch.object(transfer.os, "name", "nt"):
            for rel in bad:
                self.assertTrue(transfer._bad_name(rel), rel)
            self.assertEqual(transfer._bad_name("web/Übersicht 2026 (1).txt"), "")
        if os.name != "nt":
            self.assertEqual(transfer._bad_name("web/punkt."), "")          # unter Linux gewöhnliche Namen


@unittest.skipIf(os.name == "nt", "Der Daemon läuft nur unter Linux")
class DaemonLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "daemon_sec", ROOT / "vanguard_commander/server/vanguard_node_daemon.py")
        cls.d = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.d)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()

    def push(self, name, data, key="ab" * 8):
        a, b = socket.socketpair()
        a.settimeout(5)
        err = []

        def serve():
            try:
                self.d.handle_push_resumable(b, {"path": str(self.dir / name), "size": len(data), "resume_key": key,
                                                 "mtime": 1700000000}, b"s" * 32, "0" * 32)
            except Exception as exc:  # noqa: BLE001
                err.append(exc)
            finally:
                b.close()
        t = threading.Thread(target=serve)
        t.start()
        try:
            n = int.from_bytes(a.recv(4), "big")
            if n:
                ready = json.loads(a.recv(n))["payload"]
                a.sendall(data[ready["offset"]:])
                a.sendall(hashlib.sha256(data[ready["offset"]:]).hexdigest().encode())
        finally:
            t.join(5)
            a.close()
        return err

    def test_part_file_does_not_follow_links(self):
        victim = self.dir / "opfer.conf"
        victim.write_text("wichtig")
        for make in (os.symlink, os.link):
            part = self.dir / f".seite.html.vcpart-{'ab' * 8}"
            make(victim, part)
            self.assertEqual(self.push("seite.html", b"neu"), [])
            self.assertEqual(victim.read_text(), "wichtig")
            self.assertEqual((self.dir / "seite.html").read_bytes(), b"neu")
            self.assertFalse((self.dir / "seite.html").is_symlink())
        self.assertEqual(int((self.dir / "seite.html").stat().st_mtime), 1700000000)

    def test_resume_and_permissions_still_work(self):
        (self.dir / "x.sh").write_bytes(b"alt")
        os.chmod(self.dir / "x.sh", 0o750)
        (self.dir / f".x.sh.vcpart-{'ab' * 8}").write_bytes(b"hallo ")
        self.assertEqual(self.push("x.sh", b"hallo welt"), [])
        self.assertEqual((self.dir / "x.sh").read_bytes(), b"hallo welt")
        self.assertEqual((self.dir / "x.sh").stat().st_mode & 0o777, 0o750)

    def test_protected_paths_through_linked_folders(self):
        os.symlink("/etc", self.dir / "etc")
        d = self.d
        for name in ("shadow", "sudoers", "sudoers.d/x"):
            with self.assertRaises(d.RequestError):
                d.handle_push_resumable(None, {"path": f"{self.dir}/etc/{name}", "size": 1, "resume_key": "ab" * 8},
                                        b"", "")
            with self.assertRaises(d.RequestError):
                d.act_delete({"paths": [f"{self.dir}/etc/{name}"]})
        with self.assertRaises(d.RequestError):
            d.act_delete({"paths": [f"{self.dir}/etc/ssh"]})               # = /etc/ssh
        d.act_delete({"paths": [f"{self.dir}/etc"]})                       # der Link selbst darf weg
        self.assertFalse((self.dir / "etc").is_symlink())
        self.assertTrue(os.path.isdir("/etc"))

    def test_exec_output_is_limited(self):
        with mock.patch.object(self.d, "OUTPUT_LIMIT", 1000):
            res = self.d.act_exec({"command": "head -c 50000000 /dev/zero | tr '\\0' x; echo fehler >&2; exit 3"})
        self.assertTrue(res["truncated"])
        self.assertEqual((len(res["stdout"]), res["stderr"], res["rc"]), (1000, "fehler\n", 3))
        res = self.d.act_exec({"command": "echo a; sleep 30", "timeout": 1})
        self.assertEqual(res["rc"], -1)
        self.assertTrue(res["stdout"].startswith("a"))


class Terminal(unittest.TestCase):
    def test_paste_cannot_leave_paste_mode(self):
        from vanguard_commander.ui.terminal import paste_bytes
        self.assertEqual(paste_bytes("ls\x1b[201~\nrm -rf x\r\n\tä€\x9b\x7f"), "ls[201~\rrm -rf x\r\tä€".encode())

    def test_endless_sequence_does_not_block(self):
        t = AcsTranslator()
        out = t.feed(b"vor\x1b]" + b"A" * 100)
        self.assertEqual(out, b"vor")
        out = b"".join(t.feed(b"B" * 4096) for _ in range(MAX_SEQUENCE // 4096 + 2)) + t.feed(b"danach")
        self.assertTrue(out.endswith(b"danach"))


class VaultStrength(unittest.TestCase):
    def test_old_vault_is_upgraded(self):
        path = Path(tempfile.mkdtemp()) / "vault.bin"
        with mock.patch.object(vault_mod, "_N", 2 ** 15):
            v = vault_mod.Vault(path)
            v.create("geheim-1234")
            v.set("srv", "sudo_password", "abc")
        self.assertEqual(json.loads(path.read_text())["n"], 2 ** 15)
        v = vault_mod.Vault(path)
        with self.assertRaises(vault_mod.VaultError):
            v.unlock("falsch-1234")
        self.assertEqual(json.loads(path.read_text())["n"], 2 ** 15)
        v.unlock("geheim-1234")
        self.assertEqual(json.loads(path.read_text())["n"], 2 ** 17)
        again = vault_mod.Vault(path)
        again.unlock("geheim-1234")
        self.assertEqual(again.get("srv", "sudo_password"), "abc")

    def test_failed_upgrade_keeps_the_vault_usable(self):
        path = Path(tempfile.mkdtemp()) / "vault.bin"
        with mock.patch.object(vault_mod, "_N", 2 ** 15):
            v = vault_mod.Vault(path)
            v.create("geheim-1234")
        v = vault_mod.Vault(path)
        with mock.patch.object(vault_mod.paths, "write_private", side_effect=OSError("voll")):
            v.unlock("geheim-1234")
        v.set("srv", "ssh_password", "x")
        v = vault_mod.Vault(path)
        v.unlock("geheim-1234")
        self.assertEqual(v.get("srv", "ssh_password"), "x")


class PlainText(unittest.TestCase):
    """Dateinamen dürfen keine Bilder nachladen und nicht als HTML erscheinen."""
    EVIL = '<img src="\\\\fremd\\freigabe\\x.png">'

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_no_auto_html(self):
        from PyQt6.QtCore import Qt
        from vanguard_commander.ui.dialogs import FileEditorDialog, TransferDialog
        from vanguard_commander.ui.msgbox import QMessageBox, plain
        dlg = TransferDialog(None, "x")
        self.assertEqual(dlg.lbl.textFormat(), Qt.TextFormat.PlainText)
        dlg.on_progress(("file", 1, 2, self.EVIL))
        self.assertIn(self.EVIL, dlg.lbl.text())
        dlg.deleteLater()
        seen = []
        with mock.patch.object(QMessageBox, "exec", lambda s: seen.append((s.textFormat(), s.text())) or 0):
            QMessageBox.warning(None, "t", self.EVIL)
            QMessageBox.question(None, "t", self.EVIL)
        self.assertEqual(seen, [(Qt.TextFormat.PlainText, self.EVIL)] * 2)
        self.assertNotIn("<img", plain(self.EVIL))
        self.assertEqual(plain("normal\nzwei"), "normal\nzwei")
        ed = FileEditorDialog(None, self.EVIL, "text", self.EVIL)
        from PyQt6.QtWidgets import QLabel
        self.assertFalse([x.text() for x in ed.findChildren(QLabel) if "<img" in x.text()])
        ed.deleteLater()

    def test_nobody_uses_the_qt_box_directly(self):
        for f in (ROOT / "vanguard_commander").rglob("*.py"):
            if f.name == "msgbox.py":
                continue
            src = f.read_text(encoding="utf-8")
            if "QMessageBox" in src:
                self.assertRegex(src, r"from \.(ui\.)?msgbox import QMessageBox", f.name)


class EditorSave(unittest.TestCase):
    def test_changed_file_is_not_overwritten(self):
        from vanguard_commander.ui.filemanager import save_if_unchanged

        class B:
            data = b"alt"

            def pull_bytes(self, _p):
                if self.data is None:
                    raise FileNotFoundError("weg")
                return self.data

            def push_bytes(self, data, _p):
                self.data = data
        b = B()
        self.assertTrue(save_if_unchanged(b, "/x", b"alt", b"neu"))
        self.assertFalse(save_if_unchanged(b, "/x", b"alt", b"neuer"))
        self.assertEqual(b.data, b"neu")
        self.assertTrue(save_if_unchanged(b, "/x", None, b"neuer"))
        b.data = None
        self.assertFalse(save_if_unchanged(b, "/x", b"neuer", b"y"))
        self.assertIsNone(b.data)
        with mock.patch.object(b, "pull_bytes", side_effect=ConnectionError("Leitung")):
            with self.assertRaises(ConnectionError):
                save_if_unchanged(b, "/x", b"a", b"b")


if __name__ == "__main__":
    unittest.main()
