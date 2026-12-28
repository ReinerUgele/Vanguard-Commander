# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Bildvorschau: eingebettete JPEGs in RAW-Dateien finden, EXIF lesen, kaputte Dateien aushalten."""
import os
import struct
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("VANGUARD_LANG", "de")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vanguard_commander import imagefile as im  # noqa: E402


def jpeg(w: int, h: int, fill: int = 60) -> bytes:
    from PyQt6.QtCore import QBuffer, QIODevice
    from PyQt6.QtGui import QColor, QImage
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(fill, 90, 160))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "JPG", 85)
    return bytes(buf.data())


def ifd(tags: list[tuple[int, int, int, int]], nxt: int = 0) -> bytes:
    return struct.pack("<H", len(tags)) + b"".join(struct.pack("<HHII", *t) for t in sorted(tags)) + struct.pack("<I", nxt)


def tiff_raw(small: bytes, big: bytes, orientation: int = 1) -> bytes:
    """Aufbau wie NEF/ARW: kleines JPEG in IFD0, großes in einem SubIFD, dazu „Sensordaten“."""
    model = b"Testkamera X1\0"
    a = 8 + 2 + 12 * 6 + 4
    sub = a + len(model)
    s_off = sub + 2 + 12 * 2 + 4
    b_off = s_off + len(small)
    head = ifd([(272, 2, len(model), a), (274, 3, 1, orientation), (330, 4, 1, sub), (513, 4, 1, s_off), (514, 4, 1, len(small)),
                (34855, 3, 1, 400)])
    return b"II*\0" + struct.pack("<I", 8) + head + model + ifd([(513, 4, 1, b_off), (514, 4, 1, len(big))]) + small + big + \
        b"\x55" * 3_000_000


def box(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", 8 + len(data)) + kind + data


def cr3(preview: bytes, full: bytes, orientation: int = 1) -> bytes:
    cmt = b"II*\0" + struct.pack("<I", 8) + ifd([(274, 3, 1, orientation), (256, 4, 1, 100)])

    def build(off: int) -> bytes:
        stbl = box(b"stbl", box(b"stsz", struct.pack(">III", 0, len(full), 1)) + box(b"co64", struct.pack(">IIQ", 0, 1, off)))
        moov = box(b"moov", box(b"uuid", im._CANON + box(b"CMT1", cmt)) + box(b"trak", box(b"mdia", box(b"minf", stbl))))
        prvw = box(b"PRVW", struct.pack(">IHHHHI", 0, 1, 0, 0, 0, len(preview)) + preview)
        return box(b"ftyp", b"crx \0\0\0\1crx isom") + moov + box(b"uuid", im._PREVIEW + b"\0" * 8 + prvw)
    head = build(0)
    return build(len(head) + 8) + box(b"mdat", full + b"\x55" * 3_000_000)


def reader(data: bytes) -> im.Reader:
    return im.Reader(lambda o, n: data[o:o + n], len(data))


class Task:
    progress = mock.Mock()

    @staticmethod
    def cancelled():
        return False


class Raw(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.small, cls.big = jpeg(1600, 1066), jpeg(3000, 2000)

    def check(self, data: bytes, name: str, orientation: int = 1):
        r = reader(data)
        info = im.inspect(r, name)
        self.assertEqual([(j.width, j.height) for j in info.jpegs], [(3000, 2000), (1600, 1066)])
        self.assertEqual(info.orientation, orientation)
        j = im.pick(info, 1500)
        self.assertEqual(data[j.offset:j.offset + j.length], self.small)
        self.assertLess(r.fetched, 1_200_000)                     # nie die ganze Datei
        self.assertEqual(im.pick(info, 99999).width, 3000)
        return info

    def test_tiff_based(self):
        info = self.check(tiff_raw(self.small, self.big, 8), "a.NEF", 8)
        self.assertEqual((info.exif["Model"], info.exif["ISO"]), ("Testkamera X1", 400))
        self.assertEqual(im.describe(info.exif), "Testkamera X1 · ISO 400")

    def test_cr3(self):
        self.check(cr3(self.small, self.big, 6), "b.cr3", 6)

    def test_without_directory(self):
        data = b"UNBEKANNT" * 50 + self.small + b"\0" * 100 + self.big + b"\0" * 1000
        info = im.inspect(reader(data), "c.raw")
        self.assertEqual([j.width for j in info.jpegs], [3000, 1600])
        self.assertEqual(data[info.jpegs[0].offset:][:info.jpegs[0].length], self.big)

    def test_lossless_jpeg_is_sensor_data(self):
        data = b"\xff\xd8\xff\xc3\x00\x0b\x0e\x10\x00\x10\x00\x01\x01\x11\x00\xff\xd9" + b"\0" * 500
        self.assertEqual(im.inspect(reader(data), "d.dng").jpegs, [])

    def test_damaged_files_never_hang_or_crash(self):
        import random
        rnd = random.Random(7)
        for base, name in ((tiff_raw(self.small, self.big)[:200_000], "a.nef"), (cr3(self.small, self.big)[:200_000], "b.cr3"),
                           (self.small, "c.jpg")):
            for _ in range(150):
                d = bytearray(base[:rnd.randrange(1, len(base))])
                for _i in range(20):
                    d[rnd.randrange(min(len(d), 600))] = rnd.randrange(256)
                info = im.inspect(reader(bytes(d)), name)
                im.describe(info.exif)
        # Verzeichnis, das auf sich selbst zeigt
        loop = b"II*\0" + struct.pack("<I", 8) + ifd([(330, 4, 1, 8)], 8)
        im.inspect(reader(loop + b"\0" * 100), "e.nef")


class Load(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def load(self, data: bytes, name: str, full: bool = False):
        from vanguard_commander.ui.image_view import load
        backend = mock.Mock()
        backend.read_range = lambda _p, o, n, _c=None: data[o:o + n]
        return load(backend, "/x/" + name, len(data), full, Task())

    def test_raw_is_turned_and_full_size_on_demand(self):
        data = tiff_raw(jpeg(1600, 1066), jpeg(3000, 2000), 6)
        r = self.load(data, "a.nef")
        self.assertEqual((r.image.width(), r.image.height(), r.full, r.size), (1066, 1600, False, (2000, 3000)))
        r = self.load(data, "a.nef", True)
        self.assertEqual((r.image.width(), r.image.height(), r.full), (2000, 3000, True))

    def test_all_orientations(self):
        from PyQt6.QtGui import QColor, QImage
        from vanguard_commander.ui import image_view
        src = QImage(40, 20, QImage.Format.Format_RGB32)
        src.fill(QColor("blue"))
        for x in range(12):
            for y in range(8):
                src.setPixelColor(x, y, QColor("red"))              # Marke oben links
        from PyQt6.QtCore import QBuffer, QIODevice
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        src.save(buf, "PNG")
        want = {1: "ol", 2: "or", 3: "ur", 4: "ul", 5: "ol", 6: "or", 7: "ur", 8: "ul"}     # wo die Marke landet
        for o, where in want.items():
            img = image_view.decode(bytes(buf.data()), o)
            w, h = img.width(), img.height()
            self.assertEqual((w, h), (40, 20) if o < 5 else (20, 40))
            pos = {"ol": (2, 2), "or": (w - 3, 2), "ul": (2, h - 3), "ur": (w - 3, h - 3)}
            hit = [k for k, (x, y) in pos.items() if img.pixelColor(x, y).red() > 200]
            self.assertEqual(hit, [where], o)

    def test_errors_are_plain(self):
        for data, name in ((b"", "a.png"), (b"murks" * 100, "a.jpg"), (b"murks" * 100, "a.cr3"),
                           (b'<svg xmlns="http://www.w3.org/2000/svg"/>', "a.png")):
            with self.assertRaises(im.ImageError):
                self.load(data, name)

    def test_kinds(self):
        self.assertEqual([im.kind(x) for x in ("A.CR3", "b.jpeg", "c.webp", "d.txt", "cr3", "e.svg")],
                         ["raw", "image", "image", "", "", ""])


if __name__ == "__main__":
    unittest.main()
