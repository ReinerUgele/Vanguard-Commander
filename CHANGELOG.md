# Changelog

## 6.7.0 Beta 2

### Fixed
- **The program crashed on start** (6.7.0 Beta 1, all systems with real windows). The build now starts the finished program once and stops with a message if that fails
- If the settings file is damaged and the profiles come from an old version 5 file, the message says so

## 6.7.0 Beta 1

### New: image preview
- **JPEG, PNG, GIF, WebP (animated too), TIFF (also 16 bit), BMP and camera RAW** – CR3, CR2, NEF, ARW, DNG, RAF, ORF, RW2 and more
- Works on the PC **and directly on the server**: of a RAW file only the embedded preview is transferred (usually less than 1 MB), full size when you zoom in
- Browse the whole folder with ← / →, zoom, 100 %, rotate the view, full screen; camera, lens, exposure and date in the info line. Open with double-click, space or F3

### New: tab "🩺 Server"
- **History** – curves for CPU, RAM, disk and load for up to 30 days, with a forecast when the disk will be full. Nothing is installed on the server
- **Security check** – SSH settings, open ports (including ports that Docker opens past ufw), firewall, missing updates, accounts, certificates, each with a fix. Read-only
- **Cron jobs** – shown in plain words with the next run; create, edit, turn off, run now. Changes are refused if the crontab was changed on the server in the meantime
- **Databases** – clean dumps of PostgreSQL, MySQL/MariaDB, MongoDB (containers or installed directly) and SQLite, now or on a schedule with a limit for old dumps. Passwords stay inside the container
- **Port forwarding** – make databases and web interfaces of the server available on this PC only

### New: warnings
- Disk full, container crashed, server unreachable, backup overdue – as a notification and as a button in the header; every problem is reported once, then at most daily
- "Monitor in the background" per profile for servers you are not connected to

### New: connections
- **Jump host** (another profile, like `ProxyJump`), also for sync and backups. The connection is never made directly if the jump host is unavailable
- **Import from `~/.ssh/config`**
- **One command on several servers** with the output of each

### New: files
- **Permissions and owner** in a dialog – recursive without making files executable by accident
- **Pack and unpack** on the server (tar.gz, tar.zst, tar.xz, zip; unpacks 7z and rar if installed), always into a new folder

### Settings and safety
- Settings are copied every day and **restored automatically if the file is damaged** (before: the app started empty without a word)
- **Export and import** of all settings including the encrypted vault, without private SSH keys. Imported sync pairs start paused on a new computer
- **Vault locks itself** after a pause or when Windows is locked (optional)
- **Question before pasting several lines** into the terminal when they would run at once
- **Light theme**

## 6.6.0 Beta 3

Security release – please update, especially on Windows.

### Security
- **Downloads can no longer leave the chosen folder.** File names come from the server; a name such as `..\..\x.bat` is legal on Linux but a path on Windows. A manipulated server – or anyone allowed to create files in a folder you download – could have placed files elsewhere on the PC. Such names are now refused and listed. The folder sync was already protected
- **File names are never treated as HTML.** A file called `<img src=…>` could make a message or the progress window load an image, on Windows even from a foreign network share. All messages, tooltips and labels with names from the server are plain text now
- **Daemon 5.2.3:** protected files (`/etc/shadow`, `sudoers` …) are now also recognised when the path leads through a linked folder; partial uploads never follow links, owner and permissions are set on the open file instead of by name
- **Terminal:** control characters are removed when pasting, so copied text cannot leave paste mode unnoticed and run commands
- **Sync core 0.2.1:** PyO3 updated to 0.29 (two advisories for the old version; the affected functions were not used here)
- **Vault:** stronger key derivation (scrypt N = 2^17). Existing vaults are upgraded when they are opened next time; the master password stays the same

### Fixed
- **Editor:** if the file was changed or deleted while it was open, saving now asks first instead of silently overwriting. With "No" your text is copied to the clipboard
- A command with endless output can no longer fill the memory of the server or the PC
- Terminal: an escape sequence that never ends (e.g. `cat` on a binary file) no longer swallows all further output

## 6.6.0 Beta 2

### New: English user interface
- The whole program is available in **English and German** – windows, tooltips, questions, error messages, notifications, sync log and the messages of the server daemon
- Follows the system language on the first start; can be changed under *Settings → General → Language* (the app offers to restart itself)
- Existing settings, sync pairs and sync databases stay valid in both languages; names you gave yourself are never translated
- Dates and numbers follow the language
- For contributors: a new language is one file (`vanguard_commander/lang/`); tests report every missing text

## 6.6.0 Beta 1

### New: several servers at once
- Every sync pair now keeps **its own connection** – it no longer matters which server is selected at the top. One run per server plus one backup can be active at the same time
- Background connections never ask and never guess: passwords only come from the vault, unknown or changed host keys are never accepted, a rejected login is not repeated (no fail2ban lockout), a server that is switched off is looked for quietly
- Questions (preview, conflicts, emergency brake) appear one after the other and only when the window is open

### New: backups
- **"🛟 Neue Sicherung …"** copies a folder from the PC **or from another server** (e.g. mini PC → NAS) and starts by itself as soon as the target is switched on
- Never deletes at the target, keeps old versions (default: forever), SHA-256 is computed on both servers, interrupted runs continue. Source and target on the same server (second disk) are copied directly there

### New: tray icon, notifications, autostart
- The app can keep running next to the clock; notifications for new files, finished backups and anything that needs a decision (only while you are not working in the window)
- Start with the computer (current user only), menu with "sync everything now" and "pause sync". A second start brings the running window to the front instead of syncing the same folders twice

### New: tab "⚙️ Dienste" (systemd)
- Services, timers and user services: state, memory, autostart, start/stop/restart, live journal, edit and reload unit files. Shows your own services first; warns before stopping SSH or the network

### Docker tab reworked
- **One list** with compose projects and their containers instead of two areas with 15 buttons: start, stop, restart, update, logs, shell, details, remove. "Status", the static "Logs" and "Image laden" are gone – the list, the live log and "Aktualisieren" do the same and more
- New: shell inside a container, details (secrets masked), CPU/RAM per container, rebuild, edit and check compose files, clean-up with a choice (volumes are never touched)
- State in plain words: "keeps restarting", failed health check, exit codes – these used to look like a healthy "Up"
- **Fixed:** a project started under its own name (`docker compose -p …`) was created a **second time** by Up/Restart instead of being used; name, folder and env file are now kept
- **Fixed:** the automatic refresh every 8 seconds dropped multi-selections and could switch the selected compose project – the next button then acted on the wrong one
- **Fixed:** one image that cannot be pulled (built locally) no longer blocks the update of all others
- **Fixed:** stopping `vanguard-node` cut the app's own connection; it is protected now. Clean-up no longer removes stopped containers without naming them
- Servers without Docker show a clear hint instead of "command not found"

### More
- **Compare conflicting versions** side by side, line by line, in the conflict dialog
- **Update hint:** looks at GitHub once a day and shows a button when there is a newer version. Nothing is downloaded; can be switched off
- New settings page "Allgemein"
- Fixed: renaming a profile left its sync pairs without a server
- Fixed: settings saved while a sync was running could undo a pause set in the meantime
- Closing the live window of a running action asks before aborting it
- Hashing very large files on slow NAS devices no longer runs into a time limit

## 6.5.0 Beta 2

### Fixes: no missed changes, no false deletions
- A file that changed on the source **while a sync was still running** was recorded with its new date but the old content – the new version was then never transferred. The state from before the transfer is recorded now. After the update, every file ever transferred is checked once by SHA-256, so changes missed by older versions are repaired
- A folder that is **temporarily unreadable** (permissions, locked) is no longer taken for deleted: nothing is changed below it on either side until it can be read again, and the sync tab says so
- If the folder of an existing pair is **gone** (drive not mounted, folder renamed), the sync stops with a message instead of creating an empty folder and emptying the other side. If a side is suddenly **empty**, the emergency brake asks – also for small pairs
- A target file saved in the moment before it would be overwritten is left alone; the next run treats it as a conflict
- Files that change during the transfer are no longer reported as errors; they follow with the next run

### Faster
- **Listing the server over plain SSH** takes one `find` call instead of several round trips per folder. A run without changes on 400 folders: 6.3 s → 0.1 s (1 ms network), 17 s → 0.2 s (4 ms). NAS devices without GNU find keep using SFTP. Downloading whole folders benefits as well
- Each side is listed once per run instead of twice; the recycle bin is only measured when something changed (otherwise every 6 hours)
- The state database no longer grows without limit: runs without changes are removed after 7 days, everything after 180 days

### Internal
- Rust core 0.2.0 (reports unreadable folders), daemon 5.2.2 – both are updated automatically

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
