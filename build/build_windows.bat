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
    echo [1/5] Lege Build-Umgebung .venv-build an ...
    %PY% -m venv .venv-build || goto :fehler
)
call .venv-build\Scripts\activate.bat || goto :fehler
echo [2/5] Aktualisiere pip ...
python -m pip install --upgrade pip || goto :fehler
echo [3/5] Installiere Abhaengigkeiten ...
python -m pip install -r requirements.txt -r requirements-build.txt || goto :fehler
echo [4/5] Tests ...
python -m unittest discover -s tests || goto :fehler
echo [5/5] Baue die Exe mit PyInstaller ...
pyinstaller --noconfirm --clean --workpath .pyi-work build\vanguard_commander.spec || goto :fehler
echo.
echo Fertig: %CD%\dist\VanguardCommander.exe
if not defined CI pause
exit /b 0
:fehler
echo.
echo BUILD FEHLGESCHLAGEN - bitte die Meldung oben an Claude schicken.
if not defined CI pause
exit /b 1
