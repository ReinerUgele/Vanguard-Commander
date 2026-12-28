# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Hauptfenster: Profilauswahl, Verbindungsablauf, Tresor-Zugriff, Befehlsausführung."""

from __future__ import annotations

import getpass
import logging
import sys
import time
from pathlib import Path

from PyQt6.QtCore import QEvent, Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices, QFont, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QGraphicsBlurEffect, QHBoxLayout, QLabel, QMainWindow, QTabWidget,
    QVBoxLayout, QWidget,
)

from ..i18n import decimal, tr
from .. import APP_TITLE, HOMEPAGE, LICENSE_NAME, RELEASE, VERSION, deploy, keys, paths, remember, serverinfo, updates
from ..backends import SshBackend
from ..config import AppConfig, effective_key_path, with_jump
from ..privacy import Masker
from ..ssh import AuthNeeded, AuthRejected, HostKeyUnknown, SshConnection, SshError
from ..vault import FIELD_LABELS, Vault, VaultError
from .dialogs import MasterPasswordDialog, PasswordDialog, confirm_host_key
from .docker_tab import DockerTab
from .filemanager import FileManagerTab
from .firewall_tab import FirewallTab
from .log_tab import LogTab
from .server_tab import ServerTab
from .services_tab import ServicesTab
from .sync_tab import SyncTab
from .terminal import TerminalTab
from .msgbox import QMessageBox, plain
from .theme import GREEN, GREY, RED, YELLOW, button
from .tray import Tray
from .watch import VaultGuard, Watcher
from .workers import TaskPool, error_text


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_TITLE} {VERSION}" + (f" {RELEASE}" if RELEASE else ""))
        self.resize(1360, 860)
        self.config = AppConfig.load()
        self.vault = Vault()
        self.tasks = TaskPool(self)
        self.conn: SshConnection | None = None
        self.backend = None
        self._session_secrets: dict[tuple[str, str], str] = {}
        self._connecting = False
        self.masker = Masker()                 # Datenschutz-Modus (nur Anzeige)
        self._status_raw = (tr("⚪ Getrennt"), GREY)
        self._mode_raw = ("", "", "")          # Text, Farbe, Tooltip
        self._quitting = False
        self.restart_wanted = False
        self._update: dict | None = None       # neuere Version auf GitHub
        self._build()
        self.tray = Tray(self)
        self.watcher = Watcher(self)
        self.watcher.changed.connect(self._show_alerts)
        self.sync_tab.links.changed.connect(self.watcher.link_changed)
        self.guard = VaultGuard(self)
        self._shortcuts()
        self.alive = QTimer(self)
        self.alive.setInterval(5000)
        self.alive.timeout.connect(self._check_alive)
        self._stat_prev: dict | None = None
        self._stat_busy = False
        self.stat_timer = QTimer(self)
        self.stat_timer.setInterval(5000)
        self.stat_timer.timeout.connect(self._poll_status)
        self.update_timer = QTimer(self)
        self.update_timer.setInterval(60 * 60 * 1000)          # stündlich nachsehen, ob ein Tag um ist
        self.update_timer.timeout.connect(self.check_updates)
        self.update_timer.start()
        QTimer.singleShot(20000, self.check_updates)
        if self.config.repaired:
            QTimer.singleShot(400, lambda: QMessageBox.warning(self, tr("Einstellungen"), self.config.repaired))
        elif not self.config.profiles:
            QTimer.singleShot(300, self._first_start)

    # ================================================================== Aufbau
    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(6, 6, 6, 6)
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel(tr("<b>Profil:</b>")))
        self.prof_combo = QComboBox()
        self.prof_combo.setMinimumWidth(180)
        self._fill_profiles(self.config.active_profile)
        self.prof_combo.currentTextChanged.connect(self._profile_changed)
        hdr.addWidget(self.prof_combo)
        hdr.addWidget(button(tr("⚡ Verbinden"), self.connect_node, bg="#2e7d32", fg="#ffffff", tip=tr("Mit dem gewählten Profil verbinden (Strg+K)")))
        hdr.addWidget(button(tr("🔌 Trennen"), self.disconnect_node, bg="#8b1e1e", fg="#ffffff", tip=tr("Verbindung trennen (Strg+Umschalt+K)")))
        self.status_lbl = QLabel(tr("⚪ Getrennt"))
        self.status_lbl.setFont(QFont(self.font().family(), 10, QFont.Weight.Bold))
        hdr.addWidget(self.status_lbl)
        self.mode_lbl = QLabel("")
        hdr.addWidget(self.mode_lbl)
        self.stat_lbl = QLabel("")
        self.stat_lbl.setStyleSheet("margin-left: 10px;")
        hdr.addWidget(self.stat_lbl)
        hdr.addStretch()
        self.alert_btn = button("⚠️", self._alert_list, bg="#8b1e1e", tip="")
        self.alert_btn.setVisible(False)
        hdr.addWidget(self.alert_btn)
        self.update_btn = button(tr("⬆ Neue Version"), self._show_update, bg="#2e7d32", fg="#ffffff",
                                 tip=tr("Auf GitHub gibt es eine neuere Version"))
        self.update_btn.setVisible(False)
        hdr.addWidget(self.update_btn)
        self.key_lbl = QLabel("")
        self.key_lbl.setStyleSheet(f"color: {YELLOW};")
        hdr.addWidget(self.key_lbl)
        self.privacy_btn = button("🕶️", None, bg="#2c313a",
                                  tip=tr("Datenschutz-Modus für Screenshots (Strg+Umschalt+P): blendet Servernamen, "
                                         "IP-Adressen, Benutzer, Profilnamen und lokale Ordner aus"))
        self.privacy_btn.setCheckable(True)
        self.privacy_btn.toggled.connect(self.set_privacy)
        hdr.addWidget(self.privacy_btn)
        hdr.addWidget(button(tr("⚙️ Einstellungen"), self.open_settings, bg="#2c313a", tip=tr("Strg+,")))
        hdr.addWidget(button("❓", self.show_help, bg="#2c313a", tip=tr("Tastenkürzel (F1)")))
        v.addLayout(hdr)

        self.tabs = QTabWidget()
        self.files = FileManagerTab(self)
        self.docker = DockerTab(self)
        self.firewall = FirewallTab(self)
        self.terminal = TerminalTab(self)
        self.log_tab = LogTab(self)
        self.sync_tab = SyncTab(self)
        self.services = ServicesTab(self)
        self.server_tab = ServerTab(self)
        self.tabs.addTab(self.files, tr("📁 Dateien"))
        self.tabs.addTab(self.docker, "🐳 Docker")
        self.tabs.addTab(self.firewall, "🔥 Firewall")
        self.tabs.addTab(self.terminal, "💻 Terminal")
        self.tabs.addTab(self.log_tab, tr("📋 Protokoll"))
        self.tabs.addTab(self.sync_tab, "🔁 Sync")
        self.tabs.addTab(self.services, tr("⚙️ Dienste"))
        self.tabs.addTab(self.server_tab, "🩺 Server")
        self.tabs.currentChanged.connect(self._tab_changed)
        v.addWidget(self.tabs)
        self._update_key_label()

    def _shortcuts(self):
        def sc(keys, fn):
            QShortcut(QKeySequence(keys), self).activated.connect(fn)

        sc("F5", self._refresh_current)
        sc("F1", self.show_help)
        sc("Ctrl+K", self.connect_node)
        sc("Ctrl+Shift+K", self.disconnect_node)
        sc("Ctrl+,", self.open_settings)
        sc("Ctrl+PgDown", lambda: self.tabs.setCurrentIndex((self.tabs.currentIndex() + 1) % self.tabs.count()))
        sc("Ctrl+PgUp", lambda: self.tabs.setCurrentIndex((self.tabs.currentIndex() - 1) % self.tabs.count()))
        for i in range(self.tabs.count()):
            sc(f"Ctrl+{i + 1}", lambda i=i: self._goto_tab(i))
        sc("Ctrl+P", lambda: (self.prof_combo.setFocus(), self.prof_combo.showPopup()))
        sc("Ctrl+Shift+P", self.privacy_btn.toggle)

    def _goto_tab(self, idx: int):
        self.tabs.setCurrentIndex(idx)
        w = self.tabs.currentWidget()
        if w is self.terminal:
            if self.terminal.term is not None:
                self.terminal.term.setFocus()
            elif self.backend is not None:
                self.terminal.start()
        elif w is self.files:
            self.files.focus_table(False)

    def show_help(self):
        mod = "Cmd" if sys.platform == "darwin" else tr("Strg")
        rows = [
            (tr("Allgemein"), ""),
            (tr("{0}+K / {1}+Umschalt+K", mod, mod), tr("Verbinden / Trennen")),
            (f"{mod}+P", tr("Profil wählen")),
            (f"{mod}+1 … 8", tr("Reiter Dateien, Docker, Firewall, Terminal, Protokoll, Sync, Dienste, Server")),
            (tr("{0}+Bild↑ / Bild↓", mod), tr("Vorheriger / nächster Reiter (auch aus dem Terminal)")),
            (f"{mod}+,", tr("Einstellungen")),
            (tr("{0}+Umschalt+P", mod), tr("Datenschutz-Modus für Screenshots ein/aus")),
            ("F5", tr("Aktualisieren")),
            (tr("Dateien"), ""),
            ("Tab", tr("Zwischen lokal und Server wechseln")),
            (tr("Enter / Rücktaste / Alt+↑"), tr("Öffnen / eine Ebene höher")),
            ("F2", tr("Umbenennen")),
            (tr("Leertaste / F3"), tr("Bildvorschau (auch RAW) – mit ← und → blättern")),
            (tr("F4 / Umschalt+F4"), tr("Im Editor öffnen / neue Datei")),
            (f"{mod}+→ / {mod}+←", tr("Hochladen (links → Server) / Herunterladen (Server → links)")),
            (tr("F6 / Umschalt+F6"), tr("Auswahl zur anderen Seite kopieren / verschieben")),
            (tr("Ziehen / mit Umschalt ziehen"), tr("Kopieren / verschieben")),
            (tr("{0}+X / {1}+C, dann {2}+V", mod, mod, mod), tr("Auf dem Server ausschneiden / kopieren und einfügen (ohne Netz)")),
            ("F7", tr("Neuer Ordner")),
            (tr("Entf / F8"), tr("Löschen (lokal: Papierkorb)")),
            (f"{mod}+L / {mod}+F", tr("Pfadfeld / Filter (Esc zurück zur Liste)")),
            (tr("{0}+F, Begriff, Enter", mod), tr("In allen Unterordnern suchen – Treffer im eigenen Fenster (* und ? als Platzhalter)")),
            (tr("Doppelklick auf einen Treffer"), tr("Zum Ordner wechseln und die Datei markieren")),
            (tr("{0}+Umschalt+C", mod), tr("Pfad der Auswahl kopieren")),
            ("Alt+L", tr("Laufwerk / Ort wählen (links)")),
            (f"{mod}+A", tr("Alles markieren")),
            ("Terminal", ""),
            (tr("{0}+Umschalt+T / W", mod), tr("Neues Terminal / Terminal schließen")),
            (tr("Maus markieren, ") + ("Cmd+C / Cmd+V" if mod == "Cmd" else tr("Strg+Umschalt+C / V")), tr("Kopieren / Einfügen")),
            (tr("Umschalt+Bild↑ / ↓, Mausrad"), tr("Zurückblättern")),
            (tr("Alle anderen Tasten"), tr("gehen an den Server (Strg+C, F-Tasten, Tab …)")),
        ]
        html_rows = "".join(
            f"<tr><td colspan=2><br><b style='color:{GREEN};'>{a}</b></td></tr>" if not b else
            f"<tr><td style='padding-right:18px;'><code>{a}</code></td><td>{b}</td></tr>" for a, b in rows)
        box = QMessageBox(self)
        box.setWindowTitle(tr("Tastenkürzel"))
        box.setTextFormat(Qt.TextFormat.RichText)
        from ..applog import log_file
        box.setText(tr("<table>{0}</table><p style='color:{1};'>Version {2} {3} · Logdatei: "
                       "{4}</p>"
                       "<p style='color:{5};'>Vanguard Commander ist freie Software ({6}) und wird "
                       "<b>ohne jede Gewährleistung</b> bereitgestellt. Quellcode und Lizenz: "
                       "<a href='{7}' style='color:{8};'>{9}</a></p>", html_rows, GREY, VERSION, RELEASE, self.masker.text(str(log_file())), GREY, LICENSE_NAME, HOMEPAGE, GREEN, HOMEPAGE))
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        box.exec()

    def _fill_profiles(self, select: str = ""):
        self.prof_combo.blockSignals(True)
        self.prof_combo.clear()
        self.prof_combo.addItems(list(self.config.profiles))
        if select in self.config.profiles:
            self.prof_combo.setCurrentText(select)
        self.prof_combo.blockSignals(False)

    def _first_start(self):
        QMessageBox.information(self, APP_TITLE, tr("Willkommen! Lege zuerst ein Server-Profil an "
                                "(Host, SSH-Benutzer). Danach kannst du den SSH-Schlüssel hinterlegen, "
                                "damit kein Passwort mehr nötig ist."))
        self.open_settings()

    # ================================================================== Profil
    def current_profile_name(self) -> str:
        return self.prof_combo.currentText()

    def current_profile(self) -> dict:
        return self.config.profile(self.current_profile_name())

    def _profile_changed(self, name: str):
        if self.conn is not None:
            self.disconnect_node()
        self.config.active_profile = name
        self.config.save()
        self.files.rebuild_sidebar()
        self._update_key_label()

    def _update_key_label(self):
        prof = self.current_profile()
        if not prof:
            self.key_lbl.setText("")
        elif prof.get("auth") == "password":
            self.key_lbl.setText(tr("🔒 Anmeldung per Passwort"))
        else:
            self.key_lbl.setText(f"🔑 {keys.describe_key(effective_key_path(prof))}")

    # ================================================================== Ausgabe
    def log(self, text: str, error: bool = False):
        self.log_tab.info(text, error)
        logging.getLogger("vanguard.ui").log(logging.WARNING if error else logging.INFO, "%s", text)

    def _status(self, text: str, color: str):
        self._status_raw = (text, color)
        self.status_lbl.setText(self.masker.text(text))
        self.status_lbl.setStyleSheet(f"color: {color}; font-weight: bold;")

    def _mode(self, text: str, color: str = "", tip: str = ""):
        self._mode_raw = (text, color, tip)
        m = self.masker.text
        self.mode_lbl.setText(f"<span style='color:{color};'>{m(text)}</span>" if text else "")
        self.mode_lbl.setToolTip(m(tip))

    # ================================================================== Datenschutz-Modus
    def privacy_terms(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for name, prof in self.config.profiles.items():
            pairs += [(name, tr("Mein Server")), (prof.get("host", ""), "server.example.com"),
                      (prof.get("ssh_user", ""), "admin")]
        if self.conn is not None and self.conn.home:
            pairs.append((self.conn.home, "/home/admin"))
        info = getattr(self.backend, "info", {}) or {}
        if info.get("hostname"):
            pairs.append((str(info["hostname"]), "server"))
        try:
            pairs += [(str(Path.home()), "~"), (getpass.getuser(), "user")]
        except Exception:  # noqa: BLE001
            pass
        return pairs

    def set_privacy(self, on: bool):
        self.masker.enabled = on
        self.masker.set_terms(self.privacy_terms())
        f = self.files
        for w in (self.prof_combo, f.l_path, f.l_table, f.l_status, f.r_path, f.l_places):
            if on:
                blur = QGraphicsBlurEffect(w)
                blur.setBlurRadius(9)
                w.setGraphicsEffect(blur)
            else:
                w.setGraphicsEffect(None)
        self._status(*self._status_raw)
        self._mode(*self._mode_raw)
        f.refresh_remote()
        self.terminal.refresh_privacy()
        self.log_tab.rebuild()
        if self.privacy_btn.isChecked() != on:
            self.privacy_btn.setChecked(on)

    # ================================================================== Tresor / Passwörter
    def unlock_vault(self, create: bool = False, parent=None) -> Vault | None:
        v = self.vault
        if v.is_unlocked:
            return v
        parent = parent or self
        if v.exists():
            stored = remember.load() if remember.available() else None
            if stored:
                try:
                    v.unlock(stored)  # „Auf diesem Rechner merken“ ist eingeschaltet
                    return v
                except VaultError:
                    remember.clear()
                    self.log(tr("Das gemerkte Master-Passwort passt nicht mehr – bitte neu eingeben."), error=True)
            err = ""
            for _ in range(3):
                dlg = MasterPasswordDialog(parent, create=False, error=err)
                if not dlg.exec():
                    return None
                try:
                    v.unlock(dlg.password())
                    self._apply_remember(dlg, parent)
                    return v
                except VaultError as exc:
                    err = str(exc)
            return None
        if not create:
            return None
        dlg = MasterPasswordDialog(parent, create=True)
        if not dlg.exec():
            return None
        try:
            v.create(dlg.password())
        except VaultError as exc:
            QMessageBox.warning(parent, tr("Tresor"), str(exc))
            return None
        self._apply_remember(dlg, parent)
        return v

    def _apply_remember(self, dlg, parent):
        if not dlg.wants_remember():
            return
        try:
            remember.save(dlg.password())
            self.log(tr("Master-Passwort gemerkt ({0}).", remember.method()))
        except remember.RememberError as exc:
            QMessageBox.warning(parent, tr("Tresor"), tr("Konnte das Master-Passwort nicht merken: {0}", exc))

    def stored_secret(self, field: str, profile: str | None = None, parent=None) -> str:
        profile = profile or self.current_profile_name()
        if (profile, field) in self._session_secrets:
            return self._session_secrets[(profile, field)]
        if self.vault.exists():
            v = self.unlock_vault(parent=parent)
            if v is not None:
                value = v.get(profile, field)
                if value:
                    self._session_secrets[(profile, field)] = value
                    return value
        return ""

    def secret(self, field: str, prompt: str, profile: str | None = None, parent=None,
               fresh: bool = False, offer_store: bool = True) -> str | None:
        """Gespeichertes Passwort holen oder einmal fragen (optional im Tresor ablegen)."""
        profile = profile or self.current_profile_name()
        if not fresh:
            value = self.stored_secret(field, profile, parent)
            if value:
                return value
        res = PasswordDialog.ask(parent or self, FIELD_LABELS.get(field, tr("Passwort")), prompt, offer_store)
        if res is None:
            return None
        value, store = res
        self._session_secrets[(profile, field)] = value
        if store:
            v = self.unlock_vault(create=True, parent=parent)
            if v is not None:
                v.set(profile, field, value)
        return value

    def forget_secret(self, field: str, profile: str | None = None):
        self._session_secrets.pop((profile or self.current_profile_name(), field), None)

    # ================================================================== SSH-Hilfen
    def run_ssh(self, prof: dict, creds: dict, work, on_ok, on_fail, parent=None):
        """Baut eine SSH-Verbindung im Hintergrund auf (mit Rückfrage bei unbekanntem Server)."""
        conn = SshConnection(prof, paths.known_hosts_file())

        def job():
            conn.connect(**creds)
            try:
                return work(conn)
            except BaseException:
                conn.close()
                raise

        def failed(exc):
            if isinstance(exc, HostKeyUnknown):
                if confirm_host_key(parent or self, exc):
                    self.run_ssh(prof, {**creds, "accept_fp": exc.fingerprint}, work, on_ok, on_fail, parent)
                else:
                    on_fail(SshError(tr("Abgebrochen – der Server-Schlüssel wurde nicht bestätigt.")))
                return
            on_fail(exc)

        self.tasks.run(job, on_ok=on_ok, on_fail=failed)

    # ================================================================== Verbinden
    def connect_node(self):
        if self._connecting:
            return
        name, prof = self.current_profile_name(), dict(self.current_profile())
        if not prof or not prof.get("host") or not prof.get("ssh_user"):
            QMessageBox.information(self, tr("Profil unvollständig"), tr("Bitte im Profil Host und SSH-Benutzer eintragen."))
            self.open_settings()
            return
        self.disconnect_node(quiet=True)
        creds: dict = {}
        if prof.get("jump"):
            try:
                prof = with_jump(name, self.config.profiles)
            except ValueError as exc:
                QMessageBox.warning(self, tr("Sprungserver"), str(exc))
                return
            creds["jump_creds"] = self.jump_creds(prof)
            if creds["jump_creds"] is None:
                return
        target = f"{prof['ssh_user']}@{prof['host']}"
        if prof["auth"] == "password":
            pw = self.secret("ssh_password", tr("SSH-Passwort für {0}:", target), name)
            if pw is None:
                return
            creds["password"] = pw
        # Bei Schlüsseln wird zuerst der SSH-Agent versucht (Windows-Dienst „OpenSSH Authentication Agent“,
        # Pageant, macOS/Linux ssh-agent). Nur wenn das nicht reicht, kommt die Passphrase aus dem Tresor.
        self._connecting = True
        self._status(tr("🟡 Verbinde mit {0} …", target), YELLOW)
        self._connect_try(name, prof, creds)

    def jump_creds(self, prof: dict, parent=None) -> dict | None:
        """Zugangsdaten für alle Sprungserver auf dem Weg. None = abgebrochen."""
        out: dict[str, dict] = {}
        while prof.get("_jump"):
            name, prof = prof["_jump"]
            if prof.get("auth") == "password":
                pw = self.secret("ssh_password", tr("SSH-Passwort für den Sprungserver {0}@{1}:", prof["ssh_user"], prof["host"]),
                                 name, parent)
                if pw is None:
                    return None
                out[name] = {"password": pw}
            else:
                kp = self._session_secrets.get((name, "key_passphrase"), "")
                key = effective_key_path(prof)
                if not kp and key.exists() and keys.key_needs_passphrase(key):
                    kp = self.stored_secret("key_passphrase", name, parent)
                out[name] = {"key_passphrase": kp} if kp else {}
        return out

    def _connect_try(self, name: str, prof: dict, creds: dict):
        self.run_ssh(prof, creds, lambda c: c,
                     on_ok=lambda c: self._ssh_ready(name, prof, c, creds),
                     on_fail=lambda e: self._connect_failed(name, prof, creds, e))

    def _connect_failed(self, name: str, prof: dict, creds: dict, exc):
        target = f"{prof['ssh_user']}@{prof['host']}"
        if isinstance(exc, AuthNeeded):
            if exc.kind == "key_passphrase":
                kp = self.secret("key_passphrase", tr("{0}\nPassphrase eingeben:", exc), name,
                                 fresh="key_passphrase" in creds)
                if kp:
                    return self._connect_try(name, prof, {**creds, "key_passphrase": kp})
            else:
                go = True
                if prof["auth"] == "key":
                    go = QMessageBox.question(
                        self, tr("Anmeldung"), tr("{0}\n\nEinmalig mit Passwort anmelden? Danach kann der Schlüssel "
                        "automatisch hinterlegt werden.", exc)) == QMessageBox.StandardButton.Yes
                if go:
                    pw = self.secret("ssh_password", tr("SSH-Passwort für {0}:", target), name,
                                     fresh=bool(creds.get("password")), offer_store=prof["auth"] == "password")
                    if pw:
                        return self._connect_try(name, prof, {**creds, "password": pw,
                                                              "force_password": prof["auth"] == "key"})
        if isinstance(exc, AuthRejected) and creds.get("password"):
            # Falsches oder veraltetes Passwort: nicht wieder dasselbe aus dem Tresor nehmen, sondern neu fragen.
            self.forget_secret("ssh_password", name)
            v = self.vault
            if v.is_unlocked and v.get(name, "ssh_password") == creds["password"]:
                v.set(name, "ssh_password", "")
                self.log(tr("Gespeichertes SSH-Passwort für {0} wurde abgelehnt und aus dem Tresor entfernt.", target))
            pw = self.secret("ssh_password", tr("Der Server hat die Anmeldung als {0} abgelehnt.\n\n"
                             "Stimmt der SSH-Benutzer „{1}“? Bei NAS-Geräten ist das oft nicht der "
                             "eigene Name\n(WD My Cloud: immer „sshd“) – ändern unter Einstellungen → Profil.\n\n"
                             "Sonst das SSH-Passwort erneut eingeben:", target, prof['ssh_user']), name, fresh=True,
                             offer_store=prof["auth"] == "password")
            if pw:
                return self._connect_try(name, prof, {**creds, "password": pw})
        if creds.get("password"):
            self.forget_secret("ssh_password", name)
        self._connecting = False
        msg = error_text(exc)
        self._status(tr("🔴 Nicht verbunden"), RED)
        self.log(tr("Verbindung zu {0} fehlgeschlagen: {1}", target, msg), error=True)
        if not isinstance(exc, AuthNeeded):
            QMessageBox.warning(self, tr("Verbindung fehlgeschlagen"), msg)

    def _ssh_ready(self, name: str, prof: dict, conn: SshConnection, creds: dict):
        if name != self.current_profile_name():
            conn.close()
            self._connecting = False
            return
        self.conn = conn
        self.log(tr("SSH verbunden: {0}@{1} (Home {2})", prof['ssh_user'], prof['host'], conn.home))
        if prof.get("daemon_mode") == "auto":
            self._deploy(name, prof, self._session_secrets.get((name, "sudo_password"), ""))
        else:
            self._set_backend(SshBackend(conn, tr("Daemon im Profil ausgeschaltet")))
        if creds.get("force_password"):
            QTimer.singleShot(800, lambda: self._offer_key_install(name))

    def _deploy(self, name: str, prof: dict, sudo_pw: str = "", force: bool = False):
        conn = self.conn
        if conn is None:
            return
        self._status(tr("🟡 Prüfe Daemon …"), YELLOW)

        def job(task):
            return deploy.ensure_daemon(conn, prof, sudo_pw, log=lambda m: task.progress.emit(m), force=force)

        self.tasks.run(job, with_task=True, on_progress=lambda m: self.log(str(m)),
                       on_ok=lambda b: self._set_backend(b) if self.conn is conn else None,
                       on_fail=lambda e: self._deploy_failed(name, prof, conn, e, sudo_pw, force))

    def _deploy_failed(self, name, prof, conn, exc, sudo_pw, force):
        if self.conn is not conn:
            return
        target = f"{prof['ssh_user']}@{prof['host']}"
        if isinstance(exc, deploy.NeedSudo):
            if sudo_pw:
                self.forget_secret("sudo_password", name)
            pw = self.secret("sudo_password", tr("{0}\nsudo-Passwort für {1}, um den Daemon-Container "
                                                 "zu starten:", exc, target), name, fresh=bool(sudo_pw))
            if pw:
                return self._deploy(name, prof, pw, force)
            reason = tr("Docker braucht sudo – kein Passwort angegeben")
        elif isinstance(exc, deploy.DockerUnavailable):
            reason = str(exc)
            self.log(tr("{0} → weiter im Nur-SSH-Modus (Befehle als {1}, root per sudo).", exc, prof['ssh_user']))
        else:
            reason = tr("Daemon-Start fehlgeschlagen: {0}", error_text(exc))
            self.log(reason, error=True)
            QMessageBox.warning(self, "Daemon", tr("{0}\n\nDer Commander arbeitet jetzt im Nur-SSH-Modus.", reason))
        self._set_backend(SshBackend(conn, reason))

    def _set_backend(self, backend):
        self.backend = backend
        self._connecting = False
        prof = self.current_profile()
        self._status(tr("🟢 Verbunden ({0}@{1})", prof.get('ssh_user'), prof.get('host')), GREEN)
        self.masker.set_terms(self.privacy_terms())
        if backend.kind == "daemon":
            self._mode(f"🛡️ {backend.label}", GREEN)
        else:
            self._mode(f"🔸 {backend.label}", YELLOW, backend.reason)
        self.files.on_connected()
        self.docker.on_connected()
        self.services.on_connected()
        self.server_tab.on_connected()
        self.sync_tab.on_connected()
        self.alive.start()
        self._stat_prev = None
        self._poll_status()
        self.stat_timer.start()
        current = self.tabs.currentWidget()
        if current is self.terminal and not self.terminal.is_running():
            self.terminal.start()
        elif current is self.firewall:
            self.firewall.refresh()

    def disconnect_node(self, quiet: bool = False):
        self.alive.stop()
        self.stat_timer.stop()
        self.stat_lbl.setText("")
        self.stat_lbl.setToolTip("")
        self.terminal.stop()
        conn, self.conn, self.backend = self.conn, None, None
        self.sync_tab.on_disconnected()           # Abgleiche über diese Verbindung abbrechen (laufen gleich neu an)
        if conn is not None:
            conn.close()
            if not quiet:
                self.log(tr("Verbindung getrennt."))
        self._connecting = False
        self._status(tr("⚪ Getrennt"), GREY)
        self._mode("")
        self.files.on_disconnected()
        self.docker.on_disconnected()
        self.firewall.on_disconnected()
        self.services.on_disconnected()
        self.server_tab.on_disconnected()

    # ================================================================== Server-Status
    def _poll_status(self):
        b = self.backend
        if b is None or self._stat_busy:
            return
        self._stat_busy = True

        def ok(res):
            self._stat_busy = False
            if self.backend is b and res.ok:
                cur = serverinfo.parse_status(res.out)
                cpu = serverinfo.cpu_percent(self._stat_prev, cur)
                self._stat_prev = cur
                self._show_status(cur, cpu)
                self.watcher.record(self.current_profile_name(), cur, cpu)

        def fail(_exc):
            self._stat_busy = False

        self.tasks.run(b.exec, serverinfo.STATUS_CMD, timeout=15, quiet=True, on_ok=ok, on_fail=fail)

    def _show_status(self, info: dict, cpu: float | None):
        colors = {"ok": GREEN, "warn": YELLOW, "crit": RED}
        parts, tip = [], []

        def span(text: str, pct: float) -> str:
            return f"<span style='color:{colors[serverinfo.level(pct)]};'>{text}</span>"

        gb = lambda kb: decimal(f"{kb / 1024 / 1024:.1f}")  # noqa: E731
        if cpu is not None:
            parts.append(span(f"CPU {cpu:.0f} %", cpu))
        if "mem_total_kb" in info and "mem_avail_kb" in info:
            used = info["mem_total_kb"] - info["mem_avail_kb"]
            pct = 100 * used / max(info["mem_total_kb"], 1)
            parts.append(span(f"RAM {gb(used)}/{gb(info['mem_total_kb'])} GB", pct))
        if "disk_pct" in info:
            parts.append(span(f"/ {info['disk_pct']} %", info["disk_pct"]))
            tip.append(tr("Platte /: {0} von {1} GB belegt", gb(info['disk_used_kb']), gb(info['disk_size_kb'])))
        if "load1" in info:
            ncpu = max(info.get("ncpu", 1), 1)
            parts.append(span(decimal(tr("Last {0:.2f}", info['load1'])), 100 * info["load1"] / ncpu))
            tip.append(tr("Last (1 min) bei {0} Kernen – ab {1} ist der Server voll ausgelastet", ncpu, ncpu))
        self.stat_lbl.setText("🖥️ " + f" <span style='color:{GREY};'>·</span> ".join(parts))
        self.stat_lbl.setToolTip("\n".join(tip + [tr("Aktualisierung alle 5 s")]))

    def _check_alive(self):
        if getattr(self, "transfers_running", 0):
            return          # laufende Übertragungen verbinden selbst neu (transfer.py) – nicht dazwischenfunken
        if self.conn is not None and not self.conn.is_alive():
            self.disconnect_node(quiet=True)
            self._status(tr("🔴 Verbindung verloren"), RED)
            self.log(tr("Die SSH-Verbindung ist abgebrochen."), error=True)

    def redeploy_daemon(self):
        if self.conn is None:
            return
        if QMessageBox.question(self, "Daemon", tr("Daemon-Container neu hochladen und neu starten?")) \
                == QMessageBox.StandardButton.Yes:
            name = self.current_profile_name()
            self._deploy(name, dict(self.current_profile()), self._session_secrets.get((name, "sudo_password"), ""),
                         force=True)

    def remove_daemon(self):
        if self.conn is None:
            return
        if QMessageBox.question(self, tr("Daemon entfernen"), tr("Den Container vanguard-node stoppen und entfernen? "
                                "(Die Dateien in ~/.vanguard bleiben.)")) != QMessageBox.StandardButton.Yes:
            return
        conn = self.conn
        sudo_pw = self._session_secrets.get((self.current_profile_name(), "sudo_password"), "")
        self.tasks.run(deploy.remove_daemon, conn, sudo_pw,
                       on_ok=lambda msg: (self.log(msg), self._set_backend(SshBackend(conn, tr("Daemon entfernt")))),
                       on_fail=lambda e: QMessageBox.warning(self, "Daemon", error_text(e)))

    # ================================================================== Schlüssel
    def _offer_key_install(self, name: str):
        if self.conn is None or name != self.current_profile_name():
            return
        if QMessageBox.question(self, tr("SSH-Schlüssel"), tr("Du bist mit Passwort angemeldet. Jetzt den SSH-Schlüssel "
                                "auf dem Server hinterlegen, damit künftig kein Passwort mehr nötig ist?")) \
                != QMessageBox.StandardButton.Yes:
            return
        prof = self.current_profile()
        pub = self._ensure_key(prof, name, self)
        if pub is None:
            return
        self.tasks.run(keys.install_public_key, self.conn, pub,
                       on_ok=lambda msg: QMessageBox.information(self, tr("SSH-Schlüssel"), tr("Schlüssel {0}. "
                                                                 "Ab der nächsten Verbindung ohne Passwort.", msg)),
                       on_fail=lambda e: QMessageBox.warning(self, tr("SSH-Schlüssel"), error_text(e)))

    def _ensure_key(self, prof: dict, name: str, parent) -> str | None:
        key_path = effective_key_path(prof)
        if not key_path.exists():
            if QMessageBox.question(parent, tr("Schlüssel erzeugen"), tr("Unter {0} liegt noch kein Schlüssel.\n\n"
                                    "Neuen Ed25519-Schlüssel erzeugen?", key_path)) != QMessageBox.StandardButton.Yes:
                return None
            try:
                keys.generate_ed25519(key_path)
                self.log(tr("Neuer SSH-Schlüssel erzeugt: {0}", key_path))
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(parent, tr("Schlüssel"), error_text(exc))
                return None
        try:
            return keys.read_public_line(key_path)  # .pub-Datei reicht, keine Passphrase nötig
        except Exception:  # noqa: BLE001
            pass
        passphrase = ""
        if keys.key_needs_passphrase(key_path):
            passphrase = self.secret("key_passphrase", tr("Passphrase für {0}:", key_path.name), name, parent) or ""
        try:
            return keys.read_public_line(key_path, passphrase)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(parent, tr("Schlüssel"), error_text(exc))
            return None

    def install_key(self, name: str, prof: dict, parent, on_done=None):
        """Schlüssel per einmaligem Passwort-Login hinterlegen und danach die Schlüssel-Anmeldung testen."""
        pub = self._ensure_key(prof, name, parent)
        if pub is None:
            return
        target = f"{prof['ssh_user']}@{prof['host']}"
        pw = self.secret("ssh_password", tr("Einmalig das SSH-Passwort für {0}.\nDamit wird der Schlüssel "
                         "eingetragen – danach ist kein Passwort mehr nötig.", target), name, parent, fresh=True,
                         offer_store=False)
        if pw is None:
            return
        passphrase = self._session_secrets.get((name, "key_passphrase"), "")
        jumps = {}
        if prof.get("jump"):
            try:
                prof = with_jump(name, {**self.config.profiles, name: prof})
            except ValueError as exc:
                QMessageBox.warning(parent, tr("Sprungserver"), str(exc))
                return
            jumps = self.jump_creds(prof, parent)
            if jumps is None:
                return
        key_prof = {**prof, "auth": "key"}

        def work(conn):
            msg = keys.install_public_key(conn, pub)
            conn.close()
            test = SshConnection(key_prof, paths.known_hosts_file())
            test.connect(key_passphrase=passphrase, jump_creds=jumps)
            test.close()
            return msg

        def ok(msg):
            QMessageBox.information(parent, tr("SSH-Schlüssel"), tr("Öffentlicher Schlüssel {0}.\n"
                                    "Test-Anmeldung mit Schlüssel erfolgreich – ab jetzt kein Passwort mehr nötig.", msg))
            if on_done:
                on_done(True)

        def fail(exc):
            QMessageBox.warning(parent, tr("SSH-Schlüssel"), tr("Hat nicht geklappt:\n{0}", error_text(exc)))
            if on_done:
                on_done(False)

        self.run_ssh(prof, {"password": pw, "force_password": True, "jump_creds": jumps}, work, ok, fail, parent)

    # ================================================================== Befehle
    def run_cmd(self, cmd: str, on_done=None, *, as_root: bool = False, timeout: int = 600, title: str | None = None,
                show: bool = True, ask_password: bool = True, focus_log: bool = False):
        """Führt einen Befehl über die aktive Verbindung aus. on_done(ExecResult | None, Fehlertext)."""
        b = self.backend
        if b is None:
            if on_done:
                on_done(None, tr("Nicht verbunden"))
            elif show:
                QMessageBox.information(self, tr("Nicht verbunden"), tr("Bitte zuerst mit einem Server verbinden."))
            return
        pw = ""
        if as_root and not b.is_root:
            name = self.current_profile_name()
            pw = self._session_secrets.get((name, "sudo_password"), "")
            if not pw and ask_password:
                prof = self.current_profile()
                pw = self.secret("sudo_password", tr("sudo-Passwort für {0}@{1}:", prof.get('ssh_user'), prof.get('host'))) or ""
            if not pw:
                if on_done:
                    on_done(None, tr("sudo-Passwort fehlt"))
                return
        if show:
            self.log_tab.command(title or cmd)
            if focus_log:
                self.tabs.setCurrentWidget(self.log_tab)

        def ok(res):
            if show:
                self.log_tab.result(res)
            if as_root and not res.ok and tr("sudo-Passwort fehlt oder ist falsch") in res.err:
                self.forget_secret("sudo_password")
            if on_done:
                on_done(res, "")

        def fail(exc):
            msg = error_text(exc)
            if show:
                self.log(msg, error=True)
            if on_done:
                on_done(None, msg)

        self.tasks.run(b.exec, cmd, timeout=timeout, as_root=as_root, sudo_password=pw, quiet=not show,
                       on_ok=ok, on_fail=fail)

    def open_live(self, title: str, cmd: str, as_root: bool = False, on_finished=None, as_user: bool = False):
        """Öffnet ein Live-Ausgabe-Fenster (z. B. docker logs -f)."""
        from .livelog import LiveLogWindow
        b = self.backend
        if b is None:
            QMessageBox.information(self, tr("Nicht verbunden"), tr("Bitte zuerst mit einem Server verbinden."))
            return
        pw = ""
        if as_root and not b.is_root:
            prof = self.current_profile()
            pw = self.secret("sudo_password", tr("sudo-Passwort für {0}@{1}:", prof.get('ssh_user'), prof.get('host'))) or ""
            if not pw:
                return
        # as_user: ausdrücklich als SSH-Benutzer (der Daemon wäre root)
        LiveLogWindow(self, title, cmd, as_root, pw, on_finished,
                      backend=SshBackend(self.conn, "") if as_user else None).show()

    # ================================================================== Sonstiges
    def _tab_changed(self, _idx: int):
        w = self.tabs.currentWidget()
        if self.backend is None:
            return
        if w is self.terminal and not self.terminal.is_running():
            self.terminal.start()
        elif w is self.firewall:
            self.firewall.refresh()
        elif w is self.docker:
            self.docker.refresh(quiet=True)
        elif w is self.services:
            self.services.refresh()
        elif w is self.server_tab:
            self.server_tab.refresh()

    def _refresh_current(self):
        w = self.tabs.currentWidget()
        if w is self.files:
            self.files.refresh_local()
            self.files.refresh_remote()
        elif w is self.docker:
            self.docker.refresh_all()
        elif w is self.firewall:
            self.firewall.refresh()
        elif w is self.services:
            self.services.refresh()
        elif w is self.server_tab:
            self.server_tab.refresh()

    # ================================================================== Warnungen
    def _show_alerts(self):
        items = self.watcher.open_problems() if self.watcher.on else []
        self.alert_btn.setVisible(bool(items))
        self.alert_btn.setText(f"⚠️ {len(items)}")
        self.alert_btn.setToolTip(plain(self.masker.text("\n".join(f"{s}: {t}" if s else t for s, t, _u in items))))
        self.server_tab.show_alerts()

    def _alert_list(self):
        items = self.watcher.open_problems()
        QMessageBox.information(self, tr("Warnungen"), self.masker.text(
            "\n\n".join(("🔴 " if u else "🟡 ") + (f"{s}: {t}" if s else t) for s, t, u in items) or tr("Gerade gibt es keine Warnungen.")))

    def nativeEvent(self, event_type, message):
        # Nie das Ergebnis von super() weitergeben: PyQt6 liefert (False, None), und an diesem None stürzt Qt ab.
        try:
            self.guard.native(event_type, message)
        except Exception:  # noqa: BLE001 – kommt für jede Fenstermeldung, auch beim Auf- und Abbau: darf nie stören
            pass
        return False, 0

    def open_settings(self):
        from .settings import SettingsDialog
        dlg = SettingsDialog(self)
        if dlg.exec():
            current = self.current_profile_name()
            renamed = dict(dlg.renames)
            select = renamed.get(current, current)
            if select not in self.config.profiles:
                select = self.config.active_profile
            if self.conn is not None and select != current:
                self.disconnect_node()
            self._fill_profiles(select)
            self.config.active_profile = self.current_profile_name()
            self.config.save()
            self.files.rebuild_sidebar()
            self._update_key_label()
            self.masker.set_terms(self.privacy_terms())
            self.sync_tab.on_profiles_changed()
            self.watcher.profiles_changed(dlg.renames, dlg.deleted)
            self.server_tab.on_profiles_changed()
            if self.config.data["check_updates"]:
                self.check_updates()
            else:
                self.update_btn.setVisible(False)
            if dlg.restart:                         # neue Sprache: nach dem Beenden startet __main__ das Programm neu
                self.restart_wanted = True
                QTimer.singleShot(0, self.quit_app)

    # ================================================================== Meldungen, Hintergrund, Beenden
    def is_open(self) -> bool:
        return self.isVisible() and not self.isMinimized()

    def notify(self, title: str, text: str, urgent: bool = False, target=None):
        """Meldung am Symbol neben der Uhr – nur, wenn du gerade nicht im Commander arbeitest."""
        if self.config.data.get("notify", True) and not (self.is_open() and self.isActiveWindow()):
            self.tray.message(self.masker.text(title), self.masker.text(text), urgent, target)

    def show_window(self):
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def showEvent(self, ev):
        super().showEvent(ev)
        self.guard.register()
        QTimer.singleShot(300, self.sync_tab.show_questions)

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() == QEvent.Type.WindowStateChange and hasattr(self, "sync_tab") and self.is_open():
            QTimer.singleShot(300, self.sync_tab.show_questions)

    def quit_app(self):
        """Wirklich beenden (nicht nur das Fenster schließen)."""
        self._quitting = True
        self.close()

    def _close_choice(self) -> str:
        """Fenster schließen: tray (weiterlaufen) | quit | cancel"""
        mode = self.config.data.get("close_action", "ask")
        if self._quitting or not self.tray.available:
            return "quit"
        if mode != "ask":
            return mode
        if not any(not p["paused"] and p["trigger"] != "manual" for p in self.sync_tab.pairs()):
            return "quit"                                    # nichts, was im Hintergrund zu tun wäre
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("Fenster schließen"))
        box.setText(tr("Soll der Commander im Hintergrund weiterlaufen, damit Sync und Sicherungen weitergehen?\n\n"
                       "Er bleibt dann als Symbol neben der Uhr. Ändern kannst du das unter Einstellungen → Allgemein."))
        stay = box.addButton(tr("Im Hintergrund weiter"), QMessageBox.ButtonRole.AcceptRole)
        end = box.addButton(tr("Beenden"), QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(tr("Abbrechen"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(stay)
        keep = QCheckBox(tr("Merken und nicht mehr fragen"))
        box.setCheckBox(keep)
        box.exec()
        choice = "tray" if box.clickedButton() is stay else "quit" if box.clickedButton() is end else "cancel"
        if keep.isChecked() and choice != "cancel":
            self.config.data["close_action"] = choice
            self.config.save()
        return choice

    # ================================================================== Neue Version
    def check_updates(self, manual: bool = False, parent=None):
        """Höchstens einmal am Tag bei GitHub nachsehen. Es wird nie etwas heruntergeladen."""
        data = self.config.data
        if not manual and (not data["check_updates"] or time.time() - data["update_checked"] < updates.EVERY_S):
            return
        parent = parent or self

        def ok(new):
            self.config.data["update_checked"] = int(time.time())
            self.config.save()
            self._update = new
            show = bool(new) and (manual or new["tag"] != self.config.data["update_skipped"])
            self.update_btn.setVisible(show)
            if show:
                self.update_btn.setText(f"⬆ {new['tag']}")
            if manual and new:
                self._show_update(parent)
            elif manual:
                QMessageBox.information(parent, tr("Neue Version"), tr("Du hast die neueste Version ({0} {1}).", VERSION, RELEASE))
            elif show:
                self.log(tr("Neue Version auf GitHub: {0}", new['tag']))

        def fail(exc):
            if manual:
                QMessageBox.warning(parent, tr("Neue Version"), tr("GitHub ließ sich nicht fragen: {0}", error_text(exc)))

        self.tasks.run(updates.check, on_ok=ok, on_fail=fail)

    def _show_update(self, parent=None):
        new = self._update
        if not new:
            return
        box = QMessageBox(parent or self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(tr("Neue Version"))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr("Auf GitHub gibt es {0}.\nDu hast {1} {2}.", new['name'], VERSION, RELEASE))
        go = box.addButton(tr("Seite öffnen"), QMessageBox.ButtonRole.AcceptRole)
        skip = box.addButton(tr("Diese Version überspringen"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr("Später"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is go:
            QDesktopServices.openUrl(QUrl(new["url"]))
        elif box.clickedButton() is skip:
            self.config.data["update_skipped"] = new["tag"]
            self.config.save()
            self.update_btn.setVisible(False)

    def closeEvent(self, ev):
        choice = self._close_choice()
        if choice != "quit":
            ev.ignore()
            if choice == "tray":
                self.hide()
            return
        self._quitting = True
        self.sync_tab.shutdown()
        self.server_tab.shutdown()
        self.tray.hide()
        self.terminal.stop()
        self.tasks.cancel_all()
        self.disconnect_node(quiet=True)
        self.tasks.wait_all(2000)
        self.watcher.shutdown()
        self.vault.lock()
        ev.accept()
        QApplication.quit()
