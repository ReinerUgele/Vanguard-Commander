<p align="center"><img src="docs/banner.png" alt="Vanguard Commander" width="100%"></p>

<p align="center">
  <a href="LICENSE"><img alt="License: GPL v3" src="https://img.shields.io/badge/license-GPL--3.0--or--later-3fb950"></a>
  <img alt="Platforms" src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-61afef">
  <img alt="Python" src="https://img.shields.io/badge/python-3.10%2B-e5c07b">
  <img alt="Status" src="https://img.shields.io/badge/status-beta-c678dd">
</p>

[Deutsch](README.de.md) · **English**

# Vanguard Commander

**A desktop app to manage your Linux servers and NAS devices:** dual-pane file manager, folder sync, backups,
Docker & Docker Compose, systemd services, live logs, firewall and real SSH terminals – in one window, for Windows, macOS and Linux.

No web panel to expose, no agent to install by hand: Vanguard Commander connects via SSH and, if Docker is
available, deploys a small signed helper daemon on the server automatically. Without Docker it works over plain SSH.

> **Beta.** The user interface is available in **English and German** (follows your system, switchable under
> *Settings → General*). More languages are welcome – see [CONTRIBUTING.md](CONTRIBUTING.md).

## Screenshots

| Files | Docker & Compose | Terminal |
|---|---|---|
| ![Files](docs/screenshots/files.png) | ![Docker](docs/screenshots/en/docker.png) | ![Terminal](docs/screenshots/terminal.png) |
| **Sync & backups** | **Services** | **Firewall** |
| ![Sync](docs/screenshots/en/sync.png) | ![Services](docs/screenshots/en/services.png) | ![Firewall](docs/screenshots/firewall.png) |

## Features

* **SSH key login** – create an Ed25519 key and install it on the server with one click; SSH agent support
  (Windows OpenSSH agent, Pageant, macOS/Linux ssh-agent); host key pinning
* **Dual-pane file manager** – drives & places, drag & drop (also from Explorer/Finder), rename, built-in editor
  that keeps owner, permissions, symlinks and line endings; protection against deleting system directories
* **Automatic refresh** – new, changed and deleted files appear by themselves (local at once, server within 5 s)
* **Transfers** that resume after an interruption, "only new and changed files", time estimate, small files in
  parallel, file dates kept
* **Folder sync** PC ⇄ server: both ways or one way, SHA-256 per file, conflict decision with undo, sync recycle bin with size
  limit, emergency brake, preview before the first run, folder tree with checkboxes, safe default exclusions
  (caches, environments, secrets, OS files), `.gitignore` support, side-by-side comparison of conflicting text files
* **Several servers at once** – every sync pair keeps its own connection, no matter which server is selected
* **Backups that start by themselves** – PC → server or **server → server** (e.g. mini PC → NAS) as soon as the target is
  switched on; never deletes, keeps old versions, SHA-256 on both ends, resumes after an interruption
* **Runs in the background** – tray icon, notifications (new files, conflicts, finished backups), optional autostart
* **Move** between local and server (Shift+F6, Shift-drag) and **copy/move on the server itself** with
  Ctrl+X / Ctrl+C / Ctrl+V – the server does the work, nothing goes over the network
* **Search in all subfolders** – local and on the server (from the current folder or everywhere), wildcards like
  `*.py`, works on NAS devices with BusyBox too
* **NAS devices** (WD My Cloud, Synology, any SSH-capable box with BusyBox) – ready-made profile templates, no
  Docker needed; copying and moving on the NAS is done by the NAS itself
* **Docker & Compose** – one list of projects with their containers: start, stop, restart, update, live logs, shell in the
  container, details (secrets masked), CPU/RAM, plain-text state ("keeps restarting", failed health check), selective
  clean-up that never touches volumes; compose files are found automatically
* **Services** – systemd services, timers and user services: state, start/stop, autostart, live journal
* **Real SSH terminals** – interactive PTY sessions in tabs: `sudo`, `nano`, `htop`, `mc`, tab completion,
  correct box-drawing characters
* **Live log windows** – containers, compose projects, systemd journal, the daemon itself
* **Server status** – CPU, RAM, disk and load in the header
* **Custom buttons** – your own server commands with groups, root flag, confirmation and per-server visibility;
  28 ready-made presets (system, maintenance, Docker, network, security)
* **UFW firewall** tab, **encrypted password vault** (AES-256-GCM) with optional "remember on this computer"
* **Privacy mode** 🕶️ (Ctrl+Shift+P) – hides server names, IPs, user names and local paths, ready for screenshots
* **Image preview** – JPEG, PNG, GIF, WebP, TIFF (also 16 bit) and **camera RAW** (CR3, CR2, NEF, ARW, DNG, RAF …), local and
  directly on the server: browse a folder with the arrow keys, zoom, camera data. Only the embedded preview of a RAW file is
  transferred, usually less than 1 MB
* **Server tab** 🩺 – history curves for CPU, RAM, disk and load; a read-only **security check** (SSH, open ports, firewall,
  updates, certificates); **cron jobs** in plain words; **database dumps** (PostgreSQL, MySQL/MariaDB, MongoDB, SQLite), also
  scheduled; **port forwarding** to databases and web interfaces
* **Warnings** – disk full, container crashed, server unreachable, backup overdue
* **Jump host** support, import from `~/.ssh/config`, **one command on several servers**
* **Archives and permissions** – pack and unpack on the server, permissions and owner in a dialog
* **Settings backup** – daily copies, export and import; **dark and light** theme
* **English and German** user interface
* Keyboard driven – press **F1** for all shortcuts

## Download

Get the latest build from **[Releases](../../releases)**:

| System | File | First start |
|---|---|---|
| Windows 10/11 | `…-Windows.exe` | SmartScreen: *More info → Run anyway* (unsigned) |
| macOS 12+ Apple Silicon | `…-macOS-AppleSilicon.zip` | *System Settings → Privacy & Security → Open Anyway* |
| macOS 12+ Intel | `…-macOS-Intel.zip` | same as above |
| Linux x86_64 | `…-Linux-x86_64.tar.gz` | `chmod +x VanguardCommander && ./VanguardCommander` |

Older Macs (macOS 10.14–11): build locally with `build/build_macos.sh` – it picks a matching Qt version
(step-by-step guide in German: `ANLEITUNG_MAC.txt`).

## Getting started

1. **⚙️ Settings → Profiles → New**: host, SSH port, user.
2. **"Install key on server"**: asks once for the SSH password, installs the key, tests it – no password from now on.
3. **Connect** (Ctrl+K). If Docker runs on the server, the daemon is deployed automatically.

## How it works

```
 Desktop app ──SSH──▶ server
   │                    ├─ SFTP / shell / PTY terminals
   └─ SSH channel ─────▶├─ 127.0.0.1:50105  vanguard-node daemon (Docker container, root on the host)
                        └─ ~/.vanguard/     daemon script + secret (0600)
```

* The daemon runs as Docker container `vanguard-node` (`--privileged --pid=host --network=host`) and switches into
  the host namespaces – file operations and commands act on the host as root, without sudo prompts.
* Requests and responses are signed (HMAC-SHA256, time window, one-time nonce). Details: [SECURITY.md](SECURITY.md).
* **Honest note:** whoever can log in as that SSH user can act as root through the daemon – just like any member of
  the `docker` group. Protect the account with SSH keys.
* Without Docker (or with the daemon disabled per profile) everything works over SSH as the logged-in user;
  root commands use `sudo` with the password from the vault.

## Build from source

```bash
pip install -r requirements.txt
python run_commander.py                 # run from source
python -m unittest discover -s tests    # tests
pip install ./rust/vanguard_sync_core   # optional: Rust sync core (needs Rust from rustup.rs)
```

The folder-sync decisions (exclusions, local listing, SHA-256, per-file decision with all safety rules) run in a
**Rust core** (`rust/vanguard_sync_core`, PyO3). Without it the same logic runs in Python – differential tests make
sure both always give the same result. The build scripts and GitHub Actions compile the Rust core automatically.

Executables (PyInstaller): `build\build_windows.bat`, `build/build_macos.sh`, `build/build_linux.sh`.
GitHub Actions builds all platforms: **Actions → Build → Run workflow**; pushing a tag like `v6.7.0-beta2`
creates a release with all files attached.

Settings live outside the program folder (`%APPDATA%\VanguardCommander`, `~/Library/Application Support/
VanguardCommander`, `~/.config/VanguardCommander`) – nothing personal is compiled into the executable.

## Contributing

Issues and pull requests are welcome – see [CONTRIBUTING.md](CONTRIBUTING.md).
Security issues: please report privately, see [SECURITY.md](SECURITY.md).

## License

Vanguard Commander is free software: **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
You may use, study, change and share it; shared modifications stay free as well.
It comes **without any warranty**. Third-party components: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## About

Made by **Reiner Ugele** ([@ReinerUgele](https://github.com/ReinerUgele)).

Vanguard Commander started as the admin tool for my own server projects and is now free for everyone.
<!-- Platz für ein, zwei Sätze zu LUNA Centauri mit Link, sobald es eine Projektseite gibt. -->
