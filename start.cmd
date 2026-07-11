@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   AirPods WiFi Audio Bridge
echo ============================================
echo.

rem Resolve a Python launcher for first-run venv creation. Prefer 3.12: the
rem pinned wheels (av, PyAudioWPatch) only ship for 3.12, so a machine whose
rem default "python" is newer (3.13/3.14) would fail to install. Order:
rem   py -3.12  ->  python (whatever is on PATH)  ->  py -3
set "PYEXE="
py -3.12 --version >nul 2>&1 && set "PYEXE=py -3.12"
if not defined PYEXE ( python --version >nul 2>&1 && set "PYEXE=python" )
if not defined PYEXE ( py -3 --version >nul 2>&1 && set "PYEXE=py -3" )

rem First run: create the virtual environment and install dependencies.
if not exist ".venv\Scripts\python.exe" (
    if not defined PYEXE (
        echo.
        echo ERROR: no Python found on PATH. Install Python 3.12 from python.org
        echo and tick "Add python.exe to PATH", then run this again.
        echo.
        pause
        exit /b 1
    )
    echo First run detected - setting up Python environment with %PYEXE% ...
    echo.
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo.
        echo ERROR: could not create the virtual environment.
        echo Make sure Python 3.12 is installed and on your PATH.
        echo.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\pip.exe" install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo ERROR: dependency install failed. See messages above.
        echo.
        pause
        exit /b 1
    )
    echo.
    echo Setup complete.
    echo.
)

echo Starting server... open the printed URL in Safari on your iPhone, then tap
echo Start to play this PC's audio through your AirPods.
echo.
echo The URL is https:// - Safari will warn the certificate is not trusted the
echo first time. That is expected (it is your own PC, self-signed). Tap
echo "Show Details" then "visit this website" to continue. Accepting it lets the
echo page keep your iPhone's screen awake during playback.
echo.
echo Press Ctrl+C in this window to stop.
echo.

".venv\Scripts\python.exe" server.py %*

echo.
echo Server stopped.
pause
