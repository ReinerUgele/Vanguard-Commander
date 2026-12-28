# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Dialoge des Sync-Reiters: Paar anlegen/bearbeiten (mit Ordnerbaum und Ausnahme-Gruppen) und die Vorschau.

Der Ordnerbaum und das Textfeld „eigene Muster“ zeigen dieselbe Liste auf zwei Arten: Ein abgewählter Ordner
wird zum Muster ``/Ordner/`` (genau dieser Ordner ab der Wurzel), eine abgewählte Datei zu ``/Ordner/datei``.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

from PyQt6.QtCore import QEventLoop, Qt, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
    QSpinBox, QTabWidget, QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QVBoxLayout, QWidget,
)

from ..i18n import tr, tr_msg
from .. import protocol
from ..config import SYNC_DEFAULT_MIN, normalize_sync_pair, sync_overlap
from ..sync import LocalSide, RemoteSide
from ..sync.excludes import Rules, default_group_ids, load_groups, parse_gitignore
from ..sync.sides import SYNC_DIR
from ..transfer import local_delete_problem
from .msgbox import QMessageBox, plain
from .theme import GREEN, GREY, RED, YELLOW, button, fmt_bytes

DIRECTIONS = [("both", tr("⇄ Beidseitig")), ("up", tr("→ Nur hochladen (PC → Server)")),
              ("down", tr("← Nur herunterladen (Server → PC)"))]
TRIGGERS = [("interval", tr("Alle X Minuten")), ("change", tr("Bei Änderung (Server alle 5 min)")), ("manual", tr("Nur von Hand"))]
TRASH = [(0, tr("aus – Überschriebenes und Gelöschtes ist sofort weg")), (1, tr("1 Tag")), (7, tr("7 Tage")), (30, tr("30 Tage")),
         (90, tr("90 Tage")), (365, tr("1 Jahr"))]
CONFLICTS = [("copy", tr("Konfliktkopie behalten (nichts geht verloren)")),
             ("source", tr("Quelle gewinnt – Ziel wird zum genauen Abbild, keine Kopien"))]
CONFLICTS_BOTH = [("ask", tr("Fragen – mit Hinweis, welche Fassung neuer ist")),
                  ("remote", tr("Server gewinnt")),
                  ("local", tr("PC gewinnt")),
                  ("copy", tr("Beide behalten (Konfliktkopie daneben)"))]
INITIALS = [("", tr("— bitte wählen —")),
            ("remote", tr("Server ist das Original → PC wird angeglichen (herunterladen)")),
            ("local", tr("PC ist das Original → Server wird angeglichen (hochladen)")),
            ("merge", tr("Zusammenführen → nichts löschen, Unterschiede als Konfliktkopien"))]
ROLE_REL, ROLE_DIR, ROLE_DONE = Qt.ItemDataRole.UserRole, Qt.ItemDataRole.UserRole + 1, Qt.ItemDataRole.UserRole + 2
DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def rules_of(pair: dict, gitignore=()) -> Rules:
    return Rules.build(pair.get("exclude_groups"), pair.get("excludes") or [], gitignore)


def tree_pattern(rel: str, is_dir: bool) -> str:
    return f"/{rel}/" if is_dir else f"/{rel}"


# ============================================================================ Ordnerwahl auf dem Server
def wait_for_backend(parent, links, profile: str, seconds: float = 25):
    """Verbindung zu ``profile`` holen – wenn nötig jetzt aufbauen und kurz warten. None: ging nicht (mit Hinweis)."""
    backend = links.backend(profile)
    if backend is not None:
        return backend
    links.want(profile, now=True)
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def changed(name):
        if name == profile and links._link(profile).state != "verbindet":
            loop.quit()

    links.changed.connect(changed)
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        if links._link(profile).state == "verbindet":
            timer.start(int(seconds * 1000))
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        QApplication.restoreOverrideCursor()
        links.changed.disconnect(changed)
    backend = links.backend(profile)
    if backend is None:
        QMessageBox.information(parent, "Server", links.status(profile)[0] + tr("\n\nDu kannst den Pfad auch eintippen."))
    return backend


class RemoteFolderDialog(QDialog):
    def __init__(self, parent, backend, start: str):
        super().__init__(parent)
        self.setWindowTitle(tr("Ordner auf dem Server wählen"))
        self.resize(520, 460)
        self.backend = backend
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.path = QLineEdit(start or "/")
        self.path.returnPressed.connect(lambda: self.go(self.path.text().strip()))
        row.addWidget(self.path)
        row.addWidget(button("⬆", lambda: self.go(posixpath.dirname(self.cur.rstrip("/")) or "/"), bg="#2c313a",
                             tip=tr("Eine Ebene höher")))
        row.addWidget(button(tr("📁 Neu"), self.new_dir, bg="#2c313a", tip=tr("Neuen Ordner hier anlegen")))
        v.addLayout(row)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda it: self.go(it.data(Qt.ItemDataRole.UserRole)))
        v.addWidget(self.list)
        self.info = QLabel("")
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setStyleSheet(f"color: {GREY};")
        v.addWidget(self.info)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText(tr("Diesen Ordner nehmen"))
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.cur = "/"
        self.go(start or "/")

    def go(self, path: str):
        path = protocol.norm_remote(path or "/")
        try:
            entries = self.backend.list_dir(path, quiet=True)
        except Exception as exc:  # noqa: BLE001
            self.info.setText(f"⚠️ {tr_msg(str(exc))}")
            return
        self.cur = path
        self.path.setText(path)
        self.list.clear()
        for e in sorted((e for e in entries if e.get("dir")), key=lambda e: e["name"].lower()):
            it = QListWidgetItem(f"📁 {e['name']}")
            it.setData(Qt.ItemDataRole.UserRole, posixpath.join(path, e["name"]))
            self.list.addItem(it)
        self.info.setText(tr("Doppelklick öffnet einen Ordner."))

    def new_dir(self):
        from PyQt6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(self, tr("Neuer Ordner"), "Name:")
        if ok and name.strip() and "/" not in name:
            try:
                self.backend.mkdir(posixpath.join(self.cur, name.strip()))
                self.go(posixpath.join(self.cur, name.strip()))
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, tr("Neuer Ordner"), str(exc))

    def selected(self) -> str:
        return self.cur


# ============================================================================ Ordnerbaum (Daten)
class Node:
    __slots__ = ("name", "rel", "dirs", "files", "size", "count", "dbs", "secrets")

    def __init__(self, name: str, rel: str):
        self.name, self.rel = name, rel
        self.dirs: dict[str, Node] = {}
        self.files: dict[str, int] = {}
        self.size = self.count = self.dbs = self.secrets = 0


def build_tree(files: dict[str, tuple[int, float]]) -> Node:
    """Aus einer flachen Liste rel → (Größe, Zeit) einen Baum mit Summen je Ordner."""
    root = Node("", "")
    secret, minimal = Rules.build(groups=["secrets"]), Rules.minimal()
    for rel, (size, _m) in files.items():
        parts = rel.split("/")
        chain = [root]
        node = root
        for i, part in enumerate(parts[:-1]):
            node = node.dirs.setdefault(part, Node(part, "/".join(parts[: i + 1])))
            chain.append(node)
        node.files[parts[-1]] = size
        is_db = parts[-1].lower().endswith(DB_SUFFIXES)
        is_secret = secret.excluded(parts[-1]) and not minimal.excluded(parts[-1])
        for n in chain:
            n.size += size
            n.count += 1
            n.dbs += is_db
            n.secrets += is_secret
    return root


# ============================================================================ Paar anlegen / bearbeiten
class SyncPairDialog(QDialog):
    def __init__(self, tab, pair: dict | None = None, local: str = "", remote: str = "", profile: str = ""):
        super().__init__(tab)
        self.tab, self.main = tab, tab.main
        self.pair = pair
        self.setWindowTitle(tr("Sync-Paar bearbeiten") if pair else tr("Ordner synchronisieren"))
        self.setMinimumSize(760, 620)
        p = pair or {}
        self._alive = True
        self._scan: dict | None = None            # {"key": (Seite, Pfad), "root": Node, "files": …, "gitignore": [...]}
        self._scan_task = None
        v = QVBoxLayout(self)
        self.tabs = QTabWidget()
        v.addWidget(self.tabs)
        self.tabs.addTab(self._tab_general(p, local, remote, profile), tr("Allgemein"))
        self.tabs.addTab(self._tab_tree(), tr("Auswahl (Ordnerbaum)"))
        self.tabs.addTab(self._tab_excludes(p), tr("Ausnahmen"))
        self.tabs.addTab(self._tab_trash(p), tr("Papierkorb && Schutz"))
        self.tabs.currentChanged.connect(self._tab_changed)
        hint = QLabel(tr("Sicher: Vor dem ersten Abgleich und nach jeder Änderung der Ausnahmen zeigt der Commander, "
                         "was übertragen würde, und fragt. Jede Datei wird per SHA-256 geprüft; geöffnete Datenbanken "
                         "werden nie angefasst. Bei einer Richtung wird auf der Quelle nie etwas geschrieben."))
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {GREEN};")
        v.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.check_and_accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        if not self.f_name.text() and self.f_local.text():
            self.f_name.setText(Path(self.f_local.text()).name)
        self._dir_changed()

    # ------------------------------------------------------------------ Reiter „Allgemein“
    def _tab_general(self, p, local, remote, profile) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.f_name = QLineEdit(p.get("name", ""))
        self.f_name.setPlaceholderText(tr("z. B. Luna-Berichte"))
        form.addRow("Name:", self.f_name)
        row = QHBoxLayout()
        self.f_local = QLineEdit(p.get("local", local))
        self.f_local.setPlaceholderText(tr("Ordner auf diesem PC"))
        row.addWidget(self.f_local)
        row.addWidget(button(tr("Durchsuchen …"), self.pick_local, bg="#2c313a"))
        form.addRow(tr("💻 Ordner auf dem PC:"), row)
        self.f_profile = QComboBox()
        names = list(self.main.config.profiles)
        self.f_profile.addItems(names)
        want = p.get("profile") or profile or self.main.current_profile_name()
        if want in names:
            self.f_profile.setCurrentText(want)
        form.addRow(tr("🐧 Server (Profil):"), self.f_profile)
        row = QHBoxLayout()
        self.f_remote = QLineEdit(p.get("remote", remote))
        self.f_remote.setPlaceholderText(tr("/pfad/auf/dem/server"))
        row.addWidget(self.f_remote)
        row.addWidget(button(tr("Durchsuchen …"), self.pick_remote, bg="#2c313a",
                             tip=tr("Ordner auf dem Server auswählen (die Verbindung baut der Commander selbst auf)")))
        form.addRow(tr("📂 Ordner auf dem Server:"), row)

        self.f_init = QComboBox()
        for key, label in INITIALS:
            self.f_init.addItem(label, key)
        if self.pair:
            self.f_init.setCurrentIndex([k for k, _ in INITIALS].index(p.get("initial", "merge")))
        self.f_init.setToolTip(tr("Welche Seite stimmt? Beim ersten Abgleich wird die andere Seite genau daran "
                                  "angeglichen:\nAbweichende Dateien werden ersetzt, Dateien, die nur dort liegen, "
                                  "kommen in den Sync-Papierkorb (wiederherstellbar).\nVorher zeigt der Commander, was "
                                  "passieren würde, und fragt. Danach gilt die normale Richtung."))
        form.addRow(tr("Erster Abgleich:"), self.f_init)
        init_hint = QLabel(tr("Gilt nur für den ersten Abgleich – und wieder, wenn du die Ordner des Paars änderst."))
        init_hint.setStyleSheet(f"color: {GREY};")
        form.addRow("", init_hint)

        self.f_dir = QComboBox()
        for key, label in DIRECTIONS:
            self.f_dir.addItem(label, key)
        self.f_dir.setCurrentIndex([k for k, _ in DIRECTIONS].index(p.get("direction", "both")))
        form.addRow(tr("Richtung:"), self.f_dir)
        self.f_del = QCheckBox(tr("Löschungen übertragen"))
        self.f_del.setChecked(p.get("propagate_deletes", True))
        self.f_del.setToolTip(tr("An: Was auf einer Seite gelöscht wird, kommt auf der anderen in den Sync-Papierkorb."
                                 "\nAus: „nur hin, nie löschen“ – gut für Sicherungen und Eingangsordner."))
        form.addRow("", self.f_del)
        self.f_conf = QComboBox()
        self._conf_want = p.get("conflict", "ask" if not self.pair else "copy")
        self.f_conf.setToolTip(tr("Dieselbe Datei auf beiden Seiten verschieden geändert:\n"
                                  "• Beidseitig: fragen (zeigt, welche Fassung neuer ist), Server oder PC gewinnt, oder "
                                  "beide behalten.\n  Die unterlegene Fassung kommt immer in den Sync-Papierkorb – "
                                  "unter „⚠️ Konflikte“ lässt sich jede Entscheidung rückgängig machen.\n"
                                  "• Eine Richtung: „Quelle gewinnt“ macht das Ziel zum genauen Abbild; eigene neue "
                                  "Dateien am Ziel bleiben unberührt."))
        form.addRow(tr("Konflikte:"), self.f_conf)
        self.f_resend = QCheckBox(tr("Eingang: Was das Ziel abholt (verschiebt/löscht), nicht erneut schicken"))
        self.f_resend.setChecked(not p.get("resend_missing", True))
        self.f_resend.setToolTip(tr("Für Eingangsordner, aus denen jemand Dateien übernimmt. Nur neue oder geänderte "
                                    "Dateien werden geschickt.\nAus (Standard): Fehlt eine Datei am Ziel, wird sie wieder "
                                    "hingeschickt – richtig für Sicherungen."))
        form.addRow("", self.f_resend)
        self.f_dir.currentIndexChanged.connect(lambda _i: self._dir_changed())

        row = QHBoxLayout()
        self.f_trig = QComboBox()
        for key, label in TRIGGERS:
            self.f_trig.addItem(label, key)
        self.f_trig.setCurrentIndex([k for k, _ in TRIGGERS].index(p.get("trigger", "interval")))
        self.f_trig.setToolTip(tr("„Bei Änderung“: Änderungen im obersten PC-Ordner lösen nach kurzer Zeit einen "
                                  "Abgleich aus (höchstens einmal pro Minute),\nder Server wird alle 5 Minuten geprüft."))
        self.f_min = QSpinBox()
        self.f_min.setRange(1, 24 * 60)
        self.f_min.setSuffix(" min")
        self.f_min.setValue(p.get("interval_min", SYNC_DEFAULT_MIN))
        self.f_min.setToolTip(tr("Voreinstellung {0} Minuten. Kürzer nur, wenn du es wirklich brauchst.", SYNC_DEFAULT_MIN))
        self.f_trig.currentIndexChanged.connect(lambda _i: self.f_min.setEnabled(self.f_trig.currentData() == "interval"))
        self.f_min.setEnabled(self.f_trig.currentData() == "interval")
        row.addWidget(self.f_trig)
        row.addWidget(self.f_min)
        row.addStretch()
        form.addRow(tr("Abgleichen:"), row)
        return w

    # ------------------------------------------------------------------ Reiter „Auswahl“
    def _tab_tree(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("Baum von:")))
        self.f_tree_side = QComboBox()
        self.f_tree_side.addItem("💻 PC", "l")
        self.f_tree_side.addItem("🐧 Server", "r")
        self.f_tree_side.setToolTip(tr("Gezeigt wird die Quelle. Bei „beidseitig“ kannst du wählen."))
        self.f_tree_side.currentIndexChanged.connect(lambda _i: self._load_tree())
        row.addWidget(self.f_tree_side)
        row.addWidget(button(tr("🔄 Neu einlesen"), lambda: self._load_tree(force=True), bg="#2c313a",
                             tip=tr("Ordner neu einlesen (Größen und Dateizahlen)")))
        row.addStretch()
        v.addLayout(row)
        expl = QLabel(tr("Häkchen = wird synchronisiert. Abgewählte Ordner und Dateien landen als Muster in "
                         "„Ausnahmen → eigene Muster“. Grau = schon durch eine Gruppe, die .gitignore oder ein Muster "
                         "ausgeschlossen (Hinweis beim Darüberfahren)."))
        expl.setWordWrap(True)
        expl.setStyleSheet(f"color: {GREY};")
        v.addWidget(expl)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["Name", tr("Größe"), tr("Dateien"), tr("Hinweis")])
        hh = self.tree.header()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hh.resizeSection(3, 220)
        hh.setStretchLastSection(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemExpanded.connect(self._expand)
        self.tree.itemChanged.connect(self._item_toggled)
        v.addWidget(self.tree)
        self.tree_info = QLabel("")
        self.tree_info.setTextFormat(Qt.TextFormat.PlainText)
        self.tree_info.setWordWrap(True)
        v.addWidget(self.tree_info)
        return w

    # ------------------------------------------------------------------ Reiter „Ausnahmen“
    def _tab_excludes(self, p) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel(tr("Der Sync gleicht Arbeitsdateien ab – er ist kein Systembackup. Was Programme, Betriebssystem "
                        "oder Entwicklungsumgebungen von selbst anlegen, bleibt standardmäßig draußen. Zum Ansehen der "
                        "Muster eine Gruppe aufklappen."))
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {GREY};")
        v.addWidget(lbl)
        self.groups = QTreeWidget()
        self.groups.setHeaderLabels([tr("Gruppe"), tr("Voreinstellung")])
        self.groups.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.groups.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        active = set(default_group_ids() if p.get("exclude_groups") is None else p["exclude_groups"])
        labels = {"always": tr("immer"), "on": tr("Standard an"), "off": tr("Standard aus")}
        for g in load_groups():
            it = QTreeWidgetItem([tr_msg(g.name), labels[g.default]])
            it.setData(0, ROLE_REL, g.id)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(0, Qt.CheckState.Checked if g.always or g.id in active else Qt.CheckState.Unchecked)
            if g.always:
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            tip = tr_msg(g.hint or "")
            if g.warn_found:
                tip = (tip + "\n" if tip else "") + tr("Vorschau warnt, wenn solche Dateien übertragen würden.")
            it.setToolTip(0, plain(tip))
            for pat in g.patterns:
                QTreeWidgetItem(it, [pat, ""])
            for m in g.markers:
                what = (tr("Ordner mit einer {0}", m['dir_contains']) if m.get("dir_contains") else
                        tr("Ordner {0}/ neben einer {1}", m.get('dir_named'), m.get('sibling')))
                QTreeWidgetItem(it, [tr("Erkennung nach Inhalt: {0}", what), ""])
            self.groups.addTopLevelItem(it)
        self.groups.itemChanged.connect(self._group_toggled)
        v.addWidget(self.groups, 3)
        self.f_gitignore = QCheckBox(tr("Muster aus der .gitignore der Quelle übernehmen (falls vorhanden)"))
        self.f_gitignore.setChecked(p.get("use_gitignore", True))
        self.f_gitignore.setToolTip(tr("Wer auf GitHub veröffentlicht, hat seine Ausnahmen dort meist schon gepflegt.\n"
                                       "Nur die .gitignore im obersten Ordner. Ausnahmen mit „!“ werden nicht "
                                       "unterstützt – solche Dateien bleiben ausgeschlossen."))
        self.f_gitignore.toggled.connect(lambda _c: self._rules_changed())
        v.addWidget(self.f_gitignore)
        v.addWidget(QLabel(tr("Eigene Muster (auch die Auswahl aus dem Ordnerbaum), eins pro Zeile:")))
        self.f_ex = QPlainTextEdit("\n".join(p.get("excludes", [])))
        self.f_ex.setPlaceholderText(tr("z. B.\n/Vault/\nlogs/\n*.bak"))
        self.f_ex.setToolTip(tr("„name/“ = Ordner dieses Namens (überall) · „/name/“ = genau dieser Ordner ab der Wurzel · "
                                "„*.bak“ = Dateien · „Vault/*.db“ = Pfad ab der Wurzel · Groß-/Kleinschreibung egal"))
        v.addWidget(self.f_ex, 2)
        return w

    # ------------------------------------------------------------------ Reiter „Papierkorb & Schutz“
    def _tab_trash(self, p) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.f_trash = QComboBox()
        for days, label in TRASH:
            self.f_trash.addItem(label, days)
        cur_days = p.get("trash_days", 30)
        self.f_trash.setCurrentIndex(next((i for i, (d, _) in enumerate(TRASH) if d == cur_days), 3))
        self.f_trash.setToolTip(tr("Wie lange überschriebene und gelöschte Dateien im Sync-Papierkorb der Zielseite "
                                   "bleiben.\nDas erste Angleichen nutzt den Papierkorb immer."))
        form.addRow(tr("Sync-Papierkorb:"), self.f_trash)
        self.f_tmax = QSpinBox()
        self.f_tmax.setRange(0, 1024 * 1024)
        self.f_tmax.setSingleStep(256)
        self.f_tmax.setSuffix(" MB")
        self.f_tmax.setSpecialValueText(tr("keine Grenze"))
        self.f_tmax.setValue(p.get("trash_max_mb", 2048))
        self.f_tmax.setToolTip(tr("Ist der Papierkorb einer Seite größer, werden die ältesten Einträge zuerst entfernt "
                                  "(mit Protokollzeile).\nDer Eintrag des laufenden Abgleichs bleibt immer erhalten."))
        form.addRow(tr("Größengrenze je Seite:"), self.f_tmax)
        self.f_tskip = QSpinBox()
        self.f_tskip.setRange(0, 1024 * 1024)
        self.f_tskip.setSingleStep(100)
        self.f_tskip.setSuffix(" MB")
        self.f_tskip.setSpecialValueText(tr("aus"))
        self.f_tskip.setValue(p.get("trash_skip_mb", 0))
        self.f_tskip.setToolTip(tr("Größere Dateien werden beim Überschreiben/Löschen nicht aufbewahrt, nur protokolliert."))
        form.addRow(tr("Dateien über … nicht in den Papierkorb:"), self.f_tskip)
        self.f_repeat = QSpinBox()
        self.f_repeat.setRange(0, 1000)
        self.f_repeat.setSuffix(tr(" × pro Stunde"))
        self.f_repeat.setSpecialValueText(tr("aus"))
        self.f_repeat.setValue(p.get("repeat_max", 10))
        self.f_repeat.setToolTip(tr("Wird dieselbe Datei in einer Stunde öfter übertragen, hält das Paar an und fragt: "
                                    "„Datei ändert sich ständig – ausschließen?“\nFängt Live-Datenbanken und Protokolle ab."))
        form.addRow(tr("Wiederholt-Wächter:"), self.f_repeat)
        lbl = QLabel(tr("Der Papierkorb liegt in {0}/papierkorb auf der Zielseite, sortiert nach Datum und Uhrzeit.", SYNC_DIR))
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {GREY};")
        form.addRow("", lbl)
        return w

    # ------------------------------------------------------------------ Zustand
    def _dir_changed(self):
        d = self.f_dir.currentData()
        one_way = d in ("up", "down")
        want = self.f_conf.currentData() or self._conf_want
        opts = CONFLICTS if one_way else CONFLICTS_BOTH
        self.f_conf.blockSignals(True)
        self.f_conf.clear()
        for key, label in opts:
            self.f_conf.addItem(label, key)
        keys = [k for k, _ in opts]
        self.f_conf.setCurrentIndex(keys.index(want) if want in keys else keys.index("copy"))
        self.f_conf.blockSignals(False)
        self.f_resend.setEnabled(one_way)
        if not one_way:
            self.f_resend.setChecked(False)
        self.f_tree_side.blockSignals(True)
        if one_way:
            self.f_tree_side.setCurrentIndex(0 if d == "up" else 1)
        self.f_tree_side.setEnabled(not one_way)
        self.f_tree_side.blockSignals(False)

    def active_groups(self) -> list[str]:
        out = []
        for i in range(self.groups.topLevelItemCount()):
            it = self.groups.topLevelItem(i)
            if it.checkState(0) == Qt.CheckState.Checked:
                out.append(it.data(0, ROLE_REL))
        return out

    def user_patterns(self) -> list[str]:
        return [x.strip() for x in self.f_ex.toPlainText().splitlines() if x.strip()]

    def current_rules(self) -> Rules:
        gi = (self._scan or {}).get("gitignore", []) if self.f_gitignore.isChecked() else []
        return Rules.build(self.active_groups(), self.user_patterns(), gi)

    def _group_toggled(self, item, col):
        if col != 0 or item.parent() is not None:
            return
        from ..sync.excludes import group
        g = group(item.data(0, ROLE_REL))
        if g and g.warn_off and item.checkState(0) == Qt.CheckState.Unchecked:
            if QMessageBox.warning(self, tr_msg(g.name), tr_msg(g.warn_off), QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                self.groups.blockSignals(True)
                item.setCheckState(0, Qt.CheckState.Checked)
                self.groups.blockSignals(False)
                return
        self._rules_changed()

    def _rules_changed(self):
        if self._scan and self.tabs.currentIndex() == 1:
            self._refresh_checks()

    def _tab_changed(self, idx: int):
        if idx == 1:
            self._load_tree()

    # ------------------------------------------------------------------ Ordnerbaum
    def _tree_source(self) -> tuple[str, str] | None:
        if self.f_tree_side.currentData() == "l":
            path = self.f_local.text().strip()
            return ("l", path) if path else None
        path = self.f_remote.text().strip()
        return ("r", protocol.norm_remote(path)) if path.startswith("/") else None

    def _load_tree(self, force: bool = False):
        src = self._tree_source()
        if src is None:
            self.tree.clear()
            self.tree_info.setText(tr("Bitte zuerst den Ordner auf „Allgemein“ eintragen."))
            return
        key = (src, self.f_profile.currentText())
        if self._scan and self._scan["key"] == key and not force:
            self._refresh_checks()
            return
        side, path = src
        if side == "l" and not Path(path).is_dir():
            self.tree.clear()
            self.tree_info.setText(tr("⚠️ Den Ordner {0} gibt es nicht.", path))
            return
        backend = None
        if side == "r":
            prof = self.f_profile.currentText()
            backend = self.tab.links.backend(prof)
            if backend is None:
                self.tree.clear()
                self.tab.links.want(prof, now=True)
                self.tree_info.setText(tr("{0} – danach „🔄 Neu einlesen“.", self.tab.links.status(prof)[0]))
                return
        self.tree.clear()
        self.tree_info.setStyleSheet(f"color: {GREY};")
        self.tree_info.setText(tr("Lese den Ordner ein (Größen und Dateizahlen) …"))

        def job():
            s = LocalSide(path) if side == "l" else RemoteSide(backend, path)
            files = s.scan_all()
            gi = parse_gitignore(s.read_text(".gitignore") or "")[0] if ".gitignore" in files else []
            return files, gi

        def ok(res):
            if not self._alive:
                return
            files, gi = res
            self._scan = {"key": key, "files": files, "root": build_tree(files), "gitignore": gi}
            self._fill_tree()

        def fail(exc):
            if self._alive:
                self.tree_info.setStyleSheet(f"color: {RED};")
                self.tree_info.setText(tr("⚠️ Einlesen fehlgeschlagen: {0}", exc))

        self._scan_task = self.main.tasks.run(job, on_ok=ok, on_fail=fail)

    def _fill_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        root = self._scan["root"]
        everything = [g.id for g in load_groups()]
        self._hints = Rules.build(groups=everything).marker_dirs(self._scan["files"])
        self._hint_rules = Rules.build(groups=[g for g in everything if g not in ("databases", "secrets")])
        self._add_children(self.tree.invisibleRootItem(), root)
        self.tree.blockSignals(False)
        self._refresh_checks()

    def _add_children(self, parent_item, node: Node):
        for d in sorted(node.dirs.values(), key=lambda n: (-n.size, n.name.lower())):
            it = QTreeWidgetItem([f"📁 {d.name}", fmt_bytes(d.size), str(d.count), self._hint(d)])
            it.setData(0, ROLE_REL, d.rel)
            it.setData(0, ROLE_DIR, True)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setTextAlignment(1, Qt.AlignmentFlag.AlignRight)
            it.setTextAlignment(2, Qt.AlignmentFlag.AlignRight)
            if d.dirs or d.files:
                it.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            parent_item.addChild(it)
        for name in sorted(node.files, key=str.lower):
            rel = f"{node.rel}/{name}" if node.rel else name
            hint = tr("🗄 Datenbank") if name.lower().endswith(DB_SUFFIXES) else ""
            it = QTreeWidgetItem([f"📄 {name}", fmt_bytes(node.files[name]), "", hint])
            it.setData(0, ROLE_REL, rel)
            it.setData(0, ROLE_DIR, False)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setTextAlignment(1, Qt.AlignmentFlag.AlignRight)
            parent_item.addChild(it)

    def _hint(self, d: Node) -> str:
        """Ordner, die nach Datenbanken, Caches oder Umgebungen aussehen, markieren."""
        out = []
        if d.rel in self._hints:
            out.append(f"🧹 {self._hints[d.rel]}")
        else:
            why = self._hint_rules.why(d.rel, is_dir=True)
            if why:
                out.append("🧹 " + tr_why(why).split(":")[0])
        if d.dbs:
            out.append(tr("🗄 {0} Datenbank(en)", d.dbs))
        if d.secrets:
            out.append(tr("🔑 {0} Geheimnis(se)", d.secrets))
        return " · ".join(out)

    def _expand(self, item):
        if item.data(0, ROLE_DONE) or not item.data(0, ROLE_DIR) or not self._scan:
            return
        node = self._scan["root"]
        for part in item.data(0, ROLE_REL).split("/"):
            node = node.dirs.get(part)
            if node is None:
                return
        self.tree.blockSignals(True)
        self._add_children(item, node)
        item.setData(0, ROLE_DONE, True)
        self.tree.blockSignals(False)
        self._refresh_checks(item)

    def _refresh_checks(self, start=None):
        """Häkchen und Grau aus den aktuellen Regeln (Gruppen, .gitignore, eigene Muster) neu setzen."""
        if not self._scan:
            return
        rules = self.current_rules()
        mine = {p.strip().lower() for p in self.user_patterns() if self._is_tree_pattern(p.strip())}
        others = Rules.build(self.active_groups(), [p for p in self.user_patterns() if not self._is_tree_pattern(p)],
                             (self._scan.get("gitignore") or []) if self.f_gitignore.isChecked() else [])
        markers = others.marker_dirs(self._scan["files"])
        self.tree.blockSignals(True)
        it = QTreeWidgetItemIterator(start or self.tree)
        while it.value():
            item = it.value()
            if start is not None and item is not start and not self._is_below(item, start):
                break
            rel, is_dir = item.data(0, ROLE_REL), bool(item.data(0, ROLE_DIR))
            parent = item.parent()
            parent_off = parent is not None and parent.checkState(0) != Qt.CheckState.Checked
            own = tree_pattern(rel, is_dir).lower() in mine
            why = ""
            if parent_off:
                why = tr("Übergeordneter Ordner ist abgewählt")
            elif not own:
                why = others.why(rel, is_dir)
                if not why and is_dir and rel in markers:
                    why = tr("Erkennung nach Inhalt: {0}", tr_msg(markers[rel]))
                if not why and not is_dir and any(rel.startswith(m + "/") for m in markers):
                    why = tr("Erkennung nach Inhalt")
            checked = not (own or why)
            item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            enabled = not why
            flags = item.flags()
            item.setFlags(flags | Qt.ItemFlag.ItemIsEnabled if enabled else flags & ~Qt.ItemFlag.ItemIsEnabled)
            item.setToolTip(0, tr_why(why) or (tr("Abgewählt – Muster ") + tree_pattern(rel, is_dir) if own else ""))
            it += 1
        self.tree.blockSignals(False)
        self._update_tree_info(rules)

    @staticmethod
    def _is_tree_pattern(p: str) -> bool:
        return p.startswith("/") and "*" not in p and "?" not in p and "[" not in p

    @staticmethod
    def _is_below(item, top) -> bool:
        p = item.parent()
        while p is not None:
            if p is top:
                return True
            p = p.parent()
        return False

    def _update_tree_info(self, rules: Rules):
        files = self._scan["files"]
        kept = rules.apply(files)
        n, size = len(kept), sum(v[0] for v in kept.values())
        total = sum(v[0] for v in files.values())
        side = "PC" if self._scan["key"][0][0] == "l" else "Server"
        gi = tr(" · .gitignore wird beachtet") if self._scan.get("gitignore") and self.f_gitignore.isChecked() else ""
        warn = []
        dbs = [r for r in kept if r.lower().endswith(DB_SUFFIXES)]
        if dbs:
            warn.append(tr("{0} Datenbank(en) dabei – lieber über Sicherungspakete", len(dbs)))
        if n > 10_000 or size > 1024 ** 3:
            warn.append(tr("große Menge – stimmt die Auswahl?"))
        self.tree_info.setStyleSheet(f"color: {YELLOW if warn else GREY};")
        self.tree_info.setText(tr("{0}: {1} Dateien ({2}) – davon würden {3} Dateien "
                                  "({4}) synchronisiert{5}.", side, len(files), fmt_bytes(total), n, fmt_bytes(size), gi) + ("  ⚠️ " + "; ".join(warn) if warn else ""))

    def _item_toggled(self, item, col):
        if col != 0 or not self._scan:
            return
        rel, is_dir = item.data(0, ROLE_REL), bool(item.data(0, ROLE_DIR))
        pat = tree_pattern(rel, is_dir)
        pats = [p for p in self.user_patterns() if p.strip().lower() != pat.lower()]
        if item.checkState(0) != Qt.CheckState.Checked:
            pats.append(pat)
        self.f_ex.setPlainText("\n".join(pats))
        self._refresh_checks()

    # ------------------------------------------------------------------ Ordner wählen
    def pick_local(self):
        d = QFileDialog.getExistingDirectory(self, tr("Ordner auf dem PC"), self.f_local.text() or str(Path.home()))
        if d:
            self.f_local.setText(str(Path(d)))
            if not self.f_name.text():
                self.f_name.setText(Path(d).name)

    def pick_remote(self):
        prof = self.f_profile.currentText()
        backend = wait_for_backend(self, self.tab.links, prof)
        if backend is None:
            return
        dlg = RemoteFolderDialog(self, backend, self.f_remote.text() or (backend.conn.home or "/"))
        if dlg.exec():
            self.f_remote.setText(dlg.selected())

    # ------------------------------------------------------------------ Speichern
    def done(self, r):
        self._alive = False
        super().done(r)

    def check_and_accept(self):
        local = self.f_local.text().strip()
        remote = self.f_remote.text().strip()
        self.tabs.setCurrentIndex(0)
        if not local or not Path(local).is_dir():
            QMessageBox.warning(self, tr("Ordner"), tr("Bitte einen vorhandenen Ordner auf dem PC wählen."))
            return
        if problem := local_delete_problem(Path(local)):
            QMessageBox.warning(self, tr("Ordner"), problem.replace(tr("wird nicht gelöscht"), tr("eignet sich nicht zum Synchronisieren")))
            return
        if not remote.startswith("/"):
            QMessageBox.warning(self, tr("Ordner"), tr("Der Server-Ordner muss ein absoluter Pfad sein (beginnt mit /)."))
            return
        remote = protocol.norm_remote(remote)
        if remote == "/" or (problem := protocol.write_problem(posixpath.join(remote, "x"))) or \
                protocol.delete_problem(remote):
            QMessageBox.warning(self, tr("Ordner"), problem or tr("{0} ist ein Systemordner und eignet sich nicht.", remote))
            return
        prof = self.f_profile.currentText()
        if not prof:
            QMessageBox.warning(self, "Server", tr("Bitte ein Server-Profil wählen."))
            return
        if not self.f_init.currentData():
            QMessageBox.warning(self, tr("Erster Abgleich"), tr("Bitte festlegen, welche Seite das Original ist – "
                                "oder „Zusammenführen“ wählen."))
            self.f_init.setFocus()
            return
        clash = {("local", "down"): tr("„Nur herunterladen“ verträgt sich nicht mit „PC ist das Original“."),
                 ("remote", "up"): tr("„Nur hochladen“ verträgt sich nicht mit „Server ist das Original“.")}
        if (msg := clash.get((self.f_init.currentData(), self.f_dir.currentData()))):
            QMessageBox.warning(self, tr("Erster Abgleich"), msg + tr(" Bitte das Original passend zur Richtung wählen."))
            return
        pid = (self.pair or {}).get("id") or os.urandom(4).hex()
        pair = normalize_sync_pair({
            "id": pid, "name": self.f_name.text().strip(), "local": str(Path(local)), "profile": prof,
            "remote": remote, "direction": self.f_dir.currentData(), "propagate_deletes": self.f_del.isChecked(),
            "excludes": self.user_patterns(), "exclude_groups": self.active_groups(),
            "use_gitignore": self.f_gitignore.isChecked(),
            "trigger": self.f_trig.currentData(), "interval_min": self.f_min.value(),
            "paused": (self.pair or {}).get("paused", False), "initial": self.f_init.currentData(),
            "conflict": self.f_conf.currentData(), "trash_days": self.f_trash.currentData(),
            "resend_missing": not self.f_resend.isChecked(), "trash_max_mb": self.f_tmax.value(),
            "trash_skip_mb": self.f_tskip.value(), "repeat_max": self.f_repeat.value()})
        # Kein zweites Paar über denselben Ordner (oder Ober-/Unterordner) – auf dem PC wie auf dem Server
        hit = sync_overlap(pair, self.tab.pairs(), self.main.config.profiles)
        if hit:
            other, where = hit
            QMessageBox.warning(self, tr("Überschneidung"),
                                tr("Das Paar „{0}“ nutzt auf dem {1} denselben Ordner oder einen Ober- bzw. "
                                   "Unterordner davon:\n\n💻 {2}\n🐧 {3}: {4}\n\n"
                                   "Zwei Paare über denselben Ordner schieben sich gegenseitig Dateien hin und her. "
                                   "Bitte einen anderen Ordner wählen – oder das andere Paar ändern.", other['name'], where, other['local'], other['profile'], other['remote']))
            return
        if pair["trigger"] == "interval" and pair["interval_min"] < SYNC_DEFAULT_MIN and \
                pair["interval_min"] != (self.pair or {}).get("interval_min") and QMessageBox.question(
                    self, tr("Takt"), tr("Alle {0} Minute(n) abgleichen? Voreinstellung sind "
                    "{1} Minuten – kürzer nur, wenn du es wirklich brauchst.", pair['interval_min'], SYNC_DEFAULT_MIN)) != \
                QMessageBox.StandardButton.Yes:
            return
        self.result_pair = pair
        self.accept()


# ============================================================================ Konflikte entscheiden
def _when(ts: float) -> str:
    import time as _t
    return _t.strftime(tr("%d.%m.%Y %H:%M:%S"), _t.localtime(ts)) if ts else "?"


def tr_why(why: str) -> str:
    """„Gruppe: Muster“ aus den Ausnahme-Regeln – nur der Gruppenname wird übersetzt."""
    head, sep, tail = why.partition(": ")
    return tr_msg(why) if not sep else tr_msg(head) + sep + tail


def newer_side(it: dict) -> str:
    """Neuere Fassung: remote | local | '' (gleich alt – der Server liefert nur ganze Sekunden)"""
    left, right = int(it["l_mtime"]), int(it["r_mtime"])
    return "remote" if right > left else "local" if left > right else ""


class ConflictDecisionDialog(QDialog):
    """Dieselbe Datei auf beiden Seiten verschieden geändert: welche Fassung bleibt?
    Die neuere ist markiert und vorausgewählt. Die andere kommt in den Sync-Papierkorb ihrer Seite und lässt sich
    später unter „⚠️ Konflikte → Entschieden“ zurückholen – falls man doch das Falsche angeklickt hat."""

    CHOICES = [("remote", tr("🐧 Server-Fassung behalten")), ("local", tr("💻 PC-Fassung behalten")),
               ("copy", tr("Beide behalten (Kopie daneben)"))]

    def __init__(self, parent, pair: dict, items: list[dict]):
        super().__init__(parent)
        self.items = items
        self.setWindowTitle(tr("Konflikte entscheiden – {0}", pair['name']))
        self.resize(1000, 420)
        v = QVBoxLayout(self)
        lbl = QLabel(tr("{0} Datei(en) wurden auf beiden Seiten verschieden geändert. Welche Fassung soll "
                        "bleiben? Die neuere ist markiert (★) und vorausgewählt.", len(items)))
        lbl.setWordWrap(True)
        lbl.setStyleSheet("font-weight: 600;")
        v.addWidget(lbl)
        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels([tr("Datei"), "💻 PC", "🐧 Server", tr("Behalten"), tr("Hinweis")])
        hh = self.table.header()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3, 4):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.combos = []
        for it in items:
            newer = newer_side(it)
            row = QTreeWidgetItem([it["rel"],
                                   ("★ " if newer == "local" else "") + f"{fmt_bytes(it['l_size'])} · {_when(it['l_mtime'])}",
                                   ("★ " if newer == "remote" else "") + f"{fmt_bytes(it['r_size'])} · {_when(it['r_mtime'])}",
                                   "", ""])
            for col, side in ((1, "local"), (2, "remote")):
                if side == newer:
                    row.setForeground(col, QColor(GREEN))
            row.setToolTip(0, plain(tr_msg(it.get("why", ""))))
            self.table.addTopLevelItem(row)
            combo = QComboBox()
            for key, label in self.CHOICES:
                combo.addItem(label, key)
            combo.setCurrentIndex([k for k, _ in self.CHOICES].index(newer or "copy"))
            combo.currentIndexChanged.connect(lambda _i, r=row, c=combo, n=newer: self._hint(r, c, n))
            self.table.setItemWidget(row, 3, combo)
            self.combos.append(combo)
            self._hint(row, combo, newer)
        self.pair, self.links = pair, getattr(parent, "links", None)
        self.table.setToolTip(tr("Doppelklick auf eine Datei: beide Fassungen vergleichen"))
        self.table.itemDoubleClicked.connect(lambda it, _c: self.compare(self.table.indexOfTopLevelItem(it)))
        v.addWidget(self.table)
        row = QHBoxLayout()
        self.b_diff = button(tr("🔍 Vergleichen …"), lambda: self.compare(self.table.indexOfTopLevelItem(
            self.table.currentItem()) if self.table.currentItem() else 0), tip=tr("Zeigt Zeile für Zeile, was in den beiden "
            "Fassungen der markierten Datei verschieden ist (Doppelklick)"))
        self.b_diff.setAutoDefault(False)
        self.b_diff.setEnabled(self.links is not None and bool(items))
        row.addWidget(self.b_diff)
        row.addSpacing(20)
        row.addWidget(QLabel(tr("Alle:")))
        for label, key in ((tr("★ jeweils die neuere"), "newer"), ("🐧 Server", "remote"), ("💻 PC", "local"),
                           (tr("beide behalten"), "copy")):
            row.addWidget(button(label, lambda _c=False, k=key: self.set_all(k), bg="#2c313a"))
        row.addStretch()
        v.addLayout(row)
        info = QLabel(tr("Sicher: Die nicht gewählte Fassung wird nicht gelöscht, sondern kommt in den Sync-Papierkorb "
                         "ihrer Seite – auch wenn der Papierkorb sonst aus ist. Unter „⚠️ Konflikte → Entschieden“ holst "
                         "du sie mit „Rückgängig“ zurück. „Später“ lässt beide Fassungen unverändert stehen."))
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {GREEN};")
        v.addWidget(info)
        bb = QDialogButtonBox()
        bb.addButton(tr("Übernehmen und abgleichen"), QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton(tr("Später"), QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def compare(self, i: int):
        if self.links is None or not 0 <= i < len(self.items):
            return
        from .diff_dialog import compare_versions
        compare_versions(self, self.links, self.pair, self.items[i], self.combos[i])

    def _newer(self, i: int) -> str:
        it = self.items[i]
        return newer_side(it)

    def _hint(self, row, combo, newer):
        key = combo.currentData()
        text, color = "", GREY
        if key in ("local", "remote") and newer and key != newer:
            text, color = tr("⚠ ältere Fassung gewählt – die neuere kommt in den Papierkorb"), YELLOW
        elif key in ("local", "remote"):
            text = tr("andere Fassung → Papierkorb")
        else:
            text = tr("zweite Fassung als „… (Konflikt …)“")
        row.setText(4, text)
        row.setForeground(4, QColor(color))

    def set_all(self, key: str):
        for i, combo in enumerate(self.combos):
            k = (self._newer(i) or "copy") if key == "newer" else key
            combo.setCurrentIndex([c for c, _ in self.CHOICES].index(k))

    def decisions(self) -> dict:
        return {it["rel"]: {"win": c.currentData(), "l": it["l_sha"], "r": it["r_sha"]}
                for it, c in zip(self.items, self.combos)}


# ============================================================================ Vorschau
class PreviewDialog(QDialog):
    """Was der Abgleich übertragen würde – je Ordner der obersten Ebene, mit Warnungen."""

    EDIT = 2

    def __init__(self, parent, pair: dict, res: dict):
        super().__init__(parent)
        plan = res.get("plan")
        self.setWindowTitle(tr("Vorschau – {0}", pair['name']))
        self.resize(720, 520)
        v = QVBoxLayout(self)
        head = QLabel(tr_msg(str(res.get("notbremse", ""))))
        head.setTextFormat(Qt.TextFormat.PlainText)      # Dateinamen nie als HTML deuten
        head.setWordWrap(True)
        head.setStyleSheet("font-weight: 600;")
        v.addWidget(head)
        summ = QLabel(tr("Hochladen {0} · Herunterladen {1} · "
                         "Papierkorb PC {2} · Papierkorb Server "
                         "{3} · Konflikte {4}", res.get('hochladen', 0), res.get('herunterladen', 0), res.get('papierkorb_lokal', 0), res.get('papierkorb_server', 0), res.get('konflikte', 0)))
        summ.setStyleSheet(f"color: {GREY};")
        v.addWidget(summ)
        table = QTreeWidget()
        table.setHeaderLabels([tr("Ordner"), tr("Dateien"), tr("Größe")])
        table.setRootIsDecorated(False)
        table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for top, n, size in (plan.preview if plan else []):
            it = QTreeWidgetItem([tr_msg(top) if top.startswith("(") else top, str(n), fmt_bytes(size)])
            it.setTextAlignment(1, Qt.AlignmentFlag.AlignRight)
            it.setTextAlignment(2, Qt.AlignmentFlag.AlignRight)
            table.addTopLevelItem(it)
        v.addWidget(table, 3)
        warns = list(plan.warnings) if plan else []
        if warns:
            w = QListWidget()
            for text in warns:
                item = QListWidgetItem("⚠️ " + tr_msg(text))
                item.setForeground(QColor(RED if text.startswith("⛔") else YELLOW))
                w.addItem(item)
            w.setWordWrap(True)
            v.addWidget(w, 2)
        else:
            ok = QLabel(tr("✔ Keine Auffälligkeiten (keine Datenbanken, Geheimnisse oder Live-Dateien)."))
            ok.setStyleSheet(f"color: {GREEN};")
            v.addWidget(ok)
        note = QLabel(tr("Überschriebenes und Gelöschtes landet im Sync-Papierkorb, sofern eingeschaltet. "
                         "Diese Vorschau kommt wieder, sobald du die Ausnahmen änderst."))
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {GREY};")
        v.addWidget(note)
        bb = QDialogButtonBox()
        go = bb.addButton(tr("Abgleichen"), QDialogButtonBox.ButtonRole.AcceptRole)
        edit = QPushButton(tr("Ausnahmen bearbeiten …"))
        bb.addButton(edit, QDialogButtonBox.ButtonRole.ActionRole)
        bb.addButton(tr("Nicht jetzt"), QDialogButtonBox.ButtonRole.RejectRole)
        go.clicked.connect(self.accept)
        edit.clicked.connect(lambda: self.done(self.EDIT))
        bb.rejected.connect(self.reject)
        v.addWidget(bb)


__all__ = ["SyncPairDialog", "PreviewDialog", "ConflictDecisionDialog", "RemoteFolderDialog", "rules_of", "DIRECTIONS", "TRIGGERS"]
