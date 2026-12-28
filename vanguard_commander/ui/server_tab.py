# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reiter „Server“: Verlauf, Sicherheits-Check, Cronjobs, Datenbanken und Port-Weiterleitungen."""

from __future__ import annotations

import posixpath
import time
from datetime import datetime

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QGuiApplication, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import cron, dbdump, seccheck
from ..config import normalize_forward
from ..forwards import Forward, ForwardError
from ..history import forecast
from ..i18n import decimal, tr
from .msgbox import QMessageBox, plain
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, css

ROLE = Qt.ItemDataRole.UserRole
MARKS = {"crit": ("🔴", RED), "warn": ("🟡", YELLOW), "info": ("ℹ️", BLUE), "ok": ("🟢", GREEN)}


def _table(headers: list[str], stretch: int) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    for i in range(len(headers)):
        t.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch if i == stretch else
                                                  QHeaderView.ResizeMode.ResizeToContents)
    return t


def _note(text: str = "") -> QLabel:
    lab = QLabel()
    lab.setTextFormat(Qt.TextFormat.PlainText)
    lab.setText(text)
    lab.setWordWrap(True)
    lab.setStyleSheet(f"color: {GREY};")
    return lab


class ServerTab(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        self.tabs = QTabWidget()
        self.history = HistoryView(self)
        self.security = SecurityView(self)
        self.crons = CronView(self)
        self.databases = DatabaseView(self)
        self.forwards = ForwardView(self)
        for w, label in ((self.history, tr("📈 Verlauf")), (self.security, tr("🛡️ Sicherheits-Check")), (self.crons, tr("⏰ Cronjobs")),
                         (self.databases, tr("🗄️ Datenbanken")), (self.forwards, tr("🔌 Weiterleitungen"))):
            self.tabs.addTab(w, label)
        self.tabs.currentChanged.connect(lambda _i: self.refresh())
        v.addWidget(self.tabs)

    def views(self):
        return (self.history, self.security, self.crons, self.databases, self.forwards)

    def on_connected(self):
        for w in self.views():
            w.on_connected()
        if self.isVisible():
            self.refresh()

    def on_disconnected(self):
        for w in self.views():
            w.on_disconnected()

    def on_profiles_changed(self):
        self.history.fill()
        self.forwards.fill()

    def refresh(self):
        if self.isVisible():
            self.tabs.currentWidget().refresh()

    def show_alerts(self):
        self.history.show_alerts()

    def shutdown(self):
        self.forwards.stop_all()

    def need(self) -> bool:
        if self.main.backend is None:
            QMessageBox.information(self, tr("Nicht verbunden"), tr("Bitte zuerst mit einem Server verbinden."))
            return False
        return True


# ============================================================================ Verlauf
class Chart(QWidget):
    """Eine Kurve mit Zeitachse. Lücken (Commander war aus) bleiben Lücken."""

    def __init__(self, title: str, color: str, unit: str, top: float | None):
        super().__init__()
        self.title, self.color, self.unit, self.top = title, QColor(color), unit, top
        self.points: list[tuple[float, float]] = []
        self.span = (0.0, 1.0)
        self.gap = 180.0
        self._mouse: QPointF | None = None
        self.setMouseTracking(True)
        self.setMinimumHeight(110)

    def set_data(self, points, span, gap):
        self.points, self.span, self.gap = points, span, gap
        self.update()

    def _fmt(self, v: float) -> str:
        return f"{v:.0f} %" if self.unit == "%" else decimal(f"{v:.2f}")

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(46, 22, self.width() - 76, self.height() - 42)
        p.fillRect(self.rect(), QColor(css("#14161a")))
        top = self.top or max([v for _t, v in self.points] + [1.0]) * 1.15
        grid, text = QColor(css("#2c313a")), QColor(GREY)
        for i in range(5):
            y = area.bottom() - area.height() * i / 4
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            if i % 2 == 0:
                p.setPen(text)
                p.drawText(QRectF(0, y - 8, 40, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._fmt(top * i / 4))
        t0, t1 = self.span
        days = t1 - t0 > 2 * 86400
        n = max(2, int(area.width() // 110))
        for i in range(n + 1):
            t = t0 + (t1 - t0) * i / n
            x = area.left() + area.width() * i / n
            p.setPen(text)
            p.drawText(QRectF(x - 50, area.bottom() + 3, 100, 16), Qt.AlignmentFlag.AlignCenter,
                       time.strftime(tr("%d.%m.") if days else "%H:%M", time.localtime(t)))
        p.setPen(QColor(css("#abb2bf")))
        head = self.title
        if self.points:
            vals = [v for _t, v in self.points]
            head += tr("   jetzt {0} · Mittel {1} · höchstens {2}", self._fmt(vals[-1]), self._fmt(sum(vals) / len(vals)), self._fmt(max(vals)))
        p.drawText(QRectF(area.left(), 2, area.width(), 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, head)
        if not self.points:
            p.setPen(text)
            p.drawText(area, Qt.AlignmentFlag.AlignCenter, tr("Noch keine Werte"))
            return

        def at(t, v):
            return QPointF(area.left() + area.width() * (t - t0) / max(1.0, t1 - t0), area.bottom() - area.height() * min(v, top) / top)

        runs, last = [], None
        for t, v in self.points:
            if last is None or t - last > self.gap:
                runs.append([])
            runs[-1].append(at(t, v))
            last = t
        fill = QColor(self.color)
        fill.setAlpha(45)
        for run in runs:
            if len(run) == 1:
                p.setPen(QPen(self.color, 3))
                p.drawPoint(run[0])
                continue
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fill)
            p.drawPolygon(QPolygonF([QPointF(run[0].x(), area.bottom()), *run, QPointF(run[-1].x(), area.bottom())]))
            p.setPen(QPen(self.color, 1.6))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolyline(QPolygonF(run))
        if self._mouse is not None and area.contains(self._mouse):
            t = t0 + (self._mouse.x() - area.left()) / area.width() * (t1 - t0)
            pt, pv = min(self.points, key=lambda q: abs(q[0] - t))
            if abs(pt - t) < (t1 - t0) / 40:
                pos = at(pt, pv)
                p.setPen(QPen(text, 1, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(pos.x(), area.top()), QPointF(pos.x(), area.bottom()))
                label = time.strftime(tr("%d.%m. %H:%M"), time.localtime(pt)) + "  " + self._fmt(pv)
                w = p.fontMetrics().horizontalAdvance(label) + 12
                box = QRectF(min(pos.x() + 8, area.right() - w), area.top() + 4, w, 18)
                p.fillRect(box, QColor(css("#282c34")))
                p.setPen(QColor(css("#d7dae0")))
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, label)

    def mouseMoveEvent(self, ev):
        self._mouse = ev.position()
        self.update()

    def leaveEvent(self, _ev):
        self._mouse = None
        self.update()


class HistoryView(QWidget):
    RANGES = [(tr("Letzte Stunde"), 3600), (tr("24 Stunden"), 86400), (tr("7 Tage"), 7 * 86400), (tr("30 Tage"), 30 * 86400)]

    def __init__(self, tab: ServerTab):
        super().__init__()
        self.tab, self.main = tab, tab.main
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.f_server = QComboBox()
        self.f_server.setMinimumWidth(180)
        bar.addWidget(self.f_server)
        self.f_range = QComboBox()
        for label, sec in self.RANGES:
            self.f_range.addItem(label, sec)
        bar.addWidget(self.f_range)
        bar.addWidget(button("⚡", self.refresh, bg="#2c313a", tip=tr("Neu laden (F5)")))
        bar.addStretch()
        v.addLayout(bar)
        self.alerts = QLabel("")
        self.alerts.setTextFormat(Qt.TextFormat.PlainText)
        self.alerts.setWordWrap(True)
        self.alerts.setStyleSheet(f"color: {RED}; padding: 4px;")
        self.alerts.setVisible(False)
        v.addWidget(self.alerts)
        self.charts = [Chart("CPU", BLUE, "%", 100), Chart("RAM", GREEN, "%", 100), Chart(tr("Platte /"), YELLOW, "%", 100),
                       Chart(tr("Last (1 min)"), RED, "", None)]
        for c in self.charts:
            v.addWidget(c, 1)
        self.info = _note()
        v.addWidget(self.info)
        self.f_server.currentTextChanged.connect(lambda _t: self.refresh())
        self.f_range.currentIndexChanged.connect(lambda _i: self.refresh())
        self.timer = QTimer(self)
        self.timer.setInterval(30000)
        self.timer.timeout.connect(lambda: self.isVisible() and self.refresh())
        self.timer.start()
        self.fill()

    def fill(self):
        cur = self.f_server.currentText()
        self.f_server.blockSignals(True)
        self.f_server.clear()
        self.f_server.addItems(list(self.main.config.profiles))
        i = self.f_server.findText(cur or self.main.current_profile_name())
        self.f_server.setCurrentIndex(max(0, i))
        self.f_server.blockSignals(False)

    def on_connected(self):
        i = self.f_server.findText(self.main.current_profile_name())
        if i >= 0:
            self.f_server.setCurrentIndex(i)

    def on_disconnected(self):
        pass

    def refresh(self):
        w = getattr(self.main, "watcher", None)
        name = self.f_server.currentText()
        if w is None or not name:
            return
        now, sec = time.time(), self.f_range.currentData()
        rows = w.history.series(name, now - sec, now)
        gap = max(180.0, 2.5 * max(60, sec / 600))
        if name not in w.watched() and sec > 86400:
            gap = max(gap, 3600.0)
        for i, c in enumerate(self.charts):
            c.set_data([(r[0], r[i + 1]) for r in rows if r[i + 1] is not None], (now - sec, now), gap)
        text = tr("Aufgezeichnet wird, solange der Commander läuft und verbunden ist. Für lückenlose Kurven im Profil „Im Hintergrund "
                  "überwachen“ einschalten. Auf dem Server wird nichts installiert.")
        days = forecast(w.history.series(name, now - 30 * 86400, now)) if sec >= 7 * 86400 else None
        if days is not None:
            text = tr("📉 Wenn es so weitergeht, ist die Platte in etwa {0} Tagen voll.", int(days)) + "\n" + text
        self.info.setText(text)
        self.show_alerts()

    def show_alerts(self):
        items = [(s, t) for s, t, _u in self.main.watcher.open_problems()] if hasattr(self.main, "watcher") else []
        self.alerts.setText(self.main.masker.text("\n".join("⚠️ " + (f"{s}: {t}" if s else t) for s, t in items)))
        self.alerts.setVisible(bool(items))


# ============================================================================ Sicherheits-Check
class SecurityView(QWidget):
    def __init__(self, tab: ServerTab):
        super().__init__()
        self.tab, self.main = tab, tab.main
        self.items: list[dict] = []
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.b_run = button(tr("🛡️ Jetzt prüfen"), self.run, bg="#2e7d32", tip=tr("Liest nur – am Server wird nichts verändert"))
        bar.addWidget(self.b_run)
        bar.addWidget(button(tr("📋 Bericht kopieren"), self._copy, bg="#2c313a"))
        self.state = _note()
        bar.addWidget(self.state, 1)
        v.addLayout(bar)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setWordWrap(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        v.addWidget(self.tree)
        self.note = _note(tr("Geprüft werden SSH-Einstellungen, offene Ports, Firewall, fehlende Updates, Konten und Zertifikate. Der Check "
                             "zeigt typische Lücken – er ersetzt keine vollständige Sicherheitsprüfung."))
        v.addWidget(self.note)

    def on_connected(self):
        self.on_disconnected()

    def on_disconnected(self):
        self.items = []
        self.tree.clear()
        self.state.setText("")
        self.b_run.setEnabled(True)

    def refresh(self):
        pass

    def run(self):
        if not self.tab.need():
            return
        b = self.main.backend
        self.b_run.setEnabled(False)
        self.state.setText(tr("Prüfe … (kann eine Minute dauern)"))

        def done(res, err):
            if b is not self.main.backend:
                return
            self.b_run.setEnabled(True)
            if res is None:
                self.state.setText(f"⚠️ {err}")
                return
            self.items = seccheck.evaluate(res.out)
            self._fill()

        self.main.run_cmd(seccheck.CHECK_CMD, done, as_root=True, timeout=240, show=False)

    def _fill(self):
        self.tree.clear()
        m = self.main.masker.text
        for r in self.items:
            mark, color = MARKS[r["level"]]
            it = QTreeWidgetItem(self.tree, [f"{mark}  {m(r['title'])}"])
            it.setForeground(0, QColor(color if r["level"] in ("crit", "warn") else css("#abb2bf")))
            for text in (r["detail"], tr("→ Abhilfe: {0}", r["fix"]) if r["fix"] else ""):
                if text:
                    QTreeWidgetItem(it, [m(text)])
            it.setExpanded(r["level"] in ("crit", "warn"))
        n = {k: sum(r["level"] == k for r in self.items) for k in MARKS}
        self.state.setText(tr("{0} kritisch · {1} Hinweis(e) · {2} in Ordnung – geprüft um {3}", n["crit"], n["warn"], n["ok"],
                              time.strftime("%H:%M")))

    def _copy(self):
        if self.items:
            QGuiApplication.clipboard().setText(self.main.masker.text(seccheck.as_text(self.main.current_profile_name(), self.items)))
            self.state.setText(tr("Bericht in die Zwischenablage kopiert"))


# ============================================================================ Cronjobs
class CronDialog(QDialog):
    PRESETS = [(tr("alle 15 Minuten"), "*/15 * * * *"), (tr("stündlich"), "0 * * * *"), (tr("täglich um 3:30"), "30 3 * * *"),
               (tr("montags bis freitags um 7:00"), "0 7 * * 1-5"), (tr("sonntags um 4:00"), "0 4 * * 0"),
               (tr("am 1. des Monats um 2:00"), "0 2 1 * *"), (tr("bei jedem Start des Servers"), "@reboot")]

    def __init__(self, parent, title: str, users: list[str], user: str, schedule: str = "30 3 * * *", command: str = ""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(620)
        v = QVBoxLayout(self)
        form = QFormLayout()
        self.f_user = QComboBox()
        self.f_user.addItems(users)
        self.f_user.setCurrentText(user)
        self.f_user.setEnabled(len(users) > 1)
        form.addRow(tr("Benutzer:"), self.f_user)
        self.f_preset = QComboBox()
        self.f_preset.addItem(tr("Vorlage wählen …"), "")
        for label, s in self.PRESETS:
            self.f_preset.addItem(label, s)
        self.f_preset.activated.connect(lambda _i: self.f_preset.currentData() and self.f_time.setText(self.f_preset.currentData()))
        self.f_time = QLineEdit(schedule)
        self.f_time.setToolTip(tr("Minute Stunde Tag Monat Wochentag\n* = jede(r) · */15 = alle 15 · 1-5 = von bis · 8,20 = beide\n"
                                  "Wochentag: 0 oder 7 = Sonntag, 1 = Montag"))
        row = QHBoxLayout()
        row.addWidget(self.f_time)
        row.addWidget(self.f_preset)
        form.addRow(tr("Zeitplan:"), row)
        self.when = _note()
        form.addRow("", self.when)
        self.f_cmd = QLineEdit(command)
        self.f_cmd.setPlaceholderText(tr("z. B. /usr/local/bin/backup.sh >> /var/log/backup.log 2>&1"))
        form.addRow(tr("Befehl:"), self.f_cmd)
        v.addLayout(form)
        v.addWidget(_note(tr("Cron kennt nur einen kurzen Suchpfad – Programme am besten mit vollem Pfad angeben.")))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.f_time.textChanged.connect(lambda _t: self._explain())
        self._explain()

    def _explain(self):
        s = self.f_time.text().strip()
        nxt = cron.next_run(s, datetime.now())
        self.when.setText(cron.explain(s) + (tr(" – als Nächstes {0}", nxt.strftime(tr("%d.%m.%Y %H:%M"))) if nxt else ""))

    def _ok(self):
        why = cron.problem(self.f_time.text(), self.f_cmd.text())
        if why:
            QMessageBox.warning(self, tr("Cronjob"), why)
            return
        self.accept()


class CronView(QWidget):
    def __init__(self, tab: ServerTab):
        super().__init__()
        self.tab, self.main = tab, tab.main
        self.tabs_data: list[dict] = []
        self.own = False
        self._loaded_for = None
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(button(tr("➕ Neuer Cronjob"), self.new, bg="#2e7d32"))
        self.b_edit = button(tr("✏️ Bearbeiten"), self.edit)
        self.b_toggle = button(tr("⏸ Ausschalten"), self.toggle, tip=tr("Die Zeile bleibt stehen und wird nur auskommentiert"))
        self.b_run = button(tr("▶️ Jetzt ausführen"), self.run_now)
        self.b_del = button(tr("🗑️ Löschen"), self.delete, bg="#5a1e1e")
        for b in (self.b_edit, self.b_toggle, self.b_run, self.b_del):
            bar.addWidget(b)
        bar.addStretch()
        bar.addWidget(button("⚡", lambda: self.refresh(True), bg="#2c313a", tip=tr("Neu laden (F5)")))
        v.addLayout(bar)
        self.table = _table([tr("Benutzer"), tr("Wann"), tr("Nächster Lauf"), tr("Befehl"), tr("Quelle")], 3)
        self.table.itemSelectionChanged.connect(self._buttons)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.edit())
        v.addWidget(self.table)
        self.info = _note()
        v.addWidget(self.info)
        self._buttons()

    def on_connected(self):
        self.on_disconnected()

    def on_disconnected(self):
        self.tabs_data, self._loaded_for = [], None
        self.table.setRowCount(0)
        self.info.setText("")
        self._buttons()

    def refresh(self, force: bool = False):
        b = self.main.backend
        if b is None or self._loaded_for is b and not force and not self.isVisible():
            return
        self._loaded_for = b
        # Ohne root (Nur-SSH und kein sudo-Passwort bekannt): nur die eigenen Jobs, ohne nach einem Passwort zu fragen
        name = self.main.current_profile_name()
        root = b.is_root or bool(self.main._session_secrets.get((name, "sudo_password")))

        def done(res, err):
            if b is not self.main.backend:
                return
            if res is None:
                self.info.setText(f"⚠️ {err}")
                return
            self.own = not root
            self.tabs_data = cron.parse(res.out)
            self._fill()

        self.main.run_cmd(cron.LIST_CMD if root else cron.LIST_OWN_CMD, done, as_root=root, timeout=40, show=False, ask_password=False)

    def _fill(self):
        keep = self._key(self.selected())
        rows = [(t, j) for t in self.tabs_data for j in t["jobs"]]
        self.table.setRowCount(len(rows))
        m, now = self.main.masker.text, datetime.now()
        for r, (t, j) in enumerate(rows):
            nxt = cron.next_run(j["schedule"], now) if j["on"] else None
            vals = [m(j["user"] or t["owner"]), cron.explain(j["schedule"]),
                    nxt.strftime(tr("%d.%m.%Y %H:%M")) if nxt else ("" if j["on"] else tr("ausgeschaltet")), m(j["command"]),
                    "crontab" if t["kind"] == "user" else m(t["owner"])]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setData(ROLE, (t, j))
                if c == 1:
                    it.setToolTip(j["schedule"])
                if c == 3:
                    it.setToolTip(plain(val))
                if not j["on"]:
                    it.setForeground(QColor(GREY))
                self.table.setItem(r, c, it)
            if self._key((t, j)) == keep:
                self.table.selectRow(r)
        text = tr("{0} Cronjob(s). Einträge aus /etc/cron.d gehören meist zu installierten Programmen – sie öffnen sich zum Bearbeiten "
                  "im Editor. Zeitpläne von systemd stehen unter „Dienste → Zeitpläne (Timer)“.", len(rows))
        if self.own:
            text = tr("Ohne root sind nur die eigenen Cronjobs zu sehen. ") + text
        self.info.setText(text)
        self._buttons()

    @staticmethod
    def _key(sel):
        return (sel[0]["owner"], sel[1]["schedule"], sel[1]["command"]) if sel else None

    def selected(self):
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 and self.table.selectedItems() else None
        return it.data(ROLE) if it is not None else None

    def _buttons(self):
        sel = self.selected()
        user = bool(sel and sel[0]["kind"] == "user")
        self.b_edit.setEnabled(bool(sel))
        self.b_run.setEnabled(bool(sel))
        self.b_toggle.setEnabled(user)
        self.b_del.setEnabled(user)
        self.b_toggle.setText(tr("▶ Einschalten") if sel and not sel[1]["on"] else tr("⏸ Ausschalten"))

    def _users(self) -> list[str]:
        have = [t["owner"] for t in self.tabs_data if t["kind"] == "user"]
        me = self.main.current_profile().get("ssh_user", "")
        return have if self.own else list(dict.fromkeys(["root", *([me] if me else []), *have]))

    def add(self, user: str, schedule: str, command: str, on_done=None):
        """Neuen Job anhängen (auch von der Datenbank-Sicherung benutzt)."""
        tab = next((t for t in self.tabs_data if t["kind"] == "user" and t["owner"] == user), None) or \
            {"kind": "user", "owner": user, "lines": []}
        self._write(tab, cron.change(tab, None, cron.job_line(schedule, command)), on_done)

    def new(self):
        if not self.tab.need():
            return
        users = self._users() or [self.main.current_profile().get("ssh_user", "")]
        dlg = CronDialog(self, tr("Neuer Cronjob"), users, users[0])
        if dlg.exec():
            self.add(dlg.f_user.currentText(), dlg.f_time.text(), dlg.f_cmd.text())

    def edit(self):
        sel = self.selected()
        if not sel:
            return
        t, j = sel
        if t["kind"] == "file":
            self.main.files.edit_file(True, {"full": t["owner"]})
            return
        dlg = CronDialog(self, tr("Cronjob bearbeiten"), [t["owner"]], t["owner"], j["schedule"], j["command"])
        if dlg.exec():
            self._write(t, cron.change(t, j["line"], cron.job_line(dlg.f_time.text(), dlg.f_cmd.text(), j["on"])))

    def toggle(self):
        sel = self.selected()
        if sel:
            t, j = sel
            self._write(t, cron.change(t, j["line"], cron.job_line(j["schedule"], j["command"], not j["on"])))

    def delete(self):
        sel = self.selected()
        if sel and QMessageBox.question(self, tr("Cronjob löschen"), tr("Diesen Cronjob löschen?\n\n{0}\n{1}", cron.explain(sel[1]["schedule"]),
                                                                       self.main.masker.text(sel[1]["command"]))) == \
                QMessageBox.StandardButton.Yes:
            self._write(sel[0], cron.change(sel[0], sel[1]["line"], None))

    def run_now(self):
        sel = self.selected()
        if not sel:
            return
        t, j = sel
        user = j["user"] or t["owner"]
        import shlex
        cmd = j["command"].replace("\\%", "%")
        if QMessageBox.question(self, tr("Jetzt ausführen"), tr("Diesen Befehl jetzt als „{0}“ ausführen?\n\n{1}", user, self.main.masker.text(cmd))) \
                != QMessageBox.StandardButton.Yes:
            return
        if self.own:
            self.main.open_live(tr("Cronjob"), f"cd ~; sh -c {shlex.quote(cmd)}", on_finished=lambda _rc: None, as_user=True)
        else:
            # wie cron: mit den Rechten des Benutzers, in seinem Ordner
            run = f"cd ~{user} 2>/dev/null; sh -c {shlex.quote(cmd)}" if user == "root" else \
                f"runuser -u {shlex.quote(user)} -- sh -c {shlex.quote('cd ~; ' + cmd)}"
            self.main.open_live(tr("Cronjob"), run, as_root=True, on_finished=lambda _rc: None)

    def _write(self, tab: dict, lines: list[str], on_done=None):
        def done(res, err):
            ok = res is not None and "VCOK" in res.out
            if not ok:
                changed = res is not None and "VCCHANGED" in res.out
                QMessageBox.warning(self, tr("Cronjob"), tr("Die crontab wurde inzwischen auf dem Server geändert. Sie ist jetzt neu geladen – "
                                                            "bitte noch einmal versuchen.") if changed else (err or res.text())[:1200])
            else:
                self.main.log(tr("crontab von „{0}“ gespeichert", tab["owner"]))
            self.refresh(True)
            if on_done:
                on_done(ok)

        self.main.run_cmd(cron.write_command(tab, lines, self.own), done, as_root=not self.own, timeout=40, show=False)


# ============================================================================ Datenbanken
class DumpDialog(QDialog):
    def __init__(self, parent, title: str, folder: str, schedule: bool):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(520)
        v = QVBoxLayout(self)
        form = QFormLayout()
        self.f_dir = QLineEdit(folder)
        form.addRow(tr("Ordner auf dem Server:"), self.f_dir)
        self.f_keep = QSpinBox()
        self.f_keep.setRange(0, 999)
        self.f_keep.setValue(14 if schedule else 0)
        self.f_keep.setSpecialValueText(tr("alle"))
        self.f_keep.setToolTip(tr("Ältere Dumps derselben Datenbank in diesem Ordner werden nach einem gelungenen neuen gelöscht."))
        form.addRow(tr("Behalten:"), self.f_keep)
        self.f_time = QLineEdit("30 3 * * *")
        self.when = _note(cron.explain("30 3 * * *"))
        self.f_time.textChanged.connect(lambda t: self.when.setText(cron.explain(t)))
        if schedule:
            form.addRow(tr("Zeitplan (cron):"), self.f_time)
            form.addRow("", self.when)
        v.addLayout(form)
        v.addWidget(_note(tr("Die Dumps kann nur root lesen – sie enthalten alle Daten im Klartext.")))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)


class DatabaseView(QWidget):
    def __init__(self, tab: ServerTab):
        super().__init__()
        self.tab, self.main = tab, tab.main
        self.found: list[dict] = []
        self._for = None
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.b_dump = button(tr("💾 Jetzt sichern …"), self.dump, bg="#2e7d32")
        self.b_plan = button(tr("⏰ Täglich sichern …"), self.schedule, tip=tr("Legt ein kleines Skript und einen Cronjob auf dem Server an"))
        self.b_hint = button(tr("↩️ Zurückspielen …"), self.restore_help, bg="#2c313a", tip=tr("Zeigt den passenden Befehl"))
        for b in (self.b_dump, self.b_plan, self.b_hint):
            bar.addWidget(b)
        bar.addWidget(button(tr("➕ SQLite-Datei …"), self.add_sqlite, bg="#2c313a"))
        bar.addStretch()
        bar.addWidget(button("⚡", lambda: self.refresh(True), bg="#2c313a", tip=tr("Neu suchen (F5)")))
        v.addLayout(bar)
        self.table = _table([tr("Datenbank"), tr("Art"), tr("Wo")], 0)
        self.table.itemSelectionChanged.connect(self._buttons)
        v.addWidget(self.table)
        self.info = _note()
        v.addWidget(self.info)
        self._buttons()

    def on_connected(self):
        self.on_disconnected()

    def on_disconnected(self):
        self.found, self._for = [], None
        self.table.setRowCount(0)
        self.info.setText("")
        self._buttons()

    def refresh(self, force: bool = False):
        b = self.main.backend
        if b is None or self._for is b and not force:
            return
        self._for = b
        extra = [d for d in self.found if d["kind"] == "sqlite"]
        name = self.main.current_profile_name()
        root = b.is_root or bool(self.main._session_secrets.get((name, "sudo_password")))
        self.info.setText(tr("Suche Datenbanken …"))

        def done(res, err):
            if b is not self.main.backend:
                return
            if res is None:
                self.info.setText(f"⚠️ {err}")
                return
            self.found = dbdump.parse_found(res.out) + extra
            self._fill()

        self.main.run_cmd(dbdump.FIND_CMD, done, as_root=root, timeout=40, show=False, ask_password=False)

    def _fill(self):
        self.table.setRowCount(len(self.found))
        m = self.main.masker.text
        for r, d in enumerate(self.found):
            where = tr("Container {0}", d["container"]) if d["container"] else d.get("path") or tr("direkt installiert")
            for c, val in enumerate((m(d["name"]), dbdump.KINDS[d["kind"]], m(where))):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setData(ROLE, d)
                self.table.setItem(r, c, it)
        if self.found and not self.table.selectedItems():
            self.table.selectRow(0)
        self.info.setText(tr("Ein Dump ist eine saubere Sicherung im laufenden Betrieb – anders als eine Kopie der Datenbank-Dateien. Passwörter "
                             "liest der Befehl erst im Container; der Commander sieht sie nicht.") if self.found else
                          tr("Keine laufende PostgreSQL-, MySQL-, MariaDB- oder MongoDB-Datenbank gefunden. SQLite-Dateien lassen sich von Hand "
                             "hinzufügen (oder in der Dateiliste per Rechtsklick)."))
        self._buttons()

    def selected(self) -> dict | None:
        r = self.table.currentRow()
        it = self.table.item(r, 0) if r >= 0 and self.table.selectedItems() else None
        return it.data(ROLE) if it is not None else None

    def _buttons(self):
        for b in (self.b_dump, self.b_plan, self.b_hint):
            b.setEnabled(self.selected() is not None)

    def _folder(self) -> str:
        return "/var/backups/datenbanken"

    def _add(self, path: str) -> dict:
        d = next((x for x in self.found if x.get("path") == path), None)
        if d is None:
            d = {"kind": "sqlite", "container": "", "path": path, "name": posixpath.basename(path)}
            self.found.append(d)
            self._fill()
        self.table.selectRow(self.found.index(d))
        return d

    def add_sqlite(self):
        if not self.tab.need():
            return
        from PyQt6.QtWidgets import QInputDialog
        path, ok = QInputDialog.getText(self, tr("SQLite-Datei"), tr("Pfad auf dem Server:"), text=self.main.files.remote_path.rstrip("/") + "/")
        path = path.strip()
        if ok and path.startswith("/") and not path.endswith("/"):
            self._add(path)

    def dump_sqlite(self, path: str):
        """Aus der Dateiliste: Datenbank im laufenden Betrieb sauber kopieren."""
        self._dump(self._add(path), posixpath.dirname(path))

    def dump(self):
        d = self.selected()
        if d:
            self._dump(d, self._folder())

    def _dump(self, d: dict, folder: str):
        dlg = DumpDialog(self, tr("„{0}“ sichern", d["name"]), folder, schedule=False)
        if not dlg.exec():
            return
        try:
            cmd = dbdump.dump_command(d, dlg.f_dir.text().strip(), dlg.f_keep.value())
        except ValueError as exc:
            QMessageBox.warning(self, tr("Datenbank"), str(exc))
            return

        def finished(rc):
            self.main.files.refresh_remote()
            if rc == 0:
                self.main.log(tr("Datenbank „{0}“ gesichert nach {1}", d["name"], dlg.f_dir.text().strip()))

        self.main.open_live(tr("Datenbank sichern · {0}", d["name"]), cmd, as_root=True, on_finished=finished)

    def schedule(self):
        d = self.selected()
        if not d or not self.tab.need():
            return
        dlg = DumpDialog(self, tr("„{0}“ regelmäßig sichern", d["name"]), self._folder(), schedule=True)
        if not dlg.exec():
            return
        when, script = dlg.f_time.text().strip(), dbdump.script_path(d)
        cmd = f"{script} > /dev/null"                              # Fehler meldet cron per Mail an root
        if why := cron.problem(when, cmd):
            QMessageBox.warning(self, tr("Zeitplan"), why)
            return
        try:
            install = dbdump.install_command(d, dlg.f_dir.text().strip(), dlg.f_keep.value())
        except ValueError as exc:
            QMessageBox.warning(self, tr("Datenbank"), str(exc))
            return

        def fail(text):
            QMessageBox.warning(self, tr("Datenbank"), text[:1200])

        def installed(res, err):
            if res is None or "VCOK" not in res.out:
                fail(err or res.text())
                return
            self.main.run_cmd(cron.LIST_CMD, listed, as_root=True, timeout=40, show=False)

        def listed(res, err):
            if res is None:
                fail(err)
                return
            view = self.tab.crons
            view.own, view.tabs_data = False, cron.parse(res.out)
            root = next((t for t in view.tabs_data if t["kind"] == "user" and t["owner"] == "root"), None)
            old = next((j for j in (root or {"jobs": []})["jobs"] if j["command"].split()[0] == script), None)
            if old:                                                # schon geplant: nur den Zeitplan ändern
                view._write(root, cron.change(root, old["line"], cron.job_line(when, cmd)), planned)
            else:
                view.add("root", when, cmd, planned)

        def planned(ok):
            if ok:
                QMessageBox.information(self, tr("Datenbank"), tr("„{0}“ wird {1} gesichert.\n\nSkript: {2}\nZu sehen und zu ändern unter "
                                        "„⏰ Cronjobs“. Tipp: einmal „Jetzt ausführen“, um den Ablauf zu prüfen.", d["name"], cron.explain(when), script))

        self.main.run_cmd(install, installed, as_root=True, timeout=40, show=False)

    def restore_help(self):
        d = self.selected()
        if d is None:
            return
        cmd = dbdump.restore_hint(d)
        QGuiApplication.clipboard().setText(cmd)
        QMessageBox.information(self, tr("Zurückspielen"), tr("Zurückspielen überschreibt vorhandene Daten – deshalb macht der Commander das nicht "
                                "per Knopf. Der Befehl fürs Terminal liegt in der Zwischenablage:\n\n{0}\n\nDATEI durch den Pfad des Dumps ersetzen "
                                "und vorher am besten noch einmal sichern.", cmd))


# ============================================================================ Weiterleitungen
class ForwardDialog(QDialog):
    PRESETS = [("PostgreSQL", 5432), ("MySQL / MariaDB", 3306), ("Redis", 6379), ("MongoDB", 27017), (tr("Weboberfläche (HTTP)"), 8080),
               ("Portainer", 9000), ("Ollama", 11434)]

    def __init__(self, parent, fw: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("Port-Weiterleitung"))
        self.setMinimumWidth(480)
        self.value: dict | None = None
        fw = fw or {"name": "", "lport": 8080, "host": "127.0.0.1", "rport": 8080, "auto": False}
        v = QVBoxLayout(self)
        form = QFormLayout()
        self.f_name = QLineEdit(fw["name"])
        self.f_host = QLineEdit(fw["host"])
        self.f_host.setToolTip(tr("Vom Server aus gesehen: 127.0.0.1 = der Server selbst.\nAuch andere Geräte in seinem Netz gehen, z. B. 192.168.1.20"))
        self.f_rport, self.f_lport = QSpinBox(), QSpinBox()
        for box, val in ((self.f_rport, fw["rport"]), (self.f_lport, fw["lport"])):
            box.setRange(1, 65535)
            box.setValue(val)
        self.f_auto = QCheckBox(tr("Beim Verbinden automatisch starten"))
        self.f_auto.setChecked(fw["auto"])
        pre = QComboBox()
        pre.addItem(tr("Vorlage wählen …"), 0)
        for name, port in self.PRESETS:
            pre.addItem(f"{name} ({port})", port)

        def use(_i):
            if pre.currentData():
                self.f_name.setText(pre.currentText().rsplit(" (", 1)[0])
                self.f_rport.setValue(pre.currentData())
                self.f_lport.setValue(pre.currentData() if pre.currentData() > 1023 else 8080)
        pre.activated.connect(use)
        form.addRow("", pre)
        form.addRow("Name:", self.f_name)
        form.addRow(tr("Ziel (vom Server aus):"), self.f_host)
        form.addRow(tr("Port am Ziel:"), self.f_rport)
        form.addRow(tr("Port auf diesem PC:"), self.f_lport)
        form.addRow("", self.f_auto)
        v.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _ok(self):
        self.value = normalize_forward({"name": self.f_name.text(), "host": self.f_host.text(), "rport": self.f_rport.value(),
                                        "lport": self.f_lport.value(), "auto": self.f_auto.isChecked()})
        if self.value is None:
            QMessageBox.warning(self, tr("Port-Weiterleitung"), tr("Bitte ein gültiges Ziel angeben."))
            return
        self.accept()


class ForwardView(QWidget):
    def __init__(self, tab: ServerTab):
        super().__init__()
        self.tab, self.main = tab, tab.main
        self.running: dict[int, Forward] = {}              # lport → laufende Weiterleitung
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(button(tr("➕ Neu"), self.new, bg="#2e7d32"))
        self.b_toggle = button(tr("▶️ Starten"), self.toggle)
        self.b_open = button(tr("🌐 Im Browser öffnen"), self.open_browser)
        self.b_copy = button(tr("📋 Adresse kopieren"), self.copy, bg="#2c313a")
        self.b_edit = button(tr("✏️ Bearbeiten"), self.edit, bg="#2c313a")
        self.b_del = button("🗑️", self.delete, bg="#5a1e1e", tip=tr("Weiterleitung löschen"))
        for b in (self.b_toggle, self.b_open, self.b_copy, self.b_edit, self.b_del):
            bar.addWidget(b)
        bar.addStretch()
        v.addLayout(bar)
        self.table = _table(["Name", tr("Auf diesem PC"), tr("Ziel (vom Server aus)"), tr("Zustand")], 3)
        self.table.itemSelectionChanged.connect(self._buttons)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.toggle())
        v.addWidget(self.table)
        v.addWidget(_note(tr("Macht einen Dienst des Servers auf diesem PC erreichbar, z. B. eine Datenbank oder Weboberfläche, die der Server nur "
                             "intern anbietet. Alles läuft durch die verschlüsselte SSH-Verbindung; andere Geräte im Netz haben keinen Zugriff.")))
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        self._buttons()

    def _list(self) -> list[dict]:
        prof = self.main.config.profiles.get(self.main.current_profile_name())
        return prof.setdefault("forwards", []) if prof is not None else []

    def on_connected(self):
        self.stop_all()
        for fw in self._list():
            if fw["auto"]:
                self._start(fw, quiet=True)
        self.fill()

    def on_disconnected(self):
        self.stop_all()
        self.fill()

    def refresh(self):
        self.fill()

    def stop_all(self):
        for f in self.running.values():
            f.stop()
        self.running.clear()

    def fill(self):
        keep = self.table.currentRow()
        items = self._list()
        self.table.setRowCount(len(items))
        m = self.main.masker.text
        for r, fw in enumerate(items):
            run = self.running.get(fw["lport"])
            if run is None:
                state, color = tr("aus") + (tr(" · startet beim Verbinden") if fw["auto"] else ""), GREY
            elif run.error:
                state, color = f"⚠️ {run.error}", YELLOW
            else:
                state, color = tr("🟢 läuft · {0} offen, {1} insgesamt", run.clients, run.total), GREEN
            for c, val in enumerate((m(fw["name"]), f"127.0.0.1:{fw['lport']}", m(f"{fw['host']}:{fw['rport']}"), state)):
                it = QTableWidgetItem(val)
                if c == 3:
                    it.setForeground(QColor(color))
                self.table.setItem(r, c, it)
        if 0 <= keep < len(items):
            self.table.selectRow(keep)
        self._buttons()

    def _tick(self):
        if self.running and self.isVisible():
            for r, fw in enumerate(self._list()):
                run = self.running.get(fw["lport"])
                it = self.table.item(r, 3)
                if run is not None and it is not None:
                    it.setText(f"⚠️ {run.error}" if run.error else tr("🟢 läuft · {0} offen, {1} insgesamt", run.clients, run.total))
                    it.setForeground(QColor(YELLOW if run.error else GREEN))

    def selected(self) -> dict | None:
        r, items = self.table.currentRow(), self._list()
        return items[r] if 0 <= r < len(items) and self.table.selectedItems() else None

    def _buttons(self):
        fw = self.selected()
        on = bool(fw and fw["lport"] in self.running)
        for b in (self.b_toggle, self.b_copy, self.b_edit, self.b_del):
            b.setEnabled(bool(fw))
        self.b_open.setEnabled(on)
        self.b_toggle.setText(tr("⏹️ Stoppen") if on else tr("▶️ Starten"))

    def _start(self, fw: dict, quiet: bool = False) -> bool:
        if self.main.conn is None:
            return False if quiet else self.tab.need()
        f = Forward(self.main.conn, fw["lport"], fw["host"], fw["rport"])
        try:
            f.start()
        except ForwardError as exc:
            self.main.log(tr("Weiterleitung „{0}“: {1}", fw["name"], exc), error=True)
            if not quiet:
                QMessageBox.warning(self, tr("Port-Weiterleitung"), str(exc))
            return False
        self.running[fw["lport"]] = f
        self.main.log(tr("Weiterleitung „{0}“: 127.0.0.1:{1} → {2}:{3}", fw["name"], fw["lport"], fw["host"], fw["rport"]))
        return True

    def toggle(self):
        fw = self.selected()
        if fw is None:
            return
        run = self.running.pop(fw["lport"], None)
        if run is not None:
            run.stop()
        else:
            self._start(fw)
        self.fill()

    def _taken(self, fw: dict, but: dict | None = None) -> bool:
        if any(x is not but and x["lport"] == fw["lport"] for x in self._list()):
            QMessageBox.warning(self, tr("Port-Weiterleitung"), tr("Port {0} benutzt schon eine andere Weiterleitung.", fw["lport"]))
            return True
        return False

    def new(self):
        if not self.main.current_profile_name():
            return
        dlg = ForwardDialog(self)
        if dlg.exec() and not self._taken(dlg.value):
            self._list().append(dlg.value)
            self.main.config.save()
            if self.main.conn is not None:
                self._start(dlg.value)
            self.fill()
            self.table.selectRow(self.table.rowCount() - 1)

    def edit(self):
        fw = self.selected()
        if fw is None:
            return
        dlg = ForwardDialog(self, fw)
        if dlg.exec() and not self._taken(dlg.value, fw):
            run = self.running.pop(fw["lport"], None)
            if run is not None:
                run.stop()
            fw.update(dlg.value)
            self.main.config.save()
            if run is not None:
                self._start(fw)
            self.fill()

    def delete(self):
        fw = self.selected()
        if fw and QMessageBox.question(self, tr("Port-Weiterleitung"), tr("„{0}“ löschen?", fw["name"])) == QMessageBox.StandardButton.Yes:
            run = self.running.pop(fw["lport"], None)
            if run is not None:
                run.stop()
            self._list().remove(fw)
            self.main.config.save()
            self.fill()

    def copy(self):
        fw = self.selected()
        if fw:
            QGuiApplication.clipboard().setText(f"127.0.0.1:{fw['lport']}")

    def open_browser(self):
        fw = self.selected()
        if fw and fw["lport"] in self.running:
            QDesktopServices.openUrl(QUrl(f"http{'s' if fw['rport'] in (443, 8443, 9443) else ''}://127.0.0.1:{fw['lport']}/"))
