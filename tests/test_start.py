# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Das Programm wirklich starten – mit dem echten Fenstersystem, wo es eines gibt.

Die übrigen Tests zeichnen unsichtbar („offscreen“) und bekommen nie Fenstermeldungen des Betriebssystems. 6.7.0 Beta 1
stürzte genau daran ab."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Start(unittest.TestCase):
    def test_window_opens_and_closes(self):
        env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
        if sys.platform.startswith("linux") and not env.get("DISPLAY"):
            env["QT_QPA_PLATFORM"] = "offscreen"
        r = subprocess.run([sys.executable, "-X", "faulthandler", "-m", "vanguard_commander", "--startprobe"], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])

    def test_native_event_never_returns_none(self):
        """(False, None) aus super().nativeEvent lässt Qt abstürzen."""
        from vanguard_commander.ui.main_window import MainWindow
        self.assertEqual(MainWindow.nativeEvent(None, b"windows_generic_MSG", None), (False, 0))


if __name__ == "__main__":
    unittest.main()
