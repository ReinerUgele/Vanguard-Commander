# Changelog

## 6.5.0 Beta 1

### New: sync core in Rust
- What decides whether a sync is right or wrong now runs in **Rust** (`rust/vanguard_sync_core`, PyO3): exclusions incl. detection by content, listing the PC side, **SHA-256 (in parallel)** and the per-file decision with all safety rules (unreadable files, names impossible on this PC, open databases, conflict modes, first sync with an original, one-way rules). Python only moves the data (SSH, daemon, recycle bin, log)
- **Same results guaranteed:** differential tests compare Rust and Python on more than 200,000 pattern checks, 1,500 random sync situations with every setting and real folder listings (links, database work files, environments). The whole sync test suite runs with both cores
- The Python version stays as a **fallback** – if the Rust core is missing, nothing changes except speed. `VANGUARD_SYNC_CORE=python` forces it
- The sync tab shows which core is working ("⚙️ Sync-Kern: Rust 0.1.0"); every run records it in its log
- The Rust crate also works without Python (`--no-default-features`) – the planned base for Nemeton's sync

### Security
- File names coming from a server are checked before anything is written on the PC: names with `..`, absolute paths, `\` or drive letters (Windows) are rejected and logged – a manipulated server or daemon can no longer make the sync write outside the sync folder
- Links (symlinks/junctions) inside a sync folder can no longer redirect writes outside it – on the PC and on the server (where the daemon writes as root, every target folder is resolved and checked first)
- Hashing skips anything that is not a regular file (a FIFO would block the sync)
- File names are never interpreted as HTML in the sync dialogs

### Fixes
- A pair could start a sync while its settings dialog was open; it now waits until the dialog is closed
- Rust core: file sizes are handled as signed numbers (a server reporting an odd size can no longer stop a sync) and hashing uses at most 4 files at once (fast on SSDs without thrashing a hard disk)

### Build
- `build_windows.bat`, `build_linux.sh` and `build_macos.sh` compile the Rust core automatically when Rust is installed (rustup.rs; on Windows plus the Visual Studio Build Tools) and print which core is used
- GitHub Actions installs Rust, runs `cargo test`, builds the core for every platform and stops if it would be missing from the build

## 6.4.0 Beta 2

### New in Beta 2
- **Conflicts in two-way sync pairs:** per pair choose **ask** (default for new pairs), server wins, PC wins, or keep both. "Ask" opens a decision dialog with size and date of both versions – the newer one is marked (★) and preselected, choosing the older one shows a warning
- **Undo for conflict decisions:** the version not chosen is never deleted – it goes to the sync recycle bin of its side (even if the bin is off). "⚠️ Konflikte → Entschieden → Rückgängig" brings it back; the next run transfers it to the other side
- **Search results in their own window** (name, folder, size, date) with "Im Ordner anzeigen" (double-click), "Öffnen" and "Pfad kopieren". The file list stays where it is – typing or clearing the filter field only filters the current folder and never changes the folder

### New: Folder synchronisation (tab "🔁 Sync")
- Keep any folder on the PC in sync with any folder on a server (mini PC, vServer, NAS). Create pairs in the tab or by right-click in the file tab ("Ordner synchronisieren mit …" / "Diese beiden Ordner synchron halten")
- Per pair: direction (both ways / only up / only down), transfer deletions or "never delete", schedule (every X minutes – default 5 / on change / manual), pause that survives restarts
- **First sync with an original:** "Server is the original", "PC is the original" or "Merge" – the other side is aligned, with a preview first
- **One direction:** "source wins" (exact mirror) or keep conflict copies; **inbox mode** (files picked up at the target are not sent again). The source side is never written to
- **Folder tree with checkboxes:** the source folder with size and file count per folder; databases, caches, environments and secrets are marked. Unchecked = not synced
- **Default exclusions in groups:** OS leftovers (Windows/macOS/Linux), version control, Python, Node/web, caches, editor leftovers and **secrets** (`.env`, keys …) are excluded by default; databases, build output and editor settings can be switched on. Detection by content (`pyvenv.cfg`, `CACHEDIR.TAG`, `target/` next to `Cargo.toml`). Patterns from the source's `.gitignore` are used. Groups are defined in `sync/default_excludes.json`
- **Preview** before the first sync and after every change of the exclusions: files and size per folder, warnings for databases, secrets, live files and large amounts – nothing is transferred before confirmation
- Exclusions changed later: files already at the target can stay (default) or go to the target's sync recycle bin – never deleted at the source

### Sync safety
- SHA-256 per file, three-way comparison, write under a temporary name, verify on the target, then rename – never a half or wrong file
- Sync recycle bin (off / 1 / 7 / 30 days) with a **size limit** (default 2 GB per side, oldest entries first); optionally large files are only logged
- **Emergency brake** (more than 50 files or 20 % to delete/overwrite) and **repeat guard** (same file transferred more than 10× per hour → pause and ask)
- **Open databases are never touched** (`-wal`, `-shm`, `-journal` next to them)
- **Pairs must not overlap** (same folder or parent/subfolder, on the PC or on the same server)
- Run log with checksums; works with the daemon and over plain SSH (NAS/BusyBox)

### Also new
- **Automatic refresh** in the file tab – local changes at once, server within 5 s; selection and scroll position stay ("Auto" button)
- Local folders the recycle bin refuses can be deleted for good (with confirmation, cancellable)

### Fixes
- "🔍 Status" in the daemon section showed "docker: command not found" on servers without Docker (NAS, SSH-only mode) – it now says which mode the Commander is in and that no daemon is needed there; "Protokoll live" likewise
- Copy on the server (Ctrl+C → Ctrl+V) could rarely end with "return code -15" (daemon 5.2.1)
- A file that vanished on the other side during a sync was sent back as "new" on the next run
- Unreadable files (locked, no permission) are skipped instead of breaking the sync run; cancelling while reading changes nothing
- Names impossible on this PC (Windows: `: ? * < > | "`, CON/NUL …, trailing dot; names differing only in case) are skipped instead of failing every run
- Long paths (> 260 characters) work on Windows; only the top folder of a pair is watched (folders stay renamable in Explorer)
- Exclusions without "/" (e.g. `_archiv`) now also match folders, like `.gitignore`; `*.lock` is no longer excluded by default

## 6.4.0 Beta 1

* New: **folder tree with checkboxes** in the pair dialog (tab "Auswahl") – the source folder, local or on the
  server, with size and file count per folder; folders that look like databases, caches, environments or secrets are
  marked. Unchecked = not synced; the choice is written as patterns (`/Vault/`) into the pair's own exclusions, so
  tree and text field show the same list. Changeable at any time
* New: **default exclusions in groups** (tab "Ausnahmen"): sync internals and open databases (always), Windows,
  macOS, Linux, version control, Python, Node/web, caches, editor leftovers, **secrets** (`.env`, keys …; warning when
  switched off) – on by default; databases, build output and editor settings can be switched on. Detection by
  content: any folder with `pyvenv.cfg` (Python environment under any name), `CACHEDIR.TAG`, `target/` next to
  `Cargo.toml`. The groups live in `sync/default_excludes.json` (extendable without code changes, also via
  `sync_excludes.json` in the settings folder). `*.lock` is no longer excluded (lock files like `Cargo.lock` belong to
  the project); LibreOffice lock files `.~lock.*` are
* New: patterns from the source's **`.gitignore`** are used (option, on by default; `!` exceptions are not supported
  – such files stay excluded)
* New: **preview** before the first sync and after every change of the exclusions: files and size per top-level
  folder, warnings for databases, secrets, live files and large amounts (over 10,000 files or 1 GB). Nothing is
  transferred before confirmation
* New: exclusions changed while files are already at the target → "leave them" (default) or "move them to the
  target's sync recycle bin" (only files the sync put there and that are unchanged). Nothing is ever deleted at the
  source
* Safety: **pairs must not overlap** – the same folder, or a parent/subfolder of it, on the PC or on the same server
  is refused when saving and blocked for existing pairs (cause of flat copies landing in the wrong folder)
* Safety: **sync recycle bin with a size limit** per pair (default 2 GB per side; oldest entries are removed first,
  logged); optionally files above X MB are not kept, only logged. The bin size is shown in the overview
* Safety: **repeat guard** – if the same file is transferred more than 10 times within an hour, the pair pauses and
  asks: exclude it, keep syncing (wanted live file) or stay paused. Catches live databases and logs
* Change: default schedule **every 5 minutes**; shorter only after confirmation. "On change" checks the server every
  5 minutes (was 30 s) and runs at most once per minute
* New per pair (one direction only): **conflicts** – keep a conflict copy, or "source wins" (the target becomes an
  exact mirror; own edits at the target are replaced, own new files stay); **inbox** – files the target picks up
  (moves/deletes) are not sent again, only new or changed ones; **sync recycle bin** – off, 1, 7 or 30 days (the first
  alignment always uses it)
* Safety: with one direction the **source side is never written to** – nothing is created there (not even
  `.vanguard-sync`) and its recycle bin is not cleaned up. "Original" and direction must match (e.g. "only download"
  cannot be combined with "PC is the original")
* Review fixes: a file that cannot be read (locked by another program, no permission) is skipped instead of
  breaking the whole run; cancelling while the sync is still reading changes nothing; names that cannot exist on
  this PC (Windows: `: ? * < > | "`, CON/NUL …, trailing dot; Windows/macOS: names differing only in upper/lower
  case) are skipped instead of failing on every run; long paths (> 260 characters) work on Windows; only the top
  folder of a pair is watched (on Windows a watched folder cannot be renamed or deleted in Explorer); an exclusion
  without "/" (e.g. `_archiv`) now also matches folders, like .gitignore
* New: **"Erster Abgleich"** in the pair dialog – choose which side is the original: "Server ist das Original"
  (the PC is aligned to it), "PC ist das Original" (the server is aligned), or "Zusammenführen" (merge, nothing
  deleted). Aligning replaces differing files and moves files that exist only on the other side to its sync recycle
  bin. The Commander always shows what would happen and asks first. Afterwards the normal direction applies. Applies
  again when the folders of a pair are changed
* Safety (after the first real test): **open databases are never touched** – SQLite work files (`-wal`, `-shm`,
  `-journal`) are never synced, and a database with such a file next to it is skipped until it is closed
* Safety: the **first sync of a pair** always stops and asks first (see preview above)
* Fix: a file that was fetched and then vanished on the other side during the same run was sent back as "new" on
  the next run. Now it counts as deleted there. The run log now records the checksum actually transferred
* New: **folder synchronisation** – new tab "🔁 Sync". Keep any folder on the PC in sync with any folder on a server
  (any profile: mini PC, vServer, NAS). Create pairs in the tab or by right-click in the file tab ("Ordner
  synchronisieren mit …", or "Diese beiden Ordner synchron halten" for the folders shown left and right).
  Per pair: direction (both ways / only up / only down), transfer deletions or "never delete" (backups), own
  exclusions (e.g. folders that must never be synced), trigger (on change / every X minutes / manual), pause that
  survives restarts. Pairs run while the Commander is connected to their server.
* Safety: three-way comparison with SHA-256 per file (only each side's own clock counts), files are written under a
  temporary name, the checksum is recomputed on the target side, then renamed into place – never a half or wrong
  file at the target. Both sides changed → both versions are kept ("… (Konflikt helheim 2026-12-10 19-12).md").
  Overwritten and deleted files go to a sync recycle bin (`.vanguard-sync/papierkorb/<date>/`, 30 days). A deletion
  is only transferred if the other side is unchanged. Emergency brake: more than 50 files or 20 % to delete/overwrite
  → stops and asks. Log per run with checksums. Works with the daemon and over plain SSH (NAS/BusyBox).

## 6.3.0 Beta 2 (not released separately – included in 6.4.0 Beta 1)

* Fix (daemon 5.2.1): copying on the server (Ctrl+C → Ctrl+V) could rarely end with "return code -15" – the daemon
  ended the copy process in its last milliseconds after its output closed. It now waits for the process to finish
* New: **automatic refresh** – new, changed and deleted files appear by themselves: locally at once (the system
  reports changes), on the server within 5 s (a quiet listing, only while the file tab is visible and nothing is
  being dragged; large folders and running transfers every 15 s). Selection and scroll position stay. Toggle with
  the "Auto" button next to Refresh (on by default, saved)
* Fix: deleting local folders failed when the recycle bin refused them – folder larger than the bin may hold
  (typical for big image series), bin switched off for the drive, or drives without a bin (USB/network). The Commander now offers to delete them for good (with confirmation, in the background,
  cancellable; read-only files included). Drive roots and the home folder are refused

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
