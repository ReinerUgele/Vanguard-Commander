# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Übersetzung: kein Text ohne Englisch, keine verlorenen Platzhalter, Meldungen von Sync-Kern und Daemon."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander import i18n  # noqa: E402
from vanguard_commander.i18n import tr, tr_msg  # noqa: E402
from vanguard_commander.lang.en import TEXTS  # noqa: E402

PKG = ROOT / "vanguard_commander"
GERMAN = re.compile(r"[äöüßÄÖÜ„]")
SLOT = re.compile(r"\{\d[^}]*\}")


def template(node) -> str:
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    out, i = "", 0
    for v in node.values:
        if isinstance(v, ast.Constant):
            out += v.value.replace("{", "{{").replace("}", "}}")
        else:
            spec = "".join(x.value for x in v.format_spec.values if isinstance(x, ast.Constant)) if v.format_spec else ""
            out += "{%d%s}" % (i, ":" + spec if spec else "")
            i += 1
    return out


def strings(path: Path):
    """Alle Texte einer Datei ohne Docstrings: (Zeile, Vorlage, steht in tr/tr_msg)"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip, wrapped = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body and \
                isinstance(n.body[0], ast.Expr):
            skip.add(id(n.body[0].value))
        if isinstance(n, ast.JoinedStr):
            skip.update(id(v) for v in n.values if isinstance(v, ast.Constant))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("tr", "tr_msg") and n.args:
            wrapped.add(id(n.args[0]))
    for n in ast.walk(tree):
        if id(n) not in skip and isinstance(n, (ast.JoinedStr, ast.Constant)) and template(n):
            yield n.lineno, template(n), id(n) in wrapped


class CatalogTest(unittest.TestCase):
    def test_every_text_has_english(self):
        missing = [f"{p.relative_to(ROOT)}:{line} {s!r}" for p in PKG.rglob("*.py") if "lang" not in p.parts
                   for line, s, wrapped in strings(p) if wrapped and s not in TEXTS]
        self.assertEqual(missing, [], "Bitte in vanguard_commander/lang/en.py ergänzen")

    def test_no_german_text_without_tr(self):
        """Neue deutsche Texte in der Oberfläche müssen durch tr() laufen."""
        ok = {"später", "übersprungen", "(Konflikt ", "Entscheidung nötig"}          # Schlüssel, nie angezeigt
        found = [f"{p.relative_to(ROOT)}:{line} {s!r}" for p in (PKG / "ui").glob("*.py")
                 for line, s, wrapped in strings(p) if not wrapped and GERMAN.search(s) and s not in ok]
        self.assertEqual(found, [])

    def test_sync_and_daemon_messages_have_english(self):
        """Diese Module bleiben deutsch – ihre Meldungen müssen aber im Wörterbuch stehen."""
        intern = re.compile(r"UPDATE |INSERT |SELECT |papierkorb_|^später$|^übersprungen$|^läuft$|^vcroot")
        files = [*(PKG / "sync").glob("*.py"), PKG / "server" / "vanguard_node_daemon.py"]
        found = [f"{p.name}:{line} {s!r}" for p in files for line, s, wrapped in strings(p)
                 if GERMAN.search(s) and not intern.search(s) and s not in TEXTS]
        self.assertEqual(found, [])

    def test_placeholders_and_edges(self):
        for de, en in TEXTS.items():
            with self.subTest(de[:60]):
                self.assertEqual(sorted(set(SLOT.findall(de))), sorted(set(SLOT.findall(en))))
                self.assertEqual(de[:len(de) - len(de.lstrip())], en[:len(en) - len(en.lstrip())])
                self.assertEqual(de[len(de.rstrip()):], en[len(en.rstrip()):])
                self.assertIsNone(GERMAN.search(en))

    @unittest.skipUnless(shutil.which("bash") and sys.platform.startswith("linux"), "Shell-Prüfung nur unter Linux")
    def test_shell_commands_stay_valid(self):
        """Ein Apostroph in der Übersetzung würde den Befehl auf dem Server zerlegen."""
        n = 0
        for de, en in TEXTS.items():
            if "echo '" in de:
                n += 1
                for text in (de, en):
                    text = text.replace("{f}", "f") + (" true" if text.rstrip().endswith(";") else "")
                    self.assertEqual(subprocess.run(["bash", "-n", "-c", text], capture_output=True).returncode, 0, text)
                strip = lambda t: re.sub(r"echo '[^']*'", "echo", t)  # noqa: E731
                self.assertEqual(strip(de), strip(en))                # nur die Ausgabe ist übersetzt
        self.assertGreater(n, 4)


class TranslateTest(unittest.TestCase):
    def setUp(self):
        i18n.set_language("en")
        self.addCleanup(i18n.set_language, None)

    def test_tr(self):
        self.assertEqual(tr("Speichern gibt es hier nicht {0}", 1), "Speichern gibt es hier nicht 1")   # unbekannt → deutsch
        self.assertEqual(tr("{0} von {1} laufen", 2, 3), "2 of 3 running")
        self.assertEqual(tr("„{0}“ fehlgeschlagen: {1}", "x", OSError("Ordner /a gibt es nicht")),
                         "“x” failed: Folder /a does not exist")
        self.assertEqual(tr("CPU {0:.0f} %", 3.6), "CPU 4 %")

    def test_user_text_is_never_touched(self):
        self.assertEqual(tr("{0} von {1} laufen", "Dateien", "{0}"), "Dateien of {0} running")
        for name in ("bericht.md", "Zugangsdaten.txt", "a – b", "Fotos {0}", "", "100 %"):
            self.assertEqual(tr_msg(name), name)

    def test_messages(self):
        same = {
            "Konflikt (auf beiden Seiten geändert) – PC-Fassung gewinnt (deine Entscheidung), Server-Fassung im Sync-Papierkorb":
                "Conflict (changed on both sides) – PC version wins (your decision), server version in the sync recycle bin",
            "7 von 10 Dateien (70 %) würden gelöscht oder überschrieben (Grenze 20 %)":
                "7 of 10 files (70 %) would be deleted or overwritten (limit 20 %)",
            "Dateiname auf Windows nicht erlaubt (Zeichen :)": "File name not allowed on Windows (character :)",
            "/etc ist ein Systemordner und wird nicht gelöscht": "/etc is a system folder and will not be deleted",
            "Erster Abgleich – bitte prüfen: 3 Dateien (2 KB) würden übertragen, 1 am Ziel in den Sync-Papierkorb":
                "First sync – please check: 3 files (2 KB) would be transferred, 1 at the target to the sync recycle bin",
            "2 × Datenbanken dabei (a.db, Neuer Ordner). Bitte prüfen, ob die wirklich übertragen werden sollen.":
                "2 × Databases included (a.db, Neuer Ordner). Please check whether these should really be transferred.",
            "„Neuer Ordner“ wurde in der letzten Stunde schon 12-mal übertragen – die Datei ändert sich ständig. Ausschließen?":
                "“Neuer Ordner” was already transferred 12 times in the last hour – the file keeps changing. Exclude it?",
            "in den Papierkorb – jetzt ausgeschlossen – am Ziel in den Sync-Papierkorb":
                "moved to the recycle bin – now excluded – moved to the sync recycle bin at the target",
            "Path unknown": "Path unknown"}
        for de, en in same.items():
            self.assertEqual(tr_msg(de), en)

    def test_inner_texts_exist(self):
        for de in i18n._INNER:
            self.assertIn(de, TEXTS)

    def test_german_is_unchanged(self):
        i18n.set_language("de")
        self.assertEqual(tr("{0} von {1} laufen", 2, 3), "2 von 3 laufen")
        self.assertEqual(tr_msg("synchron"), "synchron")

    def test_real_reasons_from_the_core(self):
        """Alle Begründungen, die der Entscheidungs-Kern liefern kann, kommen englisch an."""
        from vanguard_commander.sync import decide_py
        for _line, s, _w in strings(Path(decide_py.__file__)):
            if GERMAN.search(s) and " " in s:
                text = re.sub(r"\{(\d)[^}]*\}", lambda m: f"x{m[1]}", s)
                self.assertNotEqual(tr_msg(text), text, s)
                self.assertIsNone(GERMAN.search(tr_msg(text)))


class LanguageTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, None)
        self.dir = tempfile.mkdtemp()

    def lang(self, saved=None, **env):
        if saved is not None:
            Path(self.dir, "profiles.json").write_text(json.dumps(saved), encoding="utf-8")
        with mock.patch.dict(os.environ, {"VANGUARD_LANG": "", "LC_ALL": "", "LC_MESSAGES": "", "LANG": "",
                                          "VANGUARD_CONFIG_DIR": self.dir, **env}):
            i18n.set_language(None)
            return i18n.language()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Systemsprache über LANG gibt es nur unter Linux")
    def test_system(self):
        self.assertEqual(self.lang(LANG="de_DE.UTF-8"), "de")
        self.assertEqual(self.lang(LANG="en_US.UTF-8"), "en")
        self.assertEqual(self.lang(LANG="fr_FR.UTF-8"), "en")
        self.assertEqual(self.lang(LANG="C.UTF-8"), "en")

    def test_setting_wins(self):
        self.assertEqual(self.lang({"language": "de"}, LANG="en_US"), "de")
        self.assertEqual(self.lang({"language": "en"}, LANG="de_DE"), "en")
        self.assertEqual(self.lang({"language": "en"}, VANGUARD_LANG="de"), "de")
        self.assertIn(self.lang({"language": 5}), i18n.LANGUAGES)


if __name__ == "__main__":
    unittest.main()
