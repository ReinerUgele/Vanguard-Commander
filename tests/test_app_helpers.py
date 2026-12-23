# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Update-Hinweis, Autostart, neue Einstellungen, Textvergleich."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander import autostart, updates  # noqa: E402
from vanguard_commander.config import APP_DEFAULTS, AppConfig  # noqa: E402


class UpdateTest(unittest.TestCase):
    def test_order(self):
        order = ["v6.3.0-beta1", "6.5.0 Beta 2", "v6.5.0-beta10", "6.5.0-rc1", "v6.5.0", "6.5.1", "v6.6.0-beta1", "7.0"]
        parsed = [updates.parse_version(x) for x in order]
        self.assertNotIn(None, parsed)
        self.assertEqual(parsed, sorted(parsed))
        for bad in ("", "latest", "v6", "v6.5.0/../../x", "6.5.0-beta1 <b>"):
            self.assertIsNone(updates.parse_version(bad), bad)

    def test_newest(self):
        now = updates.parse_version("6.5.0 Beta 2")
        rel = [{"tag_name": "v6.5.0-beta1"}, {"tag_name": "v6.6.0-beta1", "name": "6.6", "html_url": "https://boese.example"},
               {"tag_name": "v9.0.0", "draft": True}, {"tag_name": "quatsch"}, "müll"]
        self.assertEqual(updates.newest(rel, now), {"tag": "v6.6.0-beta1", "name": "6.6",
                                                    "url": f"{updates.PAGE}/tag/v6.6.0-beta1"})
        self.assertIsNone(updates.newest(rel, updates.parse_version("6.6.0-beta1")))
        self.assertIsNone(updates.newest({"message": "rate limit"}, now))

    def test_own_version_is_readable(self):
        self.assertGreater(updates.current(), (6, 0))


@unittest.skipIf(sys.platform.startswith("win") or sys.platform == "darwin", "Linux-Fassung")
class AutostartTest(unittest.TestCase):
    def test_on_off_and_refresh(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tempfile.mkdtemp()}):
            self.assertFalse(autostart.is_enabled())
            self.assertFalse(autostart.refresh())                 # aus bleibt aus
            autostart.enable()
            self.assertTrue(autostart.is_enabled())
            self.assertIn(autostart.FLAG, autostart.current())
            self.assertFalse(autostart.refresh())
            with mock.patch.object(autostart, "command", return_value=["/neu er/ort", autostart.FLAG]):
                self.assertTrue(autostart.refresh())              # Programm verschoben
                self.assertIn('"/neu er/ort"', autostart.current())
            autostart.disable()
            autostart.disable()
            self.assertFalse(autostart.is_enabled())

    def test_windows_quoting(self):
        self.assertEqual(autostart._win_quote([r"C:\Mein Ordner\Vanguard.exe", autostart.FLAG]),
                         r'"C:\Mein Ordner\Vanguard.exe" --autostart')


class SettingsTest(unittest.TestCase):
    def test_defaults_and_wrong_types(self):
        d = AppConfig._normalize({"notify": False, "close_action": 5, "update_checked": 17})
        self.assertEqual((d["notify"], d["close_action"], d["update_checked"]), (False, "ask", 17))
        self.assertTrue(set(APP_DEFAULTS) <= set(d))


class DiffTest(unittest.TestCase):
    def setUp(self):
        try:
            from vanguard_commander.ui import diff_dialog
        except ImportError as exc:
            self.skipTest(str(exc))
        self.d = diff_dialog

    def test_align(self):
        a, b, marks, note = self.d.align("1\n2\n3\n4", "1\nzwei\n3\n4\n5")
        self.assertEqual(len(a), len(b))
        self.assertEqual((a[1], b[1], a[4], b[4]), (("2", "~"), ("zwei", "~"), ("", " "), ("5", "+")))
        self.assertEqual((marks, note), ([1, 4], ""))
        self.assertIn("Zeilenenden", self.d.align("a\r\nb", "a\nb")[3])

    def test_decode(self):
        self.assertEqual(self.d.decode("ü".encode("cp1252")), "ü")
        self.assertEqual(self.d.decode("ü".encode("utf-16")), "ü")
        self.assertIsNone(self.d.decode(b"PK\x03\x04\x00\x00"))


if __name__ == "__main__":
    unittest.main()
