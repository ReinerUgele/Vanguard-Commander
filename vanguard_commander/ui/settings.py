# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Einstellungen: Profile, SSH-Schlüssel, Passwort-Tresor, eigene Befehle, Hintergrund und Autostart."""

from __future__ import annotations

import copy
import html
import sys
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QMenu, QPlainTextEdit, QPushButton, QScrollArea,
    QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ..i18n import LANGUAGES, language, system_language, tr
from .. import autostart, configbackup, keys, paths, remember
from ..config import DEVICE_TEMPLATES, effective_key_path, new_profile, normalize_profile, rename_profile_in_jumps, rename_profile_in_pairs
from ..vault import FIELD_LABELS, VaultError
from .dialogs import MasterPasswordDialog, PasswordDialog
from .msgbox import QMessageBox
from .theme import GREEN, GREY, LIGHT, YELLOW, button, button_style


class SettingsDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.setWindowTitle(tr("⚙️ Einstellungen"))
        self.resize(960, 760)
        self.data = copy.deepcopy(main.config.data)
        self.renames: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.current: str | None = None
        lay = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._profiles_tab(), tr("🌐 Profile"))
        self.tabs.addTab(self._commands_tab(), tr("⚡ Eigene Befehle"))
        self.tabs.addTab(self._vault_tab(), tr("🔐 Tresor"))
        self.tabs.addTab(self._general_tab(), tr("🛠 Allgemein"))
        lay.addWidget(self.tabs)
        bar = QHBoxLayout()
        bar.addWidget(QLabel(tr("<span style='color:{0};'>Ablage: {1}</span>", GREY, paths.config_dir())))
        bar.addStretch()
        save = QPushButton(tr("💾 Speichern"))
        save.setStyleSheet(button_style("#2e7d32"))
        save.clicked.connect(self._save)
        cancel = QPushButton(tr("Abbrechen"))
        cancel.clicked.connect(self.reject)
        bar.addWidget(save)
        bar.addWidget(cancel)
        lay.addLayout(bar)
        if main.masker.enabled:
            from PyQt6.QtWidgets import QGraphicsBlurEffect
            for w in (self.plist, self.f_name, self.f_host, self.f_user, self.f_key, self.key_info):
                blur = QGraphicsBlurEffect(w)
                blur.setBlurRadius(9)
                w.setGraphicsEffect(blur)
        names = list(self.data["profiles"])
        self.plist.addItems(names)
        start = main.current_profile_name()
        if start in names:
            self.plist.setCurrentRow(names.index(start))
        elif names:
            self.plist.setCurrentRow(0)
        else:
            self._set_form_enabled(False)

    # ================================================================== Profile
    def _profiles_tab(self) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        left = QVBoxLayout()
        self.plist = QListWidget()
        self.plist.setFixedWidth(210)
        self.plist.currentTextChanged.connect(self._select)
        left.addWidget(self.plist)
        row = QHBoxLayout()
        new_btn = button(tr("➕ Neu"), None, tip=tr("Neues Profil anlegen – mit Vorlage für Linux-Server oder NAS-Geräte"))
        new_menu = QMenu(new_btn)
        for label, pname, values, hint in DEVICE_TEMPLATES:
            new_menu.addAction(label, lambda n=pname, v=values, h=hint: self._add(n, v, h))
        new_menu.addSeparator()
        new_menu.addAction(tr("📥 Aus SSH-Konfiguration (~/.ssh/config) …"), self._import_ssh)
        new_btn.setMenu(new_menu)
        row.addWidget(new_btn)
        row.addWidget(button(tr("⧉ Kopie"), self._duplicate, tip=tr("Gewähltes Profil kopieren")))
        row.addWidget(button("🗑️", self._delete, bg="#5a1e1e", tip=tr("Gewähltes Profil löschen")))
        left.addLayout(row)
        h.addLayout(left)

        self.form_box = QWidget()
        right = QVBoxLayout(self.form_box)
        form = QFormLayout()
        self.f_name = QLineEdit()
        self.f_host = QLineEdit()
        self.f_host.setPlaceholderText(tr("z. B. 192.168.1.50 oder server.example.org"))
        self.f_port = QSpinBox()
        self.f_port.setRange(1, 65535)
        self.f_user = QLineEdit()
        self.f_user.setPlaceholderText(tr("z. B. dein Linux-Benutzer · WD My Cloud: sshd"))
        self.f_user.setToolTip(tr("Der Benutzer, mit dem sich SSH anmeldet – wie bei ssh benutzer@host.\n\n"
                                  "• Linux-Server: dein Benutzer mit sudo-Rechten\n"
                                  "• WD My Cloud: immer „sshd“ (nicht der Dashboard-Name)\n"
                                  "• Synology: ein DSM-Konto aus der Gruppe „administrators“\n\n"
                                  "Tipp: „➕ Neu“ bietet Vorlagen mit passenden Einstellungen."))
        form.addRow(tr("Profilname:"), self.f_name)
        form.addRow("Host / IP:", self.f_host)
        form.addRow(tr("SSH-Port:"), self.f_port)
        form.addRow(tr("SSH-Benutzer:"), self.f_user)
        self.f_jump = QComboBox()
        self.f_jump.setToolTip(tr("Verbindung über einen anderen Server (Profil) hinweg, wie ProxyJump bei ssh – für Rechner, die von hier aus "
                                  "nicht direkt erreichbar sind.\nDer Sprungserver sieht dabei weder Passwort noch Daten."))
        form.addRow(tr("Sprungserver:"), self.f_jump)
        self.f_watch = QCheckBox(tr("Im Hintergrund überwachen"))
        self.f_watch.setToolTip(tr("Alle 5 Minuten: Platte voll, Container abgestürzt, Server nicht erreichbar – und lückenlose Verlaufskurven.\n"
                                   "Der Commander hält dafür eine eigene Verbindung (Zugangsdaten müssen gespeichert sein).\n"
                                   "Für Geräte, die oft aus sind (NAS), besser ausgeschaltet lassen."))
        form.addRow("", self.f_watch)
        right.addLayout(form)

        auth = QGroupBox(tr("Anmeldung"))
        af = QFormLayout(auth)
        self.f_auth = QComboBox()
        self.f_auth.addItems([tr("SSH-Schlüssel (empfohlen, kein Passwort nötig)"), tr("Passwort")])
        af.addRow(tr("Verfahren:"), self.f_auth)
        krow = QHBoxLayout()
        self.f_key = QLineEdit()
        self.f_key.setPlaceholderText(str(paths.default_key_path()))
        self.f_key.textChanged.connect(self._update_key_info)
        krow.addWidget(self.f_key)
        browse = QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self._browse_key)
        krow.addWidget(browse)
        af.addRow(tr("Schlüssel-Datei:"), krow)
        self.key_info = QLabel("")
        af.addRow("", self.key_info)
        kbtn = QHBoxLayout()
        kbtn.addWidget(button(tr("🔑 Schlüssel erzeugen"), self._generate_key))
        kbtn.addWidget(button(tr("📤 Schlüssel auf Server hinterlegen"), self._install_key, bg="#2e7d32", fg="#ffffff",
                              tip=tr("Fragt einmal nach dem SSH-Passwort und trägt den Schlüssel in "
                                     "~/.ssh/authorized_keys ein. Danach Anmeldung ohne Passwort.")))
        kbtn.addStretch()
        af.addRow("", kbtn)
        right.addWidget(auth)

        dmn = QGroupBox(tr("Vanguard-Daemon (Server-Skript)"))
        df = QFormLayout(dmn)
        self.f_daemon = QComboBox()
        self.f_daemon.addItems([tr("Automatisch bereitstellen, wenn Docker läuft"), tr("Aus – nur SSH")])
        df.addRow(tr("Modus:"), self.f_daemon)
        self.f_dport = QSpinBox()
        self.f_dport.setRange(1024, 65535)
        df.addRow(tr("Daemon-Port (nur 127.0.0.1):"), self.f_dport)
        right.addWidget(dmn)

        misc = QGroupBox(tr("Dateien"))
        mf = QFormLayout(misc)
        self.f_workdir = QLineEdit()
        self.f_workdir.setPlaceholderText(tr("leer = Home-Verzeichnis"))
        mf.addRow(tr("Startordner:"), self.f_workdir)
        self.f_bm = QTableWidget(0, 2)
        self.f_bm.setHorizontalHeaderLabels(["Name", tr("Pfad")])
        self.f_bm.verticalHeader().setVisible(False)
        self.f_bm.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.f_bm.setFixedHeight(110)
        mf.addRow(tr("Lesezeichen:"), self.f_bm)
        brow = QHBoxLayout()
        brow.addWidget(button(tr("➕ Lesezeichen"), self._bm_add, bg="#2c313a"))
        brow.addWidget(button(tr("➖ Entfernen"), self._bm_del, bg="#2c313a"))
        brow.addStretch()
        mf.addRow("", brow)
        right.addWidget(misc)

        dc = QGroupBox("🐳 Docker Compose")
        dcf = QFormLayout(dc)
        self.f_csearch = QLineEdit()
        self.f_csearch.setPlaceholderText("/opt, /srv, /home, /root")
        self.f_csearch.setToolTip(tr("Ordner auf dem Server, in denen „🔍 Suchen“ im Docker-Reiter nach "
                                     "docker-compose.yml / compose.yaml sucht (bis 5 Ebenen tief), durch Komma getrennt."))
        dcf.addRow(tr("Suchordner:"), self.f_csearch)
        self.f_cfiles = QPlainTextEdit()
        self.f_cfiles.setPlaceholderText(tr("/opt/docker-compose.yml\n(eine Datei pro Zeile – zusätzlich zur Suche)"))
        self.f_cfiles.setFixedHeight(64)
        dcf.addRow(tr("Feste Dateien:"), self.f_cfiles)
        right.addWidget(dc)

        pw = QGroupBox(tr("Gespeicherte Passwörter (verschlüsselter Tresor)"))
        pl = QHBoxLayout(pw)
        for field in ("sudo_password", "ssh_password", "key_passphrase"):
            pl.addWidget(button(f"{FIELD_LABELS[field]} …", lambda f=field: self._edit_secret(f), bg="#2b2d42", fg=YELLOW))
        pl.addStretch()
        right.addWidget(pw)
        right.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.form_box)
        h.addWidget(scroll, stretch=1)
        return w

    def _set_form_enabled(self, on: bool):
        self.form_box.setEnabled(on)

    def _select(self, name: str):
        self._store_form()
        self.current = name if name in self.data["profiles"] else None
        self._set_form_enabled(self.current is not None)
        if self.current is None:
            return
        p = self.data["profiles"][self.current]
        self.f_name.setText(self.current)
        self.f_host.setText(p["host"])
        self.f_port.setValue(int(p["ssh_port"]))
        self.f_user.setText(p["ssh_user"])
        self.f_auth.setCurrentIndex(0 if p["auth"] == "key" else 1)
        self.f_key.setText(p["ssh_key"])
        self.f_daemon.setCurrentIndex(0 if p["daemon_mode"] == "auto" else 1)
        self.f_dport.setValue(int(p["daemon_port"]))
        self.f_workdir.setText(p["remote_workdir"])
        self.f_csearch.setText(", ".join(p.get("compose_search_paths", [])))
        self.f_cfiles.setPlainText("\n".join(p.get("compose_files", [])))
        self.f_bm.setRowCount(0)
        for bm in p["bookmarks"]:
            self._bm_add(bm["name"], bm["path"])
        self._fill_jump(p.get("jump", ""))
        self.f_watch.setChecked(bool(p.get("watch")))
        self._update_key_info()

    def _fill_jump(self, value: str):
        self.f_jump.clear()
        self.f_jump.addItem(tr("keiner – direkt verbinden"), "")
        for name in self.data["profiles"]:
            if name != self.current:
                self.f_jump.addItem(name, name)
        if value and self.f_jump.findData(value) < 0:
            self.f_jump.addItem(tr("{0} (fehlt)", value), value)
        self.f_jump.setCurrentIndex(max(0, self.f_jump.findData(value)))

    def _store_form(self) -> bool:
        """Übernimmt das Formular in self.data. Gibt False zurück, wenn der Name ungültig ist."""
        if self.current is None or self.current not in self.data["profiles"]:
            return True
        bms = []
        for r in range(self.f_bm.rowCount()):
            n, p = self.f_bm.item(r, 0), self.f_bm.item(r, 1)
            path = p.text().strip() if p else ""
            if path:
                bms.append({"name": (n.text().strip() if n else "") or path, "path": path})
        prof = normalize_profile({
            "host": self.f_host.text(), "ssh_port": self.f_port.value(), "ssh_user": self.f_user.text(),
            "auth": "key" if self.f_auth.currentIndex() == 0 else "password", "ssh_key": self.f_key.text(),
            "daemon_mode": "auto" if self.f_daemon.currentIndex() == 0 else "off",
            "daemon_port": self.f_dport.value(), "remote_workdir": self.f_workdir.text(), "bookmarks": bms,
            "compose_search_paths": [x.strip() for x in self.f_csearch.text().replace(";", ",").split(",") if x.strip()],
            "compose_files": [x.strip() for x in self.f_cfiles.toPlainText().splitlines() if x.strip()],
            "jump": self.f_jump.currentData() or "", "watch": self.f_watch.isChecked(),
            "forwards": self.data["profiles"][self.current].get("forwards", []),        # gepflegt im Reiter „Server“
        })
        new_name = self.f_name.text().strip()
        if new_name and new_name != self.current:
            if new_name in self.data["profiles"]:
                QMessageBox.warning(self, tr("Profil"), tr("Ein Profil „{0}“ gibt es schon.", new_name))
                self.f_name.setText(self.current)
                new_name = self.current
            else:
                profiles = self.data["profiles"]
                self.data["profiles"] = {(new_name if k == self.current else k): v for k, v in profiles.items()}
                self.renames.append((self.current, new_name))
                rename_profile_in_jumps(self.data["profiles"], self.current, new_name)
                self._sync_profile_combos((self.current, new_name))
                if self.data.get("active_profile") == self.current:
                    self.data["active_profile"] = new_name
                for i in range(self.plist.count()):
                    if self.plist.item(i).text() == self.current:
                        self.plist.blockSignals(True)
                        self.plist.item(i).setText(new_name)
                        self.plist.blockSignals(False)
                self.current = new_name
        self.data["profiles"][self.current] = prof
        return True

    def _unique(self, base: str) -> str:
        name, i = base, 2
        while name in self.data["profiles"]:
            name, i = f"{base} {i}", i + 1
        return name

    def _add(self, base: str = tr("Neuer Server"), values: dict | None = None, hint: str = ""):
        self._store_form()
        name = self._unique(base)
        self.data["profiles"][name] = new_profile(**copy.deepcopy(values or {}))
        self._sync_profile_combos()
        self.plist.addItem(name)
        self.plist.setCurrentRow(self.plist.count() - 1)
        if hint:
            QMessageBox.information(self, base, hint + tr("\n\nJetzt noch Host / IP eintragen."))
            self.f_host.setFocus()
        else:
            self.f_name.setFocus()
            self.f_name.selectAll()

    def _import_ssh(self):
        from .sshconfig_dialog import SshConfigDialog
        self._store_form()
        dlg = SshConfigDialog(self, self.data["profiles"])
        if not dlg.exec() or not dlg.profiles:
            return
        self.data["profiles"].update(dlg.profiles)
        self._sync_profile_combos()
        self.plist.addItems(list(dlg.profiles))
        self.plist.setCurrentRow(self.plist.count() - len(dlg.profiles))
        QMessageBox.information(self, tr("SSH-Konfiguration"), tr("{0} Profil(e) übernommen – gespeichert werden sie mit „💾 Speichern“.",
                                                                  len(dlg.profiles)) + ("\n\n" + "\n".join(dlg.notes) if dlg.notes else ""))

    def _duplicate(self):
        if self.current is None:
            return
        self._store_form()
        name = self._unique(tr("{0} (Kopie)", self.current))
        self.data["profiles"][name] = copy.deepcopy(self.data["profiles"][self.current])
        self._sync_profile_combos()
        self.plist.addItem(name)
        self.plist.setCurrentRow(self.plist.count() - 1)

    def _delete(self):
        if self.current is None:
            return
        name = self.current
        users = [n for n, p in self.data["profiles"].items() if p.get("jump") == name]
        if users:
            QMessageBox.warning(self, tr("Profil löschen"), tr("„{0}“ ist der Sprungserver von: {1}\n\nBitte dort zuerst einen anderen Weg wählen.",
                                                               name, ", ".join(users)))
            return
        if QMessageBox.question(self, tr("Profil löschen"), tr("Profil „{0}“ löschen? (Gespeicherte "
                                "Passwörter dieses Profils werden aus dem Tresor entfernt.)", self.current)) != QMessageBox.StandardButton.Yes:
            return
        name = self.current
        self.current = None
        self.data["profiles"].pop(name, None)
        self.deleted.append(name)
        self._sync_profile_combos()  # Buttons nur für dieses Profil gelten danach für alle
        row = self.plist.currentRow()
        self.plist.blockSignals(True)
        self.plist.takeItem(row)
        self.plist.blockSignals(False)
        if self.plist.count():
            self.plist.setCurrentRow(min(row, self.plist.count() - 1))
            self._select(self.plist.currentItem().text())
        else:
            self._set_form_enabled(False)

    def _bm_add(self, name: str = "", path: str = ""):
        r = self.f_bm.rowCount()
        self.f_bm.insertRow(r)
        self.f_bm.setItem(r, 0, QTableWidgetItem(name or ""))
        self.f_bm.setItem(r, 1, QTableWidgetItem(path or "/"))

    def _bm_del(self):
        r = self.f_bm.currentRow()
        if r >= 0:
            self.f_bm.removeRow(r)

    # ================================================================== Schlüssel
    def _key_path(self) -> Path:
        return effective_key_path({"ssh_key": self.f_key.text()})

    def _update_key_info(self):
        p = self._key_path()
        if p.exists():
            try:
                fp = keys.fingerprint(keys.read_public_line(p))
                self.key_info.setText(f"<span style='color:{GREEN};'>✔ {html.escape(p.name)} · {fp}</span>")
            except Exception:  # noqa: BLE001
                self.key_info.setText(tr("<span style='color:{0};'>Schlüssel vorhanden (Passphrase-geschützt)</span>", YELLOW))
        else:
            self.key_info.setText(tr("<span style='color:{0};'>Noch kein Schlüssel unter {1} – "
                                     "„Schlüssel erzeugen“ legt einen an.</span>", GREY, p))

    def _browse_key(self):
        start = str(self._key_path().parent if self._key_path().parent.exists() else Path.home())
        fn, _ = QFileDialog.getOpenFileName(self, tr("Privaten Schlüssel wählen"), start)
        if fn:
            self.f_key.setText(fn[:-4] if fn.endswith(".pub") else fn)

    def _generate_key(self):
        p = self._key_path()
        if p.exists():
            QMessageBox.information(self, tr("Schlüssel"), tr("Unter {0} liegt bereits ein Schlüssel – er wird verwendet.", p))
            return
        try:
            pub = keys.generate_ed25519(p)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, tr("Schlüssel"), str(exc))
            return
        self._update_key_info()
        QMessageBox.information(self, tr("Schlüssel erzeugt"), tr("Neuer Schlüssel: {0}\n{1}\n\n"
                                "Jetzt „Schlüssel auf Server hinterlegen“ klicken.", p, keys.fingerprint(pub)))

    def _install_key(self):
        self._store_form()
        if self.current is None:
            return
        prof = self.data["profiles"][self.current]
        if not prof["host"] or not prof["ssh_user"]:
            QMessageBox.information(self, tr("Schlüssel"), tr("Bitte zuerst Host und SSH-Benutzer eintragen."))
            return

        def done(ok: bool):
            if ok and self.current in self.data["profiles"]:
                self.f_auth.setCurrentIndex(0)
                self.data["profiles"][self.current]["auth"] = "key"
                self._update_key_info()

        self.main.install_key(self.current, prof, self, done)

    # ================================================================== Passwörter
    def _edit_secret(self, field: str):
        if self.current is None:
            return
        self._store_form()
        v = self.main.unlock_vault(create=True, parent=self)
        if v is None:
            return
        has = bool(v.get(self.current, field))
        res = PasswordDialog.ask(self, FIELD_LABELS[field],
                                 tr("{0} für „{1}“ "
                                    "({2}).\n"
                                    "Leer lassen und „Entfernen“ wählen, um es zu löschen.", FIELD_LABELS[field], self.current, tr('ist gespeichert – neu eingeben ersetzt es') if has else tr('noch nicht gespeichert')))
        if res is None:
            if has and QMessageBox.question(self, FIELD_LABELS[field], tr("Gespeichertes Passwort entfernen?")) \
                    == QMessageBox.StandardButton.Yes:
                v.set(self.current, field, "")
                self.main.forget_secret(field, self.current)
            return
        v.set(self.current, field, res[0])
        self.main.forget_secret(field, self.current)
        QMessageBox.information(self, tr("Tresor"), tr("{0} gespeichert.", FIELD_LABELS[field]))

    # ================================================================== Befehle
    CMD_COLS = [tr("Gruppe"), tr("Button-Name"), tr("Befehl"), "root", tr("Rückfrage"), tr("Profil")]

    def _commands_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        info = QLabel(tr("Eigene Buttons für Aktionen auf dem Server – sie erscheinen in der Seitenleiste, nach Gruppe "
                         "sortiert. <b>root</b> = über den Daemon bzw. mit sudo. <b>Rückfrage</b> = vor dem Ausführen "
                         "bestätigen (für Befehle, die etwas verändern). <b>Profil</b> = nur bei diesem Server zeigen. "
                         "Doppelklick auf eine Zelle zum Bearbeiten."))
        info.setWordWrap(True)
        v.addWidget(info)
        self.cmd_table = QTableWidget(0, len(self.CMD_COLS))
        self.cmd_table.setHorizontalHeaderLabels(self.CMD_COLS)
        self.cmd_table.verticalHeader().setVisible(False)
        self.cmd_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.cmd_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hh = self.cmd_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        self.cmd_table.setColumnWidth(5, 150)
        self.cmd_table.setColumnWidth(0, 110)
        self.cmd_table.setColumnWidth(1, 200)
        for c in self.data["custom_commands"]:
            self._cmd_row(c)
        v.addWidget(self.cmd_table)
        row = QHBoxLayout()
        row.addWidget(button(tr("➕ Eigener Befehl"), lambda: self._cmd_row(
            {"group": tr("Eigene"), "name": tr("Neuer Button"), "cmd": "uname -a"}, select=True)))
        row.addWidget(button(tr("📚 Aus Vorlagen …"), self._from_presets, bg="#2e7d32", fg="#ffffff"))
        row.addWidget(button("⬆️", lambda: self._cmd_move(-1), bg="#2c313a"))
        row.addWidget(button("⬇️", lambda: self._cmd_move(+1), bg="#2c313a"))
        row.addWidget(button(tr("➖ Entfernen"), self._cmd_remove, bg="#5a1e1e"))
        row.addStretch()
        v.addLayout(row)
        return w

    @staticmethod
    def _check_item(on: bool) -> QTableWidgetItem:
        it = QTableWidgetItem("")
        it.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        return it

    def _cmd_row(self, c: dict, row: int | None = None, select: bool = False):
        r = self.cmd_table.rowCount() if row is None else row
        self.cmd_table.insertRow(r)
        self.cmd_table.setItem(r, 0, QTableWidgetItem(c.get("group", "") or tr("Allgemein")))
        self.cmd_table.setItem(r, 1, QTableWidgetItem(c.get("name", "")))
        self.cmd_table.setItem(r, 2, QTableWidgetItem(c.get("cmd", "")))
        self.cmd_table.setItem(r, 3, self._check_item(bool(c.get("root"))))
        self.cmd_table.setItem(r, 4, self._check_item(bool(c.get("confirm"))))
        combo = QComboBox()
        self._fill_profile_combo(combo, c.get("profile", ""))
        self.cmd_table.setCellWidget(r, 5, combo)
        if select:
            self.cmd_table.selectRow(r)
            self.cmd_table.scrollToItem(self.cmd_table.item(r, 1))

    def _cmd_get(self, r: int) -> dict:
        t = self.cmd_table
        text = lambda col: (t.item(r, col).text().strip() if t.item(r, col) else "")  # noqa: E731
        checked = lambda col: bool(t.item(r, col) and t.item(r, col).checkState() == Qt.CheckState.Checked)  # noqa: E731
        combo = t.cellWidget(r, 5)
        profile = (combo.currentData() or "") if isinstance(combo, QComboBox) else ""
        return {"group": text(0) or tr("Allgemein"), "name": text(1), "cmd": text(2), "root": checked(3),
                "confirm": checked(4), "profile": profile}

    def _fill_profile_combo(self, combo: QComboBox, selected: str):
        combo.clear()
        combo.addItem(tr("Alle Profile"), "")
        for name in self.data["profiles"]:
            combo.addItem(name, name)
        idx = combo.findData(selected)
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def _sync_profile_combos(self, renamed: tuple[str, str] | None = None):
        """Nach Anlegen/Umbenennen/Löschen von Profilen die Auswahllisten der Befehle anpassen."""
        for r in range(self.cmd_table.rowCount()):
            combo = self.cmd_table.cellWidget(r, 5)
            if not isinstance(combo, QComboBox):
                continue
            sel = combo.currentData() or ""
            if renamed and sel == renamed[0]:
                sel = renamed[1]
            self._fill_profile_combo(combo, sel if sel in self.data["profiles"] else "")

    def _cmd_all(self) -> list[dict]:
        return [c for c in (self._cmd_get(r) for r in range(self.cmd_table.rowCount())) if c["name"] and c["cmd"]]

    def _cmd_move(self, delta: int):
        r = self.cmd_table.currentRow()
        target = r + delta
        if r < 0 or not 0 <= target < self.cmd_table.rowCount():
            return
        c = self._cmd_get(r)
        self.cmd_table.removeRow(r)
        self._cmd_row(c, row=target, select=True)

    def _cmd_remove(self):
        r = self.cmd_table.currentRow()
        if r >= 0:
            self.cmd_table.removeRow(r)

    def _from_presets(self):
        from ..presets import PRESETS
        have = {c["cmd"] for c in self._cmd_all()}
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("📚 Befehls-Vorlagen"))
        dlg.resize(720, 560)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(tr("Häkchen setzen und „Übernehmen“ – übernommene Vorlagen kannst du danach frei ändern. "
                                "Bereits vorhandene sind ausgegraut. ⚠️ = mit Rückfrage.")))
        tree = QTreeWidget()
        tree.setHeaderLabels([tr("Befehl"), tr("Ausführung")])
        tree.setColumnWidth(0, 330)
        groups: dict[str, QTreeWidgetItem] = {}
        for p in PRESETS:
            parent = groups.get(p["group"])
            if parent is None:
                parent = QTreeWidgetItem([p["group"], ""])
                parent.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
                parent.setCheckState(0, Qt.CheckState.Unchecked)
                tree.addTopLevelItem(parent)
                groups[p["group"]] = parent
            label = ("⚠️ " if p["confirm"] else "") + p["name"]
            it = QTreeWidgetItem([label, ("root · " if p["root"] else "") + p["cmd"]])
            it.setToolTip(1, p["cmd"])
            it.setData(0, Qt.ItemDataRole.UserRole, p)
            if p["cmd"] in have:
                it.setFlags(Qt.ItemFlag.NoItemFlags)
            else:
                it.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(0, Qt.CheckState.Unchecked)
            parent.addChild(it)
        tree.expandAll()
        lay.addWidget(tree)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText(tr("Übernehmen"))
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if not dlg.exec():
            return
        added = 0
        for gi in range(tree.topLevelItemCount()):
            g = tree.topLevelItem(gi)
            for ci in range(g.childCount()):
                it = g.child(ci)
                if it.flags() & Qt.ItemFlag.ItemIsEnabled and it.checkState(0) == Qt.CheckState.Checked:
                    self._cmd_row(dict(it.data(0, Qt.ItemDataRole.UserRole)), select=True)
                    added += 1
        if added:
            QMessageBox.information(self, tr("Vorlagen"), tr("{0} Befehl(e) übernommen. Mit „Speichern“ erscheinen sie "
                                    "in der Seitenleiste.", added))

    # ================================================================== Tresor
    def _vault_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        info = QLabel(
            tr("Der Tresor speichert sudo-Passwort, SSH-Passwort und Schlüssel-Passphrase verschlüsselt "
               "(AES-256-GCM, Schlüssel aus dem Master-Passwort per scrypt). Das Master-Passwort wird nur "
               "abgefragt, wenn ein gespeichertes Passwort gebraucht wird – höchstens einmal pro Programmstart.\n\n"
               "Mit SSH-Schlüssel und laufendem Daemon braucht der Commander normalerweise gar kein Passwort."))
        info.setWordWrap(True)
        v.addWidget(info)
        self.vault_state = QLabel("")
        v.addWidget(self.vault_state)
        self.remember_state = QLabel("")
        self.remember_state.setWordWrap(True)
        v.addWidget(self.remember_state)
        rrow = QHBoxLayout()
        self.btn_remember_on = button(tr("💾 Auf diesem Rechner merken"), self._remember_on, bg="#2e7d32")
        self.btn_remember_off = button(tr("🚫 Nicht mehr merken"), self._remember_off, bg="#5a1e1e")
        rrow.addWidget(self.btn_remember_on)
        rrow.addWidget(self.btn_remember_off)
        rrow.addStretch()
        v.addLayout(rrow)
        agent = QLabel(
            tr("<b>SSH-Agent:</b> Hat dein Schlüssel eine Passphrase, kann auch der SSH-Agent sie übernehmen – dann "
               "fragt der Commander gar nicht. Windows (PowerShell als Administrator, einmalig):<br>"
               "<code>Get-Service ssh-agent | Set-Service -StartupType Automatic; Start-Service ssh-agent</code><br>"
               "danach als normaler Benutzer: <code>ssh-add $env:USERPROFILE\\.ssh\\id_ed25519</code><br>"
               "Windows merkt sich den Schlüssel dann dauerhaft. macOS/Linux: <code>ssh-add</code>."))
        agent.setWordWrap(True)
        agent.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(agent)
        row = QHBoxLayout()
        row.addWidget(button(tr("🔓 Anlegen / Entsperren"), lambda: (self.main.unlock_vault(create=True, parent=self),
                                                                 self._vault_refresh())))
        row.addWidget(button(tr("🔑 Master-Passwort ändern"), self._change_master))
        row.addWidget(button(tr("🔒 Sperren"), lambda: (self.main.vault.lock(), self.main._session_secrets.clear(),
                                                   self._vault_refresh()), bg="#3e4451"))
        row.addStretch()
        v.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("Von selbst sperren:")))
        self.v_idle = QComboBox()
        for minutes in (0, 5, 15, 30, 60, 240):
            self.v_idle.addItem(tr("nach {0} Minuten ohne Eingabe", minutes) if minutes else tr("nie"), minutes)
        self.v_idle.setCurrentIndex(max(0, self.v_idle.findData(self.data.get("vault_lock_min", 0))))
        row.addWidget(self.v_idle)
        self.v_screen = QCheckBox(tr("wenn Windows gesperrt wird"))
        self.v_screen.setChecked(bool(self.data.get("vault_lock_screen")))
        self.v_screen.setVisible(sys.platform.startswith("win"))
        row.addWidget(self.v_screen)
        row.addStretch()
        v.addLayout(row)
        lock = QLabel(tr("Bestehende Verbindungen laufen weiter. Braucht ein Sync oder eine Sicherung nach dem Sperren ein Passwort neu, wartet sie, bis "
                         "du den Tresor öffnest. Mit „Auf diesem Rechner merken“ öffnet er sich von selbst wieder – dann bringt das Sperren wenig."))
        lock.setWordWrap(True)
        lock.setStyleSheet(f"color: {GREY};")
        v.addWidget(lock)
        v.addStretch()
        self._vault_refresh()
        return w

    # ================================================================== Allgemein
    def _general_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        area.setWidget(w)

        def head(text):
            lab = QLabel(f"<b>{text}</b>")
            lab.setStyleSheet("margin-top: 10px;")
            v.addWidget(lab)

        def check(text, key, tip):
            c = QCheckBox(text)
            c.setChecked(bool(self.data.get(key)))
            c.setToolTip(tip)
            v.addWidget(c)
            return c

        row = QHBoxLayout()
        row.addWidget(QLabel("<b>" + tr("Sprache") + "</b> / <b>Language</b>:" if language() != "en" else "<b>Language</b>:"))
        self.g_lang = QComboBox()
        self.g_lang.addItem(tr("Automatisch (wie das System)"), "")
        for code, name in LANGUAGES.items():
            self.g_lang.addItem(name, code)
        self.g_lang.setCurrentIndex(max(0, self.g_lang.findData(self.data.get("language", ""))))
        self.g_lang.setToolTip(tr("Sprache der Oberfläche. Gilt ab dem nächsten Start."))
        row.addWidget(self.g_lang)
        row.addSpacing(20)
        row.addWidget(QLabel(tr("Design:")))
        self.g_theme = QComboBox()
        self.g_theme.addItem(tr("Dunkel"), "dark")
        self.g_theme.addItem(tr("Hell"), "light")
        self.g_theme.setCurrentIndex(max(0, self.g_theme.findData(self.data.get("theme"))))
        self.g_theme.setToolTip(tr("Gilt ab dem nächsten Start. Das Terminal bleibt in beiden Designs dunkel."))
        row.addWidget(self.g_theme)
        row.addStretch()
        v.addLayout(row)

        tray = self.main.tray.available
        head(tr("Sync und Sicherungen"))
        self.g_bg = check(tr("Sync-Paare verbinden sich selbst mit ihrem Server"), "sync_background",
                          tr("An: Alle Paare laufen, egal welcher Server oben gewählt ist.\n"
                             "Aus: Ein Paar läuft nur, wenn du mit seinem Server verbunden bist."))
        self.g_notify = check(tr("Melden, wenn neue Dateien kommen oder etwas zu entscheiden ist"), "notify",
                              tr("Meldungen erscheinen neben der Uhr – nur, wenn du gerade nicht im Commander arbeitest."))
        self.g_notify.setEnabled(tray)
        head(tr("Warnungen"))
        self.g_alerts = check(tr("Warnen: Platte voll, Container abgestürzt, Server nicht erreichbar, Sicherung überfällig"), "alerts",
                              tr("Geprüft wird alle 5 Minuten: der verbundene Server und alle Profile mit „Im Hintergrund überwachen“.\n"
                                 "Jedes Problem wird einmal gemeldet, danach höchstens einmal am Tag."))
        row = QHBoxLayout()
        self.g_disk, self.g_backup = QSpinBox(), QSpinBox()
        self.g_disk.setRange(50, 99)
        self.g_disk.setSuffix(" %")
        self.g_disk.setValue(int(self.data.get("disk_warn_pct", 90)))
        self.g_backup.setRange(0, 365)
        self.g_backup.setSpecialValueText(tr("nie"))
        self.g_backup.setSuffix(tr(" Tagen"))
        self.g_backup.setValue(int(self.data.get("backup_warn_days", 7)))
        row.addWidget(QLabel(tr("Platte melden ab")))
        row.addWidget(self.g_disk)
        row.addSpacing(16)
        row.addWidget(QLabel(tr("Sicherung melden nach")))
        row.addWidget(self.g_backup)
        row.addStretch()
        v.addLayout(row)
        head("Terminal")
        self.g_paste = check(tr("Vor dem Einfügen mehrerer Zeilen nachfragen"), "paste_confirm",
                             tr("Jede eingefügte Zeile führt der Server sofort aus. Gefragt wird nur, wenn das Programm im Terminal\n"
                                "eingefügten Text nicht selbst erkennt (nano und neuere Shells tun das)."))
        head(tr("Hintergrund"))
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("Beim Schließen des Fensters:")))
        self.g_close = QComboBox()
        for key, label in (("ask", tr("fragen (wenn ein Sync läuft)")), ("tray", tr("als Symbol neben der Uhr weiterlaufen")),
                           ("quit", tr("beenden"))):
            self.g_close.addItem(label, key)
        self.g_close.setCurrentIndex(max(0, self.g_close.findData(self.data.get("close_action"))))
        self.g_close.setEnabled(tray)
        row.addWidget(self.g_close)
        row.addStretch()
        v.addLayout(row)
        self.g_auto = QCheckBox(tr("Mit dem Rechner starten"))
        try:
            self.g_auto.setChecked(autostart.is_enabled())
        except OSError:
            self.g_auto.setEnabled(False)
        self.g_auto.setToolTip(tr("Nur für dein Benutzerkonto. Unter Windows auch im Task-Manager → Autostart zu sehen."))
        v.addWidget(self.g_auto)
        self.g_min = check(tr("Dabei nur das Symbol neben der Uhr zeigen"), "start_minimized", tr("Das Fenster öffnet sich per Klick "
                           "auf das Symbol."))
        self.g_min.setEnabled(tray and self.g_auto.isChecked())
        self.g_auto.toggled.connect(lambda on: self.g_min.setEnabled(on and tray))
        if not tray:
            v.addWidget(QLabel(tr("<span style='color:{0};'>Dieser Desktop hat keinen Symbolbereich – Meldungen und das "
                                  "Weiterlaufen im Hintergrund gibt es hier nicht.</span>", GREY)))
        head(tr("Neue Versionen"))
        self.g_upd = check(tr("Einmal am Tag bei GitHub nach einer neuen Version sehen"), "check_updates",
                           tr("Es wird nur nachgesehen und nie etwas heruntergeladen. Dabei werden keine Daten übertragen."))
        row = QHBoxLayout()
        row.addWidget(button(tr("🔎 Jetzt nachsehen"), lambda: self.main.check_updates(manual=True, parent=self), bg="#2c313a"))
        row.addStretch()
        v.addLayout(row)
        head(tr("Einstellungen sichern"))
        lab = QLabel(tr("Jeden Tag entsteht von selbst eine Kopie der Einstellungen (die letzten {0} Tage). Für einen anderen Rechner oder als Reserve "
                        "gibt es den Export: Profile, Sync-Paare, Befehle, bekannte Server und der verschlüsselte Tresor in einer Datei – ohne "
                        "private SSH-Schlüssel.", configbackup.KEEP_DAYS))
        lab.setWordWrap(True)
        v.addWidget(lab)
        row = QHBoxLayout()
        row.addWidget(button(tr("📤 Exportieren …"), self._export))
        row.addWidget(button(tr("📥 Importieren …"), self._import, bg="#2c313a"))
        row.addStretch()
        v.addLayout(row)
        v.addStretch()
        return area

    def _export(self):
        fn, _f = QFileDialog.getSaveFileName(self, tr("Einstellungen exportieren"),
                                             str(Path.home() / f"vanguard-commander-{time.strftime('%Y-%m-%d')}.vcbackup"),
                                             tr("Sicherung (*.vcbackup)"))
        if not fn:
            return
        try:
            names = configbackup.export(Path(fn))
        except OSError as exc:
            QMessageBox.warning(self, tr("Einstellungen exportieren"), str(exc))
            return
        QMessageBox.information(self, tr("Einstellungen exportieren"), tr("Gespeichert: {0}", fn) + "\n\n" + (
            tr("Der Tresor ist mit dabei und bleibt verschlüsselt – zum Öffnen braucht es dein Master-Passwort.") if "vault.bin" in names else
            tr("Einen Tresor gibt es nicht, es sind also keine Passwörter enthalten.")) + "\n" +
            tr("Exportiert ist der zuletzt gespeicherte Stand."))

    def _import(self):
        fn, _f = QFileDialog.getOpenFileName(self, tr("Einstellungen importieren"), str(Path.home()), tr("Sicherung (*.vcbackup)"))
        if not fn:
            return
        try:
            files = configbackup.read(Path(fn))
        except configbackup.BackupError as exc:
            QMessageBox.warning(self, tr("Einstellungen importieren"), str(exc))
            return
        n, pairs, cmds = configbackup.summary(files)
        if QMessageBox.warning(
                self, tr("Einstellungen importieren"),
                tr("Die Sicherung enthält {0} Profil(e), {1} Sync-Paar(e) und {2} eigene Befehle.\n\nSie ersetzt deine jetzigen Einstellungen{3}. "
                   "Der jetzige Stand wird vorher gesichert, danach startet der Commander neu. Fortfahren?", n, pairs, cmds,
                   tr(" samt Tresor") if "vault.bin" in files else ""),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            paused = configbackup.restore(files)
        except (OSError, configbackup.BackupError) as exc:
            QMessageBox.warning(self, tr("Einstellungen importieren"), str(exc))
            return
        self.main.config.frozen = True                    # der laufende Stand darf den importierten nicht mehr überschreiben
        if paused:
            QMessageBox.information(self, tr("Einstellungen importieren"), tr("{0} Sync-Paar(e) sind angehalten, weil dieser Rechner sie noch nie "
                                    "abgeglichen hat. Schalte sie erst ein, wenn sie auf dem alten Rechner aus sind.", paused))
        self.reject()
        self.main.restart_wanted = True
        QTimer.singleShot(0, self.main.quit_app)

    def _store_general(self) -> None:
        self.data.update(language=self.g_lang.currentData(), sync_background=self.g_bg.isChecked(), notify=self.g_notify.isChecked(),
                         close_action=self.g_close.currentData(), start_minimized=self.g_min.isChecked(),
                         check_updates=self.g_upd.isChecked(), theme=self.g_theme.currentData(), alerts=self.g_alerts.isChecked(),
                         disk_warn_pct=self.g_disk.value(), backup_warn_days=self.g_backup.value(), paste_confirm=self.g_paste.isChecked(),
                         vault_lock_min=self.v_idle.currentData(), vault_lock_screen=self.v_screen.isChecked())
        try:
            if self.g_auto.isEnabled() and self.g_auto.isChecked() != autostart.is_enabled():
                (autostart.enable if self.g_auto.isChecked() else autostart.disable)()
        except OSError as exc:
            QMessageBox.warning(self, "Autostart", tr("Konnte den Autostart nicht ändern: {0}", exc))

    def _vault_refresh(self):
        vt = self.main.vault
        if not vt.exists():
            state = tr("Noch kein Tresor angelegt.")
        elif vt.is_unlocked:
            state = tr("<span style='color:{0};'>Entsperrt</span> · {1}", GREEN, vt.path)
        else:
            state = tr("<span style='color:{0};'>Gesperrt</span> · {1}", YELLOW, vt.path)
        self.vault_state.setText(state)
        if not remember.available():
            self.remember_state.setText(tr("<span style='color:{0};'>Merken ist auf diesem System nicht verfügbar "
                                           "(unter Linux: Paket libsecret-tools installieren).</span>", GREY))
            self.btn_remember_on.setEnabled(False)
            self.btn_remember_off.setEnabled(False)
            return
        on = remember.is_remembered()
        self.remember_state.setText(
            tr("Automatisch entsperren: <b style='color:{0};'>{1}</b> "
               "({2}). Wer an deinem angemeldeten Benutzerkonto sitzt, kann den Tresor dann ohne "
               "Master-Passwort öffnen.", GREEN if on else GREY, tr('an') if on else tr('aus'), remember.method()))
        self.btn_remember_on.setEnabled(vt.exists() and not on)
        self.btn_remember_off.setEnabled(on)

    def _remember_on(self):
        from ..vault import Vault
        dlg = MasterPasswordDialog(self, create=False, offer_remember=False)
        dlg.setWindowTitle(tr("🔐 Master-Passwort merken"))
        if not dlg.exec():
            return
        try:
            Vault(self.main.vault.path).unlock(dlg.password())  # nur prüfen, ob es stimmt
            remember.save(dlg.password())
        except (VaultError, remember.RememberError) as exc:
            QMessageBox.warning(self, tr("Tresor"), str(exc))
            return
        self._vault_refresh()
        QMessageBox.information(self, tr("Tresor"), tr("Gemerkt. Der Tresor öffnet sich ab jetzt automatisch."))

    def _remember_off(self):
        remember.clear()
        self._vault_refresh()

    def _change_master(self):
        v = self.main.unlock_vault(parent=self)
        if v is None:
            return
        dlg = MasterPasswordDialog(self, create=True, offer_remember=False)
        dlg.setWindowTitle(tr("🔐 Neues Master-Passwort"))
        if dlg.exec():
            try:
                v.change_password(dlg.password())
                if remember.available() and remember.is_remembered():
                    remember.save(dlg.password())  # gemerktes Passwort mitziehen
                QMessageBox.information(self, tr("Tresor"), tr("Master-Passwort geändert."))
            except VaultError as exc:
                QMessageBox.warning(self, tr("Tresor"), str(exc))

    # ================================================================== Speichern
    def _save(self):
        self._store_form()
        for name, p in self.data["profiles"].items():
            if not p["host"] or not p["ssh_user"]:
                QMessageBox.warning(self, tr("Profil unvollständig"), tr("Im Profil „{0}“ fehlen Host oder SSH-Benutzer.", name))
                return
        cmds = self._cmd_all()
        self.data["custom_commands"] = cmds
        self._store_general()
        # Was sich geändert hat, während der Dialog offen war (Sync pausiert, Update-Prüfung), nicht zurückdrehen
        live = self.main.config.data
        self.data["sync_pairs"] = live.get("sync_pairs", [])
        for key in ("update_checked", "update_skipped"):
            self.data[key] = live.get(key, self.data.get(key))
        for old, new in self.renames:
            rename_profile_in_pairs(self.data["sync_pairs"], old, new)
        if self.data.get("active_profile") not in self.data["profiles"]:
            self.data["active_profile"] = next(iter(self.data["profiles"]), "")
        self.main.config.data = self.data
        self.main.config.save()

        if (self.renames or self.deleted) and self.main.vault.exists():
            v = self.main.unlock_vault(parent=self)
            if v is not None:
                for old, new in self.renames:
                    v.rename_profile(old, new)
                for name in self.deleted:
                    v.remove_profile(name)
        for old, new in self.renames:
            for key in [k for k in self.main._session_secrets if k[0] == old]:
                self.main._session_secrets[(new, key[1])] = self.main._session_secrets.pop(key)
        want = self.data.get("language") or system_language()
        self.restart = (want != language() or (self.data["theme"] == "light") != LIGHT) and QMessageBox.question(
            self, tr("Sprache und Design"), tr("Sprache und Design ändern sich mit dem nächsten Start. Commander jetzt neu starten?")) == \
            QMessageBox.StandardButton.Yes
        self.accept()
