# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Symbol neben der Uhr, Meldungen und „nur einmal starten“."""

from __future__ import annotations

import hashlib

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from ..i18n import tr
from .. import APP_TITLE, paths


class Tray(QObject):
    """Symbol mit Menü. Ohne Symbolbereich (manche Linux-Desktops) bleibt ``available`` False und nichts ändert sich."""

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.available = QSystemTrayIcon.isSystemTrayAvailable()
        self.icon: QSystemTrayIcon | None = None
        self._target = None                    # Reiter, den ein Klick auf die letzte Meldung zeigt
        if not self.available:
            return
        icon = QApplication.windowIcon()
        if icon.isNull():
            icon = QIcon(str(paths.resource_path("vanguard_commander/resources/vanguard.png")))
        self.icon = QSystemTrayIcon(icon, self)
        self.icon.setToolTip(APP_TITLE)
        self.menu = QMenu()
        self.menu.addAction(tr("Öffnen"), main.show_window)
        self.menu.addSeparator()
        self.menu.addAction(tr("🔁 Alles jetzt abgleichen"), main.sync_tab.run_all)
        self.a_pause = self.menu.addAction(tr("⏸ Sync anhalten"), self._toggle)
        self.menu.addSeparator()
        self.menu.addAction(tr("Beenden"), main.quit_app)
        self.menu.aboutToShow.connect(self._update)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)
        self.icon.messageClicked.connect(self._message_clicked)
        self.icon.show()

    def _activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.main.show_window()

    def _message_clicked(self):
        self.main.show_window()
        self.main.tabs.setCurrentWidget(self._target or self.main.sync_tab)

    def _update(self):
        self.a_pause.setText(tr("▶ Sync fortsetzen") if self.main.sync_tab.halted else tr("⏸ Sync anhalten (bis zum Fortsetzen)"))

    def _toggle(self):
        self.main.sync_tab.set_halted(not self.main.sync_tab.halted)

    def set_state(self, text: str):
        if self.icon is not None:
            self.icon.setToolTip(f"{APP_TITLE}\n{text}" if text else APP_TITLE)

    def message(self, title: str, text: str, urgent: bool = False, target=None):
        self._target = target
        if self.icon is not None:
            kind = QSystemTrayIcon.MessageIcon.Warning if urgent else QSystemTrayIcon.MessageIcon.Information
            self.icon.showMessage(title, text[:250], kind, 10000)

    def hide(self):
        if self.icon is not None:
            self.icon.hide()


class SingleInstance(QObject):
    """Zwei laufende Commander würden dieselben Ordner gleichzeitig abgleichen. Der zweite Start holt deshalb nur das
    Fenster des ersten nach vorn und beendet sich."""

    activated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.name = "vanguard-commander-" + hashlib.sha256(str(paths.config_dir()).encode()).hexdigest()[:16]
        self.server: QLocalServer | None = None

    def first(self, wake: bool = True) -> bool:
        """True: dies ist die erste Instanz. Sonst wurde die laufende benachrichtigt (``wake``: Fenster zeigen)."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if sock.waitForConnected(700):
            if wake:
                sock.write(b"zeigen\n")
                sock.waitForBytesWritten(700)
            sock.disconnectFromServer()
            return False
        QLocalServer.removeServer(self.name)              # Rest nach einem Absturz (Linux/Mac)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._incoming)
        self.server.listen(self.name)
        return True

    def _incoming(self):
        while (sock := self.server.nextPendingConnection()) is not None:
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(sock.deleteLater)
            if sock.bytesAvailable():
                self._read(sock)

    def _read(self, sock):
        if b"zeigen" in bytes(sock.readAll()):
            self.activated.emit()
