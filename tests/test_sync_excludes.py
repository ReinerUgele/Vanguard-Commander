# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Ausnahme-Gruppen des Sync: je Gruppe Treffer und Nicht-Treffer, .gitignore, Erkennung nach Inhalt."""

from __future__ import annotations

import os
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander.sync import excludes as ex  # noqa: E402
from vanguard_commander.sync.excludes import Rules, excluded, load_groups, parse_gitignore  # noqa: E402

# Gruppe → (muss treffen, darf nicht treffen)
CASES = {
    "intern": ([".vanguard-sync/tmp/x", "a/b.vanguard-part", "a/.b.vcpart-12", "film.partial", "x.part",
                "dl.crdownload"], ["partial.md", "teil/x.md"]),
    "db_open": (["Vault/luna.db-wal", "x.sqlite-shm", "y.db-journal"], ["wal.md", "journal/x.md"]),
    "windows": (["Thumbs.db", "a/ehthumbs.db", "desktop.ini", "$RECYCLE.BIN/x", "System Volume Information/y",
                 "~$Bericht.docx", "x.tmp"], ["thumbs_up.md", "tmp/ordner.md", "desktop/x.md"]),
    "macos": ([".DS_Store", "a/._bild.jpg", ".Spotlight-V100/x", ".Trashes/y", ".fseventsd/z", ".TemporaryItems/a",
               ".AppleDouble/b", ".DocumentRevisions-V100/c"], ["DS_Store.md", "a/_bild.jpg"]),
    "linux": ([".Trash-1000/files/x", "a/.directory", "bericht.md~", ".nfs0001", "lost+found/x"],
              ["directory.md", "trash/x.md", "nfs.md"]),
    "vcs": (["a/.git/HEAD", ".svn/x", ".hg/y"], [".gitignore", ".gitattributes", "git/x.md"]),
    "python": (["x/__pycache__/m.pyc", "m.pyc", "m.pyo", ".pytest_cache/v", ".mypy_cache/x", ".ruff_cache/y",
                ".tox/z", ".nox/z", "pkg.egg-info/PKG-INFO", ".ipynb_checkpoints/a", ".venv/bin/python",
                "venv/lib/x.py"], ["environment/x.py", "env.md", "venvironment/x", "python/m.py", "pyc.md"]),
    "node": (["a/node_modules/x/y.js", ".npm/x", "p/.yarn/cache/z", ".pnpm-store/a", ".next/b", ".nuxt/c",
              ".parcel-cache/d", ".turbo/e", ".svelte-kit/f"], [".yarn/releases/yarn.js", "node/x.js", "next.md"]),
    "caches": ([".cache/x", "a/.gradle/y", "u/.m2/repository/a.jar", ".terraform/p"],
               ["cache.md", ".m2/settings.xml", "target/x.txt"]),
    "editor_tmp": (["a/.b.swp", "c.swo", "p/.idea/workspace.xml", ".~lock.bericht.odt#"],
                   ["p/.idea/misc.xml", "swap.md"]),
    "secrets": ([".env", "cfg/.env", ".env.local", "cert.pem", "server.key", "id_rsa", "id_rsa.pub", "id_ed25519",
                 "a.pfx", "b.p12", "api_schluessel.txt", "client_secret.json"],
                ["environment/x.md", "env.md", "keys.md", "pem.md", "monkey.md"]),
    "databases": (["luna.db", "a/b.sqlite", "c.sqlite3"], ["db.md", "database/x.md", "x.dbx"]),
    "build": (["build/x", "dist/y", "a/out/z", "m.o", "n.obj"], ["builder.md", "output.md", "o.md"]),
    "editor_cfg": ([".vscode/settings.json", ".idea/misc.xml"], ["vscode.md"]),
}


class GroupTest(unittest.TestCase):
    def test_json_is_complete(self):
        groups = load_groups()
        ids = [g.id for g in groups]
        self.assertEqual(len(ids), len(set(ids)), "doppelte Gruppen-IDs")
        self.assertEqual(set(ids), set(CASES), "jede Gruppe braucht Testfälle")
        self.assertEqual({g.id for g in groups if g.always}, {"intern", "db_open"})
        self.assertEqual({g.id for g in groups if g.default == "off"}, {"databases", "build", "editor_cfg"})
        self.assertTrue(ex.group("secrets").warn_off, "Abwählen von Geheimnissen muss warnen")
        self.assertTrue(ex.group("databases").warn_found)

    def test_each_group_hits_and_misses(self):
        for g in load_groups():
            hits, misses = CASES[g.id]
            for rel in hits:
                self.assertTrue(excluded(rel, g.patterns), f"{g.name}: {rel} muss ausgeschlossen sein")
            for rel in misses:
                self.assertFalse(excluded(rel, g.patterns), f"{g.name}: {rel} darf nicht ausgeschlossen sein")

    def test_defaults_and_always(self):
        r = Rules.build()
        self.assertTrue(r.excluded(".env"))
        self.assertTrue(r.excluded("node_modules/x"))
        self.assertFalse(r.excluded("luna.db"), "Datenbanken sind standardmäßig nicht ausgeschlossen (nur Warnung)")
        self.assertFalse(r.excluded("build/x"))
        none = Rules.build(groups=[])
        self.assertFalse(none.excluded(".env"))
        self.assertTrue(none.excluded(".vanguard-sync/tmp/x"), "feste Gruppen gelten immer")
        self.assertTrue(none.excluded("x.db-wal"))
        self.assertEqual(Rules.build().signature(), Rules.build().signature())
        self.assertNotEqual(Rules.build().signature(), Rules.build(user=["x/"]).signature())

    def test_tree_patterns_are_anchored(self):
        r = Rules.build(user=["/Vault/", "/docs/geheim.md"])
        self.assertTrue(r.excluded("Vault/luna.db"))
        self.assertTrue(r.excluded("Vault", is_dir=True))
        self.assertFalse(r.excluded("sub/Vault/x.md"), "/Vault/ gilt nur ab der Wurzel")
        self.assertTrue(r.excluded("docs/geheim.md"))
        self.assertFalse(r.excluded("docs/offen.md"))
        self.assertIn("eigenes Muster", r.why("Vault/a"))

    def test_markers(self):
        r = Rules.build()
        files = {"p/irgendwas/pyvenv.cfg": 1, "p/irgendwas/lib/a.py": 1, "p/main.py": 1, "rs/Cargo.toml": 1,
                 "rs/target/debug/a": 1, "doku/target/ziel.md": 1, "c/CACHEDIR.TAG": 1, "c/x": 1}
        self.assertEqual(sorted(r.apply(files)), ["doku/target/ziel.md", "p/main.py", "rs/Cargo.toml"])
        self.assertEqual(r.marker_dirs(files), {"p/irgendwas": "Python-Umgebung", "rs/target": "Rust-Build",
                                               "c": "Cache"})
        off = Rules.build(groups=["windows"])
        self.assertEqual(len(off.apply(files)), len(files), "Gruppen aus → keine Erkennung nach Inhalt")

    def test_gitignore(self):
        pats, neg = parse_gitignore("# Kommentar\n\n*.log\n/build/\n!wichtig.log\n\\#hash\nnode_modules\ntrail \\ \n")
        self.assertEqual(pats, ["*.log", "/build/", "#hash", "node_modules", "trail  "])
        self.assertEqual(neg, 1)
        r = Rules.build(groups=[], gitignore=pats)
        self.assertTrue(r.excluded("a/x.log"))
        self.assertTrue(r.excluded("build/out"))
        self.assertFalse(r.excluded("src/build/out"))
        self.assertTrue(r.excluded("web/node_modules/a.js"))
        self.assertIn(".gitignore", r.why("x.log"))

    def test_found_for_warnings(self):
        r = Rules.build()
        self.assertEqual(r.found("databases", ["a.md", "Vault/x.db", "y.sqlite3"]), ["Vault/x.db", "y.sqlite3"])
        self.assertEqual(r.found("secrets", ["a.md", ".env"]), [".env"])

    def test_user_file_extends_groups(self):
        import tempfile
        from unittest import mock
        d = Path(tempfile.mkdtemp())
        (d / ex.USER_GROUPS_NAME).write_text(json.dumps({"groups": [
            {"id": "intern", "name": "darf nicht ersetzt werden", "default": "off", "patterns": []},
            {"id": "eigen", "name": "Eigene", "default": "on", "patterns": ["*.bak"]}]}), encoding="utf-8")
        ex.load_groups.cache_clear()
        try:
            with mock.patch("vanguard_commander.paths.config_dir", return_value=d):
                groups = {g.id: g for g in load_groups()}
                self.assertIn("eigen", groups)
                self.assertTrue(groups["intern"].always, "feste Gruppen lassen sich nicht abschalten")
                self.assertTrue(Rules.build().excluded("x.bak"))
        finally:
            ex.load_groups.cache_clear()

    def test_missing_defaults_stop_the_sync(self):
        from unittest import mock
        ex.load_groups.cache_clear()
        try:
            with mock.patch.object(ex, "GROUPS_FILE", Path("/gibt/es/nicht.json")):
                with self.assertRaises(RuntimeError):
                    load_groups()
        finally:
            ex.load_groups.cache_clear()


if __name__ == "__main__":
    unittest.main()
