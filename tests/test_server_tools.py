# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Cronjobs, Archive, Rechte, Datenbank-Dumps, Sicherheits-Check, Überwachung und Verlauf."""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault("VANGUARD_LANG", "de")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vanguard_commander import archive, cron, dbdump, monitor, seccheck  # noqa: E402
from vanguard_commander.history import History, forecast  # noqa: E402

LINUX = sys.platform.startswith("linux") and shutil.which("bash")


def sh(cmd: str, **kw):
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, **kw)


class Cron(unittest.TestCase):
    OUT = ("VCCRON user root\n# Kommentar\nMAILTO=x\n30 3 * * * /usr/bin/a --x\n#VC-AUS# 0 5 * * 1 b c\n@reboot d\nkein job\n\n"
           "VCCRON file /etc/cron.d/x\n17 * * * * www-data e f\n\nVCCRON user leer\n\n")

    def test_parse(self):
        root, file, empty = cron.parse(self.OUT)
        self.assertEqual([(j["schedule"], j["command"], j["on"]) for j in root["jobs"]],
                         [("30 3 * * *", "/usr/bin/a --x", True), ("0 5 * * 1", "b c", False), ("@reboot", "d", True)])
        self.assertEqual((file["jobs"][0]["user"], file["jobs"][0]["command"]), ("www-data", "e f"))
        self.assertEqual((empty["lines"], empty["jobs"]), ([], []))

    def test_change_touches_one_line_only(self):
        t = cron.parse(self.OUT)[0]
        j = t["jobs"][0]
        off = cron.change(t, j["line"], cron.job_line(j["schedule"], j["command"], False))
        self.assertEqual(off, t["lines"][:2] + ["#VC-AUS# 30 3 * * * /usr/bin/a --x"] + t["lines"][3:])
        self.assertEqual(cron.change(t, j["line"], None), t["lines"][:2] + t["lines"][3:])
        self.assertEqual(cron.change(t, None, "neu"), t["lines"] + ["neu"])

    def test_next_run(self):
        now = datetime(2026, 12, 27, 22, 40)                     # ein Sonntag
        for s, want in (("30 3 * * *", (2026, 12, 28, 3, 30)), ("*/15 * * * *", (2026, 12, 27, 22, 45)), ("0 0 29 2 *", (2028, 2, 29, 0, 0)),
                        ("0 9 1 * 1", (2026, 12, 28, 9, 0)), ("0 4 * * 7", (2027, 1, 3, 4, 0)), ("5 0 * JAN mon-fri", (2027, 1, 1, 0, 5)),
                        ("40 22 * * *", (2026, 12, 28, 22, 40)), ("@monthly", (2027, 1, 1, 0, 0))):
            self.assertEqual(cron.next_run(s, now), datetime(*want), s)
        self.assertIsNone(cron.next_run("@reboot", now))
        self.assertIsNone(cron.next_run("0 0 31 2 *", now))

    def test_problems(self):
        for s in ("61 * * * *", "* * * *", "a b c d e", "*/0 * * * *", "5-1 * * * *"):
            self.assertTrue(cron.problem(s, "x"), s)
        self.assertTrue(cron.problem("* * * * *", "date +%F"))
        self.assertFalse(cron.problem("* * * * *", "date +\\%F"))
        self.assertTrue(cron.problem("* * * * *", "a\nb"))
        self.assertEqual(cron.explain("15 7 * * 1-5"), "montags bis freitags um 07:15")

    @unittest.skipUnless(LINUX, "braucht bash")
    def test_write_refuses_a_changed_crontab(self):
        """Mit nachgebautem crontab: geschrieben wird nur, wenn sich seit dem Lesen nichts geändert hat."""
        d = Path(tempfile.mkdtemp())
        (d / "crontab").write_text('#!/bin/bash\nf="$TAB"\n[ "$1" = -u ] && shift 2\nif [ "$1" = -l ]; then cat "$f"; else cat > "$f"; fi\n')
        os.chmod(d / "crontab", 0o755)
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "TAB": str(d / "tab")}
        for start in ("a b\n1 2 * * * ä 'q\"\n", "ohne ende", ""):
            (d / "tab").write_text(start, encoding="utf-8")
            t = cron.parse("VCCRON user u\n" + (start if start.endswith("\n") or not start else start + "\n") + ("\n" if start.endswith("\n") or not start else ""))[0]
            r = sh(cron.write_command(t, cron.change(t, None, "0 1 * * * neu")), env=env)
            self.assertIn("VCOK", r.stdout, (start, r.stderr))
            self.assertEqual((d / "tab").read_text(encoding="utf-8").splitlines(), start.splitlines() + ["0 1 * * * neu"])
            r = sh(cron.write_command(t, ["weg"]), env=env)
            self.assertIn("VCCHANGED", r.stdout)
            self.assertIn("neu", (d / "tab").read_text(encoding="utf-8"))


class Archive(unittest.TestCase):
    @unittest.skipUnless(LINUX, "braucht bash")
    def test_pack_and_unpack(self):
        w = Path(tempfile.mkdtemp()) / "ordner mit ' leer"
        (w / "a b").mkdir(parents=True)
        (w / "a b" / "-x\"y.txt").write_text("hallo")
        (w / "-datei").write_text("z")
        for fmt, need in (("tar.gz", "gzip"), ("tar.xz", "xz"), ("tar", "tar"), ("zip", "zip")):
            if not shutil.which(need) or fmt == "zip" and not shutil.which("unzip"):
                continue
            t, out = f"{w}/Mein Archiv.{fmt}", f"{w}/aus {fmt}"
            r = sh(archive.pack_command(str(w), ["a b", "-datei"], t, fmt))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotEqual(sh(archive.pack_command(str(w), ["-datei"], t, fmt)).returncode, 0)     # nie überschreiben
            self.assertEqual(sh(archive.unpack_command(t, out)).returncode, 0)
            self.assertEqual((Path(out) / "a b" / "-x\"y.txt").read_text(), "hallo")
            self.assertNotEqual(sh(archive.unpack_command(t, out)).returncode, 0)
        self.assertEqual([p.name for p in w.iterdir() if "teil" in p.name], [])
        self.assertNotEqual(sh(archive.pack_command(str(w), ["gibt es nicht"], f"{w}/x.tar", "tar")).returncode, 0)
        self.assertFalse((w / "x.tar").exists())

    def test_modes(self):
        for text, want in (("-rwxr-sr-t", 0o3755), ("drwxr-xr-x", 0o755), ("-rwSr--r--", 0o4644), ("640", 0o640), ("murks", None)):
            self.assertEqual(archive.parse_mode(text), want)
        self.assertEqual([archive.dir_mode(m) for m in (0o644, 0o600, 0o640)], [0o755, 0o700, 0o750])

    def test_perm_command_is_guarded(self):
        for path, rec in (("/etc", True), ("/", True), ("/home/ich", True), ("/etc/shadow", False)):
            with self.assertRaises(ValueError):
                archive.perm_command([path], 0o777, "", "", rec)
        with self.assertRaises(ValueError):
            archive.perm_command(["/srv/x/y"], None, "root; rm -rf /", "", False)
        self.assertEqual(archive.perm_command(["/srv/x/y"], None, "", "", False), "")

    @unittest.skipUnless(LINUX, "braucht bash")
    def test_recursive_does_not_follow_links_or_make_files_executable(self):
        w = Path(tempfile.mkdtemp()).resolve()
        (w / "p" / "u").mkdir(parents=True)
        (w / "p" / "u" / "f").write_text("x")
        (w / "fremd").write_text("x")
        os.chmod(w / "fremd", 0o600)
        os.symlink(w / "fremd", w / "p" / "link")
        self.assertEqual(sh(archive.perm_command([str(w / "p")], 0o644, "", "", True)).returncode, 0)
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in (w / "p", w / "p" / "u", w / "p" / "u" / "f", w / "fremd")],
                         ["0o755", "0o755", "0o644", "0o600"])


class Dumps(unittest.TestCase):
    def test_find(self):
        out = ("C\tdb1\tpostgres:16\t5432/tcp\nC\tx\tghcr.io/a/pgvector:1\t\nC\tm\tmariadb@sha256:ab\t3306/tcp\nC\tpma\tphpmyadmin:5\t80/tcp\n"
               "C\texp\tprom/mysqld-exporter\t\nC\teigen\tmeins:1\t0.0.0.0:27017->27017/tcp\nC\tweb\tnginx\t80/tcp\nN\tmysql\n")
        self.assertEqual([(d["kind"], d["container"]) for d in dbdump.parse_found(out)],
                         [("postgres", "db1"), ("postgres", "x"), ("mysql", "m"), ("mongo", "eigen"), ("mysql", "")])

    def test_target_folder_is_checked(self):
        db = {"kind": "sqlite", "container": "", "path": "/srv/a.db", "name": "a"}
        for folder in ("relativ", "/etc/sudoers.d", "/proc/x"):
            with self.assertRaises(ValueError):
                dbdump.dump_command(db, folder)
        self.assertNotEqual(dbdump.base_name(db), dbdump.base_name({**db, "path": "/opt/a.db"}))

    @unittest.skipUnless(LINUX and shutil.which("gzip"), "braucht bash und gzip")
    def test_sqlite_dump_while_in_use(self):
        w = Path(tempfile.mkdtemp()) / "mit leer"
        w.mkdir()
        con = sqlite3.connect(w / "q ä.db")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (a)")
        con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(500)])
        con.commit()                                               # Daten stehen noch in der -wal-Datei
        db = {"kind": "sqlite", "container": "", "path": str(w / "q ä.db"), "name": "q"}
        before = hashlib.sha256((w / "q ä.db").read_bytes()).hexdigest()
        r = sh(dbdump.dump_command(db, str(w / "ziel")))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(hashlib.sha256((w / "q ä.db").read_bytes()).hexdigest(), before)
        name = os.listdir(w / "ziel")[0]
        self.assertEqual((w / "ziel" / name).stat().st_mode & 0o777, 0o600)
        sh(f"gunzip '{w}/ziel/{name}'")
        with sqlite3.connect(w / "ziel" / name[:-3]) as c2:
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM t").fetchone()[0], 500)
        con.close()

    @unittest.skipUnless(LINUX and shutil.which("gzip"), "braucht bash und gzip")
    def test_failed_dump_leaves_old_ones_alone(self):
        w = Path(tempfile.mkdtemp())
        db = {"kind": "postgres", "container": "c1", "name": "c1"}
        (w / "bin").mkdir()
        fake = w / "bin" / "docker"
        env = {**os.environ, "PATH": f"{w}/bin:{os.environ['PATH']}"}
        old = [f"c1-2026-01-0{i}_000000.sql.gz" for i in range(1, 5)]
        (w / "z").mkdir()
        for o in old:
            (w / "z" / o).write_bytes(b"alt")
        for body in ("exit 1", "echo zu kurz", "head -c 9999 /dev/zero; exit 3"):
            fake.write_text("#!/bin/sh\n" + body + "\n")
            os.chmod(fake, 0o755)
            self.assertNotEqual(sh(dbdump.dump_command(db, str(w / "z"), 2), env=env).returncode, 0, body)
            self.assertEqual(sorted(os.listdir(w / "z")), old)
        fake.write_text("#!/bin/sh\nhead -c 9999 /dev/zero | tr '\\0' x\n")
        self.assertEqual(sh(dbdump.dump_command(db, str(w / "z"), 2), env=env).returncode, 0)
        left = sorted(os.listdir(w / "z"))
        self.assertEqual((len(left), left[0]), (2, old[-1]))


class Security(unittest.TestCase):
    GOOD = ("VCSEC root\n0\nVCSEC sshd\npermitrootlogin without-password\npasswordauthentication no\nkbdinteractiveauthentication no\n"
            "VCSEC listen\ntcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:((\"sshd\",pid=1,fd=3))\n"
            "tcp LISTEN 0 128 127.0.0.1:5432 0.0.0.0:*\ntcp LISTEN 0 128 [::1]:6379 [::]:*\nVCSEC docker\nVCSEC ufw\nStatus: active\n1\n"
            "VCSEC fail2ban\nactive\nVCSEC updates\napt\nVCAGE 3600\nVCSEC auto\nenabled\nVCSEC reboot\nVCSEC users\nroot\n--\nVCSEC certs\n"
            "60\t/etc/letsencrypt/live/a.de/fullchain.pem\nVCSEC os\nDebian 13\nVCSEC end\n")

    def test_good_server(self):
        self.assertFalse([r for r in seccheck.evaluate(self.GOOD) if r["level"] in ("crit", "warn")])

    def test_bad_server(self):
        bad = self.GOOD.replace("permitrootlogin without-password", "permitrootlogin yes").replace("passwordauthentication no", "passwordauthentication yes") \
            .replace("127.0.0.1:5432", "0.0.0.0:5432").replace("[::1]:6379", "*:6379").replace("Status: active\n1\n", "0\ninactive\n") \
            .replace("VCSEC fail2ban\nactive", "VCSEC fail2ban\ninactive").replace("VCAGE 3600", "Inst openssl [1] (2 Debian-Security:13)\nVCAGE 3600") \
            .replace("60\t", "-3\t").replace("VCSEC reboot\n", "VCSEC reboot\nja\n").replace("root\n--\n", "root\nhacker\n--\ngast\n")
        res = seccheck.evaluate(bad)
        crit = " | ".join(r["title"] for r in res if r["level"] == "crit")
        for word in ("root darf sich per SSH mit Passwort", "1 Sicherheitsupdate(s)", "hacker", "gast", "Zertifikat abgelaufen: a.de"):
            self.assertIn(word, crit)
        warn = " | ".join(r["title"] for r in res if r["level"] == "warn")
        for word in ("PostgreSQL", "Redis", "Firewall", "Passwort-Raten", "Neustart"):
            self.assertIn(word, warn)
        self.assertEqual(res[0]["level"], "crit")
        self.assertIn("🔴", seccheck.as_text("s", res))

    def test_docker_bypasses_the_firewall(self):
        out = self.GOOD.replace("127.0.0.1:5432", "0.0.0.0:5432").replace("VCSEC docker\n", "VCSEC docker\ndb\t0.0.0.0:5432->5432/tcp\n")
        r = next(r for r in seccheck.evaluate(out) if "PostgreSQL" in r["title"])
        self.assertEqual(r["level"], "crit")
        self.assertIn("db", r["detail"])

    def test_cut_off_output(self):
        self.assertEqual(seccheck.evaluate("VCSEC root\n0\n")[0]["level"], "warn")

    @unittest.skipUnless(LINUX, "braucht bash")
    def test_command_is_valid_shell(self):
        for cmd in (seccheck.CHECK_CMD, monitor.MONITOR_CMD, cron.LIST_CMD, dbdump.FIND_CMD):
            for shell in ("bash", "sh"):
                self.assertEqual(subprocess.run([shell, "-n", "-c", cmd], capture_output=True).returncode, 0, cmd[:60])


class Watch(unittest.TestCase):
    OUT = ("cpu 10 0 10 80 0 0 0 0\nMemTotal: 1000 kB\nMemAvailable: 250 kB\n/dev/sda1 100 95 5 95% /\n0.5 0.4 0.3 1/2 3\n4\nVCDISKS\n"
           "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 100 95 5 95% /\ntmpfs 10 10 0 100% /run\n/dev/loop3 1 1 0 100% /snap/x\n"
           "/dev/sdb1 100 98 2 98% /mnt/Daten mit Leer\n/dev/sda1 100 95 5 95% /auch\nVCINODES\n/dev/sda1 100 10 90 10% /\nVCDOCKER\n"
           "web\trunning\tUp 2 hours\ncrash\trestarting\tRestarting (1) 3 seconds ago\nalt\texited\tExited (0) 2 days ago\nweg\texited\tExited (1) 3 weeks ago\nneu\texited\tExited (1) 5 minutes ago\n")

    def test_problems(self):
        s = monitor.parse(self.OUT)
        self.assertEqual((s["disks"], s["ram"]), ({"/": 95, "/mnt/Daten mit Leer": 98}, 75.0))
        p = monitor.problems(s, 90)
        self.assertEqual({k: u for k, (_t, u) in p.items()}, {"disk:/": False, "disk:/mnt/Daten mit Leer": True, "container:crash": True, "container:neu": True})
        self.assertEqual(list(monitor.problems(s, 96)), ["disk:/mnt/Daten mit Leer", "container:crash", "container:neu"])

    def test_every_problem_is_reported_once(self):
        a, p = monitor.Alerts(), {"disk:/": ("voll", False)}
        self.assertEqual(a.update("s", p, now=1000), ([("voll", False)], []))
        self.assertEqual(a.update("s", p, now=2000), ([], []))
        self.assertEqual(monitor.Alerts(a.seen).update("s", p, now=3000), ([], []))            # auch nach einem Neustart
        self.assertEqual(a.update("s", p, now=1000 + 86400)[0], [("voll", False)])
        self.assertEqual(a.update("s", {}, now=1001 + 86400), ([], ["disk:/"]))
        self.assertEqual(a.open("s"), [])

    def test_offline(self):
        a = monitor.Alerts()
        a.update("s", {"disk:/": ("voll", False)}, ("disk:",), 1)
        self.assertEqual(a.reachable("s", False, 2), ([], []))                                 # kurzer Aussetzer
        self.assertEqual(len(a.reachable("s", False, 3)[0]), 1)
        self.assertEqual(a.reachable("s", False, 4), ([], []))
        self.assertEqual(len(a.open("s")), 2)                                                  # die Plattenwarnung bleibt bestehen
        self.assertEqual(a.reachable("s", True, 5), ([], ["offline"]))

    def test_overdue(self):
        self.assertEqual([monitor.overdue(t, d, 100 * 86400) for t, d in ((90 * 86400, 7), (95 * 86400, 7), (0, 7), (1, 0))], [10, 0, 0, 0])


class HistoryTest(unittest.TestCase):
    def test_minutes_ranges_and_forecast(self):
        path = Path(tempfile.mkdtemp()) / "v.sqlite"
        h = History(path)
        now = int(time.time() // 60) * 60.0
        for i in range(30):
            h.add("s", now - 120 + i * 5, cpu=i, ram=50, disk=None, load=1)
        rows = h.series("s", now - 3600, now + 100)
        self.assertEqual([(r[0] - now, r[1], r[3]) for r in rows], [(-120, 5.5, None), (-60, 17.5, None), (0, 26.5, None)])
        h.close()
        h = History(path)
        self.assertEqual(len(h.series("s", now - 3600, now + 100)), 3)
        for d in range(20):
            h.db.execute("INSERT OR REPLACE INTO samples VALUES ('p', ?, 1, 1, ?, 1)", (int(now) - d * 86400, 80 - d))
        self.assertAlmostEqual(forecast(h.series("p", now - 30 * 86400, now)), 20, delta=0.5)
        self.assertIsNone(forecast(h.series("s", now - 30 * 86400, now)))
        h.rename("p", "q")
        self.assertEqual((len(h.series("p", 0, now)), len(h.series("q", now - 30 * 86400, now))), (0, 20))
        h.remove("q")
        self.assertEqual(h.series("q", 0, now), [])
        h.close()

    def test_damaged_file(self):
        path = Path(tempfile.mkdtemp()) / "v.sqlite"
        path.write_bytes(b"kaputt" * 1000)
        h = History(path)
        h.add("s", cpu=1)
        h.close()
        self.assertTrue(path.with_name("verlauf.defekt.sqlite").exists())
        path.write_bytes(b"kaputt" * 1000)
        with mock.patch.object(Path, "replace", side_effect=PermissionError("gesperrt")):          # wie unter Windows
            h = History(path)
        h.add("s", cpu=1)
        h.flush()
        self.assertEqual(len(h.series("s", 0)), 1)
        h.close()


if __name__ == "__main__":
    unittest.main()
