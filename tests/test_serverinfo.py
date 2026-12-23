# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
"""Tests für Statusauswertung, Compose-Befehle und ANSI-Filter (ohne Qt)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("VANGUARD_LANG", "de")          # geprüft werden die deutschen Texte

from vanguard_commander import serverinfo as si  # noqa: E402

SAMPLE = """cpu  4705 356 584 3699176 23060 0 277 0 0 0
MemTotal:        8146348 kB
MemAvailable:    6123456 kB
/dev/vda1        81000000 36450000 40000000      48% /
0.42 0.37 0.30 2/412 12345
4
"""


class StatusTest(unittest.TestCase):
    def test_parse(self):
        info = si.parse_status(SAMPLE)
        self.assertEqual(info["mem_total_kb"], 8146348)
        self.assertEqual(info["mem_avail_kb"], 6123456)
        self.assertEqual(info["disk_pct"], 48)
        self.assertAlmostEqual(info["load1"], 0.42)
        self.assertEqual(info["ncpu"], 4)
        self.assertEqual(info["cpu_idle"], 3699176 + 23060)

    def test_cpu_percent(self):
        a = {"cpu_total": 1000, "cpu_idle": 900}
        b = {"cpu_total": 1200, "cpu_idle": 1000}
        self.assertAlmostEqual(si.cpu_percent(a, b), 50.0)
        self.assertIsNone(si.cpu_percent(None, b))

    @unittest.skipUnless(os.path.exists("/proc/stat"), "nur unter Linux")
    def test_real_command(self):
        out = subprocess.run(["bash", "-c", si.STATUS_CMD], capture_output=True, text=True).stdout
        info = si.parse_status(out)
        for key in ("cpu_total", "mem_total_kb", "mem_avail_kb", "load1", "ncpu"):
            self.assertIn(key, info, out)


PS_LINE = ('{{"ID":"{id}","Names":"{name}","Image":"img:1","State":"{state}","Status":"{status}","Ports":"{ports}"}}'
           "\t{project}\t{service}\t{workdir}\t{files}\t{env}")


def ps(name="web-1", state="running", status="Up 2 hours", ports="", project="", service="", workdir="", files="",
       env="", id="abc"):
    return PS_LINE.format(**locals())


class DockerTest(unittest.TestCase):
    def test_parse_ps(self):
        out = "\n".join([ps(project="shop", service="web", workdir="/opt/shop", files="/opt/shop/a.yml,b.yml",
                            env="/opt/shop/.env", ports="0.0.0.0:80->80/tcp, [::]:80->80/tcp, 127.0.0.1:5432->5432/tcp, 9000/tcp"),
                         "kaputte Zeile", ps(name="solo")])
        a, solo = si.parse_docker_ps(out)
        self.assertEqual(a["files"], ["/opt/shop/a.yml", "/opt/shop/b.yml"])       # alte docker-compose: relativ
        self.assertEqual(a["ports"], "80→80/tcp, 127.0.0.1:5432→5432/tcp, 9000/tcp")
        self.assertEqual((solo["project"], solo["files"]), ("", []))

    def test_state(self):
        lv = lambda st, tx: si.container_state({"state": st, "status": tx})[1]  # noqa: E731
        self.assertEqual(lv("running", "Up 2 hours"), "ok")
        self.assertEqual(lv("running", "Up 2 hours (healthy)"), "ok")
        self.assertEqual(lv("running", "Up 2 hours (unhealthy)"), "crit")
        self.assertEqual(lv("running", "Up 2 seconds (health: starting)"), "warn")
        self.assertEqual(lv("paused", "Up 2 hours (Paused)"), "warn")
        self.assertEqual(lv("restarting", "Restarting (3) 5 seconds ago"), "crit")
        self.assertEqual(lv("exited", "Exited (0) 2 days ago"), "off")
        self.assertEqual(lv("exited", "Exited (143) 2 days ago"), "off")
        self.assertEqual(lv("exited", "Exited (1) 2 days ago"), "crit")

    def test_projects(self):
        cs = si.parse_docker_ps("\n".join([ps(name="a", project="anders", workdir="/opt/x", files="/opt/x/compose.yml"),
                                           ps(name="b", project="weg", workdir="/w", files="/w/compose.yml")]))
        out = "###MISSING\n/w/compose.yml\n###FIND\n/opt/x/compose.yml\n/opt/neu/docker-compose.yml\n"
        found, missing = si.parse_compose_scan(out)
        got = si.compose_projects(cs, found, ["/hand/compose.yml"], missing)
        self.assertEqual([(p["name"], p["running"], p["missing"]) for p in got],
                         [("anders", True, False), ("weg", True, True), ("hand", False, False), ("neu", False, False)])

    def test_details_hide_secrets(self):
        raw = json.dumps([{"State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True,
                                     "StartedAt": "2026-01-01T10:00:00.5Z", "FinishedAt": "0001-01-01T00:00:00Z"},
                           "Config": {"Image": "x", "Env": ["DB_PASSWORD=geheim", "TZ=Europe/Berlin"]},
                           "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}}])
        text = str(si.container_details(raw))
        self.assertNotIn("geheim", text)
        self.assertIn("Europe/Berlin", text)
        self.assertIn("Speicher ausgegangen", text)
        self.assertIn("geheim", str(si.container_details(raw, True)))
        self.assertEqual(si.container_details("kein json"), [])


@unittest.skipUnless(shutil.which("bash") and sys.platform.startswith("linux"),
                     "Die Compose-Befehle laufen auf Linux-Servern (GNU-Werkzeuge)")
class ComposeTest(unittest.TestCase):
    IDLE = {"name": "p", "files": ["/opt/mein projekt/docker-compose.yml"], "running": False, "missing": False}

    def test_command_syntax(self):
        for action in si.COMPOSE_ACTIONS:
            cmd = si.compose_command(self.IDLE, action, "" if action in ("down", "check") else "web app")
            r = subprocess.run(["bash", "-n", "-c", cmd], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("cd '/opt/mein projekt'", cmd)

    def test_running_project_keeps_its_name(self):
        """Mit „-p name“ gestartet: ohne den Namen legte „up“ ein zweites Projekt daneben an."""
        p = {"name": "anders", "files": ["/opt/x/compose.yml"], "workdir": "/opt/basis", "running": True,
             "missing": False, "env_files": ["/opt/basis/.env", "/etc/x.env"]}
        cmd = si.compose_command(p, "up")
        self.assertIn("-p anders --project-directory /opt/basis --env-file /etc/x.env -f /opt/x/compose.yml up -d", cmd)
        self.assertNotIn(" -p ", si.compose_command(self.IDLE, "up"))

    def test_missing_file(self):
        p = {"name": "weg", "files": ["/w/c.yml"], "running": True, "missing": True}
        self.assertIn("-p weg stop", si.compose_command(p, "stop"))
        with self.assertRaises(ValueError):
            si.compose_command(p, "update")

    def test_scan_finds_files_and_skips_junk(self):
        root = Path(tempfile.mkdtemp())
        (root / "projekt" / "node_modules" / "x").mkdir(parents=True)
        (root / "web").mkdir()
        (root / "projekt" / "docker-compose.yml").write_text("x")
        (root / "web" / "compose.yaml").write_text("x")
        (root / "projekt" / "node_modules" / "x" / "docker-compose.yml").write_text("x")
        out = subprocess.run(["bash", "-c", si.compose_scan_command([str(root)], [f"{root}/web/compose.yaml", "/weg/a b.yml"])],
                             capture_output=True, text=True).stdout
        found, missing = si.parse_compose_scan(out)
        self.assertEqual(sorted(found), [f"{root}/projekt/docker-compose.yml", f"{root}/web/compose.yaml"])
        self.assertEqual(missing, {"/weg/a b.yml"})

    def test_update_goes_on_when_a_pull_fails(self):
        d = Path(tempfile.mkdtemp())
        fake = d / "docker"
        fake.write_text('#!/bin/sh\nif [ "$1 $2" = "compose version" ]; then exit 0; fi\necho "ARGS: $*"; pwd\n'
                        'case "$*" in *pull*) exit 1;; esac\n')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}")
        cmd = si.compose_command({"name": "x", "files": ["/tmp/docker-compose.yml"]}, "update")
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env)
        self.assertIn("ARGS: compose -f /tmp/docker-compose.yml pull --ignore-pull-failures", r.stdout)
        self.assertIn("ARGS: compose -f /tmp/docker-compose.yml up -d", r.stdout)
        self.assertEqual(r.returncode, 0)


class ServicesTest(unittest.TestCase):
    OUT = """Id=luna.service
Description=Luna
LoadState=loaded
ActiveState=active
SubState=running
UnitFileState=enabled
FragmentPath=/etc/systemd/system/luna.service
MemoryCurrent=1048576
NRestarts=2
Result=success

Id=alt.service
Description=alt.service
LoadState=not-found
ActiveState=inactive

Id=kaputt.service
Description=K=V
LoadState=loaded
ActiveState=failed
SubState=failed
MemoryCurrent=18446744073709551615
Result=exit-code

###FILES
luna.service enabled enabled
schlaeft.service disabled enabled
getty@.service static -
###OWN
/etc/systemd/system/schlaeft.service
"""

    def test_parse(self):
        us = {u["id"]: u for u in si.parse_services(self.OUT)}
        self.assertEqual(sorted(us), ["kaputt.service", "luna.service", "schlaeft.service"])
        self.assertTrue(us["luna.service"]["own"] and us["schlaeft.service"]["own"])
        self.assertEqual((us["luna.service"]["mem"], us["kaputt.service"]["mem"]), (1048576, 0))
        self.assertEqual(us["kaputt.service"]["desc"], "K=V")
        self.assertEqual(si.service_state(us["kaputt.service"]), ("fehlgeschlagen (exit-code)", "crit"))
        self.assertEqual(si.service_state(us["luna.service"])[1], "ok")

    def test_unit_names_are_checked(self):
        for bad in ("x; rm -rf /", "-a.service", "a b.service", "$(x).service", "x"):
            if bad == "-a.service":
                self.assertIn("-- -a.service", si.service_command(bad, "stop"))
                continue
            with self.assertRaises(ValueError):
                si.service_command(bad, "stop")
            with self.assertRaises(ValueError):
                si.service_log_command(bad)
        with self.assertRaises(ValueError):
            si.service_command("x.service", "mask")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Shell-Prüfung nur unter Linux")
    def test_syntax(self):
        for user in (False, True):
            for cmd in (si.services_command(user), si.services_command(user, "timer"), si.service_log_command("a@b.service", user),
                        si.service_command("a.service", "restart", user), si.DOCKER_PS_CMD, si.DOCKER_STATS_CMD):
                self.assertEqual(subprocess.run(["sh", "-n", "-c", cmd]).returncode, 0, cmd)


class PresetTest(unittest.TestCase):
    def test_profile_filter(self):
        from vanguard_commander.presets import groups_in_order, normalize_command
        cmds = [normalize_command(c) for c in ({"name": "a", "cmd": "x"},
                                               {"name": "b", "cmd": "y", "profile": "Webserver", "group": "G"},
                                               {"name": "c", "cmd": "z", "profile": "Homelab"})]
        names = lambda prof: [c["name"] for _g, lst in groups_in_order(cmds, prof) for c in lst]  # noqa: E731
        self.assertEqual(names("Webserver"), ["a", "b"])
        self.assertEqual(names("Homelab"), ["a", "c"])
        self.assertEqual(names(None), ["a", "c", "b"])


class AnsiTest(unittest.TestCase):
    def test_strip(self):
        self.assertEqual(si.strip_ansi("\x1b[32mgrün\x1b[0m text\r\n"), "grün text\r\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
