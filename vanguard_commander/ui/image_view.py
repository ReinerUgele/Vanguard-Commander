# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Bildvorschau für lokale Dateien und Dateien auf dem Server: JPEG, PNG, GIF, WebP, TIFF, BMP und RAW.

Aus RAW-Dateien wird nur das eingebettete Vorschaubild geholt (siehe imagefile.py) – vom Server kommen dafür statt
der ganzen Datei meist unter 1 MB. Entschlüsselt wird im Hintergrund, die Oberfläche bleibt bedienbar.
"""

from __future__ import annotations

import os
import posixpath
from collections import OrderedDict

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QUrl
from PyQt6.QtGui import QColor, QColorSpace, QDesktopServices, QImage, QImageReader, QMovie, QPainter, QPixmap, QTransform
from PyQt6.QtWidgets import (
    QDialog, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QVBoxLayout,
)

from ..i18n import tr
from ..imagefile import ANIMATED, ImageError, Reader, describe, inspect, kind, pick
from .theme import GREY, button, css, fmt_bytes
from .workers import error_text

FAST_PX = 1500                       # vom Server zuerst ein Bild dieser Größe, die volle Auflösung beim Hineinzoomen
MAX_FILE = 600 * 1024 * 1024
MAX_PIXELS = 500_000_000
CHUNK = 4 * 1024 * 1024
KEEP = 4                             # so viele Bilder bleiben zum Zurückblättern im Speicher


class Loaded:
    def __init__(self):
        self.image: QImage | None = None
        self.movie_data = b""
        self.full = True             # False: es gibt eine größere Fassung in der Datei
        self.size = (0, 0)           # Pixel der größten enthaltenen Fassung
        self.exif = ""
        self.note = ""
        self.fetched = 0
        self.file_size = 0


def _source(backend, path: str, size: int, cancelled):
    """Reader für eine lokale oder entfernte Datei."""
    if backend is None:
        size = os.path.getsize(path)

        def read(off, n):
            with open(path, "rb") as fh:
                fh.seek(off)
                return fh.read(n)
    else:
        def read(off, n):
            return backend.read_range(path, off, n, cancelled)
    return Reader(read, size)


def load(backend, path: str, size: int, want_full: bool, task) -> Loaded:
    """Läuft im Hintergrund. ``backend`` None = lokale Datei."""
    r = _source(backend, path, size, task.cancelled)
    res, name = Loaded(), posixpath.basename(path.replace("\\", "/"))
    what = kind(name)
    if r.size == 0:
        raise ImageError(tr("Die Datei ist leer."))
    info = inspect(r, name)
    res.exif = describe(info.exif)
    if what == "raw":
        best = info.jpegs[0] if info.jpegs else None
        j = best if want_full else pick(info, FAST_PX)
        if j is None or max(j.width, j.height) < 200:
            raise ImageError(tr("In dieser RAW-Datei steckt kein Vorschaubild – zum Ansehen braucht es ein RAW-Programm."))
        data = _read(r, j.offset, j.length, task)
        res.full, res.size = j is best, (best.width, best.height)
        res.image = decode(data, j.orientation or info.orientation)
        if res.image.width() * res.image.height() and res.size[0] and \
                (res.image.width() > res.image.height()) != (res.size[0] > res.size[1]):
            res.size = res.size[::-1]                                     # hochkant fotografiert
        res.note = tr("eingebettete Vorschau")
    else:
        if r.size > MAX_FILE:
            raise ImageError(tr("Mit {0} ist die Datei für die Vorschau zu groß.", fmt_bytes(r.size)))
        data = _read(r, 0, r.size, task)
        res.image = decode(data, 0)
        res.size = (res.image.width(), res.image.height())
        if name.rsplit(".", 1)[-1].lower() in ANIMATED and _frames(data) > 1:
            res.movie_data = data
    res.fetched, res.file_size = r.fetched, r.size
    return res


def _read(r: Reader, off: int, length: int, task) -> bytes:
    if length <= CHUNK:
        return r.at(off, length)
    out = bytearray()
    while len(out) < length:
        if task.cancelled():
            raise ImageError(tr("Abgebrochen."))
        part = r.at(off + len(out), min(CHUNK, length - len(out)))
        if not part:
            break
        out += part
        task.progress.emit((len(out), length))
    return bytes(out)


def _reader(data: bytes) -> tuple[QImageReader, QBuffer]:
    buf = QBuffer()
    buf.setData(QByteArray(data))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    rd = QImageReader(buf)
    rd.setDecideFormatFromContent(True)
    return rd, buf


def _frames(data: bytes) -> int:
    rd, _buf = _reader(data)
    if not rd.supportsAnimation():
        return 1
    n = rd.imageCount()
    return n if n else 2                 # 0 = unbekannt: als Animation behandeln


def decode(data: bytes, orientation: int) -> QImage:
    """``orientation`` 0: wie in der Datei angegeben, sonst EXIF-Wert aus der RAW-Datei."""
    QImageReader.setAllocationLimit(4096)                  # Standard 256 MB reicht schon für ein 45-MP-TIFF mit 16 Bit nicht
    rd, _buf = _reader(data)
    if bytes(rd.format()) in (b"svg", b"svgz"):            # kann auf fremde Dateien verweisen
        raise ImageError(tr("Dieses Bildformat zeigt die Vorschau nicht an."))
    size = rd.size()
    if size.isValid() and size.width() * size.height() > MAX_PIXELS:
        raise ImageError(tr("Das Bild ist mit {0} × {1} Pixeln für die Vorschau zu groß.", size.width(), size.height()))
    rd.setAutoTransform(orientation == 0)
    img = rd.read()
    if img.isNull():
        raise ImageError(tr("Das Bild lässt sich nicht lesen: {0}", rd.errorString()))
    space = img.colorSpace()
    if space.isValid() and space != QColorSpace(QColorSpace.NamedColorSpace.SRgb):
        good = img.convertedToColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgb))
        img = img if good.isNull() else good
    if orientation > 1:
        flip = {2: (-1, 1), 4: (1, -1), 5: (-1, 1), 7: (-1, 1)}.get(orientation)
        if flip:
            img = img.transformed(QTransform().scale(*flip))
        turn = {3: 180, 5: 270, 6: 90, 7: 90, 8: 270}.get(orientation, 0)
        if turn:
            img = img.transformed(QTransform().rotate(turn))
    if img.depth() > 32 or img.format() not in (QImage.Format.Format_RGB32, QImage.Format.Format_ARGB32_Premultiplied):
        img = img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied if img.hasAlphaChannel() else QImage.Format.Format_RGB32)
    return img


class _View(QGraphicsView):
    def __init__(self, dlg):
        super().__init__()
        self.dlg = dlg
        self.fit = True
        self.setScene(QGraphicsScene(self))
        self.item = QGraphicsPixmapItem()
        self.item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.scene().addItem(self.item)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setBackgroundBrush(QColor(css("#14161a")))
        self.setStyleSheet("border: none;")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def show_pixmap(self, px: QPixmap, keep: bool = False):
        old = self.item.pixmap().width()
        self.item.setPixmap(px)
        self.scene().setSceneRect(self.item.boundingRect())
        if keep and not self.fit and old and px.width():           # schärfere Fassung: Ausschnitt bleibt
            self.scale(old / px.width(), old / px.width())
        elif not keep:
            self.set_fit()

    def set_fit(self):
        self.fit = True
        self.resetTransform()
        r = self.item.boundingRect()
        if r.width() > self.viewport().width() * self.ratio() or r.height() > self.viewport().height() * self.ratio():
            self.fitInView(self.item, Qt.AspectRatioMode.KeepAspectRatio)
        else:
            self.resetTransform()                                  # kleine Bilder nicht aufblasen
            self.scale(1 / self.ratio(), 1 / self.ratio())

    def ratio(self) -> float:
        return self.devicePixelRatioF()

    def zoom(self, factor: float):
        cur = self.transform().m11() * self.ratio()
        factor = max(0.02 / cur, min(16 / cur, factor)) if cur else 1
        self.fit = False
        self.scale(factor, factor)
        self.dlg.zoomed()

    def actual(self):
        self.fit = False
        self.resetTransform()
        self.scale(1 / self.ratio(), 1 / self.ratio())
        self.dlg.zoomed()

    def wheelEvent(self, ev):
        d = ev.angleDelta().y()
        if d:
            self.zoom(1.2 if d > 0 else 1 / 1.2)
        ev.accept()

    def mouseDoubleClickEvent(self, ev):
        self.actual() if self.fit else self.set_fit()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self.fit:
            self.set_fit()


class ImagePreview(QDialog):
    """Fenster mit Blättern durch alle Bilder des Ordners. entries: Zeilen der Dateiliste in angezeigter Reihenfolge."""

    def __init__(self, tab, remote: bool, entries: list[dict], start: int):
        super().__init__(tab)
        self.tab, self.main, self.remote = tab, tab.main, remote
        self.backend = tab.main.backend if remote else None
        self.entries, self.idx = entries, start
        self._cache: OrderedDict[tuple, Loaded] = OrderedDict()
        self._tasks: dict[tuple, object] = {}
        self._movie = self._movie_buf = None
        self._turn = 0
        self.cur: Loaded | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowFlag(Qt.WindowType.WindowMinMaxButtonsHint, True)
        self.resize(1100, 780)
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 6)
        bar = QHBoxLayout()
        self.b_prev = button("◀", lambda: self.step(-1), bg="#2c313a", tip=tr("Vorheriges Bild (←)"))
        self.b_next = button("▶", lambda: self.step(1), bg="#2c313a", tip=tr("Nächstes Bild (→ oder Leertaste)"))
        self.pos = QLabel("")
        bar.addWidget(self.b_prev)
        bar.addWidget(self.b_next)
        bar.addWidget(self.pos)
        bar.addStretch()
        self.view = _View(self)
        for text, fn, tip in ((tr("Einpassen"), self.view.set_fit, tr("Ganzes Bild zeigen (0)")),
                              ("100 %", self.view.actual, tr("Ein Bildpunkt = ein Bildschirmpunkt (1 oder Doppelklick)")),
                              ("−", lambda: self.view.zoom(1 / 1.25), tr("Kleiner (− oder Mausrad)")),
                              ("+", lambda: self.view.zoom(1.25), tr("Größer (+ oder Mausrad)")),
                              ("↺", lambda: self.turn(-90), tr("Ansicht nach links drehen (L) – die Datei bleibt unverändert")),
                              ("↻", lambda: self.turn(90), tr("Ansicht nach rechts drehen (R) – die Datei bleibt unverändert"))):
            bar.addWidget(button(text, fn, bg="#2c313a", tip=tip))
        bar.addStretch()
        if remote:
            bar.addWidget(button(tr("⬅️ Herunterladen"), self._download, tip=tr("In den links angezeigten Ordner herunterladen")))
        else:
            bar.addWidget(button(tr("↗ Im Bildprogramm öffnen"), self._open_extern,
                                 tip=tr("Mit dem Programm öffnen, das auf diesem Rechner dafür eingestellt ist")))
        v.addLayout(bar)
        v.addWidget(self.view, 1)
        self.info = QLabel("")
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setStyleSheet(f"color: {GREY};")
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.info.setWordWrap(True)
        self.info.setMinimumWidth(1)
        v.addWidget(self.info)
        self._go(start)

    # ------------------------------------------------------------------ Blättern
    def _key(self, i: int) -> tuple:
        e = self.entries[i]
        return e["full"], e.get("size"), e.get("mtime")

    def step(self, d: int):
        if len(self.entries) > 1:
            self._go((self.idx + d) % len(self.entries))

    def _go(self, i: int):
        self.idx, self._turn, self.cur = i, 0, None
        self._stop_movie()
        e = self.entries[i]
        self.setWindowTitle(f"🖼️ {self.main.masker.text(e['name'])}")
        self.pos.setText(f"  {i + 1} / {len(self.entries)}")
        for b in (self.b_prev, self.b_next):
            b.setEnabled(len(self.entries) > 1)
        keep = {self._key(j % len(self.entries)) for j in (i, i + 1, i - 1)}
        for key in [k for k in self._tasks if k[0] not in keep]:         # weitergeblättert: alte Übertragung abbrechen
            self._tasks.pop(key).cancel()
        hit = self._cache.get(self._key(i))
        if hit is not None:
            self._cache.move_to_end(self._key(i))
            self._show(hit)
        else:
            self.view.show_pixmap(QPixmap())
            self.info.setText(tr("Lade {0} …", self.main.masker.text(e["name"])))
            self._load(i)

    def _load(self, i: int, full: bool = False):
        key = self._key(i)
        if (key, full) in self._tasks:
            return
        e = self.entries[i]

        def ok(res):
            self._tasks.pop((key, full), None)
            self._cache[key] = res
            self._cache.move_to_end(key)
            while len(self._cache) > KEEP:
                self._cache.popitem(last=False)
            if self._key(self.idx) == key:
                self._show(res, keep=full)

        def fail(exc):
            self._tasks.pop((key, full), None)
            if self._key(self.idx) == key:
                self.info.setText(self.main.masker.text(f"⚠️ {e['name']}: {error_text(exc)}"))

        def progress(p):
            if self._key(self.idx) == key and (self.cur is None or full):
                self.info.setText(tr("Lade {0} …  {1} von {2}", self.main.masker.text(e["name"]), fmt_bytes(p[0]), fmt_bytes(p[1])))

        full_now = full or self.backend is None              # lokal gleich die volle Auflösung
        self._tasks[(key, full)] = self.main.tasks.run(
            load, self.backend, e["full"], int(e.get("size") or 0), full_now, with_task=True,
            on_ok=lambda r: self._alive() and ok(r), on_fail=lambda x: self._alive() and fail(x),
            on_progress=lambda p: self._alive() and progress(p))

    def _alive(self) -> bool:
        return not getattr(self, "_closed", False)

    # ------------------------------------------------------------------ Anzeigen
    def _show(self, res: Loaded, keep: bool = False):
        self.cur = res
        if res.movie_data and not keep:
            self._movie_buf = QBuffer(self)
            self._movie_buf.setData(QByteArray(res.movie_data))
            self._movie_buf.open(QIODevice.OpenModeFlag.ReadOnly)
            self._movie = QMovie(self._movie_buf, QByteArray(), self)
            self._movie.frameChanged.connect(lambda _n: self._movie and self.view.item.setPixmap(self._movie.currentPixmap()))
            self.view.show_pixmap(QPixmap.fromImage(res.image))
            self._movie.start()
        else:
            img = res.image.transformed(QTransform().rotate(self._turn)) if self._turn else res.image
            self.view.show_pixmap(QPixmap.fromImage(img), keep)
        self._info()
        nxt = (self.idx + 1) % len(self.entries)             # das nächste schon holen – Blättern geht dann sofort
        if len(self.entries) > 1 and self._key(nxt) not in self._cache and len(self._tasks) < 2:
            size = int(self.entries[nxt].get("size") or 0)
            if self.backend is None or size < 20 * 1024 * 1024 or kind(self.entries[nxt]["name"]) == "raw":
                self._load(nxt)

    def _info(self):
        e, res = self.entries[self.idx], self.cur
        if res is None:
            return
        parts = [self.main.masker.text(e["name"]), f"{res.size[0]} × {res.size[1]}", fmt_bytes(res.file_size)]
        if res.exif:
            parts.append(res.exif)
        if res.note:
            parts.append(res.note + ("" if res.full else tr(" ({0} × {1}, volle Größe beim Hineinzoomen)", res.image.width(),
                                                            res.image.height())))
        self.info.setText("  ·  ".join(parts))

    def zoomed(self):
        """Hineingezoomt, und in der Datei steckt eine größere Fassung? Dann nachladen."""
        if self.cur is not None and not self.cur.full and not self.view.fit and \
                self.view.transform().m11() * self.view.ratio() > 0.9:
            self._load(self.idx, full=True)

    def turn(self, deg: int):
        if self.cur is not None and self._movie is None:
            self._turn = (self._turn + deg) % 360
            self.view.show_pixmap(QPixmap.fromImage(self.cur.image.transformed(QTransform().rotate(self._turn))))

    def _stop_movie(self):
        if self._movie is not None:
            self._movie.stop()
            self._movie.deleteLater()
            self._movie_buf.deleteLater()
        self._movie = self._movie_buf = None

    # ------------------------------------------------------------------ Aktionen
    def _download(self):
        self.tab.download([self.entries[self.idx]])

    def _open_extern(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.entries[self.idx]["full"]))

    def keyPressEvent(self, ev):
        k = ev.key()
        K = Qt.Key
        for keys, fn in (((K.Key_Right, K.Key_Space, K.Key_PageDown), lambda: self.step(1)),
                         ((K.Key_Left, K.Key_Backspace, K.Key_PageUp), lambda: self.step(-1)),
                         ((K.Key_0,), self.view.set_fit), ((K.Key_1,), self.view.actual),
                         ((K.Key_Plus, K.Key_Equal), lambda: self.view.zoom(1.25)), ((K.Key_Minus,), lambda: self.view.zoom(0.8)),
                         ((K.Key_L,), lambda: self.turn(-90)), ((K.Key_R,), lambda: self.turn(90)),
                         ((K.Key_F11, K.Key_F), self._fullscreen)):
            if k in [x.value for x in keys]:
                fn()
                return
        if k == K.Key_Escape.value and self.isFullScreen():
            self.showNormal()
            return
        super().keyPressEvent(ev)

    def _fullscreen(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def done(self, code):
        self._closed = True
        for t in self._tasks.values():
            t.cancel()
        self._stop_movie()
        super().done(code)

    def sizeHint(self) -> QSize:
        return QSize(1100, 780)


def images(rows: list[dict]) -> list[dict]:
    return [d for d in rows if not d.get("dir") and not d.get("parent") and kind(d.get("name", ""))]

