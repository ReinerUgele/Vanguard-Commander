# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Profile und Einstellungen – ohne Passwörter oder Secrets.

Passwörter liegen ausschließlich im verschlüsselten Tresor (vault.py).
Das Daemon-Secret wird gar nicht lokal gespeichert: der Commander liest es bei jeder
Verbindung per SSH aus dem Home-Verzeichnis des Server-Benutzers.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .i18n import tr
from . import paths
from .presets import DEFAULT_COMMANDS, normalize_command

CONFIG_VERSION = 6
DEFAULT_DAEMON_PORT = 50105

PROFILE_TEMPLATE: dict[str, Any] = {
    "host": "",
    "ssh_port": 22,
    "ssh_user": "",
    "auth": "key",                 # "key" oder "password"
    "ssh_key": "",                 # leer = Standardschlüssel (~/.ssh/vanguard_ed25519)
    "daemon_mode": "auto",         # "auto" = bei laufendem Docker bereitstellen, "off" = nur SSH
    "daemon_port": DEFAULT_DAEMON_PORT,
    "remote_workdir": "",          # leer = Home-Verzeichnis des Benutzers
    "bookmarks": [],               # [{"name": "...", "path": "/..."}]
    "compose_files": [],           # zusätzlich zu den automatisch gefundenen Compose-Projekten
    "compose_search_paths": ["/opt", "/srv", "/home", "/root"],   # hier wird nach Compose-Dateien gesucht
    "jump": "",                    # Profilname eines Sprungservers, über den die Verbindung läuft
    "watch": False,                # im Hintergrund überwachen (Platte voll, Container abgestürzt, nicht erreichbar)
    "forwards": [],                # Port-Weiterleitungen: [{"name", "lport", "host", "rport", "auto"}]
}

DEFAULT_CUSTOM_COMMANDS = DEFAULT_COMMANDS

# Einstellungen → Allgemein
APP_DEFAULTS: dict[str, Any] = {
    "language": "",                # Sprache der Oberfläche: de | en, leer = wie das System
    "sync_background": True,       # Sync-Paare verbinden sich selbst mit ihrem Server
    "notify": True,                # Meldungen (neue Dateien, Konflikte, Fehler)
    "close_action": "ask",         # Fenster schließen: ask | tray (im Hintergrund weiter) | quit
    "start_minimized": True,       # Autostart: nur das Symbol neben der Uhr zeigen
    "check_updates": True,         # einmal am Tag bei GitHub nach einer neuen Version sehen
    "update_checked": 0,           # Zeitpunkt der letzten Prüfung
    "update_skipped": "",          # diese Version nicht mehr melden
    "theme": "dark",               # dark | light
    "vault_lock_min": 0,           # Tresor nach so vielen Minuten ohne Eingabe sperren (0 = nie)
    "vault_lock_screen": False,    # Tresor sperren, wenn Windows gesperrt wird
    "paste_confirm": True,         # vor dem Einfügen mehrerer Zeilen ins Terminal fragen
    "alerts": True,                # Warnungen: Platte voll, Container abgestürzt, Server weg, Sicherung überfällig
    "disk_warn_pct": 90,           # ab dieser Belegung wird gewarnt
    "backup_warn_days": 7,         # so lange darf eine Sicherung höchstens her sein (0 = nicht warnen)
}


# Vorlagen für „➕ Neu“: (Anzeige, Profilname, Werte, Hinweis). Gerade bei NAS-Geräten ist der SSH-Benutzer oft
# nicht der eigene Name – das ist die häufigste Ursache für „Anmeldung abgelehnt“.
DEVICE_TEMPLATES: list[tuple[str, str, dict[str, Any], str]] = [
    (tr("🐧 Linux-Server"), tr("Neuer Server"), {},
     tr("SSH-Benutzer: dein Linux-Benutzer mit sudo-Rechten (z. B. der bei der Installation angelegte).")),
    ("💾 WD My Cloud (OS 5)", "WD My Cloud",
     {"ssh_user": "sshd", "auth": "password", "daemon_mode": "off", "remote_workdir": "/shares",
      "bookmarks": [{"name": tr("Freigaben"), "path": "/shares"}]},
     tr("• SSH im Dashboard unter Einstellungen → Netzwerk einschalten.\n"
        "• Der Benutzer heißt bei WD immer „sshd“ – nicht dein Dashboard-Name.\n"
        "• Passwort ist das SSH-Passwort, das beim Einschalten von SSH festgelegt wurde.\n"
        "• Achtung: sshd hat Root-Rechte. Schlüssel überleben keinen Neustart der NAS, deshalb Passwort.")),
    ("💾 Synology (DSM)", "Synology",
     {"auth": "password", "daemon_mode": "off", "remote_workdir": "/volume1",
      "bookmarks": [{"name": "Volume 1", "path": "/volume1"}]},
     tr("• SSH in der Systemsteuerung unter „Terminal & SNMP“ einschalten.\n"
        "• SSH-Benutzer: ein DSM-Konto aus der Gruppe „administrators“ (dein Anmeldename).")),
]


def new_profile(**values: Any) -> dict[str, Any]:
    prof = copy.deepcopy(PROFILE_TEMPLATE)
    prof.update({k: v for k, v in values.items() if k in PROFILE_TEMPLATE})
    return prof


def normalize_profile(raw: dict[str, Any]) -> dict[str, Any]:
    prof = new_profile()
    for key in PROFILE_TEMPLATE:
        if key in raw:
            prof[key] = raw[key]
    prof["ssh_port"] = _as_int(prof.get("ssh_port"), 22)
    prof["daemon_port"] = _as_int(prof.get("daemon_port"), DEFAULT_DAEMON_PORT)
    if prof["auth"] not in ("key", "password"):
        prof["auth"] = "key"
    if prof["daemon_mode"] not in ("auto", "off"):
        prof["daemon_mode"] = "auto"
    prof["bookmarks"] = [
        {"name": str(b.get("name", "")).strip() or str(b.get("path", "")), "path": str(b.get("path", "")).strip()}
        for b in prof.get("bookmarks") or []
        if isinstance(b, dict) and str(b.get("path", "")).strip()
    ]
    prof["compose_files"] = [str(f).strip() for f in prof.get("compose_files") or []
                             if isinstance(f, str) and str(f).strip().startswith("/")]
    prof["compose_search_paths"] = [str(f).strip().rstrip("/") or "/" for f in prof.get("compose_search_paths") or []
                                    if isinstance(f, str) and str(f).strip().startswith("/")] \
        or list(PROFILE_TEMPLATE["compose_search_paths"])
    prof["watch"] = bool(prof.get("watch"))
    prof["forwards"] = [f for f in (normalize_forward(x) for x in prof.get("forwards") or []) if f]
    for key in ("host", "ssh_user", "ssh_key", "remote_workdir", "jump"):
        prof[key] = str(prof.get(key) or "").strip()
    host, port = clean_host(prof["host"])
    prof["host"] = host
    if port:
        prof["ssh_port"] = port
    return prof


def normalize_forward(raw: Any) -> dict[str, Any] | None:
    """Port-Weiterleitung: 127.0.0.1:lport auf diesem PC → host:rport, vom Server aus gesehen."""
    if not isinstance(raw, dict):
        return None
    lport, rport = _as_int(raw.get("lport"), 0), _as_int(raw.get("rport"), 0)
    host = str(raw.get("host") or "127.0.0.1").strip()
    if not (0 < lport < 65536 and 0 < rport < 65536) or not host or any(c.isspace() for c in host):
        return None
    return {"name": str(raw.get("name") or "").strip() or f"{host}:{rport}", "lport": lport, "host": host, "rport": rport,
            "auto": bool(raw.get("auto", False))}


JUMP_MAX = 3


def with_jump(name: str, profiles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Profil mit eingesetztem Sprungserver: ``_jump`` = (Name, Profil). Ein fehlendes Profil oder ein Kreis ist ein
    Fehler – die Verbindung darf nie still am Sprungserver vorbei direkt aufgebaut werden."""
    seen: list[str] = []

    def build(n: str) -> dict[str, Any]:
        if n not in profiles:
            raise ValueError(tr("Den Sprungserver „{0}“ gibt es nicht mehr – bitte im Profil prüfen.", n))
        if n in seen or len(seen) > JUMP_MAX:
            raise ValueError(tr("Die Sprungserver verweisen im Kreis aufeinander: {0}", " → ".join(seen + [n])))
        seen.append(n)
        prof = dict(profiles[n])
        if prof.get("jump"):
            prof["_jump"] = (prof["jump"], build(prof["jump"]))
        return prof

    return build(name)


def clean_host(raw: str) -> tuple[str, int | None]:
    """Macht aus kopierten Adressen den reinen Hostnamen bzw. die IP.

    ``http://192.168.2.176/`` → ``192.168.2.176``; ``nas.local:2222`` → (``nas.local``, 2222);
    ``ssh://user@host:22`` → (``host``, 22); ``[fe80::1]:22`` → (``fe80::1``, 22). Ein Port aus einer
    http(s)-Adresse ist der Webport und wird ignoriert.
    """
    h = str(raw or "").strip()
    scheme = ""
    if "://" in h:
        scheme, h = h.split("://", 1)
        scheme = scheme.lower()
    h = h.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in h:
        h = h.rsplit("@", 1)[1]
    port: int | None = None
    if h.startswith("["):                                   # [IPv6]:port
        end = h.find("]")
        rest = h[end + 1:] if end > 0 else ""
        h = h[1:end] if end > 0 else h.strip("[]")
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
    elif h.count(":") == 1:                                 # host:port (IPv6 ohne Klammern bleibt unangetastet)
        name, p = h.split(":", 1)
        h = name
        if p.isdigit():
            port = int(p)
    if scheme not in ("", "ssh", "sftp") or not (port and 0 < port < 65536):
        port = None
    return h.strip(), port


SYNC_DIRECTIONS = ("both", "up", "down")
SYNC_TRIGGERS = ("change", "interval", "manual", "online")
KEEP_FOREVER = 36500          # Papierkorb-Frist „immer behalten“ (Tage)
SYNC_DEFAULT_MIN = 5          # Takt: Voreinstellung nicht unter 5 Minuten


def normalize_sync_pair(raw: Any) -> dict[str, Any] | None:
    """Ein Sync-Paar: lokaler Ordner ↔ Ordner auf dem Server eines Profils."""
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "").strip()
    local = str(raw.get("local") or "").strip()
    remote = str(raw.get("remote") or "").strip().rstrip("/") or "/"
    profile = str(raw.get("profile") or "").strip()
    source = str(raw.get("source_profile") or "").strip()      # Sicherung Server → Server; leer = von diesem PC
    backup = raw.get("kind") == "backup"
    if not (pid and local and profile and remote.startswith("/")) or (source and not (backup and local.startswith("/"))):
        return None
    if backup:                    # Sicherung: nur hin, nie löschen – egal, was sonst in der Datei steht
        raw = {**raw, "direction": "up", "propagate_deletes": False, "conflict": "source", "initial": "merge",
               "resend_missing": True}
    return {
        "id": pid,
        "kind": "backup" if backup else "sync",
        "source_profile": source,
        "name": str(raw.get("name") or "").strip() or Path(local).name or pid,
        "local": local,
        "profile": profile,
        "remote": remote,
        "direction": raw.get("direction") if raw.get("direction") in SYNC_DIRECTIONS else "both",
        "propagate_deletes": bool(raw.get("propagate_deletes", True)),
        "excludes": [str(x).strip() for x in raw.get("excludes") or [] if str(x).strip()],
        "trigger": raw.get("trigger") if raw.get("trigger") in SYNC_TRIGGERS else "interval",
        "interval_min": max(1, _as_int(raw.get("interval_min"), SYNC_DEFAULT_MIN)),
        "paused": bool(raw.get("paused", False)),
        "initial": raw.get("initial") if raw.get("initial") in ("merge", "remote", "local") else "merge",
        # beidseitig: copy | remote | local | ask – eine Richtung: copy | source
        "conflict": (raw.get("conflict") if raw.get("conflict") in
                     (("copy", "source") if raw.get("direction") in ("up", "down") else ("copy", "remote", "local", "ask"))
                     else "copy"),
        "trash_days": max(0, min(KEEP_FOREVER, _as_int(raw.get("trash_days"), 30))),
        "resend_missing": bool(raw.get("resend_missing", True)),
        # Ausnahme-Gruppen (None = Voreinstellung der Gruppen), .gitignore der Quelle übernehmen
        "exclude_groups": ([str(x) for x in raw["exclude_groups"] if str(x).strip()]
                           if isinstance(raw.get("exclude_groups"), list) else None),
        "use_gitignore": bool(raw.get("use_gitignore", True)),
        "trash_max_mb": max(0, _as_int(raw.get("trash_max_mb"), 2048)),
        "trash_skip_mb": max(0, _as_int(raw.get("trash_skip_mb"), 0)),
        "repeat_max": max(0, _as_int(raw.get("repeat_max"), 10)),
    }


def _norm_local(path: str) -> str:
    import os
    return os.path.normcase(os.path.normpath(os.path.abspath(path))).rstrip("\\/")


def _nested(a: str, b: str, sep: str) -> bool:
    """Gleich oder einer liegt im anderen."""
    return a == b or a.startswith(b + sep) or b.startswith(a + sep)


def sync_overlap(pair: dict[str, Any], others: list[dict[str, Any]],
                 profiles: dict[str, dict[str, Any]] | None = None) -> tuple[dict[str, Any], str] | None:
    """Überschneidet sich ``pair`` mit einem anderen Paar? Gleicher Ordner oder Ober-/Unterordner – auf dem PC
    oder auf demselben Server. Rückgabe: (anderes Paar, wo) oder None.

    Zwei Paare über denselben Ordner schreiben sich gegenseitig Dateien hin und her (11.12.: flache Kopien im
    Hub-Hauptverzeichnis). Deshalb wird so ein Paar nicht gespeichert."""
    import os
    profiles = profiles or {}

    def server(p):
        prof = profiles.get(p.get("profile"), {})
        host = clean_host(prof.get("host", ""))[0].lower() if prof.get("host") else ""
        return host or f"profil:{p.get('profile')}"

    def remote_dirs(p) -> list[tuple[str, str, bool]]:
        """[(Server, Ordner, wird nur gelesen)]"""
        out = [(server(p), p["remote"].rstrip("/") or "/", False)]
        if p.get("source_profile"):
            out.append((server({"profile": p["source_profile"]}), p["local"].rstrip("/") or "/", True))
        return out

    def is_backup(p) -> bool:
        return p.get("kind") == "backup"

    if pair.get("source_profile") and _hit(remote_dirs(pair)):
        return pair, tr("Server (Quelle und Ziel)")
    for o in others:
        if o.get("id") == pair.get("id"):
            continue
        # Eine Sicherung liest ihre Quelle nur – derselbe Ordner darf zugleich synchronisiert oder mehrfach
        # gesichert werden. Schreiben dürfen zwei Paare nie in denselben Ordner.
        if not pair.get("source_profile") and not o.get("source_profile") and not is_backup(pair) and \
                not is_backup(o) and _nested(_norm_local(pair["local"]), _norm_local(o["local"]), os.sep):
            return o, "PC"
        for a in remote_dirs(pair):
            for b in remote_dirs(o):
                if not (a[2] or b[2]) and a[0] == b[0] and _nested(a[1], b[1], "/"):
                    return o, "Server"
    return None


def _hit(dirs: list[tuple[str, str, bool]]) -> bool:
    return len(dirs) == 2 and dirs[0][0] == dirs[1][0] and _nested(dirs[0][1], dirs[1][1], "/")


def rename_profile_in_pairs(pairs: list[dict[str, Any]], old: str, new: str) -> int:
    """Profil umbenannt → die Sync-Paare ziehen mit (sonst warten sie für immer auf einen Server, den es nicht gibt)."""
    n = 0
    for p in pairs:
        for key in ("profile", "source_profile"):
            if p.get(key) == old:
                p[key] = new
                n += 1
    return n


def rename_profile_in_jumps(profiles: dict[str, dict[str, Any]], old: str, new: str) -> None:
    for p in profiles.values():
        if p.get("jump") == old:
            p["jump"] = new


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def effective_key_path(profile: dict[str, Any]) -> Path:
    raw = str(profile.get("ssh_key") or "").strip()
    return Path(raw).expanduser() if raw else paths.default_key_path()


class AppConfig:
    def __init__(self, data: dict[str, Any]):
        self.data = data
        self.frozen = False            # nach einem Import: nichts mehr schreiben, das Programm startet gleich neu
        self.repaired = ""             # gesetzt, wenn die Datei beschädigt war: Hinweis für den Benutzer

    # --- Laden / Speichern -------------------------------------------------
    @classmethod
    def load(cls) -> "AppConfig":
        path = paths.profiles_file()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                return cls(cls._normalize(raw))
            except (OSError, ValueError, AttributeError, TypeError):
                broken = path.with_name("profiles.defekt.json")
                try:
                    path.replace(broken)
                except OSError:
                    pass
                from . import configbackup
                saved = configbackup.newest()
                cfg = cls(cls._normalize(saved[0] if saved else cls._migrate_legacy()))
                if saved:
                    note = tr("Die Einstellungsdatei war beschädigt. Wiederhergestellt ist der Stand vom {0}.", saved[1])
                elif cfg.profiles:
                    note = tr("Die Einstellungsdatei war beschädigt und es gibt keine Kopie davon. Übernommen sind die Profile aus der alten "
                              "Datei von Version 5 – bitte prüfen.")
                else:
                    note = tr("Die Einstellungsdatei war beschädigt und es gibt keine Kopie davon – der Commander startet leer.")
                cfg.repaired = note + "\n\n" + tr("Die beschädigte Datei liegt noch hier: {0}", broken)
                cfg.save()
                return cfg
        cfg = cls(cls._normalize(cls._migrate_legacy()))
        cfg.save()
        return cfg

    @staticmethod
    def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
        profiles = {}
        for name, prof in (raw.get("profiles") or {}).items():
            if isinstance(prof, dict) and str(name).strip():
                profiles[str(name).strip()] = normalize_profile(prof)
        cmds = [n for n in (normalize_command(c) for c in raw.get("custom_commands", DEFAULT_CUSTOM_COMMANDS)) if n]
        active = raw.get("active_profile", "")
        if active not in profiles:
            active = next(iter(profiles), "")
        return {
            "version": CONFIG_VERSION,
            "active_profile": active,
            "profiles": profiles,
            "custom_commands": cmds,
            "terminal_font_size": _as_int(raw.get("terminal_font_size"), 11),
            "auto_refresh": bool(raw.get("auto_refresh", True)),
            "sync_pairs": [p for p in (normalize_sync_pair(x) for x in raw.get("sync_pairs") or []) if p],
            **{k: (raw[k] if isinstance(raw.get(k), type(v)) else v) for k, v in APP_DEFAULTS.items()},
        }

    @staticmethod
    def _migrate_legacy() -> dict[str, Any]:
        """Übernimmt Profile aus v5 (~/.vanguard_commander.json) – ohne das alte Daemon-Secret.

        Das alte Secret gehört zum Protokoll v4 und passt nicht zum neuen Daemon.
        Die alte Datei wird nicht verändert.
        """
        legacy = paths.legacy_config_file()
        if not legacy.exists():
            return {"profiles": {}, "custom_commands": DEFAULT_CUSTOM_COMMANDS}
        try:
            old = json.loads(legacy.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"profiles": {}, "custom_commands": DEFAULT_CUSTOM_COMMANDS}
        profiles = {}
        for name, p in (old.get("profiles") or {}).items():
            if not isinstance(p, dict):
                continue
            host = str(p.get("host", "")).strip()
            if host in ("", "127.0.0.1", "localhost") and not p.get("use_ssh_tunnel"):
                continue  # Vorlage ohne echten Server
            profiles[name] = new_profile(
                host=host,
                ssh_user=str(p.get("ssh_user", "")).strip(),
                ssh_key=str(p.get("ssh_key", "")).strip(),
                remote_workdir=str(p.get("remote_workdir", "")).strip(),
            )
        cmds = [
            {"name": c.get("name", ""), "cmd": c.get("cmd", ""), "root": False}
            for c in old.get("custom_commands", []) if isinstance(c, dict) and c.get("name") and c.get("cmd")
        ] or DEFAULT_CUSTOM_COMMANDS
        return {"profiles": profiles, "custom_commands": cmds, "active_profile": old.get("active_profile", "")}

    def save(self) -> None:
        if self.frozen:
            return
        data = json.dumps(self.data, indent=2, ensure_ascii=False).encode("utf-8")
        paths.write_private(paths.profiles_file(), data)
        from . import configbackup
        configbackup.daily()

    # --- Zugriff -------------------------------------------------------------
    @property
    def profiles(self) -> dict[str, dict[str, Any]]:
        return self.data["profiles"]

    @property
    def custom_commands(self) -> list[dict[str, Any]]:
        return self.data["custom_commands"]

    @property
    def active_profile(self) -> str:
        return self.data.get("active_profile", "")

    @active_profile.setter
    def active_profile(self, name: str) -> None:
        self.data["active_profile"] = name

    def profile(self, name: str) -> dict[str, Any]:
        return self.profiles.get(name, {})


def legacy_config_path() -> Path:
    return paths.legacy_config_file()
