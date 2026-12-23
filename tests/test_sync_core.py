# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Vergleichstests: Rust-Kern (vanguard_sync_core) und Python-Fassung müssen in jedem Fall dasselbe liefern.

Zufällige, aber reproduzierbare Fälle (fester Startwert): Muster und Pfade, Erkennung nach Inhalt, Auflistung echter
Ordner (mit Verknüpfungen, Datenbank-Arbeitsdateien, Umgebungen), SHA-256 und vor allem die Entscheidung je Datei
mit allen Einstellungen. Ohne Rust-Kern werden die Tests übersprungen.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import random
import string
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander.sync import core, decide_py, excludes  # noqa: E402
from vanguard_commander.sync.excludes import Rules, _Matcher, load_groups  # noqa: E402
from vanguard_commander.sync.sides import LocalSide  # noqa: E402

RS = core._rs
SEED = 20261216


@contextlib.contextmanager
def python_core():
    """Für die Dauer des Blocks die Python-Fassung erzwingen."""
    saved = core._rs
    core._rs = None
    excludes._matcher.cache_clear()
    try:
        yield
    finally:
        core._rs = saved
        excludes._matcher.cache_clear()


def all_patterns() -> list[str]:
    pats = []
    for g in load_groups():
        pats += g.patterns
    return pats


def all_markers() -> list[dict]:
    out = []
    for g in load_groups():
        out += [{**m, "group": g.name} for m in g.markers]
    return out


NAMES = ["a", "b", "docs", "Vault", "node_modules", "venv", ".env", "x.tmp", "luna.db", "luna.db-wal", "bild.JPG",
         "target", "Cargo.toml", "pyvenv.cfg", "CACHEDIR.TAG", ".git", "__pycache__", "m.pyc", "notiz.md~", "lost+found",
         "$RECYCLE.BIN", "~$bericht.docx", ".~lock.x.odt#", "build", "q[1].txt", "Konto (Konflikt helheim 2026).md",
         "schluessel.txt", "environment", ".yarn", "cache", ".idea", "workspace.xml", "ä ö.txt"]


def rand_path(rnd: random.Random) -> str:
    return "/".join(rnd.choice(NAMES) for _ in range(rnd.randint(1, 4)))


def rand_pattern(rnd: random.Random) -> str:
    name = rnd.choice(NAMES + ["*.md", "*", "?", "*.db", "a*", "*~", "[ab]", "[!a]*", "q[1].txt", "[", "x[.md"])
    kind = rnd.randint(0, 6)
    if kind == 0:
        return name + "/"
    if kind == 1:
        return "/" + name + "/"
    if kind == 2:
        return f"{rnd.choice(NAMES)}/{name}"
    if kind == 3:
        return f"**/{rnd.choice(NAMES)}/{name}/"
    if kind == 4:
        return name.upper()
    return name


@unittest.skipUnless(RS is not None, "Rust-Kern nicht installiert")
class CoreCompareTest(unittest.TestCase):
    def test_version(self):
        self.assertEqual(RS.ABI, core.ABI)
        self.assertTrue(core.name().startswith("Rust "))

    def test_matcher_same_results(self):
        rnd = random.Random(SEED)
        pattern_sets = [all_patterns()] + [[rand_pattern(rnd) for _ in range(rnd.randint(1, 12))] for _ in range(300)]
        paths = [rand_path(rnd) for _ in range(400)]
        checked = 0
        for pats in pattern_sets:
            py = _Matcher(tuple(pats))
            rs = RS.Matcher(pats)
            for p in paths:
                for is_dir in (False, True):
                    self.assertEqual(py.match(p, is_dir), rs.is_match(p, is_dir), f"{pats} – {p} (Ordner={is_dir})")
                    checked += 1
        self.assertGreater(checked, 200_000)

    def test_rules_markers_and_keep(self):
        rnd = random.Random(SEED + 1)
        for _ in range(150):
            pats = all_patterns() if rnd.random() < .5 else [rand_pattern(rnd) for _ in range(5)]
            rels = sorted({rand_path(rnd) for _ in range(rnd.randint(5, 80))})
            files = {r: (1, 1.0) for r in rels}
            r_rs = Rules(pats, all_markers())
            with python_core():
                r_py = Rules(pats, all_markers())
                self.assertIsNone(r_py.rust())
                want_dirs, want_keep = r_py.marker_dirs(rels), r_py.apply(files)
            self.assertIsNotNone(r_rs.rust())
            self.assertEqual(r_rs.marker_dirs(rels), want_dirs)
            self.assertEqual(r_rs.apply(files), want_keep)

    def test_list_local_same_results(self):
        d = Path(tempfile.mkdtemp())
        rnd = random.Random(SEED + 2)
        for _ in range(250):
            rel = rand_path(rnd)
            p = d.joinpath(*rel.split("/"))
            try:
                if rnd.random() < .2:
                    p.mkdir(parents=True, exist_ok=True)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    if not p.is_dir():
                        p.write_bytes(os.urandom(rnd.randint(0, 3000)))
            except OSError:
                pass                                    # Datei liegt schon, wo ein Ordner hin soll – egal
        if os.name != "nt":
            (d / "link_ordner").symlink_to(d / "docs" if (d / "docs").is_dir() else d)
            (d / "link_datei.md").symlink_to(d / "gibt_es_nicht")
        for rules_args in ((all_patterns(), all_markers()), ([], []), (["/docs/", "*.md"], all_markers())):
            side = LocalSide(d)
            got_rs, busy_rs = side.list(Rules(*rules_args)), set(side.busy)
            with python_core():
                side = LocalSide(d)
                got_py, busy_py = side.list(Rules(*rules_args)), set(side.busy)
            self.assertEqual(got_rs, got_py)
            self.assertEqual(busy_rs, busy_py)
        self.assertTrue(got_py, "Testordner darf nicht leer sein")

    def test_sha256(self):
        d = Path(tempfile.mkdtemp())
        rels = []
        for i in range(40):
            (d / f"f{i}.bin").write_bytes(os.urandom(i * 50_000))
            rels.append(f"f{i}.bin")
        got = core.sha256_files(d, rels + ["fehlt.bin"], lambda: False)
        self.assertEqual(got, {r: hashlib.sha256((d / r).read_bytes()).hexdigest() for r in rels})

    def test_windows_names(self):
        rnd = random.Random(SEED + 3)
        alphabet = string.ascii_letters + '<>:"|?*\\. \x01\x1f\tÄ-_' + "'"
        cases = ["CON", "con.txt", "COM1.log", "lpt9", "COM0", "aux.tar.gz", "ok", "a/b.", "x /y", "nul/ok"]
        cases += ["".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 10))) for _ in range(3000)]
        for c in cases:
            self.assertEqual(RS.windows_name_problem(c), decide_py.windows_name_problem(c), repr(c))

    def test_decide_same_results(self):
        rnd = random.Random(SEED + 4)
        shas = ["s1", "s2", "s3", ""]
        for case in range(1500):
            rels = sorted({rnd.choice(["a.md", "A.md", "b.txt", "x:y.md", "CON.txt", "db/l.db", "c/d.bin", "e", "f",
                                       "g", "h", "i", "j"]) + ("" if rnd.random() < .8 else str(rnd.randint(0, 5)))
                           for _ in range(rnd.randint(1, 14))})
            L, R, base, lsha, rsha = {}, {}, {}, {}, {}
            for r in rels:
                bsize, bt = rnd.randint(0, 3), float(rnd.choice([100, 200, 300]))
                has_b = rnd.random() < .6
                if has_b:
                    base[r] = (bsize, bt, rnd.randint(0, 3), float(rnd.choice([100, 200, 300])), rnd.choice(shas[:3]))
                for cur, sh, idx in ((L, lsha, 0), (R, rsha, 2)):
                    if rnd.random() < .75:
                        if has_b and rnd.random() < .5:
                            cur[r] = (base[r][idx], base[r][idx + 1] + rnd.choice([0, 0.5, 0.0000001, 2]))
                        else:
                            cur[r] = (rnd.randint(0, 3), float(rnd.choice([100, 200, 300, 400])))
                        if rnd.random() < .85:
                            sh[r] = rnd.choice(shas)
            ls_py = decide_py.states(rels, L, base, True)
            rs_py = decide_py.states(rels, R, base, False)
            self.assertEqual(RS.states(rels, L, base, True), ls_py)
            self.assertEqual(RS.states(rels, R, base, False), rs_py)
            direction = rnd.choice(["both", "up", "down"])
            kw = dict(
                rels=rels, l=L, r=R, base=base, ls=ls_py, rs=rs_py, lsha=lsha, rsha=rsha, direction=direction,
                propagate_deletes=rnd.random() < .6,
                conflict=rnd.choice(["copy", "source", "remote", "local", "ask"]),
                resend_missing=rnd.random() < .5, initial=rnd.choice(["", "", "local", "remote"]),
                decisions={r: (rnd.choice(["remote", "local", "copy", ""]), rnd.choice(shas), rnd.choice(shas))
                           for r in rels if rnd.random() < .3},
                excl_del={r: rnd.choice(["del_l", "del_r"]) for r in rels if rnd.random() < .05},
                busy={r for r in rels if rnd.random() < .08},
                case_insensitive=rnd.random() < .5, windows_names=rnd.random() < .5)
            got_rs = RS.decide(**kw)
            got_py = decide_py.decide(**kw)
            self.assertEqual(list(got_rs[0]), list(got_py[0]), f"Fall {case}: {kw}")
            self.assertEqual(got_rs[1], got_py[1], f"Fall {case}: lsha")
            self.assertEqual(got_rs[2], got_py[2], f"Fall {case}: rsha")


class UnsafeNamesTest(unittest.TestCase):
    """Ein manipulierter Server darf mit Namen wie „../x“ nie außerhalb des Sync-Ordners schreiben lassen."""

    def test_rel_check(self):
        from vanguard_commander.sync.sides import unsafe_rel
        for bad in ("../x", "a/../../x", "/etc/passwd", "a//b", "./a", "a/.", "", "a\x00b"):
            self.assertTrue(unsafe_rel(bad), bad)
        for ok in ("a.md", "docs/..notiz", "x/y z/ä.txt", ".env", "a..b"):
            self.assertEqual(unsafe_rel(ok), "", ok)

    def test_local_abs_refuses(self):
        from vanguard_commander.sync.sides import UnsafePath
        side = LocalSide(tempfile.mkdtemp())
        with self.assertRaises(UnsafePath):
            side.abs("../draußen.txt")

    def test_remote_listing_drops_crafted_names(self):
        from vanguard_commander.sync.sides import RemoteSide, UnsafePath

        class Fake:
            def scan(self, path):
                return [{"full": "/srv/x/ok.md", "size": 1, "mtime": 1},
                        {"full": "/srv/x/../../home/reiner/.bashrc", "size": 1, "mtime": 1},
                        {"full": "/srv/x/a/./b", "size": 1, "mtime": 1},
                        {"full": "/srv/anders/datei", "size": 1, "mtime": 1},
                        {"full": "/srv/xy/datei", "size": 1, "mtime": 1}], []

        side = RemoteSide(Fake(), "/srv/x")
        self.assertEqual(list(side.list([])), ["ok.md"])
        self.assertEqual(len(side.unsafe), 4)
        with self.assertRaises(UnsafePath):
            side.abs("../y")


@unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0,
                 "braucht Linux/macOS und einen Benutzer ohne root")
class UnreadableTest(unittest.TestCase):
    def test_reported_by_both_cores(self):
        d = Path(tempfile.mkdtemp())
        (d / "zu").mkdir()
        (d / "zu" / "x.md").write_text("x")
        (d / "auf.md").write_text("y")
        (d / "zu").chmod(0)
        try:
            side = LocalSide(d)
            self.assertEqual((list(side.list([])), side.unreadable), (["auf.md"], {"zu"}))
            with python_core():
                side = LocalSide(d)
                self.assertEqual((list(side.list([])), side.unreadable), (["auf.md"], {"zu"}))
        finally:
            (d / "zu").chmod(0o755)


class FallbackTest(unittest.TestCase):
    def test_python_core_is_complete(self):
        """Auch ohne Rust-Kern muss alles da sein (Rückfall)."""
        with python_core():
            self.assertEqual(core.name(), "Python")
            self.assertIsNone(core.list_local(Path("."), Rules([])))
            self.assertIsNone(core.sha256_files(Path("."), [], lambda: False))
            self.assertEqual(core.windows_name_problem("a:b"), "Zeichen ':'")


if __name__ == "__main__":
    unittest.main()
