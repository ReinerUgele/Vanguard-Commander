# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Einstellungen sichern: tägliche Kopien, Export in eine Datei und Wiederherstellen.

Gesichert werden die Profile und Einstellungen, die Liste der bekannten Server und der Tresor – der Tresor bleibt dabei
so verschlüsselt, wie er ist. Private SSH-Schlüssel kommen nie in die Sicherung.
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

from .i18n import tr
from . import paths

KEEP_DAYS = 14
MARK = "vanguard-commander-backup"
_FILES = {"profiles.json": paths.profiles_file, "known_hosts": paths.known_hosts_file, "vault.bin": paths.vault_file}
_LIMIT = 20 * 1024 * 1024


class BackupError(Exception):
    pass


def folder() -> Path:
    return paths.config_dir() / "sicherungen"


def _valid(data: bytes) -> dict | None:
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("profiles"), dict) else None


def daily(now: float | None = None) -> None:
    """Beim Speichern: den Stand jedes Tages aufheben. Überschrieben wird nur die Kopie von heute."""
    stamp = time.strftime("%Y-%m-%d", time.localtime(now))
    try:
        for name, where in _FILES.items():
            src = where()
            if not src.exists() or not (data := src.read_bytes()):
                continue
            if name == "profiles.json" and _valid(data) is None:
                continue
            paths.write_private(folder() / f"{stamp}_{name}", data)
        days = sorted({p.name[:10] for p in folder().glob("????-??-??_*")})
        for day in days[:-KEEP_DAYS]:
            for p in folder().glob(f"{day}_*"):
                p.unlink()
    except OSError:
        pass                                   # eine misslungene Kopie darf das Speichern nie verhindern


def newest() -> tuple[dict, str] | None:
    """Jüngste brauchbare Tageskopie: (Inhalt, Tag)."""
    for p in sorted(folder().glob("????-??-??_profiles.json"), reverse=True):
        try:
            raw = _valid(p.read_bytes())
        except OSError:
            continue
        if raw is not None:
            return raw, p.name[:10]
    return None


# ============================================================================ Export / Import
def export(target: Path, with_vault: bool = True) -> list[str]:
    """Alles in eine Datei. Rückgabe: was enthalten ist."""
    buf, names = io.BytesIO(), []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("info.json", json.dumps({"kind": MARK, "v": 1, "created": int(time.time())}))
        for name, where in _FILES.items():
            if name == "vault.bin" and not with_vault or not where().exists():
                continue
            z.writestr(name, where().read_bytes())
            names.append(name)
    paths.write_private(Path(target), buf.getvalue())
    return names


def read(source: Path) -> dict[str, bytes]:
    """Sicherungsdatei prüfen und lesen. Es werden nur die drei bekannten Namen beachtet."""
    try:
        with zipfile.ZipFile(source) as z:
            infos = {i.filename: i for i in z.infolist()}
            if "info.json" not in infos or infos["info.json"].file_size > 10000 or \
                    json.loads(z.read("info.json")).get("kind") != MARK:
                raise BackupError(tr("Das ist keine Sicherung des Vanguard Commander."))
            out = {}
            for name in _FILES:
                if name in infos:
                    if infos[name].file_size > _LIMIT:
                        raise BackupError(tr("Die Sicherung ist beschädigt."))
                    out[name] = z.read(name)
    except BackupError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, AttributeError) as exc:
        raise BackupError(tr("Die Datei lässt sich nicht lesen: {0}", exc)) from exc
    if _valid(out.get("profiles.json", b"")) is None:
        raise BackupError(tr("Die Sicherung ist beschädigt."))
    return out


def summary(files: dict[str, bytes]) -> tuple[int, int, int]:
    """(Profile, Sync-Paare, eigene Befehle)"""
    raw = _valid(files["profiles.json"]) or {}
    return len(raw["profiles"]), len(raw.get("sync_pairs") or []), len(raw.get("custom_commands") or [])


def restore(files: dict[str, bytes], with_vault: bool = True) -> int:
    """Stand aus der Sicherung übernehmen; der bisherige bleibt als „vor-import“ liegen.

    Sync-Paare, die dieser Rechner noch nie abgeglichen hat, kommen angehalten herein: Sonst glichen nach dem Umzug
    womöglich zwei Rechner dieselben Ordner ab. Rückgabe: Zahl der angehaltenen Paare."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for name, where in _FILES.items():
        if where().exists():
            paths.write_private(folder() / f"vor-import-{stamp}_{name}", where().read_bytes())
    raw = _valid(files["profiles.json"])
    if raw is None:
        raise BackupError(tr("Die Sicherung ist beschädigt."))
    paused = 0
    for p in raw.get("sync_pairs") or []:
        if isinstance(p, dict) and not (paths.config_dir() / "sync" / f"{p.get('id')}.sqlite").exists():
            paused += not p.get("paused")
            p["paused"] = True
    if "known_hosts" in files:                      # nur ergänzen – ein hier bestätigter Schlüssel wird nie ersetzt
        kh = paths.known_hosts_file()
        have = kh.read_text(encoding="utf-8", errors="replace").splitlines() if kh.exists() else []
        known = {tuple(x.split()[:2]) for x in have if len(x.split()) >= 3}
        new = [x for x in files["known_hosts"].decode("utf-8", "replace").splitlines()
               if len(x.split()) >= 3 and tuple(x.split()[:2]) not in known]
        paths.write_private(kh, ("\n".join(have + new) + "\n").encode("utf-8"))
    if with_vault and "vault.bin" in files:
        paths.write_private(paths.vault_file(), files["vault.bin"])
    paths.write_private(paths.profiles_file(), json.dumps(raw, indent=2, ensure_ascii=False).encode("utf-8"))
    daily()
    return paused
