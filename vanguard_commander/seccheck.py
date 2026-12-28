# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Sicherheits-Check eines Servers: liest nur, ändert nichts. Auswertung getrennt vom Befehl, damit sie sich testen lässt."""

from __future__ import annotations

import re
import time

from .i18n import tr
from .serverinfo import DOCKER_PATH

CHECK_CMD = (
    "s() { echo \"VCSEC $1\"; }; "
    "s root; id -u; "
    "s sshd; (sshd -T || /usr/sbin/sshd -T) 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|permitemptypasswords|"
    "kbdinteractiveauthentication|port|maxauthtries) '; "
    "s listen; ss -Htulpn 2>/dev/null || netstat -tulpn 2>/dev/null | tail -n +3; "
    "s docker; " + DOCKER_PATH + "docker ps --format '{{.Names}}\\t{{.Ports}}' 2>/dev/null; "
    "s ufw; LC_ALL=C ufw status 2>/dev/null | head -n1; (nft list ruleset 2>/dev/null || iptables -S 2>/dev/null) | "
    "grep -Eci 'hook input.*policy drop|^-P INPUT DROP|firewalld'; systemctl is-active firewalld 2>/dev/null; "
    "s fail2ban; systemctl is-active fail2ban crowdsec sshguard 2>/dev/null; "
    "s updates; if command -v apt-get >/dev/null; then echo apt; LC_ALL=C apt-get -s -o Debug::NoLocking=true upgrade 2>/dev/null | grep '^Inst '; "
    "echo VCAGE $(( $(date +%s) - $(stat -c %Y /var/lib/apt/periodic/update-success-stamp /var/lib/apt/lists 2>/dev/null | sort -n | tail -n1 || echo 0) )); "
    "elif command -v dnf >/dev/null; then echo dnf; dnf -q check-update --security 2>/dev/null | grep -c '\\.'; fi; "
    "s auto; systemctl is-enabled unattended-upgrades dnf-automatic.timer 2>/dev/null; "
    "s reboot; [ -f /var/run/reboot-required ] && echo ja; "
    "s users; awk -F: '$3==0 {print $1}' /etc/passwd; echo --; awk -F: '$2==\"\" {print $1}' /etc/shadow 2>/dev/null; "
    "s certs; n=$(date +%s); for f in $(find /etc/letsencrypt/live /etc/ssl/private /opt /srv /var/lib/docker/volumes -maxdepth 9 "
    "\\( -name fullchain.pem -o -path '*/certificates/*' -name '*.crt' \\) 2>/dev/null | head -n 60); do "
    "e=$(openssl x509 -enddate -noout -in \"$f\" 2>/dev/null | cut -d= -f2); [ -n \"$e\" ] && "
    "printf '%s\\t%s\\n' $(( ($(date -d \"$e\" +%s) - n) / 86400 )) \"$f\"; done; "
    "s os; . /etc/os-release 2>/dev/null; echo \"$PRETTY_NAME\"; echo \"$SUPPORT_END\"; s end")

# Dienste, die praktisch nie offen im Netz stehen sollten
RISKY = {2375: "Docker-API", 3306: "MySQL/MariaDB", 5432: "PostgreSQL", 6379: "Redis", 27017: "MongoDB", 9200: "Elasticsearch",
         11211: "Memcached", 5900: "VNC", 23: "Telnet", 21: "FTP", 111: "rpcbind", 2049: "NFS", 5984: "CouchDB", 1433: "MSSQL",
         11434: "Ollama", 9000: "Portainer/PHP-FPM", 445: "SMB", 139: "SMB", 3389: "RDP", 8086: "InfluxDB"}
_ORDER = {"crit": 0, "warn": 1, "info": 2, "ok": 3}


def _sections(out: str) -> dict[str, list[str]]:
    res: dict[str, list[str]] = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("VCSEC "):
            cur = res.setdefault(line[6:].strip(), [])
        elif cur is not None and line.strip():
            cur.append(line.rstrip())
    return res


def is_public(addr: str) -> bool:
    """Lauscht der Dienst auf einer Adresse, die andere Rechner erreichen können?"""
    a = addr.strip("[]").split("%")[0].lower()
    return not (a.startswith("127.") or a in ("::1", "localhost") or a.startswith("::ffff:127."))


def listeners(lines: list[str]) -> list[tuple[int, str, str, str]]:
    """[(Port, tcp|udp, Adresse, Programm)] – nur, was von außen erreichbar sein kann."""
    found = {}
    for line in lines:
        cut = line.split()
        if not cut or not cut[0].lower().startswith(("tcp", "udp")):
            continue
        ends = [x for x in cut[1:] if re.search(r":\d+$", x)]
        if not ends:
            continue
        addr, port = ends[0].rsplit(":", 1)
        if not is_public(addr):
            continue
        m = re.search(r'\(\("([^"]+)"', line) or re.search(r"\d+/(\S+)\s*$", line)
        found.setdefault((int(port), cut[0][:3].lower()), (addr, m[1] if m else ""))
    return [(p, proto, a, prog) for (p, proto), (a, prog) in sorted(found.items())]


def evaluate(out: str) -> list[dict]:
    """[{level: crit|warn|info|ok, title, detail, fix}] – Wichtiges zuerst."""
    s = _sections(out)
    if "end" not in s:
        return [{"level": "warn", "title": tr("Der Check wurde nicht fertig"), "detail": out[-400:].strip(), "fix": ""}]
    res: list[dict] = []

    def add(level, title, detail="", fix=""):
        res.append({"level": level, "title": title, "detail": detail, "fix": fix})

    root = (s.get("root") or ["1"])[0].strip() == "0"
    if not root:
        add("info", tr("Ohne root geprüft"), tr("Einige Prüfungen (SSH-Einstellungen, Firewall, Zertifikate) brauchen root und fehlen."))

    ssh = {k.lower(): v.lower() for k, _, v in (x.partition(" ") for x in s.get("sshd", []))}
    if ssh:
        pw = ssh.get("passwordauthentication") == "yes" or ssh.get("kbdinteractiveauthentication") == "yes"
        rootlogin = ssh.get("permitrootlogin", "")
        if ssh.get("permitemptypasswords") == "yes":
            add("crit", tr("SSH erlaubt leere Passwörter"), "", "PermitEmptyPasswords no")
        if pw and rootlogin == "yes":
            add("crit", tr("root darf sich per SSH mit Passwort anmelden"), tr("Genau das probieren automatische Angriffe ständig durch."),
                "PermitRootLogin prohibit-password")
        if pw:
            add("warn", tr("SSH-Anmeldung mit Passwort ist erlaubt"),
                tr("Sicherer ist nur der Schlüssel. Vorher unbedingt prüfen, dass die Anmeldung mit Schlüssel klappt."),
                "PasswordAuthentication no")
        else:
            add("ok", tr("SSH nur mit Schlüssel"))
        if not pw and rootlogin == "yes":
            add("info", tr("root darf sich per SSH direkt anmelden (nur mit Schlüssel)"))
    elif root:
        add("info", tr("SSH-Einstellungen nicht lesbar"), tr("sshd -T hat nichts geliefert (z. B. auf NAS-Geräten)."))

    fw = " ".join(s.get("ufw", [])).lower()
    fw_on = "status: active" in fw or any(x.strip() not in ("0", "inactive", "unknown") and "status" not in x.lower() for x in s.get("ufw", []))
    if fw_on:
        add("ok", tr("Eine Firewall ist aktiv"))
    elif root:
        add("warn", tr("Keine aktive Firewall gefunden"), tr("Hinter einem Router im Heimnetz ist das weniger schlimm als auf einem Server im Internet."),
            tr("Reiter „🔥 Firewall“ – vorher Port 22 (SSH) erlauben"))

    pub = listeners(s.get("listen", []))
    docker = {int(p) for line in s.get("docker", []) for p in re.findall(r"(?:0\.0\.0\.0|\[::\]|::):(\d+)->", line)}
    for port, proto, addr, prog in pub:
        if port in RISKY and (proto == "tcp" or port in (111, 2049)):
            names = [line.split("\t")[0] for line in s.get("docker", []) if re.search(rf":{port}->", line)]
            who = names[0] if names else prog
            crit = port in (2375, 23) or (port in docker and fw_on)
            add("crit" if crit else "warn", tr("{0} ist im Netz erreichbar (Port {1})", RISKY[port], port),
                (tr("Programm: {0}. ", who) if who else "") +
                (tr("Achtung: Docker öffnet Ports an ufw vorbei – die Firewall schützt hier nicht.") if port in docker else ""),
                tr("In der Compose-Datei „127.0.0.1:{0}:{0}“ statt „{0}:{0}“ schreiben", port) if port in docker else
                tr("Nur auf 127.0.0.1 lauschen lassen oder den Port in der Firewall sperren"))
    if pub:
        add("info", tr("{0} Port(s) nehmen Verbindungen von außen an", len({p for p, *_ in pub})),
            ", ".join(f"{p}/{proto}" + (f" ({prog})" if prog else "") for p, proto, _a, prog in pub[:40]))

    guards = s.get("fail2ban", [])
    if any(x.strip() == "active" for x in guards):
        add("ok", tr("Schutz gegen Passwort-Raten läuft (fail2ban o. ä.)"))
    elif ssh and (ssh.get("passwordauthentication") == "yes"):
        add("warn", tr("Kein Schutz gegen Passwort-Raten"), tr("Bei erlaubter Passwort-Anmeldung sperrt fail2ban Angreifer aus."), "apt install fail2ban")

    up = s.get("updates", [])
    if up and up[0] == "apt":
        inst = [x for x in up if x.startswith("Inst ")]
        sec = [x for x in inst if re.search(r"security", x, re.I)]
        age = next((int(x.split()[1]) for x in up if re.fullmatch(r"VCAGE -?\d+", x)), 0)
        if sec:
            add("crit", tr("{0} Sicherheitsupdate(s) fehlen", len(sec)), ", ".join(x.split()[1] for x in sec[:25]), "apt update && apt upgrade")
        elif inst:
            add("info", tr("{0} normale Updates verfügbar", len(inst)), ", ".join(x.split()[1] for x in inst[:25]), "apt upgrade")
        elif 0 <= age < 8 * 86400:
            add("ok", tr("Alle Pakete sind aktuell"))
        if age >= 8 * 86400 and age < 10 * 365 * 86400:
            add("warn", tr("Seit {0} Tagen wurde nicht nach Updates gesehen", age // 86400), "", "apt update")
    elif up and up[0] == "dnf" and len(up) > 1 and up[1].isdigit():
        n = int(up[1])
        add("crit" if n else "ok", tr("{0} Sicherheitsupdate(s) fehlen", n) if n else tr("Alle Pakete sind aktuell"), "", "dnf upgrade --security" if n else "")
    if up:
        if any(x.strip() == "enabled" for x in s.get("auto", [])):
            add("ok", tr("Sicherheitsupdates werden automatisch eingespielt"))
        else:
            add("info", tr("Sicherheitsupdates kommen nicht automatisch"), "", "apt install unattended-upgrades" if up[0] == "apt" else "")
    if s.get("reboot"):
        add("warn", tr("Neustart nötig"), tr("Ein Update (meist der Kernel) wirkt erst nach einem Neustart."), "reboot")

    users = s.get("users", [])
    cut = users.index("--") if "--" in users else len(users)
    extra = [u for u in users[:cut] if u != "root"]
    if extra:
        add("crit", tr("Weitere Konten mit root-Rechten (UID 0): {0}", ", ".join(extra)), tr("Auf NAS-Geräten kann das normal sein, sonst nicht."))
    empty = users[cut + 1:]
    if empty:
        add("crit", tr("Konten ohne Passwort: {0}", ", ".join(empty)), "", tr("passwd BENUTZER oder das Konto sperren: passwd -l BENUTZER"))

    seen = set()
    for line in s.get("certs", []):
        days, _, path = line.partition("\t")
        m = re.fullmatch(r"-?\d+", days)
        name = path.rsplit("/", 2)[-2] if path.endswith("fullchain.pem") else path.rsplit("/", 1)[-1].removesuffix(".crt")
        if not m or name in seen:
            continue
        seen.add(name)
        d = int(days)
        if d < 0:
            add("crit", tr("Zertifikat abgelaufen: {0}", name), tr("vor {0} Tag(en) – {1}", -d, path))
        elif d < 21:
            add("warn", tr("Zertifikat läuft bald ab: {0}", name), tr("in {0} Tag(en) – {1}", d, path),
                tr("Normalerweise erneuert es sich 30 Tage vorher von selbst – bitte nachsehen, warum nicht."))
    if seen and not any(r["title"].startswith((tr("Zertifikat abgelaufen: {0}", ""), tr("Zertifikat läuft bald ab: {0}", ""))) for r in res):
        add("ok", tr("{0} Zertifikat(e) gültig", len(seen)))

    osinfo = s.get("os", [])
    if len(osinfo) > 1 and re.fullmatch(r"\d{4}-\d\d-\d\d", osinfo[1]) and osinfo[1] < time.strftime("%Y-%m-%d"):
        add("crit", tr("{0} bekommt seit {1} keine Updates mehr", osinfo[0], osinfo[1]), "", tr("Auf eine neuere Version umsteigen"))
    res.sort(key=lambda r: _ORDER[r["level"]])
    return res


def as_text(server: str, items: list[dict]) -> str:
    """Bericht zum Kopieren."""
    mark = {"crit": "🔴", "warn": "🟡", "info": "ℹ️", "ok": "🟢"}
    out = [tr("Sicherheits-Check {0}", server), ""]
    for r in items:
        out.append(f"{mark[r['level']]} {r['title']}")
        out += [f"    {x}" for x in (r["detail"], f"→ {r['fix']}" if r["fix"] else "") if x]
    return "\n".join(out)
