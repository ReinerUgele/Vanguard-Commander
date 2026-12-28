# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reiter „Dienste“: Programme, die auf dem Server im Hintergrund laufen (systemd) – starten, stoppen, Protokoll."""

from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..i18n import tr
from ..serverinfo import (
    CRITICAL_UNITS, ENABLED_TEXT, NO_SYSTEMD, parse_services, service_command, service_log_command, service_state,
    services_command, USER_ENV,
)
from .msgbox import QMessageBox, plain
from .theme import GREEN, GREY, RED, YELLOW, button, css, fmt_bytes

COLUMNS = [tr("Dienst"), tr("Zustand"), tr("Startet mit"), "RAM", tr("Beschreibung")]
COLORS = {"ok": GREEN, "warn": YELLOW, "crit": RED, "off": GREY}
FILTERS = [("own", tr("Eigene Dienste")), ("running", tr("Laufende")), ("failed", tr("Mit Problemen")), ("all", tr("Alle"))]
VERBS = {"start": tr("Starten"), "stop": tr("Stoppen"), "restart": tr("Neustarten"), "enable": tr("Mit dem Server starten"),
         "disable": tr("Nicht mehr mit dem Server starten")}


class ServicesTab(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self._units: list[dict] = []
        self._loading = self._picked = False
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        bar = QHBoxLayout()
        self.f_scope = QComboBox()
        self.f_scope.addItem("🖥️ System", False)
        self.f_scope.addItem(tr("👤 Mein Benutzer"), True)
        self.f_scope.setToolTip(tr("System: Dienste des ganzen Servers (starten und stoppen braucht root).\n"
                                   "Mein Benutzer: eigene Dienste des angemeldeten Benutzers (systemctl --user), ohne root."))
        self.f_scope.currentIndexChanged.connect(lambda _i: self._switch())
        bar.addWidget(self.f_scope)
        self.f_kind = QComboBox()
        self.f_kind.addItem(tr("Dienste"), "service")
        self.f_kind.addItem(tr("Zeitpläne (Timer)"), "timer")
        self.f_kind.currentIndexChanged.connect(lambda _i: self._switch())
        bar.addWidget(self.f_kind)
        self.f_show = QComboBox()
        for key, label in FILTERS:
            self.f_show.addItem(label, key)
        self.f_show.setToolTip(tr("Eigene Dienste: selbst eingerichtete aus /etc/systemd/system – nicht die des Betriebssystems"))
        self.f_show.activated.connect(lambda _i: (setattr(self, "_picked", True), self._show()))
        bar.addWidget(self.f_show)
        self.f_text = QLineEdit()
        self.f_text.setPlaceholderText(tr("Filtern … (z. B. luna)"))
        self.f_text.setClearButtonEnabled(True)
        self.f_text.setMaximumWidth(260)
        self.f_text.textChanged.connect(lambda _t: self._show())
        bar.addWidget(self.f_text)
        bar.addStretch()
        self.b_start = button(tr("▶️ Starten"), lambda: self.act("start"), bg="#2e7d32", fg="#ffffff", tip="systemctl start")
        self.b_stop = button(tr("⏹️ Stoppen"), lambda: self.act("stop"), tip="systemctl stop")
        self.b_restart = button(tr("🔄 Neustarten"), lambda: self.act("restart"), tip="systemctl restart")
        self.b_logs = button(tr("📡 Protokoll"), self.logs, fg=YELLOW,
                             tip=tr("Letzte 200 Zeilen und live weiter (journalctl, Doppelklick)"))
        self.b_info = button("ℹ️ Status", self.status_text, tip="systemctl status")
        self.b_auto = button(tr("Autostart an"), self._toggle_auto, bg="#2c313a",
                             tip=tr("Soll der Dienst beim Hochfahren des Servers mitstarten? (systemctl enable / disable)"))
        for b in (self.b_start, self.b_stop, self.b_restart, self.b_logs, self.b_info, self.b_auto):
            bar.addWidget(b)
        bar.addWidget(button("⚡", self.refresh, bg="#2c313a", tip=tr("Neu laden (F5)")))
        v.addLayout(bar)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        h = self.table.horizontalHeader()
        for c, w in ((0, 280), (1, 180), (2, 130), (3, 90)):
            h.resizeSection(c, w)
        h.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.logs())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context)
        v.addWidget(self.table)
        self.info = QLabel("")
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setStyleSheet(f"color: {GREY};")
        self.info.setWordWrap(True)
        v.addWidget(self.info)
        self.timer = QTimer(self)
        self.timer.setInterval(10000)
        self.timer.timeout.connect(lambda: self.isVisible() and not self._loading and self.refresh())
        self._update_buttons()

    # ------------------------------------------------------------------ Verbindung
    def on_connected(self):
        self.on_disconnected()
        self.timer.start()
        if self.isVisible():
            self.refresh()

    def on_disconnected(self):
        self.timer.stop()
        self._units, self._loading, self._picked = [], False, False
        self.table.setRowCount(0)
        self.info.setText("")
        self._update_buttons()

    @property
    def user(self) -> bool:
        return bool(self.f_scope.currentData())

    def _switch(self):
        self._units, self._picked = [], False
        self.table.setRowCount(0)
        self.refresh()

    # ------------------------------------------------------------------ Laden
    def refresh(self):
        b, conn = self.main.backend, self.main.conn
        if b is None or conn is None:
            return
        self._loading = True
        user, kind = self.user, self.f_kind.currentData()
        # Lesen geht ohne root – immer als SSH-Benutzer (der Daemon wäre root und sähe andere Benutzerdienste)
        self.main.tasks.run(conn.exec, services_command(user, kind), 40,
                            on_ok=lambda r: self._loaded(b, user, kind, r),
                            on_fail=lambda e: self._loaded(b, user, kind, (1, "", str(e))))

    def _loaded(self, b, user, kind, res):
        if b is not self.main.backend or user != self.user or kind != self.f_kind.currentData():
            return
        self._loading = False
        rc, out, err = res
        if NO_SYSTEMD in out:
            self.timer.stop()
            self.info.setText(tr("Dieser Server benutzt kein systemd (typisch für NAS-Geräte) – Dienste lassen sich hier nicht "
                                 "anzeigen."))
            return
        if rc != 0:
            text = err.strip().splitlines()[0] if err.strip() else tr("Rückgabewert {0}", rc)
            if "Failed to connect" in err or "bus" in err.lower():
                text = tr("Für diesen Benutzer laufen gerade keine eigenen Dienste (kein Benutzer-systemd).") if user else text
            self.info.setText(f"⚠️ {text}")
            return
        self._units = parse_services(out)
        if not self._picked:                       # sinnvoller Anfang: eigene, sonst laufende
            want = "own" if any(u["own"] for u in self._units) else "running" if kind == "service" else "all"
            self.f_show.setCurrentIndex(self.f_show.findData(want))
        self._show()

    def _show(self):
        keep = self.selected()
        mode, text = self.f_show.currentData(), self.f_text.text().strip().lower()
        rows = [u for u in self._units
                if (text in (u["id"] + " " + u["desc"]).lower() if text else
                    mode == "all" or (mode == "own" and u["own"]) or (mode == "running" and u["active"] == "active") or
                    (mode == "failed" and service_state(u)[1] == "crit"))]
        scroll = self.table.verticalScrollBar().value()
        self.table.blockSignals(True)
        self.table.setRowCount(len(rows))
        self.table.clearSelection()
        for r, u in enumerate(rows):
            state, level = service_state(u)
            vals = [u["id"].removesuffix(".service").removesuffix(".timer"), state, ENABLED_TEXT.get(u["enabled"], u["enabled"]),
                    fmt_bytes(u["mem"]) if u["mem"] and u["active"] == "active" else "", u["desc"]]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(self.main.masker.text(val))
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, u["id"])
                    it.setToolTip(plain(self.main.masker.text(u["path"] or u["id"])))
                if c == 1:
                    it.setForeground(QColor(COLORS[level]))
                    it.setToolTip((tr("seit {0}", u['since']) if u["since"] else "") +
                                  (tr("\n{0} automatische Neustarts", u['restarts']) if u["restarts"] else ""))
                self.table.setItem(r, c, it)
            if u["id"] == keep:
                self.table.selectRow(r)
        self.table.blockSignals(False)
        self.table.verticalScrollBar().setValue(scroll)
        bad = [u["id"].rsplit(".", 1)[0] for u in self._units if service_state(u)[1] == "crit"]
        self.info.setText(tr("{0} von {1} angezeigt", len(rows), len(self._units)) +
                          (tr("  ·  ⚠️ Probleme: {0}", ', '.join(bad[:6])) if bad else tr("  ·  keine Probleme")))
        self._update_buttons()

    # ------------------------------------------------------------------ Handeln
    def selected(self) -> str:
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 and self.table.selectedItems() else None
        return it.data(Qt.ItemDataRole.UserRole) if it is not None else ""

    def _unit(self) -> dict | None:
        uid = self.selected()
        return next((u for u in self._units if u["id"] == uid), None)

    def _update_buttons(self):
        u = self._unit()
        on = bool(u and u["active"] in ("active", "activating", "reloading"))
        self.b_start.setEnabled(bool(u) and not on)
        for b in (self.b_stop, self.b_restart):
            b.setEnabled(on)
        self.b_logs.setEnabled(bool(u))
        self.b_info.setEnabled(bool(u))
        self.b_auto.setEnabled(bool(u) and u["enabled"] in ("enabled", "disabled"))
        self.b_auto.setText(tr("Autostart aus") if u and u["enabled"] == "enabled" else tr("Autostart an"))

    def _toggle_auto(self):
        u = self._unit()
        if u:
            self.act("disable" if u["enabled"] == "enabled" else "enable")

    def act(self, verb: str):
        u = self._unit()
        if u is None:
            return
        name = u["id"].rsplit(".", 1)[0]
        if verb in ("stop", "disable", "restart") and not self.user and u["id"] in CRITICAL_UNITS:
            if QMessageBox.warning(
                    self, tr("Vorsicht"), tr("„{0}“ gehört zu den Diensten, über die du überhaupt auf den Server kommst.\n\nWird er "
                    "gestoppt, kommst du aus der Ferne vielleicht nicht mehr hinein – dann hilft nur Bildschirm und Tastatur "
                    "am Gerät (oder die Konsole des Anbieters).\n\nTrotzdem fortfahren?", name),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        elif verb in ("stop", "restart") and QMessageBox.question(
                self, VERBS[verb], (tr("„{0}“ stoppen?", name) if verb == "stop" else tr("„{0}“ neu starten?", name)) + f"\n\n{u['desc']}") != \
                QMessageBox.StandardButton.Yes:
            return
        cmd = service_command(u["id"], verb, self.user)

        def done(ok: bool, text: str):
            if not ok:
                QMessageBox.warning(self, VERBS[verb], tr("{0}: {1}\n\nMehr dazu im "
                                    "„📡 Protokoll“ des Dienstes.", name, text.strip()[:1200] or tr('Fehlgeschlagen')))
            else:
                self.main.log(tr("Dienst „{0}“: {1} – erledigt", name, VERBS[verb]))
            self.refresh()

        if self.user:
            self.main.tasks.run(self.main.conn.exec, cmd, 120, on_ok=lambda r: done(r[0] == 0, r[2] or r[1]),
                                on_fail=lambda e: done(False, str(e)))
        else:
            self.main.run_cmd(cmd, as_root=True, timeout=120, title=f"systemctl {verb} {name}",
                              on_done=lambda res, err: done(bool(res and res.ok), err or (res.text() if res else "")))

    def reload_units(self):
        """Nach dem Bearbeiten einer Dienst-Datei nötig, sonst gilt weiter die alte Fassung."""
        def done(ok, text):
            if ok:
                self.main.log(tr("Dienst-Dateien neu eingelesen – laufende Dienste nutzen sie nach einem Neustart des Dienstes"))
            else:
                QMessageBox.warning(self, tr("Dienste"), text or tr("Fehlgeschlagen"))
            self.refresh()

        if self.user:
            self.main.tasks.run(self.main.conn.exec, USER_ENV + "systemctl --user daemon-reload", 60,
                                on_ok=lambda r: done(r[0] == 0, r[2]), on_fail=lambda e: done(False, str(e)))
        else:
            self.main.run_cmd("systemctl daemon-reload", as_root=True, timeout=60,
                              on_done=lambda res, err: done(bool(res and res.ok), err or (res.text() if res else "")))

    def logs(self):
        u = self._unit()
        if u:
            self.main.open_live(tr("Protokoll · {0}", u['id'].rsplit('.', 1)[0]), service_log_command(u["id"], self.user),
                                as_root=not self.user, as_user=self.user)

    def status_text(self):
        u = self._unit()
        if u is None:
            return
        cmd = "SYSTEMD_COLORS=0 " + service_command(u["id"], "status", False) if not self.user else \
            service_command(u["id"], "status", True)

        def show(r):
            from PyQt6.QtWidgets import QDialog, QPlainTextEdit
            dlg = QDialog(self)
            dlg.setWindowTitle(f"Status – {u['id']}")
            dlg.resize(900, 480)
            lay = QVBoxLayout(dlg)
            view = QPlainTextEdit(self.main.masker.text((r[1] or r[2]).strip()))
            view.setReadOnly(True)
            view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            view.setStyleSheet(css("font-family: Consolas, 'DejaVu Sans Mono', monospace; background-color: #14161a;"))
            lay.addWidget(view)
            dlg.exec()

        self.main.tasks.run(self.main.conn.exec, cmd, 30, on_ok=show,
                            on_fail=lambda e: QMessageBox.warning(self, "Status", str(e)))

    def _context(self, _pos):
        u = self._unit()
        if u is None:
            return
        m = QMenu(self)
        for b, fn in ((self.b_start, lambda: self.act("start")), (self.b_stop, lambda: self.act("stop")),
                      (self.b_restart, lambda: self.act("restart")), (self.b_logs, self.logs),
                      (self.b_info, self.status_text), (self.b_auto, self._toggle_auto)):
            if b.isEnabled():
                m.addAction(b.text(), fn)
        if u["path"] and u["own"]:
            m.addSeparator()
            m.addAction(tr("✏️ Dienst-Datei bearbeiten"), lambda: self.main.files.edit_file(True, {"full": u["path"]}))
            m.addAction(tr("🔃 Geänderte Dienst-Dateien einlesen"), self.reload_units)
        m.exec(self.cursor().pos())
