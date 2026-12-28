# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Datenbanken auf dem Server sauber sichern (Dump statt Dateikopie) – baut die Befehle und wertet die Suche aus.

Passwörter fasst der Commander nie an: Für Container liest sie der Dump-Befehl erst im Container aus dessen eigenen
Umgebungsvariablen (auch aus ``*_FILE``-Secrets). Bei direkt installierten Datenbanken meldet sich root ohne Passwort an.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import shlex

from .i18n import tr
from .protocol import write_problem
from .serverinfo import DOCKER_PATH

KINDS = {"postgres": "PostgreSQL", "mysql": "MySQL / MariaDB", "mongo": "MongoDB", "sqlite": "SQLite"}
ENDS = {"postgres": ".sql.gz", "mysql": ".sql.gz", "mongo": ".archive.gz", "sqlite": ".sqlite.gz"}
SQLITE_EXT = (".db", ".sqlite", ".sqlite3", ".db3")

FIND_CMD = (DOCKER_PATH + "docker ps --format '{{.Names}}\\t{{.Image}}\\t{{.Ports}}' 2>/dev/null | sed 's/^/C\\t/'; "
            "command -v pg_dumpall >/dev/null && id postgres >/dev/null 2>&1 && pgrep -x 'postgres|postmaster' >/dev/null "
            "&& printf 'N\\tpostgres\\n'; "
            "{ command -v mysqldump || command -v mariadb-dump; } >/dev/null && pgrep -x 'mysqld|mariadbd' >/dev/null "
            "&& printf 'N\\tmysql\\n'; true")


def kind_of(image: str, ports: str = "") -> str:
    name = image.rsplit("/", 1)[-1].split("@")[0].split(":")[0].lower()
    if any(x in name for x in ("exporter", "admin", "backup", "express", "bouncer")):
        return ""
    if re.search(r"postgres|postgis|timescale|pgvector", name):
        return "postgres"
    if re.search(r"mysql|mariadb|percona", name):
        return "mysql"
    if name.startswith("mongo"):
        return "mongo"
    m = re.search(r"\b(5432|3306|27017)/tcp", ports)
    return {"5432": "postgres", "3306": "mysql", "27017": "mongo"}[m[1]] if m else ""


def parse_found(out: str) -> list[dict]:
    """[{kind, container, name}] – container leer = direkt auf dem Server installiert"""
    res, native = [], set()
    for line in out.splitlines():
        cut = line.split("\t")
        if cut[0] == "C" and len(cut) >= 3:
            k = kind_of(cut[2], cut[3] if len(cut) > 3 else "")
            if k:
                res.append({"kind": k, "container": cut[1], "name": cut[1]})
        elif cut[0] == "N" and len(cut) == 2:
            native.add(cut[1])
    # Container-Prozesse sieht pgrep auf dem Server auch; „direkt installiert“ zählt nur mit den Werkzeugen dazu
    return res + [{"kind": k, "container": "", "name": tr("{0} (direkt installiert)", KINDS[k])} for k in sorted(native)]


def is_sqlite(name: str) -> bool:
    return name.lower().endswith(SQLITE_EXT)


# Läuft im Container. Variablen heißen je nach Image anders; X_FILE zeigt auf eine Datei mit dem Wert.
_PW = ('v() {{ for n in "$@"; do eval "x=\\${{$n:-}}; f=\\${{${{n}}_FILE:-}}"; [ -n "$x" ] && {{ printf %s "$x"; return; }}; '
       '[ -n "$f" ] && [ -r "$f" ] && {{ cat "$f"; return; }}; done; }}; ').replace("{{", "{").replace("}}", "}")
_IN = {
    "postgres": _PW + 'u=$(v POSTGRES_USER POSTGRESQL_USERNAME); export PGPASSWORD="$(v POSTGRES_PASSWORD POSTGRESQL_PASSWORD)"; '
                      'exec pg_dumpall -U "${u:-postgres}" --clean --if-exists',
    "mysql": _PW + 'd=$(command -v mariadb-dump || command -v mysqldump); p=$(v MYSQL_ROOT_PASSWORD MARIADB_ROOT_PASSWORD); '
                   'export MYSQL_PWD="$p"; exec "$d" -uroot --all-databases --single-transaction --quick --routines --events '
                   '--triggers',
    "mongo": _PW + 'u=$(v MONGO_INITDB_ROOT_USERNAME); p=$(v MONGO_INITDB_ROOT_PASSWORD); if [ -n "$u" ]; then '
                   'printf "password: %s\\n" "$p" > /tmp/.vcm && chmod 600 /tmp/.vcm; mongodump --archive -u "$u" '
                   '--authenticationDatabase admin --config /tmp/.vcm; r=$?; rm -f /tmp/.vcm; exit $r; else exec mongodump --archive; fi',
}
_NATIVE = {
    "postgres": "cd /; if [ $(id -u) = 0 ]; then runuser -u postgres -- pg_dumpall --clean --if-exists; else pg_dumpall --clean --if-exists; fi",
    "mysql": "d=$(command -v mariadb-dump || command -v mysqldump); \"$d\" --all-databases --single-transaction --quick --routines "
             "--events --triggers",
}
_SQLITE = ("import sqlite3,sys\n"
           "s=sqlite3.connect('file:'+__import__('urllib.parse',fromlist=['x']).quote(sys.argv[1])+'?mode=ro',uri=True,timeout=30)\n"
           "d=sqlite3.connect(sys.argv[2])\ns.backup(d)\nr=d.execute('PRAGMA integrity_check').fetchone()[0]\nd.close()\n"
           "sys.exit(0 if r=='ok' else 'integrity_check: '+r)")


def base_name(db: dict) -> str:
    raw = db["container"] or (posixpath.basename(db["path"]) if db["kind"] == "sqlite" else db["kind"])
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._") or db["kind"]
    if db["kind"] == "sqlite":              # zwei gleichnamige Dateien aus verschiedenen Ordnern auseinanderhalten
        name += "-" + hashlib.sha256(db["path"].encode("utf-8", "surrogateescape")).hexdigest()[:4]
    return name


def dump_script(db: dict, folder: str, keep: int = 0) -> str:
    """bash-Befehl: Dump in eine Zwischendatei, prüfen, umbenennen. ``keep`` > 0: nur die neuesten n Dumps behalten.

    Ein fehlgeschlagener Dump hinterlässt nie eine Datei, die wie eine gute Sicherung aussieht, und löscht keine alten."""
    if not folder.startswith("/"):
        raise ValueError(tr("Der Zielordner muss mit / beginnen."))
    if why := write_problem(folder.rstrip("/") + "/x"):
        raise ValueError(why)
    name, end = base_name(db), ENDS[db["kind"]]
    q = shlex.quote
    if db["kind"] == "sqlite":
        src = (f"python3 -c {q(_SQLITE)} {q(db['path'])} \"$t.db\" && gzip -c \"$t.db\"")
    elif db["container"]:
        src = DOCKER_PATH + f"docker exec {q(db['container'])} sh -c {q(_IN[db['kind']])} | gzip -c"
    else:
        src = f"{{ {_NATIVE[db['kind']]}; }} | gzip -c"
    lines = ["set -euo pipefail", "umask 077", f"d={q(folder.rstrip('/') or '/')}; n={q(name)}", 'mkdir -p -- "$d"',
             f'o="$d/$n-$(date +%Y-%m-%d_%H%M%S){end}"; t="$o.vc-teil"', 'trap \'rm -f -- "$t" "$t.db" "$t.db-journal"\' EXIT',
             f"( {src} ) > \"$t\"", 'gzip -t -- "$t"', '[ "$(gzip -dc -- "$t" | head -c 200 | wc -c)" -ge 100 ]' if db["kind"] != "sqlite" else "true",
             'mv -- "$t" "$o"', 'ls -lh -- "$o"']
    if keep > 0:
        lines.append(f'ls -1 -- "$d"/"$n"-????-??-??_??????{end} | sort -r | tail -n +{int(keep) + 1} | while IFS= read -r x; '
                     'do rm -f -- "$x"; done')
    return "\n".join(lines)


def dump_command(db: dict, folder: str, keep: int = 0) -> str:
    return "bash -c " + shlex.quote(dump_script(db, folder, keep))


def script_path(db: dict) -> str:
    return f"/usr/local/sbin/vanguard-dump-{base_name(db)}"


def install_command(db: dict, folder: str, keep: int) -> str:
    """Den Dump als kleines Skript ablegen, das cron starten kann."""
    text = "#!/bin/bash\n# " + tr("Angelegt vom Vanguard Commander (Datenbank-Sicherung)") + "\n" + dump_script(db, folder, keep) + "\n"
    p = shlex.quote(script_path(db))
    return f"umask 077; printf %s {shlex.quote(text)} > {p}.neu && chmod 700 {p}.neu && mv -f {p}.neu {p} && echo VCOK"


def restore_hint(db: dict, file: str = "DATEI") -> str:
    c, f = shlex.quote(db["container"]), shlex.quote(file) if file != "DATEI" else tr("DATEI")
    if db["kind"] == "sqlite":
        return f"gunzip -c {f} > neu.sqlite"
    run = {"postgres": 'psql -U "${POSTGRES_USER:-postgres}" -d postgres',
           "mysql": 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD$MARIADB_ROOT_PASSWORD" "$(command -v mariadb || command -v mysql)" -uroot',
           "mongo": "mongorestore --archive"}[db["kind"]]
    if not db["container"]:
        return f"gunzip -c {f} | " + ("sudo -u postgres psql -d postgres" if db["kind"] == "postgres" else "sudo mysql")
    return f"gunzip -c {f} | docker exec -i {c} sh -c {shlex.quote(run)}"
