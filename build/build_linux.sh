#!/usr/bin/env bash
# Baut dist/VanguardCommander (eine ausführbare Datei). Auf Debian/Ubuntu vorher einmal:
#   sudo apt install python3-venv libxcb-cursor0 libxkbcommon-x11-0 libegl1
set -euo pipefail
cd "$(dirname "$0")/.."
[ -d .venv-build ] || python3 -m venv .venv-build
source .venv-build/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt -r requirements-build.txt
# Rust-Sync-Kern (ohne Rust: Python-Fassung, gleiche Ergebnisse) – Rust: https://rustup.rs
if command -v cargo >/dev/null 2>&1; then
    python -m pip install --force-reinstall --no-deps ./rust/vanguard_sync_core
else
    echo "WARNUNG: Rust fehlt (cargo nicht gefunden) – die App nutzt die Python-Fassung des Sync-Kerns."
fi
python -c "from vanguard_commander.sync import core; print('Sync-Kern:', core.name())"
python -m unittest discover -s tests -v
pyinstaller --noconfirm --clean --workpath .pyi-work build/vanguard_commander.spec
echo "Fertig: $(pwd)/dist/VanguardCommander"
