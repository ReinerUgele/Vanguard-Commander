@echo off
REM Baut dist\VanguardCommander.exe  (Voraussetzung: Python 3.11 oder neuer von python.org)
REM Per Doppelklick startbar: das Fenster bleibt am Ende offen, damit man Erfolg oder Fehler sieht.
setlocal
cd /d "%~dp0\.."
echo Vanguard Commander - Windows-Build in %CD%
echo.
set PY=py -3
where py >nul 2>nul || set PY=python
if not exist .venv-build (
    echo [1/6] Lege Build-Umgebung .venv-build an ...
    %PY% -m venv .venv-build || goto :fehler
)
call .venv-build\Scripts\activate.bat || goto :fehler
echo [2/6] Aktualisiere pip ...
python -m pip install --upgrade pip || goto :fehler
echo [3/6] Installiere Abhaengigkeiten ...
python -m pip install -r requirements.txt -r requirements-build.txt || goto :fehler
echo [4/6] Rust-Sync-Kern ...
where cargo >nul 2>nul
if errorlevel 1 (
    echo   WARNUNG: Rust fehlt ^(cargo nicht gefunden^) - die Exe nutzt die Python-Fassung des Sync-Kerns.
    echo   Gleiche Ergebnisse, nur langsamer. Rust installieren: https://rustup.rs
) else (
    python -m pip install --force-reinstall --no-deps .\rust\vanguard_sync_core || goto :fehler
)
python -c "from vanguard_commander.sync import core; print('  Sync-Kern:', core.name())" || goto :fehler
echo [5/6] Tests ...
python -m unittest discover -s tests || goto :fehler
echo [6/6] Baue die Exe mit PyInstaller ...
pyinstaller --noconfirm --clean --workpath .pyi-work build\vanguard_commander.spec || goto :fehler
echo Startprobe: das Fenster geht kurz auf und schliesst sich wieder ...
start "" /wait dist\VanguardCommander.exe --startprobe
if not "%errorlevel%"=="0" (
    echo   Die Exe ist gebaut, startet aber nicht richtig ^(Code %errorlevel%^).
    goto :fehler
)
echo.
echo Fertig: %CD%\dist\VanguardCommander.exe
if not defined CI pause
exit /b 0
:fehler
echo.
echo BUILD FEHLGESCHLAGEN - bitte die Meldung oben an Claude schicken.
if not defined CI pause
exit /b 1
