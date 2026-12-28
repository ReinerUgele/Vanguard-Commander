# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Start: python -m vanguard_commander"""

import os
import sys

PROBE = "--startprobe"             # Bau und Tests: Fenster mit leeren Einstellungen kurz öffnen und wieder beenden


def main() -> int:
    probe = PROBE in sys.argv
    if probe:                      # vor allen anderen Importen: nie die echten Einstellungen anfassen
        import tempfile
        os.environ["VANGUARD_CONFIG_DIR"] = tempfile.mkdtemp(prefix="vanguard-probe-")
    from PyQt6.QtWidgets import QApplication

    from . import APP_NAME, applog, autostart
    from .i18n import language
    from .ui.main_window import MainWindow
    from .ui.theme import APP_QSS

    if sys.platform.startswith("win"):
        try:  # eigenes Symbol in der Taskleiste statt dem Python-Symbol
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LunaCentauri.VanguardCommander")
        except Exception:  # noqa: BLE001
            pass
    applog.setup()
    applog.install_excepthook()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)          # das Symbol neben der Uhr läuft auch ohne Fenster weiter
    hidden = autostart.FLAG in sys.argv
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setStyleSheet(APP_QSS)
    from PyQt6.QtCore import QLibraryInfo, QTranslator
    from PyQt6.QtGui import QIcon
    buttons = QTranslator(app)                    # Standardknöpfe (Speichern, Abbrechen …) in derselben Sprache
    if language() != "en" and buttons.load(f"qtbase_{language()}",
                                           QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(buttons)

    from .paths import resource_path
    icon = resource_path("vanguard_commander/resources/vanguard.png")
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))
    if probe:
        from PyQt6.QtCore import QTimer
        win = MainWindow()
        win._first_start = lambda: None
        win.show()
        for i in range(win.tabs.count()):         # jeder Reiter muss sich öffnen lassen
            QTimer.singleShot(500 + 250 * i, lambda i=i: win.tabs.setCurrentIndex(i))
        QTimer.singleShot(4000, win.quit_app)
        QTimer.singleShot(20000, lambda: app.exit(3))
        code = app.exec()
        import logging
        import shutil
        logging.shutdown()                        # gibt die Protokolldatei frei (Windows)
        shutil.rmtree(os.environ["VANGUARD_CONFIG_DIR"], ignore_errors=True)
        return code
    from .ui.tray import SingleInstance
    single = SingleInstance()
    if not single.first(wake=not hidden):         # läuft schon: dessen Fenster zeigen, hier beenden
        return 0
    win = MainWindow()
    single.activated.connect(win.show_window)
    app.commitDataRequest.connect(lambda _sm: setattr(win, "_quitting", True))     # Abmelden/Herunterfahren nie aufhalten
    try:
        autostart.refresh()                       # Programm verschoben? Eintrag nachziehen
    except OSError:
        pass
    if not (hidden and win.tray.available and win.config.data["start_minimized"] and win.config.profiles):
        win.show()
    code = app.exec()
    if win.restart_wanted:
        if single.server is not None:
            single.server.close()                 # sonst hielte sich der neue Start für den zweiten
        autostart.start_again()
    return code


if __name__ == "__main__":
    sys.exit(main())
