# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Start: python -m vanguard_commander"""

import sys


def main() -> int:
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
