# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Bildvorschau ohne Qt: Welche Dateien sind Bilder, wo steckt in einer RAW-Datei die Vorschau, was steht in den EXIF?

RAW-Dateien werden nicht entwickelt. Jede Kamera legt ein fertiges JPEG mit in die Datei (oft in voller Größe) – genau
das wird gesucht. Dafür reichen meist wenige hundert KB vom Anfang der Datei, deshalb geht es auch über eine langsame
Leitung: Gelesen wird über ``read(offset, länge)``, nie die ganze Datei.

Alle Angaben in der Datei gelten als nicht vertrauenswürdig: Längen werden begrenzt, Schleifen haben eine Obergrenze.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable

from .i18n import tr

PLAIN = {"jpg", "jpeg", "jpe", "jfif", "png", "gif", "tif", "tiff", "webp", "bmp", "ico", "tga", "ppm", "pgm", "pbm"}
RAW = {"cr3", "cr2", "crw", "nef", "nrw", "arw", "srf", "sr2", "dng", "raf", "orf", "ori", "rw2", "raw", "rwl", "pef",
       "srw", "x3f", "kdc", "dcr", "mrw", "3fr", "fff", "iiq", "mos", "mef", "erf", "gpr"}
ANIMATED = {"gif", "webp"}
BLOCK = 256 * 1024
SCAN_LIMIT = 24 * 1024 * 1024          # ohne Wegweiser: so weit wird nach JPEG-Daten gesucht
MAX_JPEG = 200 * 1024 * 1024


class ImageError(Exception):
    pass


def kind(name: str) -> str:
    """"image", "raw" oder "" – nach der Endung."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return "image" if ext in PLAIN else "raw" if ext in RAW else ""


class Reader:
    """Liest Ausschnitte und merkt sich Blöcke, damit viele kleine Zugriffe nur wenige über die Leitung ergeben."""

    def __init__(self, read: Callable[[int, int], bytes], size: int):
        self._read, self.size, self._blocks = read, size, {}
        self.fetched = 0

    def at(self, off: int, n: int) -> bytes:
        if off < 0 or n <= 0 or off >= self.size:
            return b""
        n = min(n, self.size - off)
        if n > BLOCK * 2:
            self.fetched += n
            return self._read(off, n)
        out = bytearray()
        for i in range(off // BLOCK, (off + n - 1) // BLOCK + 1):
            if i not in self._blocks:
                self._blocks[i] = self._read(i * BLOCK, min(BLOCK, self.size - i * BLOCK))
                self.fetched += len(self._blocks[i])
            out += self._blocks[i]
        start = off % BLOCK
        return bytes(out[start:start + n])


@dataclass
class Jpeg:
    offset: int
    length: int
    width: int = 0
    height: int = 0
    orientation: int = 0           # aus dem JPEG selbst, 0 = nicht angegeben


@dataclass
class ImageInfo:
    orientation: int = 1
    exif: dict = field(default_factory=dict)
    jpegs: list = field(default_factory=list)      # RAW: gefundene Vorschaubilder, größtes zuerst


# ============================================================================ JPEG
def jpeg_header(r: Reader, off: int, length: int) -> Jpeg | None:
    """Größe und Drehung aus dem Kopf. None, wenn dort kein anzeigbares JPEG liegt (z. B. verlustfreie RAW-Daten)."""
    if r.at(off, 2) != b"\xff\xd8":
        return None
    j = Jpeg(off, length)
    p, end = off + 2, off + length
    for _ in range(200):
        h = r.at(p, 4)
        if len(h) < 4 or p >= end or h[0] != 0xFF:
            return None
        m = h[1]
        if m == 0xFF:                              # Füllbyte
            p += 1
            continue
        n = struct.unpack(">H", h[2:4])[0]
        if m in (0xC0, 0xC1, 0xC2):
            b = r.at(p + 4, 5)
            if len(b) < 5 or b[0] != 8:
                return None
            j.height, j.width = struct.unpack(">HH", b[1:5])
            return j if j.width and j.height else None
        if 0xC3 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):    # verlustfrei/arithmetisch: das sind Sensordaten
            return None
        if m in (0xD9, 0xDA):
            return None
        if m == 0xE1 and r.at(p + 4, 6) == b"Exif\0\0":
            info = ImageInfo()
            _tiff(r, p + 10, info, jpegs=False)
            j.orientation = info.orientation if "Orientation" in info.exif else 0
        p += 2 + n
    return None


def _jpeg_end(data: bytes, start: int) -> int:
    e = data.find(b"\xff\xd9", start)
    return e + 2 if e >= 0 else -1


def _scan(r: Reader, limit: int) -> list[Jpeg]:
    """Ohne Wegweiser in der Datei: nach JPEG-Anfängen suchen."""
    data = r.at(0, min(limit, r.size))
    found, p = [], 0
    while len(found) < 40:
        p = data.find(b"\xff\xd8\xff", p)
        if p < 0:
            break
        j = jpeg_header(r, p, r.size - p)
        if j is None:
            p += 3
            continue
        # Im EXIF steckt oft noch ein Mini-JPEG mit eigenem Ende – das passende Ende liegt hinter dem Bildanfang (SOS)
        sos, q = -1, p + 2
        for _ in range(200):
            h = data[q:q + 4]
            if len(h) < 4 or h[0] != 0xFF:
                break
            if h[1] == 0xDA:
                sos = q
                break
            q += 2 + struct.unpack(">H", h[2:4])[0]
        e = _jpeg_end(data, sos) if sos > 0 else -1
        j.length = (e if e > 0 else min(len(data), p + MAX_JPEG)) - p
        found.append(j)
        p += max(j.length, 3)
    return found


# ============================================================================ TIFF-Aufbau (CR2, NEF, ARW, DNG, PEF, ORF, RW2 …)
_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}
_EXIF_TAGS = {271: "Make", 272: "Model", 306: "DateTime", 33434: "ExposureTime", 33437: "FNumber", 34855: "ISO",
              36867: "DateTimeOriginal", 37386: "FocalLength", 42036: "LensModel", 40962: "Width", 40963: "Height"}


def _ifd(r: Reader, base: int, off: int, en: str) -> tuple[dict, int]:
    """Ein Verzeichnis: Tag → Werte (Zahlen als Liste, Text als str)."""
    head = r.at(base + off, 2)
    if len(head) < 2:
        return {}, 0
    n = struct.unpack(en + "H", head)[0]
    if not 0 < n <= 1000:
        return {}, 0
    raw = r.at(base + off + 2, n * 12 + 4)
    tags: dict[int, list | str] = {}
    for i in range(min(n, len(raw) // 12)):
        tag, typ, cnt = struct.unpack(en + "HHI", raw[i * 12:i * 12 + 8])
        size = _SIZES.get(typ, 0) * cnt
        if not size:
            continue
        if size <= 4:
            val = raw[i * 12 + 8:i * 12 + 8 + size]
        else:
            pos = struct.unpack(en + "I", raw[i * 12 + 8:i * 12 + 12])[0]
            if typ in (1, 6, 7) and size > 64:            # große Datenblöcke nur vermerken: (Stelle, Länge)
                tags[tag] = [base + pos, size]
                continue
            val = r.at(base + pos, min(size, 4096))
        try:
            if typ == 2:
                tags[tag] = val.split(b"\0")[0].decode("utf-8", "replace").strip()
            elif typ in (5, 10):
                q = struct.unpack(en + ("II" if typ == 5 else "ii") * (len(val) // 8), val[:len(val) // 8 * 8])
                tags[tag] = [a / b if b else 0.0 for a, b in zip(q[::2], q[1::2])]
            else:
                fmt = {1: "B", 3: "H", 4: "I", 6: "b", 7: "B", 8: "h", 9: "i", 11: "f", 12: "d", 13: "I"}.get(typ)
                if fmt:
                    w = struct.calcsize(en + fmt)
                    tags[tag] = list(struct.unpack(en + fmt * (len(val) // w), val[:len(val) // w * w]))
        except struct.error:
            continue
    nxt = raw[n * 12:n * 12 + 4]
    return tags, struct.unpack(en + "I", nxt)[0] if len(nxt) == 4 else 0


def _num(tags: dict, tag: int, default: int = 0) -> int:
    v = tags.get(tag)
    try:
        return int(v[0]) if isinstance(v, list) and v else default
    except (TypeError, ValueError, OverflowError):
        return default


def _tiff(r: Reader, base: int, info: ImageInfo, jpegs: bool = True) -> bool:
    head = r.at(base, 8)
    if len(head) < 8 or head[:2] not in (b"II", b"MM"):
        return False
    en = "<" if head[:2] == b"II" else ">"
    first = struct.unpack(en + "I", head[4:8])[0]
    todo, seen = [(first, True)], set()
    while todo and len(seen) < 40:
        off, main = todo.pop(0)
        if not off or off in seen:
            continue
        seen.add(off)
        tags, nxt = _ifd(r, base, off, en)
        if not tags:
            continue
        if main:
            _exif(tags, info)
        if nxt and jpegs:
            todo.append((nxt, False))
        exif = _num(tags, 34665)
        if exif and exif not in seen:
            seen.add(exif)
            _exif(_ifd(r, base, exif, en)[0], info)
        if not jpegs:
            continue
        for sub in (tags.get(330) or [])[:16]:
            if isinstance(sub, int):
                todo.append((sub, False))
        spots = [(_num(tags, 513), _num(tags, 514))]
        if _num(tags, 259) in (6, 7) and len(tags.get(273) or []) == 1:
            spots.append((_num(tags, 273), _num(tags, 279)))
        for o, n in spots:
            if o and 0 < n <= MAX_JPEG and (j := jpeg_header(r, base + o, n)):
                info.jpegs.append(j)
        blob = tags.get(0x2E)                                 # Panasonic: JpgFromRaw
        if isinstance(blob, list) and len(blob) == 2 and (j := jpeg_header(r, blob[0], blob[1])):
            info.jpegs.append(j)
    return True


def _exif(tags: dict, info: ImageInfo) -> None:
    o = _num(tags, 274)
    if 1 <= o <= 8 and "Orientation" not in info.exif:
        info.orientation = info.exif["Orientation"] = o
    for tag, name in _EXIF_TAGS.items():
        v = tags.get(tag)
        if v in (None, "", []) or name in info.exif:
            continue
        info.exif[name] = v if isinstance(v, str) else v[0]


# ============================================================================ Canon CR3 (Aufbau wie MP4)
_CANON = bytes.fromhex("85c0b687820f11e08111f4ce462b6a48")
_PREVIEW = bytes.fromhex("eaf42b5e1c984b88b9fbb7dc406e4d16")


def _boxes(r: Reader, start: int, end: int):
    p = start
    for _ in range(300):
        h = r.at(p, 16)
        if len(h) < 8 or p >= end:
            return
        size, typ, head = struct.unpack(">I", h[:4])[0], h[4:8], 8
        if size == 1 and len(h) == 16:
            size, head = struct.unpack(">Q", h[8:16])[0], 16
        elif size == 0:
            size = end - p
        if size < head:
            return
        yield typ, p + head, min(p + size, end)
        p += size


def _cr3(r: Reader, info: ImageInfo) -> None:
    for typ, a, b in _boxes(r, 0, r.size):
        if typ == b"moov":
            tracks = 0
            for t2, a2, b2 in _boxes(r, a, b):
                if t2 == b"uuid" and r.at(a2, 16) == _CANON:
                    for t3, a3, _b3 in _boxes(r, a2 + 16, b2):
                        if t3 in (b"CMT1", b"CMT2"):
                            sub = ImageInfo()
                            _tiff(r, a3, sub, jpegs=False)
                            for k, v in sub.exif.items():
                                info.exif.setdefault(k, v)
                    info.orientation = info.exif.get("Orientation", 1)
                elif t2 == b"trak":
                    tracks += 1
                    if tracks == 1 and (j := _cr3_track(r, a2, b2)):
                        info.jpegs.append(j)
        elif typ == b"uuid" and r.at(a, 16) == _PREVIEW:
            head = r.at(a + 16, 256)
            p = head.find(b"PRVW")
            q = head.find(b"\xff\xd8\xff", p) if p >= 0 else -1
            if q > 0:
                n = struct.unpack(">I", head[q - 4:q])[0]
                if 0 < n <= b - a and (j := jpeg_header(r, a + 16 + q, n)):
                    info.jpegs.append(j)
        elif typ == b"mdat":
            break


def _cr3_track(r: Reader, a: int, b: int) -> Jpeg | None:
    """Erste Spur: das JPEG in voller Größe."""
    size = off = 0
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        for typ, p, q in _boxes(r, x, y):
            if typ in (b"mdia", b"minf", b"stbl"):
                stack.append((p, q))
            elif typ == b"stsz" and len(h := r.at(p, 16)) == 16:
                size = struct.unpack(">I", h[4:8])[0] or struct.unpack(">I", h[12:16])[0]
            elif typ == b"co64" and len(h := r.at(p, 16)) == 16:
                off = struct.unpack(">Q", h[8:16])[0]
            elif typ == b"stco" and len(h := r.at(p, 12)) == 12:
                off = struct.unpack(">I", h[8:12])[0]
    return jpeg_header(r, off, size) if off and 0 < size <= MAX_JPEG else None


# ============================================================================ Öffentlich
def inspect(r: Reader, name: str) -> ImageInfo:
    """EXIF-Angaben und – bei RAW – die enthaltenen Vorschaubilder, größtes zuerst."""
    info = ImageInfo()
    head = r.at(0, 32)
    raw = kind(name) == "raw"
    if head[4:12] == b"ftypcrx ":
        _cr3(r, info)
    elif head.startswith(b"FUJIFILMCCD-RAW"):
        o, n = struct.unpack(">II", r.at(84, 8).ljust(8, b"\0"))
        if (j := jpeg_header(r, o, n)):
            info.jpegs.append(j)
            _jpeg_exif(r, o, info)
    elif head[:2] in (b"II", b"MM"):
        _tiff(r, 0, info, jpegs=raw)
    elif head[:2] == b"\xff\xd8":
        _jpeg_exif(r, 0, info)
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        p = 12
        for _ in range(200):
            h = r.at(p, 8)
            if len(h) < 8:
                break
            n = struct.unpack("<I", h[4:8])[0]
            if h[:4] == b"EXIF":
                _tiff(r, p + 8 + (6 if r.at(p + 8, 4) == b"Exif" else 0), info, jpegs=False)
                break
            p += 8 + n + (n & 1)
    if raw:
        if not any(max(j.width, j.height) >= 1000 for j in info.jpegs):
            known = {j.offset for j in info.jpegs}
            info.jpegs += [j for j in _scan(r, SCAN_LIMIT) if j.offset not in known]
        info.jpegs.sort(key=lambda j: -(j.width * j.height))
    return info


def _jpeg_exif(r: Reader, off: int, info: ImageInfo) -> None:
    p = off + 2
    for _ in range(50):
        h = r.at(p, 4)
        if len(h) < 4 or h[0] != 0xFF or h[1] in (0xDA, 0xD9):
            return
        if h[1] == 0xE1 and r.at(p + 4, 6) == b"Exif\0\0":
            _tiff(r, p + 10, info, jpegs=False)
            return
        p += 2 + struct.unpack(">H", h[2:4])[0]


def pick(info: ImageInfo, want: int) -> Jpeg | None:
    """Kleinstes Vorschaubild, dessen lange Seite mindestens ``want`` Pixel hat – sonst das größte."""
    if not info.jpegs:
        return None
    big = [j for j in info.jpegs if max(j.width, j.height) >= want]
    return big[-1] if big else info.jpegs[0]


def describe(exif: dict) -> str:
    """Kurzzeile: Kamera · Objektiv · 85 mm · f/1,8 · 1/500 s · ISO 100 · Datum"""
    from .i18n import decimal
    out = []
    make, model = str(exif.get("Make", "")), str(exif.get("Model", ""))
    if model:
        out.append(model if not make or model.lower().startswith(make.split()[0].lower()) else f"{make} {model}")
    if exif.get("LensModel"):
        out.append(str(exif["LensModel"]))

    def num(key):
        v = exif.get(key)
        return float(v) if isinstance(v, (int, float)) and 0 < v < 1e7 else 0.0
    if num("FocalLength"):
        out.append(f"{num('FocalLength'):.0f} mm")
    if num("FNumber"):
        out.append("f/" + decimal(f"{num('FNumber'):.1f}"))
    t = num("ExposureTime")
    if t:
        out.append(f"1/{round(1 / t)} s" if t < 0.3 else decimal(f"{t:.1f}") + " s")
    if num("ISO"):
        out.append(f"ISO {num('ISO'):.0f}")
    when = str(exif.get("DateTimeOriginal") or exif.get("DateTime") or "")
    if len(when) >= 16 and when[4] == ":":
        out.append(tr("{0}.{1}.{2} {3}", when[8:10], when[5:7], when[:4], when[11:16]))
    return " · ".join(out)
