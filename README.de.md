<p align="center"><img src="docs/banner.png" alt="Vanguard Commander" width="100%"></p>

**Deutsch** · [English](README.md)

# Vanguard Commander 6.7.0 Beta 2

Fernverwaltung für Linux-Server und NAS-Geräte: Dateien, Ordner-Sync, Sicherungen, Docker und Compose, Dienste
(systemd), Firewall, Live-Logs, Server-Status, mehrere SSH-Terminals.
Läuft als eigenständiges Programm unter **Windows, macOS und Linux**.

## Schnellstart (aus dem Quellcode)

```bash
python -m pip install -r requirements.txt
python run_commander.py
```

Beim ersten Start legst du ein Profil an (Host, SSH-Benutzer). Danach unter **⚙️ Einstellungen → „Schlüssel auf Server hinterlegen“** klicken:
Der Commander erzeugt bei Bedarf einen Ed25519-Schlüssel (`~/.ssh/vanguard_ed25519`), fragt **einmal** nach dem SSH-Passwort,
trägt den Schlüssel in `~/.ssh/authorized_keys` ein und testet die Anmeldung. Ab dann ist **kein Passwort mehr nötig**.

## Builds

### Erster Build (Beta)

**Rust (für den Sync-Kern):** Ist Rust installiert ([rustup.rs](https://rustup.rs); unter Windows dazu die
„Visual Studio Build Tools“ mit „Desktopentwicklung mit C++“), bauen die Skripte den Rust-Sync-Kern automatisch mit
und zeigen „Sync-Kern: Rust …“. Ohne Rust läuft alles mit der Python-Fassung – gleiche Ergebnisse, nur langsamer.

**Windows** – im Projektordner doppelklicken oder in der Eingabeaufforderung starten:
```
build\build_windows.bat
```
Das dauert beim ersten Mal ein paar Minuten (eigene Python-Umgebung, Pakete, Tests, PyInstaller).
Ergebnis: `dist\VanguardCommander.exe` – eine einzelne Datei, die ohne installiertes Python läuft.
Unsigniert: Windows SmartScreen zeigt beim ersten Start „Der Computer wurde geschützt“ → **Weitere Informationen →
Trotzdem ausführen**. Manche Virenscanner melden selbst gebaute PyInstaller-Programme fälschlich (Fehlalarm).

**macOS** – braucht einen Mac (Apple Silicon oder Intel, macOS 10.14 oder neuer) mit Python 3.10+ von python.org.
Schritt-für-Schritt für Helfer ohne Programmierkenntnisse: `ANLEITUNG_MAC.txt`.
```
bash build/build_macos.sh
```
Das Skript wählt die Qt-Version passend zum macOS (ab 12: aktuell, 11: Qt 6.7, 10.14/10.15: Qt 6.4) und
baut für den Prozessor des Macs. Ergebnis: `dist/VanguardCommander.app` und `dist/VanguardCommander-<Version>-macOS-<arm64|x86_64>.zip`.
Unsigniert: Beim ersten Start blockiert macOS. Dann **Systemeinstellungen → Datenschutz & Sicherheit → „Trotzdem öffnen“**
(bis macOS 14 reicht auch Rechtsklick → Öffnen). Weitergeben am besten als ZIP (`ditto -c -k --keepParent …`).

**Ohne Mac:** Im GitHub-Repository unter „Actions → Build → Run workflow“ starten (Workflow: `.github/workflows/build.yml`).
Ein Tag wie `v6.3.0-beta1` erzeugt automatisch ein Release mit allen Dateien. GitHub baut dann Windows, Mac (Apple Silicon und Intel)
und Linux und stellt die Dateien unter „Artifacts“ bereit.

Programm-Symbol: `build/icons/` (Windows `.ico`, Mac `.icns`), neu erzeugen mit `python build/icons/make_icon.py`.
Die Versionsnummer steht nur in `vanguard_commander/__init__.py` (`VERSION`, `RELEASE`).

### Übersicht

| System  | Befehl (im Projektordner)        | Ergebnis                         |
|---------|----------------------------------|----------------------------------|
| Windows | `build\build_windows.bat`        | `dist\VanguardCommander.exe`     |
| macOS   | `build/build_macos.sh`           | `dist/VanguardCommander.app`     |
| Linux   | `build/build_linux.sh`           | `dist/VanguardCommander`         |

Jedes Skript legt eine eigene virtuelle Umgebung (`.venv-build`) an, baut den Rust-Sync-Kern (falls Rust da ist),
führt die Tests aus und baut mit PyInstaller. GitHub Actions baut den Rust-Kern für alle Systeme und bricht ab, wenn
er im Build fehlen würde.
Eine Windows-Exe kann nur unter Windows gebaut werden, eine Mac-App nur auf einem Mac.
Wer nicht drei Rechner hat: GitHub baut alle drei über `.github/workflows/build.yml` (Actions → „Run workflow“).
Das ist optional und setzt voraus, dass der Ordner in ein GitHub-Repository kommt.

Die macOS-App ist unsigniert: Beim ersten Start Rechtsklick → **Öffnen**.

## Wo liegt was?

Nichts davon steht im Programmcode, deshalb kann das Programm weitergegeben werden:

| Inhalt | Ort |
|---|---|
| Profile (Host, Benutzer, Port, Lesezeichen, eigene Befehle) | `profiles.json` im Konfigurationsordner |
| Passwörter (sudo, SSH, Schlüssel-Passphrase) | `vault.bin`, verschlüsselt (AES-256-GCM, scrypt aus Master-Passwort) |
| Bekannte Server (Host-Keys) | `known_hosts` im Konfigurationsordner |
| Protokoll / Fehler | `vanguard.log` im Konfigurationsordner (max. 3 × 1 MB). Unerwartete Fehler werden dort festgehalten und angezeigt, das Programm läuft weiter |
| SSH-Schlüssel | `~/.ssh/vanguard_ed25519` (oder eigener Pfad im Profil) |
| Daemon-Secret | **nur auf dem Server** in `~/.vanguard/daemon.secret`. Der Commander liest es bei jeder Verbindung per SSH |

Konfigurationsordner: Windows `%APPDATA%\VanguardCommander`, macOS `~/Library/Application Support/VanguardCommander`,
Linux `~/.config/VanguardCommander`. Mit `VANGUARD_CONFIG_DIR` lässt sich ein eigener Ordner setzen (portabel).

### Weniger Passwort-Abfragen

* **Master-Passwort merken:** Häkchen „Auf diesem Rechner merken“ im Abfragefenster, oder **⚙️ Einstellungen → Tresor**.
  Windows nutzt dafür DPAPI (nur dein Windows-Benutzer auf diesem Rechner kann es entschlüsseln), macOS den
  Schlüsselbund, Linux `secret-tool`. Der Tresor öffnet sich dann automatisch. Abwägung: Wer an deinem
  angemeldeten Konto sitzt, kommt dann auch ohne Master-Passwort an den Tresor.
* **SSH-Agent:** Bei Schlüssel-Anmeldung versucht der Commander zuerst den Agent und fragt die Passphrase nur, wenn
  der nicht hilft. Unter Windows einmalig (PowerShell als Administrator):
  `Get-Service ssh-agent | Set-Service -StartupType Automatic; Start-Service ssh-agent`, danach als normaler Benutzer
  `ssh-add $env:USERPROFILE\.ssh\id_ed25519`. Windows merkt sich den Schlüssel dauerhaft.

Profile der alten Version (`~/.vanguard_commander.json`) werden beim ersten Start übernommen, **ohne** das alte Secret.
Die alte Datei bleibt unverändert.

## Was beim Verbinden passiert

1. SSH-Anmeldung mit Schlüssel. Ein unbekannter Server wird nur nach Bestätigung seines Fingerabdrucks aufgenommen, ein geänderter Server-Schlüssel bricht die Verbindung ab.
2. **Daemon (Server-Skript) automatisch:** Läuft auf dem Server Docker, lädt der Commander `vanguard_node_daemon.py` nach
   `~/.vanguard/` und startet ihn als Container `vanguard-node` (`--privileged --pid=host --network=host --restart unless-stopped`).
   Der Container startet nach einem Neustart des Servers von selbst. Nur bei einer neuen Daemon-Version wird er
   ersetzt. Von 6.0 auf 6.1 passiert das automatisch beim nächsten Verbinden (Daemon 5.0 → 5.1, neu: Live-Ausgabe).
3. Läuft der Daemon, arbeiten Dateien, Docker und Firewall **als root**. Neue Dateien erben den Besitzer ihres Ordners, bestehende behalten Besitzer und Rechte.
4. Ohne Docker (oder wenn der Daemon im Profil auf „Aus“ steht) läuft alles **nur über SSH** als angemeldeter Benutzer. Root-Befehle gehen dann über sudo mit dem Passwort aus dem Tresor.

Der Daemon lauscht nur auf `127.0.0.1` des Servers (Standard-Port **50105**) und wird über einen SSH-Kanal angesprochen.
Es wird kein Port freigegeben, und `ssh.exe` wird nicht gebraucht.

## Dateien

Links dein Rechner, rechts der Server. Beide Seiten sind gleich breit, ein Doppelklick auf einen Trenner stellt das wieder her. Über **💽 Laufwerke / Orte** links wählst du Laufwerke (C:, D:, USB-Sticks …)
sowie Benutzerordner, Desktop, Downloads und Dokumente. Die Liste wird bei jedem Aufklappen neu eingelesen.
Rechts gibt es pro Profil eigene Lesezeichen („➕ Aktuellen Ordner merken“, Rechtsklick entfernt).

**Drag & Drop:** Dateien und Ordner zwischen links und rechts ziehen, oder direkt aus dem Windows-Explorer bzw.
macOS-Finder auf die Server-Seite. Wird auf einer Ordnerzeile abgelegt, landet alles in diesem Ordner, sonst im
angezeigten. Von links in den Explorer ziehen kopiert lokal. Vor dem Überschreiben wird auf beiden Seiten nachgefragt.

**🔎 Suche:** Tippen ins Filterfeld filtert den angezeigten Ordner – Leeren (✕ oder Esc) zeigt wieder alles, der
Ordner bleibt, wo er ist. **Enter** (oder „Suchen“) durchsucht alle Unterordner – „Ab hier“ oder den ganzen Server
bzw. das ganze Laufwerk. Die Treffer erscheinen in einem **eigenen Fenster** mit Ordner, Größe und Datum;
**„Im Ordner anzeigen“** (oder Doppelklick) wechselt dorthin und markiert die Datei, das Fenster bleibt offen.
`bild` findet alles mit „bild“ im Namen, `*.py` sucht genau nach dem Muster, `docs/*.md` auch nach Pfadteilen.
Läuft auch auf NAS-Geräten mit BusyBox.

**Übertragen:** Gibt es Dateien am Ziel schon, fragt der Commander: **„Nur neue und geänderte“** (überspringt
gleich große, nicht ältere Dateien) oder „Alle ersetzen“. Bricht eine große Datei ab (Abbrechen, WLAN weg …),
bleibt ab 8 MB eine versteckte Teildatei liegen – beim nächsten Mal geht es dort weiter. Das Fenster zeigt
Geschwindigkeit, Restzeit und Dauer. Kleine Dateien laufen zu dritt gleichzeitig, große nacheinander.
Datum und Uhrzeit der Dateien bleiben erhalten.

**Automatisch aktualisieren:** Neue, geänderte und gelöschte Dateien erscheinen von selbst – lokal sofort, auf dem
Server nach spätestens 5 Sekunden. Markierung und Position bleiben erhalten. Abschaltbar mit dem Knopf **„Auto“**
neben „Neu laden“.

**Verschieben:** Rechtsklick → „Verschieben“, **Umschalt+F6** oder mit gedrückter **Umschalt-Taste ziehen**.
Die Quelle wird je Datei erst gelöscht, wenn sie vollständig angekommen ist.

**Auf dem Server kopieren/verschieben:** Auf der Server-Seite **Strg+X** (ausschneiden) oder **Strg+C** (kopieren),
in den Zielordner wechseln, **Strg+V**. Das erledigt der Server selbst – nichts läuft durchs Netz. Verschieben auf
derselben Platte ist sofort fertig, beim Kopieren zeigt das Fenster Fortschritt und Restzeit.

**🖼️ Bildvorschau:** Doppelklick, Leertaste oder F3 auf ein Bild öffnet die Vorschau – lokal und direkt auf dem Server. Mit ← und →
blätterst du durch alle Bilder des Ordners (in der angezeigten Reihenfolge), Mausrad oder + / − zoomen, `1` zeigt 100 %, `0` passt ein,
`F11` füllt den Bildschirm. Angezeigt werden JPEG, PNG, GIF und WebP (auch animiert), TIFF (auch 16 Bit), BMP und **RAW-Dateien** der
meisten Kameras (CR3, CR2, NEF, ARW, DNG, RAF, ORF, RW2 …). Aus RAW-Dateien wird das eingebettete JPEG gezeigt, nicht selbst
entwickelt; vom Server kommt dafür meist weniger als 1 MB, die volle Größe erst beim Hineinzoomen.

**🔐 Rechte und Besitzer**, **🗜️ Packen** und **📦 Entpacken** stehen im Rechtsklick-Menü der Server-Seite. Entpackt wird immer in einen
neuen Ordner, vorhandene Dateien werden nie überschrieben.

## Ordner synchronisieren

Im Reiter **🔁 Sync** – oder per **Rechtsklick → „Ordner synchronisieren mit …“** im Dateien-Reiter – verbindest du
einen beliebigen Ordner auf dem PC mit einem beliebigen Ordner auf einem Server (Mini PC, vServer, NAS …).
„**Diese beiden Ordner synchron halten**“ nimmt direkt den links und rechts geöffneten Ordner.

* **Erster Abgleich:** festlegen, welche Seite das Original ist (z. B. „Server ist das Original“) – die andere wird
  daran angeglichen; vorher zeigt der Commander, was passiert, und fragt. Oder „Zusammenführen“ (nichts löschen).
* **Richtung:** beidseitig, nur hochladen oder nur herunterladen; Löschungen übertragen oder „nie löschen“ (Sicherung)
* **Wann:** alle X Minuten (Voreinstellung 5), bei Änderung (lokal nach kurzer Zeit, höchstens einmal pro Minute,
  Server alle 5 Minuten) oder nur von Hand; **Pause** hält auch über Neustarts
* **Sicher:** SHA-256 je Datei, erst unter Zwischennamen schreiben, auf der Zielseite prüfen, dann umbenennen.
  Beidseitig geändert → je Paar: **fragen** (Dialog zeigt, welche Fassung neuer ist), Server gewinnt, PC gewinnt
  oder beide behalten („… (Konflikt helheim …)“). Die unterlegene Fassung kommt immer in den Sync-Papierkorb und
  lässt sich unter „⚠️ Konflikte → Entschieden“ mit **Rückgängig** zurückholen. Überschriebenes und Gelöschtes kommt in
  den Sync-Papierkorb (`.vanguard-sync/papierkorb`; Frist und **Größengrenze** je Paar, älteste Einträge zuerst raus).
  **Notbremse** ab 50 Dateien bzw. 20 %. **Wiederholt-Wächter:** ändert sich eine Datei ständig (Live-Datenbank,
  Protokoll), hält das Paar an und fragt.
* **Vorschau:** vor dem ersten Abgleich und nach jeder Änderung der Ausnahmen – Dateien und Größe je Ordner, mit
  Warnungen bei Datenbanken, Geheimnissen, Live-Dateien und großen Mengen. Erst nach Bestätigung wird übertragen.
* **Auswahl:** Ordnerbaum der Quelle mit Häkchen, Größe und Dateizahl je Ordner. Abgewählt = wird nicht
  synchronisiert.
* **Ausnahmen:** Der Sync gleicht Arbeitsdateien ab, er ist kein Systembackup. Standardmäßig bleiben draußen:
  Betriebssystem-Reste (Windows, macOS, Linux), `.git/`, Python- und Node-Umgebungen und Caches (auch nach Inhalt
  erkannt: `pyvenv.cfg`, `CACHEDIR.TAG`), Editor-Reste und **Geheimnisse** (`.env`, Schlüssel …). Datenbanken,
  Build-Ausgaben und Editor-Einstellungen lassen sich zuschalten. Muster aus der `.gitignore` der Quelle werden
  übernommen. Die Gruppen stehen in `vanguard_commander/sync/default_excludes.json` – ergänzbar ohne Code-Änderung,
  auch über eine eigene `sync_excludes.json` im Einstellungsordner.
* Zwei Paare dürfen sich nicht überschneiden (gleicher Ordner oder Ober-/Unterordner, auf dem PC wie auf dem Server).
  Eine Sicherung darf denselben Quellordner benutzen wie ein Sync-Paar – sie liest ihn nur.
* **Mehrere Server gleichzeitig:** Jedes Paar baut seine Verbindung selbst auf – egal, welcher Server oben gewählt ist.
  Passwörter kommen dabei nur aus dem Tresor; unbekannte Server-Schlüssel werden im Hintergrund nie angenommen, und
  eine abgelehnte Anmeldung wird nicht wiederholt. Ein ausgeschalteter Server wird leise weiter gesucht.
* **Konflikte vergleichen:** Im Entscheidungs-Dialog zeigt „🔍 Vergleichen“ (oder Doppelklick) beide Fassungen einer
  Textdatei Zeile für Zeile nebeneinander.
* **Rust-Sync-Kern:** Was über Richtig oder Falsch eines Abgleichs entscheidet – Ausnahmen samt Erkennung nach Inhalt,
  Auflistung der PC-Seite, SHA-256 (parallel) und die Entscheidung je Datei mit allen Schutzregeln – läuft in Rust
  (`rust/vanguard_sync_core`). Python bewegt nur die Daten (SSH, Daemon, Papierkorb, Protokoll). Fehlt der Rust-Kern,
  springt dieselbe Logik in Python ein; Vergleichstests stellen sicher, dass beide in jedem Fall dasselbe liefern.
  Welcher Kern arbeitet, steht oben im Sync-Reiter. `VANGUARD_SYNC_CORE=python` erzwingt die Python-Fassung.

## Sicherungen (z. B. auf eine NAS)

**🛟 Neue Sicherung …** im Sync-Reiter sichert einen Ordner **vom PC oder von einem Server** auf einen anderen Server –
etwa das Archiv vom Mini PC auf die NAS.

* **Startet von selbst**, sobald das Ziel eingeschaltet ist (höchstens alle 6/12 Stunden, täglich oder wöchentlich).
  Der Commander muss dafür laufen, das Symbol neben der Uhr reicht.
* **Löscht nie:** An der Quelle Gelöschtes bleibt am Ziel. Von geänderten Dateien bleibt die alte Fassung erhalten
  (Voreinstellung: für immer) – zu finden über „🗑️ Papierkorb“.
* **Geprüft:** SHA-256 auf dem Quell- und auf dem Ziel-Server. Bricht es ab, geht es beim nächsten Mal weiter.
* Von Server zu Server laufen die Daten paketweise über den PC (etwa 1 GB Zwischenlager, eine größere Einzeldatei
  braucht ihren Platz). Liegen Quelle und Ziel auf demselben Server (zweite Platte), wird direkt dort kopiert.
* Datenbank-Dateien, Caches und Geheimnisse bleiben in der Voreinstellung draußen – abwählbar.

## Sprache

Die Oberfläche gibt es auf **Deutsch und Englisch**. Beim ersten Start richtet sie sich nach dem System, umstellen kannst
du sie unter **⚙️ Einstellungen → Allgemein → Sprache** (gilt ab dem nächsten Start, der Commander bietet ihn gleich an).
Selbst angelegte Namen – Profile, Sync-Paare, eigene Buttons – bleiben, wie sie sind.

## Im Hintergrund laufen

Das Symbol neben der Uhr zeigt, ob alles in Ordnung ist, und meldet neue Dateien, fertige Sicherungen und alles, was
eine Entscheidung braucht. Beim Schließen des Fensters kann der Commander dort weiterlaufen; **Beenden** steht im Menü
des Symbols. **⚙️ Einstellungen → Allgemein:** mit dem Rechner starten, Meldungen, Verhalten beim Schließen und der
tägliche Blick auf GitHub nach einer neuen Version (es wird nie etwas heruntergeladen, abschaltbar).
Der Commander läuft nur einmal – ein zweiter Start holt das offene Fenster nach vorn.

## NAS-Geräte

Ein NAS mit SSH lässt sich wie ein Server verwalten – ohne Docker, der Daemon bleibt aus. Am einfachsten über
**Einstellungen → ➕ Neu** und die passende Vorlage:

* **WD My Cloud (OS 5):** SSH im Dashboard unter *Einstellungen → Netzwerk* einschalten. Der SSH-Benutzer heißt
  **immer `sshd`** (nicht der Dashboard-Name), das Passwort ist das beim Einschalten festgelegte SSH-Passwort.
  `sshd` hat Root-Rechte – Löschen ist endgültig. Schlüssel überleben keinen Neustart, deshalb Anmeldung per Passwort.
  Die Freigaben liegen unter `/shares`.
* **Synology (DSM):** SSH unter *Systemsteuerung → Terminal & SNMP* einschalten, anmelden mit einem Konto der Gruppe
  *administrators*. Daten unter `/volume1`.

Kopieren und Verschieben innerhalb der NAS erledigt die NAS selbst – viel schneller als über ein Netzlaufwerk.

## Docker und Compose

Eine Liste zeigt alle **Compose-Projekte mit ihren Containern**, dazu einzelne Container. Zeile markieren, Knopf drücken:
Beim Projekt gilt er für alle Container, beim Container nur für ihn.

* **Starten, Stoppen, Neustarten, Entfernen** – für Projekte (`compose up -d`, `stop`, `restart`, `down`) und Container.
* **Aktualisieren** lädt neue Images und erstellt geänderte Container neu. Lässt sich ein Image nicht laden (etwa ein
  selbst gebautes), werden die übrigen trotzdem aktualisiert.
* **📡 Logs** (die letzten 200 Zeilen und live weiter, auch per Doppelklick), **💻 Shell** im Container, **ℹ️ Details**
  (Rückgabewert, Neustarts, Netzwerke, Ordner, Variablen – Passwörter verdeckt).
* **Zustand** in Klartext: „startet ständig neu“, „meldet Fehler“ (Healthcheck), „mit Fehler 3 beendet“; CPU und RAM
  je Container.
* **🧹 Aufräumen …** zeigt den belegten Platz und entfernt nur, was du auswählst. Volumes werden nie angefasst.
* **Rechtsklick auf ein Projekt:** neu bauen, Compose-Datei bearbeiten oder prüfen.
* Laufende Projekte behalten Namen, Ordner und `.env`-Datei, mit denen sie gestartet wurden. Noch nicht gestartete
  findet der Commander in den **Suchordnern des Profils** (Standard `/opt, /srv, /home, /root`, bis 5 Ebenen);
  „➕ Compose-Datei …“ ergänzt eine von Hand.
* Der eigene Daemon (`vanguard-node`) ist gegen versehentliches Stoppen geschützt.

Funktioniert mit `docker compose` (v2) und dem alten `docker-compose`.

## Dienste (systemd)

Für alles, was **ohne Docker** im Hintergrund läuft: Zustand, RAM, Autostart; starten, stoppen, neu starten,
**📡 Protokoll** live (`journalctl`), Dienst-Datei bearbeiten und einlesen. Voreingestellt sind die selbst eingerichteten
Dienste (`/etc/systemd/system`), umschaltbar auf laufende, fehlerhafte oder alle, auf Zeitpläne (Timer) und auf die
Dienste des eigenen Benutzers (`systemctl --user`). Vor dem Stoppen von SSH oder Netzwerk warnt der Commander.

## Live-Logs

Eigene Fenster, beliebig viele gleichzeitig: Container, Compose-Projekte, Daemon und Systemlog (`journalctl -f`, Seitenleiste).
Die Ausgabe lässt sich anhalten, fortsetzen und filtern, Mitlaufen kann man abschalten. Schließt du das Fenster,
wird der Befehl auf dem Server beendet.

## Server-Status

Solange eine Verbindung besteht, zeigt die Kopfzeile alle 5 s **CPU, RAM, Platte (/) und Last**.
Grün heißt in Ordnung, gelb bedeutet ab 75 %, rot ab 90 %. Die Abfrage nur liest und braucht kein root.

## Reiter „🩺 Server“

* **📈 Verlauf:** Kurven für CPU, RAM, Platte und Last (bis 30 Tage), gespeichert nur auf deinem Rechner (`verlauf.sqlite`). Aufgezeichnet
  wird, solange der Commander läuft und verbunden ist – lückenlos mit **„Im Hintergrund überwachen“** im Profil.
* **🛡️ Sicherheits-Check:** liest SSH-Einstellungen, offene Ports, Firewall, Updates, Konten und Zertifikate und nennt die Abhilfe.
  Er ändert nichts und ersetzt keine vollständige Prüfung.
* **⏰ Cronjobs:** alle Cronjobs in Worten mit dem nächsten Lauf; anlegen, bearbeiten, ausschalten, sofort ausführen.
* **🗄️ Datenbanken:** saubere Dumps von PostgreSQL, MySQL/MariaDB und MongoDB (auch in Containern) sowie SQLite, sofort oder regelmäßig.
* **🔌 Weiterleitungen:** Dienste des Servers auf deinem PC erreichbar machen (wie `ssh -L`), nur für diesen PC.

**Warnungen:** Platte voll, Container abgestürzt, überwachter Server nicht erreichbar, Sicherung überfällig – als Meldung und als
⚠️-Knopf oben. Grenzen und Aus-Schalter: Einstellungen → Allgemein.

## Sprungserver, SSH-Konfiguration, mehrere Server

Im Profil lässt sich ein anderes Profil als **Sprungserver** wählen (wie `ProxyJump`). **➕ Neu → Aus SSH-Konfiguration** übernimmt
Einträge aus `~/.ssh/config`. **🖧 Auf mehreren Servern …** in der Seitenleiste führt einen Befehl auf allen angekreuzten Servern aus.

## Einstellungen sichern

Der Commander hebt jeden Tag eine Kopie der Einstellungen auf (14 Tage, Ordner `sicherungen`) und stellt sie wieder her, falls die Datei
beschädigt ist. **Einstellungen → Allgemein → Exportieren** schreibt Profile, Sync-Paare, Befehle, bekannte Server und den weiterhin
verschlüsselten Tresor in eine Datei. Private SSH-Schlüssel sind nicht dabei.

## Tastenkürzel (F1 im Programm zeigt die Übersicht)

| Taste | Wirkung |
|---|---|
| Strg+K / Strg+Umschalt+K | Verbinden / Trennen |
| Strg+P | Profil wählen |
| Strg+1 … 8, Strg+Bild↑/↓ | Reiter wechseln (auch aus dem Terminal heraus) |
| Strg+, | Einstellungen |
| Strg+Umschalt+P | Datenschutz-Modus 🕶️ ein/aus |
| F5 | Aktualisieren |
| Tab | Dateien: zwischen lokal und Server wechseln |
| Enter / Rücktaste / Alt+↑ | Öffnen / eine Ebene höher |
| F2 | Umbenennen (überschreibt nie) |
| Leertaste / F3 | Bildvorschau |
| F4 / Umschalt+F4 | Im Editor öffnen / neue Datei |
| Strg+→ / Strg+← | Hochladen (links → Server) / Herunterladen (Server → links) |
| F6 | Auswahl zur anderen Seite übertragen |
| F7 | Neuer Ordner |
| Entf / F8 | Löschen (lokal: Papierkorb) |
| Strg+L / Strg+F | Pfadfeld / Filter, Esc springt zurück in die Liste |
| Strg+Umschalt+C | Pfad der Auswahl kopieren |
| Alt+L | Laufwerk / Ort wählen |
| Strg+Umschalt+T / W | Neues Terminal / Terminal schließen |
| F1 | Übersicht aller Tastenkürzel |

Unter macOS steht Cmd statt Strg. Im Terminal gehen alle anderen Tasten an den Server (Strg+C, F-Tasten, Tab …).

## Datenschutz-Modus für Screenshots

Der Knopf 🕶️ oben rechts (Strg+Umschalt+P) ersetzt in der Anzeige Profilnamen, Hostnamen, IP-Adressen,
Benutzernamen und das Home-Verzeichnis durch neutrale Platzhalter (z. B. „Mein Server“, „admin“, 192.0.2.10).
Lokale Liste, Pfade und Orte werden unscharf. Das gilt auch für Terminal, Protokoll und Live-Logs.
Gespeichert und gesendet wird weiterhin das Echte – nur die Anzeige ändert sich.

## Eigene Buttons für Server-Aktionen

Unter **⚙️ Einstellungen → Eigene Befehle** legst du Buttons an. Jeder Button hat eine **Gruppe** (Abschnitt in der
Seitenleiste), einen Namen, den Befehl und zwei Schalter: **root** (über den Daemon bzw. mit sudo) und
**Rückfrage** (vor dem Ausführen bestätigen). Die bisherigen Standard-Buttons (df, free, ss) bleiben erhalten.
**📚 Aus Vorlagen** bietet rund 30 gängige Befehle zum Ankreuzen an, zum Beispiel aus den Bereichen System
(Prozesse, Dienste, Systemlog, Neustart nötig?), Wartung (Updates, Aufräumen), Docker (Speicher, Ressourcen,
Compose, Images), Netzwerk (IPs, Ports, Verbindungen) und Sicherheit (Logins, Fail2ban, Firewall).
Befehle, die etwas verändern, sind mit ⚠️ markiert und fragen nach. Mit der Spalte **Profil** erscheint ein Button
nur bei einem bestimmten Server (z. B. ein Compose-Neustart nur beim Webserver). „Alle Profile“ zeigt ihn überall.
Die Vorlagen stehen in
`vanguard_commander/presets.py` und lassen sich dort erweitern.

## Terminal

Beliebig viele Sitzungen als Unterreiter (➕ oder Strg+Umschalt+T). Rahmen und Linien von Programmen wie
whiptail, needrestart, mc oder dialog werden korrekt gezeichnet. Jede Sitzung ist eine echte interaktive Shell (PTY, xterm-256color): `sudo` fragt nach dem Passwort, `cd` bleibt erhalten, Pipes, Tab-Vervollständigung,
`nano`, `top` und `htop` funktionieren. Der Knopf **„🔑 sudo-Passwort senden“** schickt das gespeicherte Passwort an eine laufende Abfrage.
Markieren mit der Maus. Kopieren mit Strg+Umschalt+C (macOS Cmd+C), Einfügen mit Strg+Umschalt+V (macOS Cmd+V), Strg+C bricht ab wie gewohnt.
Umschalt+Bild↑/↓ oder das Mausrad blättern zurück.

## Sicherheitsmodell, ehrlich

* Wer sich per SSH als der Server-Benutzer anmelden kann, kann das Daemon-Secret lesen und hat damit root. Das ist genauso wie bei jedem Mitglied der Gruppe `docker`.
  Eine Positivliste für Befehle, wie es sie in v5 gab, schützt davor nicht (v5 erlaubte `python3`, `find` und alles unter `/home`).
* Jede Anfrage an den Daemon ist vollständig signiert (HMAC-SHA256 über alle Felder, Zeitfenster, Einmal-Nonce), ebenso jede Antwort.
* Schutz vor Versehen: `/etc/shadow`, `sudoers`, SSH-Host-Keys usw. werden nie überschrieben. `/`, `/etc`, `/usr`, `/home/<name>` und ähnliche Ordner werden nie gelöscht.
  Auf dem Server gibt es keinen Papierkorb, deshalb wird vor dem Löschen ausdrücklich nachgefragt. Lokal Gelöschtes kommt in den Papierkorb.

## Behoben gegenüber v5.2

* **Gefährlich:** Nach jedem Upload und jedem Speichern im Editor lief `chmod -R a+rX` und `chown -R <user>` auf dem *ganzen aktuellen Ordner*.
  In `/etc` hätte das `/etc/shadow` lesbar gemacht und sudo und ssh zerstört. Das ist entfernt.
* `rm` konnte ganze Systemordner löschen. Jetzt gibt es feste Sperren, die Daemon und Client gleichermaßen prüfen.
* Konsole: `sudo`, `apt`, Pipes, `;`, `>`, Variablen und `cd` gingen nicht. Lange Befehle brachen nach 20 s ab, und Fehlerausgaben verschwanden.
  HTML in der Ausgabe wurde ausgeführt bzw. verschluckt. Jetzt gibt es das echte Terminal, und Einzelbefehle laufen in einer bash mit Rückgabewert.
* Die Buttons „apt update/upgrade“ konnten nie funktionieren, weil `apt` nicht erlaubt war.
* Ordner-Uploads mit mehreren Unterordnern brachen ab, weil mehrere Befehle über eine Verbindung liefen.
* Download-Fehler wurden verschluckt, und trotzdem wurde Erfolg gemeldet. Upload-Prüfsummenfehler wurden nicht erkannt.
* Dateinamen mit Leerzeichen wurden abgeschnitten (`ls`-Auswertung). Jetzt kommt die Liste als JSON.
* Der Button „Key auf Server hinterlegen“ legte nur einen Ordner an. Jetzt wird wirklich eingetragen und getestet.
* Fünf Fehlversuche über den Tunnel sperrten 127.0.0.1 und damit alle Nutzer für zehn Minuten.
* Der Editor änderte den Besitzer bearbeiteter Systemdateien. Jetzt bleiben Besitzer, Rechte, Symlinks und Zeilenenden erhalten.
* Eigene Befehle erschienen erst nach dem Öffnen der Einstellungen. Das Bearbeiten mehrerer Profile verlor Änderungen.
* Fest eingebaute Pfade sind entfernt. Jedes Profil hat jetzt eigene Lesezeichen („➕ Aktuellen Ordner merken“).

## Tests

```bash
python -m unittest discover -s tests -v
```

Rund 250 Tests, u. a.: Vergleich Rust-Kern ↔ Python (über 200 000 Musterprüfungen, 1 500 zufällige
Abgleich-Situationen mit allen Einstellungen, echte Ordnerlisten mit Verknüpfungen und Datenbank-Arbeitsdateien), Daemon-Protokoll Ende-zu-Ende (Signaturen, Replay, Manipulation, Upload und Download mit
Prüfsumme, Rechte, Symlinks, Löschsperren, Live-Ausgabe mit Abbruch), Fortsetzen abgebrochener Übertragungen und
Neuverbinden, Verschieben, Suche, Ordner-Sync (jeder Fall dreimal: PC ↔ PC, PC ↔ Server mit Daemon, PC ↔ Server
über reines SSH – Konflikte, Papierkorb, Notbremse, Vorschau, Wiederholt-Wächter, Verbindungsabbruch), jede
Ausnahme-Gruppe mit Treffern und Nicht-Treffern, Statusauswertung, Compose, Terminal-Rahmenzeichen, Tresor,
Schlüssel, Profil-Migration. Rust-Teil: `cargo test --manifest-path rust/vanguard_sync_core/Cargo.toml
--no-default-features`. Unter Windows und macOS werden die Tests mit Daemon bzw. SSH-Server übersprungen,
weil diese Seite nur auf Linux läuft.

## Bekannte Grenzen

* Mit rootless Docker kann der Daemon nicht auf den Host zugreifen. Dann arbeitet der Commander im Nur-SSH-Modus.
* Läuft auf dem Server noch der alte `vanguard_daemon` (v4, Port 50005), stört das nicht, weil v6 Port 50105 nutzt.
  Der alte Dienst kann bei Gelegenheit abgeschaltet werden (`sudo systemctl disable --now vanguard_daemon`).
* Programme mit Mausbedienung im Terminal (z. B. `mc` mit Maus) werden nur über die Tastatur bedient.
* Ordner-Sync und Sicherungen laufen, solange der Commander läuft (auch nur als Symbol neben der Uhr).
  Von der `.gitignore` gilt nur die im obersten Ordner, Ausnahmen mit `!` werden
  nicht unterstützt (solche Dateien bleiben ausgeschlossen).

## Aufbau

```
run_commander.py              Startpunkt
vanguard_commander/
  config.py  paths.py         Profile und Ablageorte (ohne Secrets)
  vault.py                    verschlüsselter Passwort-Tresor
  applog.py                   Logdatei, Fehlerfang
  remember.py                 Master-Passwort merken (DPAPI / Schlüsselbund / secret-tool)
  keys.py                     Ed25519 erzeugen und auf dem Server hinterlegen
  ssh.py                      paramiko: Anmeldung, Host-Keys, exec, SFTP, Kanäle
  protocol.py                 Daemon-Protokoll v5 (Client)
  backends.py                 DaemonBackend (root) / SshBackend (Fallback)
  transfer.py                 Übertragen: parallel, Fortsetzen, Neuverbinden, Verschieben
  servercopy.py               Kopieren/Verschieben auf dem Server selbst (Strg+X/C/V)
  search.py                   Suche in allen Unterordnern (lokal und Server, auch BusyBox)
  sync/                       Ordner-Sync ohne Qt: engine.py (Drei-Wege-Vergleich, Vorschau, Notbremse),
                              sides.py (PC- und Server-Seite, Papierkorb), state.py (SQLite je Paar),
                              excludes.py + default_excludes.json (Ausnahme-Gruppen),
                              core.py (Rust-Kern oder Python-Rückfall), decide_py.py (Entscheidung in Python)
                              relay.py (Sicherung von Server zu Server)
  i18n.py  lang/en.py         Sprache: tr() für die Oberfläche, tr_msg() für Meldungen von Sync-Kern und Daemon
  autostart.py  updates.py    Mit dem Rechner starten, Hinweis auf neue Versionen
  imagefile.py                Bildvorschau: eingebettete JPEGs in RAW-Dateien, EXIF
  archive.py  cron.py  dbdump.py  seccheck.py   Befehle für Archive, Cronjobs, Dumps und den Sicherheits-Check
  monitor.py  history.py      Warnungen und Verlauf
  forwards.py  sshconfig.py   Port-Weiterleitung, Import aus ~/.ssh/config
  configbackup.py             Einstellungen sichern und wiederherstellen
  presets.py                  Vorlagen für eigene Buttons
  serverinfo.py               Server-Status, Docker-, Compose- und systemd-Befehle samt Auswertung (ohne Qt, testbar)
  termfilter.py               Rahmen-/Linienzeichen fürs Terminal
  deploy.py                   Daemon automatisch per Docker bereitstellen
  server/vanguard_node_daemon.py   Server-Skript (nur Standardbibliothek)
  ui/                         Oberfläche (PyQt6, Terminal mit pyte)
rust/vanguard_sync_core/      Sync-Kern in Rust (PyO3): Muster, Auflistung, SHA-256, Entscheidung –
                              ohne Python-Anbindung auch als Rust-Bibliothek nutzbar
tests/                        Unittests
build/                        PyInstaller-Spec und Build-Skripte je System
```

## Autor

Entwickelt von **Reiner Ugele** ([@ReinerUgele](https://github.com/ReinerUgele)).
Vanguard Commander ist als Verwaltungswerkzeug für meine eigenen Server-Projekte entstanden und steht jetzt allen frei zur Verfügung.

## Lizenz

Vanguard Commander ist freie Software unter der **GNU General Public License v3.0 oder neuer** (`LICENSE`).
Du darfst es nutzen, verändern und weitergeben – Änderungen, die du weitergibst, bleiben ebenfalls frei.
Es wird **ohne jede Gewährleistung** bereitgestellt. Verwendete Fremdsoftware: `THIRD_PARTY_NOTICES.md`.
