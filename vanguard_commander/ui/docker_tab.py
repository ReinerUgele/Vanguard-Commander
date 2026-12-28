# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Docker: eine Liste mit Compose-Projekten und ihren Containern.

Eine Zeile markieren, dann handeln – beim Projekt gilt der Knopf für alle seine Container, beim Container nur für ihn.
Die Befehle selbst baut :mod:`vanguard_commander.serverinfo`.
"""

from __future__ import annotations

import shlex

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMenu,
    QPlainTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ..i18n import tr
from ..serverinfo import (
    COMPOSE_ACTIONS, DAEMON_CONTAINER, DOCKER_DF_CMD, DOCKER_PATH, DOCKER_PS_CMD, DOCKER_STATS_CMD, NO_DOCKER,
    compose_command, compose_projects, compose_scan_command, container_details, container_state, parse_compose_scan,
    parse_docker_ps, parse_docker_stats,
)
from .msgbox import QMessageBox, plain
from .theme import BLUE, GREEN, GREY, RED, YELLOW, button, css

COLUMNS = [tr("Projekt / Container"), tr("Zustand"), "CPU", "RAM", "Image", "Ports"]
C_NAME, C_STATE, C_CPU, C_RAM, C_IMAGE, C_PORTS = range(6)
COLORS = {"ok": GREEN, "warn": YELLOW, "crit": RED, "off": GREY}
KEY, KIND = Qt.ItemDataRole.UserRole, Qt.ItemDataRole.UserRole + 1


class DockerTab(QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self._loading = self._stats_loading = False
        self._root = False            # im Nur-SSH-Modus erst ohne sudo versuchen (Gruppe docker)
        self._containers: list[dict] = []
        self._projects: list[dict] = []
        self._found: list[str] = []   # Compose-Dateien aus der Suche
        self._missing: set[str] = set()
        self._scanned = False
        self._rows: dict[str, QTreeWidgetItem] = {}
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)

        bar = QHBoxLayout()
        self.b_start = button(tr("▶️ Starten"), lambda: self.act("up"), bg="#2e7d32", fg="#ffffff",
                              tip=tr("Projekt: starten, geänderte Compose-Datei anwenden (docker compose up -d)\n"
                                     "Container: starten (docker start)"))
        self.b_stop = button(tr("⏹️ Stoppen"), lambda: self.act("stop"), tip=tr("Anhalten – nichts wird entfernt"))
        self.b_restart = button(tr("🔄 Neustarten"), lambda: self.act("restart"),
                                tip=tr("Neu starten. Änderungen an der Compose-Datei übernimmt nur „Starten“."))
        self.b_update = button(tr("⬇️ Aktualisieren"), lambda: self.act("update"),
                               tip=tr("Neue Images laden und die Container damit neu erstellen (compose pull + up -d)"))
        self.b_logs = button("📡 Logs", self.logs, fg=YELLOW, tip=tr("Letzte 200 Zeilen und live weiter (Doppelklick)"))
        self.b_shell = button("💻 Shell", self.shell, tip=tr("Terminal im Container öffnen"))
        self.b_info = button("ℹ️ Details", self.details, tip=tr("Rückgabewert, Neustarts, Netzwerke, Ordner, Variablen …"))
        self.b_remove = button(tr("🗑️ Entfernen"), self.remove, bg="#5a1e1e",
                               tip=tr("Projekt: Container stoppen und entfernen (compose down) – Volumes bleiben\n"
                                      "Container: entfernen (mit Rückfrage)"))
        for b in (self.b_start, self.b_stop, self.b_restart, self.b_update, self.b_logs, self.b_shell, self.b_info,
                  self.b_remove):
            bar.addWidget(b)
        bar.addStretch()
        bar.addWidget(button(tr("➕ Compose-Datei …"), self._add_compose_file, bg="#2c313a",
                             tip=tr("Compose-Datei von Hand hinzufügen (wird im Profil gemerkt).\nDateien in den Suchordnern "
                                    "des Profils findet der Commander selbst.")))
        bar.addWidget(button(tr("🧹 Aufräumen …"), self.cleanup, bg="#3e4451",
                             tip=tr("Zeigt, was Platz belegt, und entfernt, was du auswählst")))
        bar.addWidget(button("⚡", self.refresh_all, bg="#2c313a", tip=tr("Neu laden und Compose-Dateien neu suchen (F5)")))
        v.addLayout(bar)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setUniformRowHeights(True)
        self.tree.setStyleSheet(css("QTreeWidget::item { height: 26px; } "
                                "QTreeWidget::item:selected { background-color: #3e4451; color: #ffffff; }"))
        h = self.tree.header()
        h.setStretchLastSection(False)
        h.resizeSection(C_NAME, 300)
        h.resizeSection(C_STATE, 270)
        h.resizeSection(C_CPU, 70)
        h.resizeSection(C_RAM, 90)
        h.resizeSection(C_IMAGE, 260)
        h.setSectionResizeMode(C_PORTS, QHeaderView.ResizeMode.Stretch)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        self.tree.itemDoubleClicked.connect(lambda it, _c: self.logs() if it.data(0, KIND) == "c" else None)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context)
        v.addWidget(self.tree)
        self.status = QLabel("")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setStyleSheet(f"color: {GREY};")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setInterval(8000)
        self.timer.timeout.connect(self._auto_refresh)
        self._update_buttons()

    # ================================================================== Verbindung
    def on_connected(self):
        self._reset()
        self.refresh(quiet=True)
        self.timer.start()

    def on_disconnected(self):
        self.timer.stop()
        self._reset()

    def _reset(self):
        self._root = self._loading = self._stats_loading = self._scanned = False
        self._containers, self._projects, self._found, self._missing = [], [], [], set()
        self._rows.clear()
        self.tree.clear()
        self.status.setText("")
        self._update_buttons()

    def _auto_refresh(self):
        if self.isVisible() and not self._loading:
            self.refresh(quiet=True)

    def _cmd(self, cmd: str, **kw):
        self.main.run_cmd(cmd, as_root=self._root, **kw)

    # ================================================================== Laden
    def refresh_all(self):
        self._scanned = False
        self.refresh()

    def refresh(self, quiet: bool = False):
        b = self.main.backend
        if b is None:
            return
        self._loading = True
        self._cmd(DOCKER_PS_CMD, show=False, ask_password=not quiet, timeout=60,
                  on_done=lambda res, err: self._fill(b, res, err, quiet))

    def _fill(self, b, res, err, quiet):
        if b is not self.main.backend:
            return                                       # inzwischen getrennt oder anderer Server
        self._loading = False
        if res is not None and not res.ok and "permission denied" in res.err.lower() and not self._root:
            self._root = True                            # Benutzer ist nicht in der Gruppe docker → mit sudo
            self.status.setText(tr("Docker braucht hier sudo – „⚡“ fragt nach dem sudo-Passwort (oder den Benutzer auf dem "
                                   "Server in die Gruppe docker aufnehmen)."))
            return self.refresh(quiet)
        if res is None and self._root and tr("sudo-Passwort fehlt") in err:
            return
        if res is not None and res.ok and NO_DOCKER in res.out:
            self.timer.stop()
            self._containers, self._projects = [], []
            self._rows.clear()
            self.tree.clear()
            self.status.setText(tr("Auf diesem Server ist kein Docker installiert. Programme, die ohne Docker laufen, findest "
                                   "du im Reiter „⚙️ Dienste“."))
            self._update_buttons()
            return
        if res is None or not res.ok:
            msg = err or (res.text() if res else "")
            low = msg.lower()
            if "cannot connect to the docker daemon" in low or "is the docker daemon running" in low:
                msg = tr("Docker ist installiert, läuft aber gerade nicht (Reiter „⚙️ Dienste“ → docker.service starten).")
            self.status.setText(f"⚠️ {msg.splitlines()[0] if msg else tr('Fehler')}")
            return
        self._containers = parse_docker_ps(res.out)
        self._rebuild()
        if not self._scanned:
            self._scanned = True
            self._scan()
        self._load_stats(b)

    def _scan(self):
        """Compose-Dateien suchen – auch solche, deren Projekt gerade nicht läuft."""
        b, prof = self.main.backend, self.main.current_profile()
        manual = prof.get("compose_files", [])
        known = sorted({f for c in self._containers for f in c["files"]} | set(manual))

        def done(res, _err):
            if b is self.main.backend and res is not None:
                self._found, self._missing = parse_compose_scan(res.out)
                self._rebuild()

        self._cmd(compose_scan_command(prof.get("compose_search_paths") or ["/opt"], known), show=False,
                  ask_password=False, timeout=120, on_done=done)

    def _load_stats(self, b):
        if self._stats_loading or not self.isVisible() or not any(c["state"] == "running" for c in self._containers):
            return
        self._stats_loading = True

        def done(res, _err):
            if b is not self.main.backend:
                return
            self._stats_loading = False
            if res is None or not res.ok:
                return
            stats = parse_docker_stats(res.out)
            for c in self._containers:
                it = self._rows.get("c:" + c["name"])
                if it is not None:
                    cpu, ram = stats.get(c["name"], ("", ""))
                    it.setText(C_CPU, cpu)
                    it.setText(C_RAM, ram)

        self._cmd(DOCKER_STATS_CMD, show=False, ask_password=False, timeout=30, on_done=done)

    # ================================================================== Anzeige
    def _rebuild(self):
        """Liste auffrischen, ohne Auswahl, Reihenfolge und auf-/zugeklappte Projekte anzufassen."""
        self._projects = compose_projects(self._containers, self._found,
                                          self.main.current_profile().get("compose_files", []), self._missing)
        want: list[tuple[str, str]] = []                 # (Schlüssel, Schlüssel des Projekts oder "")
        for p in self._projects:
            want.append((p["key"], ""))
            want += [("c:" + c["name"], p["key"]) for c in self._members(p)]
        want += [("c:" + c["name"], "") for c in sorted(self._containers, key=lambda c: c["name"]) if not c["project"]]
        if want != [(k, self._parent_key(it)) for k, it in self._rows.items()]:
            selected = {it.data(0, KEY) for it in self.tree.selectedItems()}
            closed = {k for k, it in self._rows.items() if it.childCount() and not it.isExpanded()}
            old = {k: (it.text(C_CPU), it.text(C_RAM)) for k, it in self._rows.items()}
            scroll = self.tree.verticalScrollBar().value()
            self.tree.blockSignals(True)
            self.tree.clear()
            self._rows = {}
            for key, parent in want:
                it = QTreeWidgetItem(self._rows[parent] if parent else self.tree)
                it.setData(0, KEY, key)
                it.setData(0, KIND, "c" if key.startswith("c:") else "p")
                it.setText(C_CPU, old.get(key, ("", ""))[0])
                it.setText(C_RAM, old.get(key, ("", ""))[1])
                self._rows[key] = it
            for key, it in self._rows.items():
                it.setExpanded(key not in closed)
                it.setSelected(key in selected)
            self.tree.blockSignals(False)
            self.tree.verticalScrollBar().setValue(scroll)
        m = self.main.masker.text
        bad = []
        for c in self._containers:
            it = self._rows["c:" + c["name"]]
            text, level = container_state(c)
            it.setText(C_NAME, c["service"] if c["project"] and c["service"] else c["name"])
            it.setToolTip(C_NAME, plain(f"{c['name']}  ({c['id']})"))
            it.setText(C_STATE, text)
            it.setForeground(C_STATE, QColor(COLORS[level]))
            it.setText(C_IMAGE, c["image"])
            it.setText(C_PORTS, m(c["ports"]))
            if c["state"] != "running":
                it.setText(C_CPU, "")
                it.setText(C_RAM, "")
            if level == "crit":
                bad.append(c["name"])
        for p in self._projects:
            it = self._rows[p["key"]]
            mem = self._members(p)
            up = sum(c["state"] == "running" for c in mem)
            crit = any(container_state(c)[1] == "crit" for c in mem)
            it.setText(C_NAME, "🧩 " + p["name"])
            f = it.font(C_NAME)
            f.setBold(True)
            it.setFont(C_NAME, f)
            if p["missing"]:
                state, color = tr("Compose-Datei fehlt") + (tr(" · {0} von {1} laufen", up, len(mem)) if mem else ""), YELLOW
            elif not mem:
                state, color = tr("nicht gestartet"), GREY
            else:
                state = tr("{0} von {1} laufen", up, len(mem))
                color = RED if crit else GREEN if up == len(mem) else YELLOW if up else GREY
            it.setText(C_STATE, state)
            it.setForeground(C_STATE, QColor(color))
            it.setText(C_IMAGE, m(", ".join(p["files"])))
            it.setToolTip(C_IMAGE, plain(m("\n".join(p["files"]))))
            it.setForeground(C_IMAGE, QColor(GREY))
        run = sum(c["state"] == "running" for c in self._containers)
        self.status.setText(tr("{0} Container, {1} laufen", len(self._containers), run) +
                            (f"  ·  ⚠️ Problem: {', '.join(bad[:5])}" if bad else ""))
        self._update_buttons()

    @staticmethod
    def _parent_key(it) -> str:
        return it.parent().data(0, KEY) if it.parent() is not None else ""

    def _members(self, p: dict) -> list[dict]:
        if not p["running"]:
            return []
        return sorted((c for c in self._containers if c["project"] == p["name"]), key=lambda c: c["name"])

    # ================================================================== Auswahl
    def targets(self) -> tuple[list[dict], list[dict]]:
        """(markierte Projekte, markierte einzelne Container – ohne die, deren Projekt schon markiert ist)"""
        keys = {it.data(0, KEY) for it in self.tree.selectedItems()}
        projects = [p for p in self._projects if p["key"] in keys]
        names = {p["name"] for p in projects if p["running"]}
        return projects, [c for c in self._containers if "c:" + c["name"] in keys and c["project"] not in names]

    def _update_buttons(self):
        projects, containers = self.targets()
        some = bool(projects or containers)
        for b in (self.b_start, self.b_stop, self.b_restart, self.b_logs, self.b_remove):
            b.setEnabled(some)
        self.b_update.setEnabled(bool(projects) or any(c["project"] for c in containers))
        one = len(containers) == 1 and not projects
        self.b_shell.setEnabled(one and containers[0]["state"] == "running")
        self.b_info.setEnabled(one)

    def _project_of(self, c: dict) -> dict | None:
        return next((p for p in self._projects if p["running"] and p["name"] == c["project"]), None)

    # ================================================================== Handeln
    def _spare_daemon(self, projects: list[dict], containers: list[dict], what: str) -> list[dict]:
        """vanguard-node ist die Verbindung, über die der Commander gerade spricht – nicht versehentlich kappen."""
        rest = [c for c in containers if c["name"] != DAEMON_CONTAINER]
        if len(rest) != len(containers):
            QMessageBox.information(self, "Docker", tr("„{0}“ ist der Daemon dieser Verbindung und wird hier nicht "
                                    "{1}.\nDafür gibt es im Reiter „Dateien“ links „Neu bereitstellen“ und „Daemon "
                                    "entfernen“.", DAEMON_CONTAINER, what))
        return rest

    def act(self, action: str):
        projects, containers = self.targets()
        if not projects and not containers:
            return
        if action in ("stop", "restart"):
            containers = self._spare_daemon(projects, containers, tr("gestoppt") if action == "stop" else tr("neu gestartet"))
        if action in ("stop", "restart", "update") and projects:
            names = ", ".join(p["name"] for p in projects)
            text = {"stop": tr("Alle Container werden angehalten (nichts wird entfernt)."),
                    "restart": tr("Alle Container werden neu gestartet (kurze Unterbrechung)."),
                    "update": tr("Neue Images werden geladen, geänderte Container neu erstellt (kurze Unterbrechung).")}[action]
            if QMessageBox.question(self, COMPOSE_ACTIONS[action][0], f"{names}: {COMPOSE_ACTIONS[action][0]}?\n\n{text}") \
                    != QMessageBox.StandardButton.Yes:
                return
        for p in projects:
            self.compose(p, action)
        if not containers:
            return
        if action == "update":
            loose = [c["name"] for c in containers if not c["project"]]
            for c in containers:
                if (p := self._project_of(c)) is not None:
                    self.compose(p, "update", c["service"])
            if loose:
                QMessageBox.information(self, tr("Aktualisieren"), tr("Ohne Compose gestartet: ") + ", ".join(loose) + tr("\n\nSolche "
                                        "Container behalten ihr Image, bis sie mit demselben „docker run“ neu erstellt "
                                        "werden – das kann der Commander nicht erraten."))
            return
        verb = "start" if action == "up" else action
        names = [c["name"] for c in containers]
        if verb == "start":                                # pausierte Container brauchen „unpause“
            paused = [c["name"] for c in containers if c["state"] == "paused"]
            names = [n for n in names if n not in paused]
            if paused:
                self._docker("unpause", paused)
        if names:
            self._docker(verb, names)

    def _docker(self, verb: str, names: list[str]):
        def done(res, err):
            if res is None or not res.ok:
                QMessageBox.warning(self, "Docker", (err or res.text()).strip()[:1500] or tr("Fehlgeschlagen"))
            self.refresh(quiet=True)

        self._cmd(f"{DOCKER_PATH}docker {verb} " + " ".join(shlex.quote(n) for n in names),
                  title=f"docker {verb} {' '.join(names)}", on_done=done)

    def compose(self, p: dict, action: str, service: str = ""):
        """Compose-Aktion im Live-Fenster (man sieht, was passiert); danach Liste auffrischen."""
        label = COMPOSE_ACTIONS[action][0]
        try:
            cmd = compose_command(p, action, service)
        except ValueError as exc:
            QMessageBox.information(self, "Compose", f"{p['name']}: {exc}")
            return
        title = f"{label} · {p['name']}" + (f" / {service}" if service else "")
        if action != "logs_f":
            self.main.log(tr("Compose: {0} (Ausgabe im eigenen Fenster)", title))
        self.main.open_live(title, cmd, as_root=self._root,
                            on_finished=None if action == "logs_f" else lambda _rc: self.refresh_all())

    def logs(self):
        projects, containers = self.targets()
        for p in projects[:3]:
            self.compose(p, "logs_f")
        for c in containers[:4]:
            self.main.open_live(f"Logs · {c['name']}", f"{DOCKER_PATH}docker logs -f --tail 200 {shlex.quote(c['name'])}",
                                as_root=self._root)

    def shell(self):
        _p, containers = self.targets()
        if len(containers) != 1:
            return
        name = shlex.quote(containers[0]["name"])
        run = f"docker exec -it {name} sh -c 'if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi'"
        # Das Terminal läuft als SSH-Benutzer: ohne Rechte auf Docker geht es mit sudo (fragt dort nach dem Passwort)
        self.main.terminal.run_in_new(f"if docker info >/dev/null 2>&1; then {run}; else sudo {run}; fi")
        self.main.tabs.setCurrentWidget(self.main.terminal)

    def details(self):
        _p, containers = self.targets()
        if len(containers) != 1:
            return
        name = containers[0]["name"]

        def done(res, err):
            if res is None or not res.ok:
                QMessageBox.warning(self, "Details", err or res.text())
                return
            DetailsDialog(self, name, res.out).exec()

        self._cmd(f"{DOCKER_PATH}docker inspect --type container {shlex.quote(name)}", show=False, on_done=done)

    def remove(self):
        projects, containers = self.targets()
        containers = self._spare_daemon(projects, containers, tr("entfernt"))
        gone = [p for p in projects if not self._members(p)]
        for p in gone:
            self._forget_file(p)
        projects = [p for p in projects if p not in gone]
        if not projects and not containers:
            return
        lines = [tr("🧩 {0} – {1} Container", p['name'], len(self._members(p))) for p in projects] + [c["name"] for c in containers]
        if QMessageBox.warning(self, tr("Entfernen"), tr("Diese Container stoppen und entfernen?\n\n") + "\n".join(lines) +
                               tr("\n\nVolumes, Ordner und Images bleiben. Daten, die nur im Container liegen, sind danach weg."),
                               QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                               QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        for p in projects:
            self.compose(p, "down")
        if containers:
            self._docker("rm -f", [c["name"] for c in containers])

    def _forget_file(self, p: dict):
        """Nicht gestartetes Projekt: es gibt nichts zu entfernen – nur einen von Hand gemerkten Eintrag."""
        files = self.main.current_profile().get("compose_files", [])
        mine = [f for f in p["files"] if f in files]
        if not mine:
            QMessageBox.information(self, tr("Entfernen"), tr("„{0}“ läuft nicht – es gibt keine Container zum Entfernen. Die "
                                    "Compose-Datei bleibt auf dem Server.", p['name']))
            return
        for f in mine:
            files.remove(f)
        self.main.config.save()
        self._rebuild()

    def cleanup(self):
        b = self.main.backend
        if b is None:
            return

        def done(res, err):
            if res is None or not res.ok:
                QMessageBox.warning(self, tr("Aufräumen"), err or res.text())
                return
            stopped = [c["name"] for c in self._containers if c["state"] in ("exited", "created", "dead")]
            dlg = CleanupDialog(self, res.out, stopped)
            if dlg.exec() and dlg.command() and b is self.main.backend:
                self.main.open_live(tr("Docker aufräumen"), dlg.command(), as_root=self._root,
                                    on_finished=lambda _rc: self.refresh(quiet=True))

        self._cmd(DOCKER_DF_CMD, show=False, timeout=120, on_done=done)

    def _add_compose_file(self):
        name = self.main.current_profile_name()
        if not name or self.main.backend is None:
            return
        path, ok = QInputDialog.getText(self, tr("Compose-Datei"), tr("Pfad auf dem Server:"), text="/opt/docker-compose.yml")
        path = path.strip()
        if not ok or not path:
            return
        if not path.startswith("/"):
            QMessageBox.information(self, tr("Compose-Datei"), tr("Bitte den vollen Pfad angeben (beginnt mit /)."))
            return
        files = self.main.config.profiles[name].setdefault("compose_files", [])
        if path not in files:
            files.append(path)
            self.main.config.save()
        self.refresh_all()

    def _context(self, pos):
        projects, containers = self.targets()
        if not projects and not containers:
            return
        m = QMenu(self)
        m.addAction(tr("▶️ Starten"), lambda: self.act("up"))
        m.addAction(tr("⏹️ Stoppen"), lambda: self.act("stop"))
        m.addAction(tr("🔄 Neustarten"), lambda: self.act("restart"))
        if self.b_update.isEnabled():
            m.addAction(tr("⬇️ Aktualisieren"), lambda: self.act("update"))
        m.addSeparator()
        m.addAction("📡 Logs", self.logs)
        if self.b_shell.isEnabled():
            m.addAction("💻 Shell", self.shell)
        if self.b_info.isEnabled():
            m.addAction("ℹ️ Details", self.details)
        if len(projects) == 1 and not containers and projects[0]["files"] and not projects[0]["missing"]:
            p = projects[0]
            m.addSeparator()
            m.addAction(tr("🔨 Neu bauen und starten"), lambda: self.compose(p, "build"))
            for f in p["files"]:
                m.addAction(tr("✏️ {0} bearbeiten", f.rsplit('/', 1)[-1]), lambda f=f: self.main.files.edit_file(True, {"full": f}))
            m.addAction(tr("✔ Compose-Datei prüfen"), lambda: self.compose(p, "check"))
        m.addSeparator()
        m.addAction(tr("🗑️ Entfernen"), self.remove)
        m.exec(self.tree.viewport().mapToGlobal(pos))


# ============================================================================ Dialoge
class DetailsDialog(QDialog):
    def __init__(self, parent, name: str, raw: str):
        super().__init__(parent)
        self.raw, self.mask = raw, parent.main.masker.text
        self.setWindowTitle(f"Details – {name}")
        self.resize(900, 620)
        v = QVBoxLayout(self)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr("Was"), tr("Wert")])
        self.tree.header().resizeSection(0, 280)
        self.tree.itemDoubleClicked.connect(self._show_value)
        self.tree.setToolTip(tr("Doppelklick zeigt den ganzen Wert zum Kopieren"))
        v.addWidget(self.tree)
        self.secrets = QCheckBox(tr("Passwörter und Schlüssel in den Umgebungsvariablen zeigen"))
        self.secrets.toggled.connect(lambda _on: self.fill())
        v.addWidget(self.secrets)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.fill()

    def fill(self):
        self.tree.clear()
        for title, rows in container_details(self.raw, self.secrets.isChecked()):
            top = QTreeWidgetItem(self.tree, [title])
            top.setForeground(0, QColor(BLUE))
            for k, val in rows:
                it = QTreeWidgetItem(top, [self.mask(k), self.mask(val)])
                it.setToolTip(1, plain(it.text(1)[:1000]))
            top.setExpanded(True)

    def _show_value(self, it, _col):
        if it.parent() is None:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(it.text(0))
        dlg.resize(640, 260)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit(it.text(1))
        view.setReadOnly(True)
        lay.addWidget(view)
        dlg.exec()


class CleanupDialog(QDialog):
    """Was soll weg? Vorausgewählt ist nur, was sicher niemand mehr braucht. Volumes werden nie angeboten."""

    def __init__(self, parent, df: str, stopped: list[str]):
        super().__init__(parent)
        self.stopped = stopped
        self.setWindowTitle(tr("Docker aufräumen"))
        self.resize(680, 420)
        v = QVBoxLayout(self)
        v.addWidget(QLabel(tr("So viel Platz belegt Docker gerade („RECLAIMABLE“ = wird nicht benutzt):")))
        view = QPlainTextEdit(df.strip())
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        view.setStyleSheet("font-family: Consolas, 'DejaVu Sans Mono', monospace;")
        view.setFixedHeight(130)
        v.addWidget(view)
        self.dangling = QCheckBox(tr("Alte Image-Fassungen ohne Namen (bleiben nach jedem Aktualisieren übrig)"))
        self.dangling.setChecked(True)
        self.cache = QCheckBox(tr("Zwischenspeicher vom Bauen eigener Images"))
        self.cache.setChecked(True)
        self.images = QCheckBox(tr("Alle Images, die gerade kein Container benutzt (müssten später neu geladen werden)"))
        self.nets = QCheckBox(tr("Unbenutzte Netzwerke"))
        names = ", ".join(stopped[:6]) + (tr(" und {0} weitere", len(stopped) - 6) if len(stopped) > 6 else "")
        self.containers = QCheckBox(tr("{0} gestoppte Container: {1}", len(stopped), names) if stopped else tr("Gestoppte Container: keine"))
        self.containers.setEnabled(bool(stopped))
        self.containers.setToolTip(plain("\n".join(stopped)))
        for c in (self.dangling, self.cache, self.images, self.nets, self.containers):
            v.addWidget(c)
        note = QLabel(tr("Volumes – also deine Daten – fasst der Commander hier nie an."))
        note.setStyleSheet(f"color: {GREEN};")
        v.addWidget(note)
        v.addStretch()
        bb = QDialogButtonBox()
        bb.addButton(tr("Aufräumen"), QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton(tr("Abbrechen"), QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def command(self) -> str:
        parts = []
        if self.containers.isChecked() and self.stopped:
            parts.append("docker rm " + " ".join(shlex.quote(n) for n in self.stopped))     # genau die gezeigten
        if self.images.isChecked():
            parts.append("docker image prune -a -f")
        elif self.dangling.isChecked():
            parts.append("docker image prune -f")
        if self.cache.isChecked():
            parts.append("docker builder prune -f")
        if self.nets.isChecked():
            parts.append("docker network prune -f")
        return DOCKER_PATH + "; ".join(parts) if parts else ""
