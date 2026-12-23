# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander import search


# Die Server-Suche erzeugt einen Shell-Befehl für Linux-Server. Geprüft wird er nur unter Linux
# (Windows hat kein passendes bash, macOS ein BSD-find) – sonst nur die lokalen Teile.
HAVE_SH = sys.platform.startswith("linux") and shutil.which("bash") is not None
needs_sh = unittest.skipUnless(HAVE_SH, "braucht eine Linux-Shell mit GNU-Werkzeugen")


class FakeBackend:
    """Führt den find-Befehl lokal mit bash aus und liefert die Ausgabe stückweise wie stream()."""

    def __init__(self, chunk: int = 7):
        self.chunk = chunk

    def stream(self, cmd, on_data, cancelled, **_kw):
        out = subprocess.run(["bash", "-c", cmd], capture_output=True).stdout
        for i in range(0, len(out), self.chunk):
            if cancelled():
                return None
            on_data(out[i:i + self.chunk])
        return 0


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for rel in ("app/docs/README.md", "app/sub/readme.txt", "app/Bild.JPG", "app/mit leer zeichen.py",
                    "other/x.py"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("hallo")
        (root / "app/readme_dir").mkdir()
        self.root = str(root)

    def tearDown(self):
        self.tmp.cleanup()

    def rels(self, res):
        return sorted(h["rel"] for h in res["hits"])

    def test_pattern(self):
        self.assertEqual(search.pattern_for(" bild "), "*bild*")
        self.assertEqual(search.pattern_for("*.py"), "*.py")
        self.assertEqual(search.pattern_for(""), "")

    def test_local(self):
        for q, want in (("readme", ["app/docs/README.md", "app/readme_dir", "app/sub/readme.txt"]),
                        ("*.py", ["app/mit leer zeichen.py", "other/x.py"]),
                        ("docs/*.md", ["app/docs/README.md"]),
                        ("BILD", ["app/Bild.JPG"])):
            with self.subTest(q=q):
                self.assertEqual(self.rels(search.local_search(self.root, q, lambda: False)), want)

    @needs_sh
    def test_local_and_remote_agree(self):
        for q, want in (("readme", ["app/docs/README.md", "app/readme_dir", "app/sub/readme.txt"]),
                        ("*.py", ["app/mit leer zeichen.py", "other/x.py"]),
                        ("docs/*.md", ["app/docs/README.md"]),
                        ("BILD", ["app/Bild.JPG"])):
            with self.subTest(q=q):
                self.assertEqual(self.rels(search.local_search(self.root, q, lambda: False)), want)
                self.assertEqual(self.rels(search.remote_search(FakeBackend(), self.root, q, lambda: False)), want)

    @needs_sh
    def test_remote_fields(self):
        res = search.remote_search(FakeBackend(), self.root, "readme", lambda: False)
        by = {h["rel"]: h for h in res["hits"]}
        self.assertTrue(by["app/readme_dir"]["dir"])
        self.assertEqual(by["app/readme_dir"]["size"], -1)
        self.assertEqual(by["app/sub/readme.txt"]["size"], 5)
        self.assertEqual(by["app/sub/readme.txt"]["name"], "readme.txt")
        self.assertEqual(by["app/sub/readme.txt"]["full"], os.path.join(self.root, "app/sub/readme.txt"))

    @needs_sh
    def test_busybox_fallback(self):
        cmd = search.remote_find_command(self.root, "readme").replace("find / -maxdepth 0 -printf ''", "false")
        out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True).stdout
        hits = [search.parse_find_line(line, self.root) for line in out.splitlines()]
        self.assertEqual(sorted(h["rel"] for h in hits if h),
                         ["app/docs/README.md", "app/readme_dir", "app/sub/readme.txt"])
        self.assertTrue(any(h and h["dir"] for h in hits))

    @needs_sh
    def test_remote_limit(self):
        res = search.remote_search(FakeBackend(), self.root, "*", lambda: False, limit=3)
        self.assertEqual(len(res["hits"]), 3)
        self.assertTrue(res["truncated"])

    def test_limit(self):
        res = search.local_search(self.root, "*", lambda: False, limit=3)
        self.assertEqual(len(res["hits"]), 3)
        self.assertTrue(res["truncated"])

    def test_quoting(self):
        cmd = search.remote_find_command("/srv/a b", "x'; rm -rf /")
        self.assertIn("'/srv/a b'", cmd)
        self.assertNotIn("; rm -rf / ", cmd.replace("'\"'\"'", ""))

    def test_rel_and_drive(self):
        self.assertEqual(search.rel_remote("/opt/a/b", "/opt"), "a/b")
        self.assertEqual(search.rel_remote("/opt/a/b", "/"), "opt/a/b")
        self.assertEqual(search.rel_remote("/opt/a/b", "/opt/"), "a/b")
        self.assertTrue(search.drive_root(self.root).endswith(os.sep))

    def test_empty_query(self):
        with self.assertRaises(ValueError):
            search.remote_find_command("/", "  ")


if __name__ == "__main__":
    unittest.main()
