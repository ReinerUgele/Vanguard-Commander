# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Reine Hilfsfunktionen ohne Qt: Server-Status auswerten, Docker-Compose-Befehle bauen, ANSI entfernen."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from datetime import datetime, timezone

from .i18n import tr

# ============================================================================ Server-Status
# Nur lesende Befehle, laufen auch ohne root. CPU-Last ergibt sich aus der Differenz zweier Abfragen.
STATUS_CMD = ("head -n1 /proc/stat; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo; "
              "df -P / | tail -n1; cat /proc/loadavg; nproc 2>/dev/null || echo 1")


def parse_status(out: str) -> dict:
    info: dict = {}
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "cpu" and len(parts) >= 5:
            vals = [int(x) for x in parts[1:] if x.isdigit()]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
            info["cpu_total"], info["cpu_idle"] = sum(vals[:8]), idle
        elif parts[0] == "MemTotal:":
            info["mem_total_kb"] = int(parts[1])
        elif parts[0] == "MemAvailable:":
            info["mem_avail_kb"] = int(parts[1])
        elif len(parts) >= 6 and parts[-1] == "/" and parts[4].endswith("%"):
            info["disk_size_kb"], info["disk_used_kb"] = int(parts[1]), int(parts[2])
            info["disk_pct"] = int(parts[4].rstrip("%"))
        elif len(parts) >= 5 and "/" in parts[3] and re.fullmatch(r"\d+\.\d+", parts[0]):
            info["load1"] = float(parts[0])
        elif len(parts) == 1 and parts[0].isdigit():
            info["ncpu"] = int(parts[0])
    return info


def cpu_percent(prev: dict | None, cur: dict) -> float | None:
    if not prev or "cpu_total" not in prev or "cpu_total" not in cur:
        return None
    dt = cur["cpu_total"] - prev["cpu_total"]
    di = cur["cpu_idle"] - prev["cpu_idle"]
    if dt <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (dt - di) / dt))


def level(pct: float, warn: float = 75, crit: float = 90) -> str:
    return "crit" if pct >= crit else ("warn" if pct >= warn else "ok")


# ============================================================================ Docker
# Auch auf NAS-Geräten und mit Snap liegt docker nicht immer im Suchpfad einer SSH-Sitzung
DOCKER_PATH = 'PATH="$PATH:/usr/local/bin:/usr/bin:/snap/bin:/var/packages/ContainerManager/target/usr/bin"; '
NO_DOCKER = "VCNODOCKER"
_L = "com.docker.compose."
_LABELS = (_L + "project", _L + "service", _L + "project.working_dir", _L + "project.config_files",
           _L + "project.environment_file")
DOCKER_PS_CMD = (DOCKER_PATH + f"command -v docker >/dev/null 2>&1 || {{ echo {NO_DOCKER}; exit 0; }}; "
                 "docker ps -a --format '{{json .}}" + "".join('\\t{{.Label "' + x + '"}}' for x in _LABELS) + "'")
DOCKER_STATS_CMD = DOCKER_PATH + "docker stats --no-stream --format '{{.Name}}\\t{{.CPUPerc}}\\t{{.MemUsage}}'"
DOCKER_DF_CMD = DOCKER_PATH + "docker system df"
DAEMON_CONTAINER = "vanguard-node"


def parse_docker_ps(out: str) -> list[dict]:
    """Ausgabe von DOCKER_PS_CMD → Container mit den Compose-Angaben als eigene Felder."""
    rows = []
    for line in out.splitlines():
        cut = line.split("\t")
        try:
            row = json.loads(cut[0])
        except ValueError:
            continue
        if not isinstance(row, dict) or not row.get("Names"):
            continue
        cut += [""] * (6 - len(cut))
        project, service, workdir, files, env = (x.strip() for x in cut[1:6])
        full = [f if f.startswith("/") else posixpath.join(workdir or "/", f)
                for f in (x.strip() for x in files.split(",")) if f]
        rows.append({"id": str(row.get("ID", "")), "name": str(row["Names"]).split(",")[0],
                     "image": str(row.get("Image", "")), "status": str(row.get("Status", "")),
                     "state": str(row.get("State", "")), "ports": short_ports(str(row.get("Ports", ""))),
                     "project": project, "service": service, "workdir": workdir, "files": full,
                     "env_files": [e if e.startswith("/") else posixpath.join(workdir or "/", e)
                                   for e in (x.strip() for x in env.split(",")) if e]})
    return rows


def short_ports(ports: str) -> str:
    """„0.0.0.0:80->80/tcp, [::]:80->80/tcp“ → „80→80/tcp“ (IPv4 und IPv6 nicht doppelt)."""
    seen: list[str] = []
    for part in (p.strip() for p in ports.split(",")):
        if not part:
            continue
        m = re.match(r"^(\[?[0-9a-fA-F:.*]*\]?):(\S+)->(\S+)$", part)
        if m:
            host = "" if m[1] in ("0.0.0.0", "[::]", "::", ":::", "") else m[1] + ":"
            part = f"{host}{m[2]}→{m[3]}"
        if part not in seen:
            seen.append(part)
    return ", ".join(seen)


def container_state(row: dict) -> tuple[str, str]:
    """(Klartext, Bewertung ok | warn | crit | off) – ein „Up“ allein heißt noch nicht, dass es dem Container gut geht."""
    st, text = row.get("state", "").lower(), row.get("status", "")
    low = text.lower()
    if st == "restarting" or low.startswith("restarting"):
        return tr("startet ständig neu – {0}", text), "crit"
    if "(unhealthy)" in low:
        return tr("läuft, meldet Fehler – {0}", text), "crit"
    if st == "paused" or "(paused)" in low:
        return tr("pausiert – {0}", text), "warn"
    if "health: starting" in low:
        return text, "warn"
    if st == "running" or low.startswith("up"):
        return text, "ok"
    m = re.match(r"exited \((\d+)\)", low)
    if m and m[1] not in ("0", "137", "143"):          # 137/143 = gestoppt (SIGKILL/SIGTERM), kein Fehler
        return tr("mit Fehler {0} beendet – {1}", m[1], text), "crit"
    if st == "dead":
        return text or "dead", "crit"
    return text or st, "off"


def parse_docker_stats(out: str) -> dict[str, tuple[str, str]]:
    res = {}
    for line in out.splitlines():
        cut = line.split("\t")
        if len(cut) == 3:
            res[cut[0]] = (cut[1].strip(), cut[2].split("/")[0].strip())
    return res


SECRET_KEY = re.compile(r"PASS|PWD|SECRET|TOKEN|KEY|CREDENTIAL|AUTH|DSN|DATABASE_URL|SALT", re.I)


def container_details(out: str, show_secrets: bool = False) -> list[tuple[str, list[tuple[str, str]]]]:
    """„docker inspect“ → das Wichtige in Abschnitten. Werte, die nach Passwort aussehen, sind verdeckt."""
    try:
        d = json.loads(out)[0]
    except (ValueError, IndexError, KeyError, TypeError):
        return []
    st, host, cfg = d.get("State") or {}, d.get("HostConfig") or {}, d.get("Config") or {}

    def when(x) -> str:
        x = str(x or "")
        if not x or x.startswith("0001"):
            return ""
        try:                                              # Docker liefert UTC → Ortszeit
            t = datetime.strptime(x[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            return t.astimezone().strftime(tr("%d.%m.%Y %H:%M:%S")) if x.endswith("Z") else x[:19].replace("T", " ")
        except (ValueError, OSError):
            return x[:19].replace("T", " ")

    pol = host.get("RestartPolicy") or {}
    names = {"no": tr("nein"), "": tr("nein"), "always": tr("immer"), "unless-stopped": tr("ja, außer von Hand gestoppt"),
             "on-failure": tr("nur bei Fehler")}
    general = [(tr("Zustand"), str(st.get("Status", ""))), (tr("Gestartet"), when(st.get("StartedAt"))),
               (tr("Beendet"), when(st.get("FinishedAt"))),
               (tr("Rückgabewert"), str(st.get("ExitCode", "")) + (tr(" (Speicher ausgegangen)") if st.get("OOMKilled") else "")),
               (tr("Neustarts bisher"), str(d.get("RestartCount", 0))), (tr("Fehler"), str(st.get("Error") or "")),
               (tr("Startet von selbst"), names.get(pol.get("Name", ""), str(pol.get("Name")))),
               ("Image", str(cfg.get("Image", ""))), (tr("Erstellt"), when(d.get("Created"))),
               (tr("Befehl"), " ".join([*(cfg.get("Entrypoint") or []), *(cfg.get("Cmd") or [])])),
               (tr("Speichergrenze"), f"{host['Memory'] // 1024 ** 2} MB" if host.get("Memory") else tr("keine")),
               (tr("Volle Rechte (privileged)"), tr("ja") if host.get("Privileged") else "")]
    health = st.get("Health") or {}
    if health:
        log = (health.get("Log") or [{}])[-1]
        general.insert(1, (tr("Gesundheitsprüfung"), f"{health.get('Status', '')} – {str(log.get('Output', '')).strip()[:300]}"))
    nets = [(n, ", ".join(x for x in ((v or {}).get("IPAddress"), (v or {}).get("GlobalIPv6Address")) if x) or "–")
            for n, v in ((d.get("NetworkSettings") or {}).get("Networks") or {}).items()]
    ports = [(k, ", ".join(sorted({f"{b.get('HostIp') or '*'}:{b.get('HostPort')}" for b in v or []})) or tr("nur intern"))
             for k, v in ((d.get("NetworkSettings") or {}).get("Ports") or {}).items()]
    mounts = [(m.get("Destination", ""), f"{m.get('Name') or m.get('Source', '')} ({m.get('Type', '')}"
               + ("" if m.get("RW", True) else tr(", nur lesen")) + ")") for m in d.get("Mounts") or []]
    env = []
    for e in cfg.get("Env") or []:
        k, _, val = e.partition("=")
        env.append((k, val if show_secrets or not SECRET_KEY.search(k) or not val else "••••••"))
    out_ = [(tr("Allgemein"), [(k, v) for k, v in general if v]), (tr("Netzwerke"), nets), ("Ports", ports),
            (tr("Ordner und Volumes"), mounts), (tr("Umgebungsvariablen"), env)]
    return [(t, r) for t, r in out_ if r]


# ============================================================================ Docker Compose
_DC = (DOCKER_PATH + 'if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi; ')

# {f} = Projekt und Dateien, {s} = einzelner Dienst (leer = alle)
COMPOSE_ACTIONS = {
    # Schlägt das Laden eines Images fehl (selbst gebaut, Registry gerade weg), werden die übrigen trotzdem aktualisiert
    "update": (tr("Aktualisieren"), "$DC {f} pull --ignore-pull-failures {s}; $DC {f} up -d {s}"),
    "up": (tr("Starten"), "$DC {f} up -d {s}"),
    "build": (tr("Neu bauen und starten"), "$DC {f} up -d --build {s}"),
    "stop": (tr("Stoppen"), "$DC {f} stop {s}"),
    "restart": (tr("Neustarten"), "$DC {f} restart {s}"),
    "down": (tr("Stoppen und entfernen"), "$DC {f} down"),
    "logs_f": ("Logs", "$DC {f} logs -f --tail 200 --no-color {s}"),
    "check": (tr("Datei prüfen"), tr("$DC {f} config -q && echo 'Die Compose-Datei ist in Ordnung.'")),
}
COMPOSE_WITHOUT_FILE = ("stop", "restart", "down", "logs_f")      # gehen auch, wenn die Compose-Datei fehlt


def compose_command(project: dict, action: str, service: str = "") -> str:
    """Befehl für ein Projekt. ``project``: name, files, workdir, env_files, running, missing.

    Bei schon laufenden Projekten gehen Name, Arbeitsordner und .env-Datei mit, mit denen sie gestartet wurden –
    sonst legt „up“ ein **zweites** Projekt neben dem laufenden an (docker compose -p anderer-name …)."""
    files = project.get("files") or []
    if action not in COMPOSE_ACTIONS:
        raise ValueError(tr("Unbekannte Compose-Aktion"))
    running, name = project.get("running"), project.get("name", "")
    if project.get("missing") or not files:
        if action not in COMPOSE_WITHOUT_FILE or not running:
            raise ValueError(tr("Die Compose-Datei dieses Projekts gibt es auf dem Server nicht (mehr)."))
        return (_DC + "cd / && " + COMPOSE_ACTIONS[action][1].format(f=f"-p {shlex.quote(name)}",
                                                                     s=shlex.quote(service) if service else "")).strip()
    folder = posixpath.dirname(files[0]) or "/"
    flags = []
    if running and name:
        flags.append(f"-p {shlex.quote(name)}")
        if project.get("workdir") and project["workdir"].rstrip("/") != folder.rstrip("/"):
            flags.append(f"--project-directory {shlex.quote(project['workdir'])}")
        default_env = posixpath.join(project.get("workdir") or folder, ".env")
        flags += [f"--env-file {shlex.quote(e)}" for e in project.get("env_files") or [] if e != default_env]
    flags += [f"-f {shlex.quote(f)}" for f in files]
    return (_DC + f"cd {shlex.quote(folder)} && {{ " +
            COMPOSE_ACTIONS[action][1].format(f=" ".join(flags), s=shlex.quote(service) if service else "").strip() + "; }")


COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")


def compose_scan_command(search_paths: list[str], known: list[str] | None = None) -> str:
    """Sucht Compose-Dateien in den Suchordnern und prüft, ob die schon bekannten (``known``) noch da sind."""
    paths = " ".join(shlex.quote(p) for p in search_paths if p.startswith("/")) or "/opt"
    names = " -o ".join(f"-name {n}" for n in COMPOSE_NAMES)
    check = "".join(f"[ -e {shlex.quote(f)} ] || echo {shlex.quote(f)}; " for f in known or [])
    return (f"echo '###MISSING'; {check}"
            f"echo '###FIND'; find {paths} -maxdepth 5 \\( -name node_modules -o -name .git -o -name proc \\) -prune "
            f"-o -type f \\( {names} \\) -print 2>/dev/null; true")


def parse_compose_scan(out: str) -> tuple[list[str], set[str]]:
    """→ (gefundene Dateien, fehlende Dateien)"""
    found: list[str] = []
    missing: set[str] = set()
    current = None
    for line in out.splitlines():
        line = line.rstrip("\r")
        if line.strip() in ("###MISSING", "###FIND"):
            current = line.strip()
        elif line.startswith("/"):
            if current == "###MISSING":
                missing.add(line)
            elif current == "###FIND" and line not in found:
                found.append(line)
    return found, missing


def compose_projects(containers: list[dict], found: list[str], manual: list[str], missing: set[str]) -> list[dict]:
    """Projekte aus den Containern (mit Namen und Ordner, wie sie gestartet wurden) + noch nicht gestartete Dateien."""
    projects: dict[str, dict] = {}
    for c in containers:
        if not c["project"]:
            continue
        p = projects.setdefault(c["project"], {"key": "p:" + c["project"], "name": c["project"], "files": [],
                                               "workdir": c["workdir"], "env_files": [], "running": True,
                                               "missing": False})
        p["files"] += [f for f in c["files"] if f not in p["files"]]
        p["env_files"] += [e for e in c["env_files"] if e not in p["env_files"]]
    used = set()
    for p in projects.values():
        used.update(p["files"])
        p["missing"] = not p["files"] or any(f in missing for f in p["files"])
    out = sorted(projects.values(), key=lambda p: p["name"].lower())
    idle = []
    for f in [*found, *manual]:
        if f in used:
            continue
        used.add(f)
        idle.append({"key": "f:" + f, "name": posixpath.basename(posixpath.dirname(f)) or "/", "files": [f],
                     "workdir": "", "env_files": [], "running": False, "missing": f in missing})
    return out + sorted(idle, key=lambda p: (p["name"].lower(), p["files"][0]))


# ============================================================================ Dienste (systemd)
NO_SYSTEMD = "VCNOSYSTEMD"
_UNIT_PROPS = ("Id,Description,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,MemoryCurrent,"
               "StateChangeTimestamp,NRestarts,Result")
UNIT_RE = re.compile(r"^[A-Za-z0-9:_.@\\-]+\.(service|timer|socket)$")
USER_ENV = 'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '


def services_command(user: bool = False, kind: str = "service") -> str:
    ctl = "systemctl --user" if user else "systemctl"
    env = USER_ENV if user else ""
    dirs = '"$HOME/.config/systemd/user" /etc/systemd/user' if user else "/etc/systemd/system"
    return (f"{env}command -v systemctl >/dev/null 2>&1 || {{ echo {NO_SYSTEMD}; exit 0; }}; export LC_ALL=C; "
            f"{ctl} show '*.{kind}' --all --no-pager -p {_UNIT_PROPS} || exit 1; "
            f"echo; echo '###FILES'; {ctl} list-unit-files --type={kind} --no-legend --no-pager 2>/dev/null; "
            f"echo '###OWN'; find {dirs} "
            f"-maxdepth 1 -type f -name '*.{kind}' 2>/dev/null; true")


def parse_services(out: str) -> list[dict]:
    """→ [{id, desc, active, sub, enabled, path, mem, since, restarts, result, own}]"""
    shown, _, files = out.partition("###FILES")
    files, _, own = files.partition("###OWN")
    own_files = {posixpath.basename(p.strip()): p.strip() for p in own.splitlines() if p.strip().startswith("/")}
    units: dict[str, dict] = {}
    for block in re.split(r"\n\s*\n", shown):
        d = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        uid = d.get("Id", "")
        if not UNIT_RE.match(uid) or d.get("LoadState") in ("not-found", "masked"):
            continue
        mem = d.get("MemoryCurrent", "")
        units[uid] = {"id": uid, "desc": d.get("Description", ""), "active": d.get("ActiveState", ""),
                      "sub": d.get("SubState", ""), "enabled": d.get("UnitFileState", ""),
                      "path": d.get("FragmentPath", ""), "mem": int(mem) if mem.isdigit() and int(mem) < 2 ** 60 else 0,
                      "since": d.get("StateChangeTimestamp", ""), "result": d.get("Result", ""),
                      "restarts": int(d["NRestarts"]) if d.get("NRestarts", "").isdigit() else 0}
    for line in files.splitlines():             # vorhandene, aber gerade nicht geladene Dienste
        cut = line.split()
        if len(cut) >= 2 and UNIT_RE.match(cut[0]) and cut[0] not in units and not cut[0].split(".")[0].endswith("@") \
                and cut[1] not in ("masked", "alias", "generated"):
            units[cut[0]] = {"id": cut[0], "desc": "", "active": "inactive", "sub": "dead", "enabled": cut[1],
                             "path": own_files.get(cut[0], ""), "mem": 0, "since": "", "result": "", "restarts": 0}
    for u in units.values():
        u["own"] = u["path"].startswith(("/etc/systemd/system/", "/etc/systemd/user/", "/usr/local/lib/systemd/")) or \
            "/.config/systemd/user/" in u["path"]
    return sorted(units.values(), key=lambda u: u["id"].lower())


def service_state(u: dict) -> tuple[str, str]:
    a, sub = u["active"], u["sub"]
    if a == "failed":
        return tr("fehlgeschlagen") + (f" ({u['result']})" if u["result"] not in ("", "success") else ""), "crit"
    if sub == "auto-restart":
        return tr("startet ständig neu"), "crit"
    if a == "active":
        return {"running": tr("läuft"), "exited": tr("erledigt"), "waiting": tr("wartet"), "listening": tr("lauscht")}.get(sub, sub), "ok"
    if a in ("activating", "deactivating", "reloading"):
        return {"activating": tr("startet …"), "deactivating": tr("stoppt …"), "reloading": tr("lädt neu …")}[a], "warn"
    return tr("aus"), "off"


ENABLED_TEXT = {"enabled": tr("ja"), "enabled-runtime": tr("ja (bis Neustart)"), "disabled": tr("nein"), "static": tr("bei Bedarf"),
                "indirect": tr("bei Bedarf"), "generated": tr("erzeugt"), "transient": tr("vorübergehend"), "": ""}
# Ohne diese Dienste kommst du nicht mehr auf den Server
CRITICAL_UNITS = ("ssh.service", "sshd.service", "dropbear.service", "networking.service", "NetworkManager.service",
                  "systemd-networkd.service", "systemd-logind.service", "dbus.service", "wpa_supplicant.service")


def service_command(unit: str, verb: str, user: bool = False) -> str:
    if not UNIT_RE.match(unit) or verb not in ("start", "stop", "restart", "enable", "disable", "status", "reset-failed"):
        raise ValueError(tr("Unbekannter Dienst oder unbekannte Aktion"))
    base = (USER_ENV + "systemctl --user") if user else "systemctl"
    return f"{base} {verb} --no-pager -- {shlex.quote(unit)}"


def service_log_command(unit: str, user: bool = False, lines: int = 200) -> str:
    if not UNIT_RE.match(unit):
        raise ValueError(tr("Unbekannter Dienst"))
    if user:
        return f"{USER_ENV}journalctl --user-unit {shlex.quote(unit)} -n {int(lines)} -f --no-pager"
    return f"journalctl -u {shlex.quote(unit)} -n {int(lines)} -f --no-pager"


# ============================================================================ Text
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r(?!\n)")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)
