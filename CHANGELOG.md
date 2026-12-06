# Changelog

## 6.3.0 Beta 1

All changes since 6.2.0 Beta 2 (an earlier build of this state was published briefly as 6.2.0 Beta 3).

* New: **resume interrupted transfers** – a cancelled or broken upload/download keeps a hidden partial file
  (from 8 MB on) and continues from there next time. The partial name contains a key of the source's path, size and
  date, so a changed source starts over. Works over plain SSH (e.g. NAS) and with the daemon (daemon 5.2.0,
  updated automatically on the next connect)
* New: **"Nur neue und geänderte"** when files already exist – skips files that are the same size and not older at
  the destination. A cancelled folder transfer thus continues where it stopped. File dates are now kept on upload
  and download, so the comparison is exact
* New: **time estimate** in the transfer window (speed over the last 10 s, "noch ca. 12 min" / "1 h 05 min",
  elapsed time, resumed amount)
* New: **automatic reconnect during transfers** – if the SSH connection drops, the transfer waits and reconnects
  (up to 3 tries: after 3, 10 and 30 s) and continues with the same file (partial files make this lossless).
  If reconnecting fails, all workers stop at once with one clear message instead of failing every remaining file
* New: **move** between local and server – context menu "Verschieben", Shift+F6, or drag with Shift held. Each
  source file is deleted only after it arrived completely; skipped files stay; empty source folders are removed
* New: **copy and move on the server itself** – Ctrl+X / Ctrl+C on the server side, go to the target folder,
  Ctrl+V. The server does it with `cp -a` / `mv` (no data over the network); moving on the same disk is instant.
  Copy progress and remaining time via `du`, can be cancelled. Works on NAS devices (BusyBox) too
* New: **minimize during transfers** – "🗕 Minimieren" in the transfer window (or its minimize button) puts the
  whole Commander into the taskbar while copying continues. The taskbar title shows the progress ("37 % · Hochladen"),
  and the taskbar entry flashes when the transfer is done
* Faster: small files (< 16 MB) are transferred 3 at a time, large files one after another (parallel large files
  would only make an HDD seek); one SFTP session per worker instead of one per file; larger SSH window and read-ahead
* New: **search in all subfolders** – type a name in the filter field and press Enter (or click "Suchen").
  Scope "Ab hier" (current folder and everything below) or the whole server / whole drive. Wildcards `*` and `?`,
  path parts like `docs/*.md`, case-insensitive. Hits are listed with their path; download, upload, rename, delete
  and the editor work directly on them, "Im Ordner anzeigen" jumps to the folder. Runs in the background and can be
  stopped; works on GNU and BusyBox systems (e.g. NAS devices), the daemon is not needed
* "Up" and "Refresh" buttons are now drawn icons in different colours and larger – on Windows the emoji versions
  looked almost identical
* Tooltips for all buttons in the file tab (with keyboard shortcuts)
* Fix: a host entered as a web address (`http://192.168.2.176/`) failed with "getaddrinfo failed". Scheme, path
  and user are now stripped; `host:2222` sets the SSH port
* Fix: a wrong SSH password saved in the vault was reused on every attempt ("Anmeldung abgelehnt") without
  asking again. A rejected password is now removed from the vault and the password dialog opens again
* New: "➕ Neu" in the profile settings offers templates – Linux server, **WD My Cloud (OS 5)** (user `sshd`,
  password, no daemon, start in `/shares`) and **Synology (DSM)** – with a short setup hint. The SSH user field has
  a tooltip, and a rejected login now asks whether the SSH user is right

## 6.2.0 Beta 2

* Fix: cancelling a download in SSH-only mode froze until the connection was closed. paramiko requested the
  whole file in advance, so the cancel had to wait for the rest of it (for a 90 GB model: minutes, and RAM).
  Read-ahead is now limited, and a cancel cuts the SFTP channel at once (upload too)
* Fix: Esc in the transfer dialog only hid the window while the transfer kept running; it now cancels.
  The dialog shows "Breche ab …" until the transfer has really stopped

## 6.2.0 Beta 1 – first public release

Complete rewrite of the former internal tool (v5).

* Native desktop app for Windows, macOS and Linux (PyQt6), no external `ssh` binary needed
* SSH key login incl. one-click key creation and installation on the server; SSH agent support
* Encrypted password vault (AES-256-GCM), optional "remember on this computer" (DPAPI / Keychain / Secret Service)
* Server daemon deployed automatically as Docker container when Docker is available; SSH-only fallback otherwise
* Dual-pane file manager: drives/places, drag & drop (also from Explorer/Finder), rename, editor that keeps
  owner, permissions, symlinks and line endings, protection against deleting system directories
* Docker: containers, live logs, image pull, **Docker Compose** discovery (running projects, container labels,
  file search) with Pull & Up / Up / Restart / Down and live output
* Real SSH terminals (PTY) in tabs, correct box-drawing characters, sudo password helper
* Live log windows (containers, compose, daemon, journal)
* Server status in the header (CPU, RAM, disk, load)
* Custom buttons for server commands, 28 presets, per-profile buttons, confirmation for risky commands
* UFW firewall tab, keyboard shortcuts (F1), log file, crash protection
* Privacy mode 🕶️ (Ctrl+Shift+P) for screenshots: masks names, hosts, IPs, users and local paths in the display
