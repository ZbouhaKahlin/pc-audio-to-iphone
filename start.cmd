@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   AirPods WiFi Audio Bridge
echo ============================================
echo.

rem The Python versions all pinned packages exist for. No quotes around the whole:
rem they would end before the "<", which then reads a file.
set ISGOOD=-c "import sys; sys.exit(not (3, 10) <= sys.version_info < (3, 15))"

rem Also not good: a .venv whose Python has been uninstalled since.
if exist ".venv\Scripts\python.exe" ".venv\Scripts\python.exe" %ISGOOD% >nul 2>&1 && goto packages

rem Find a Python for the first run. Prefer 3.12, which everything is tested on. Order:
rem   py -3.12  ->  python (whatever is on PATH)  ->  py -3
rem Without Python, Windows has a "python" that only opens the Store. It fails the test.
set "PYEXE="
py -3.12 --version >nul 2>&1 && set "PYEXE=py -3.12"
if not defined PYEXE ( python %ISGOOD% >nul 2>&1 && set "PYEXE=python" )
if not defined PYEXE ( py -3 %ISGOOD% >nul 2>&1 && set "PYEXE=py -3" )

if not defined PYEXE call :get_python
if not defined PYEXE (
    echo.
    echo ERROR: Python is missing. Install Python 3.12 from python.org and tick
    echo "Add python.exe to PATH", then run this again.
    echo.
    pause
    exit /b 1
)
echo First run detected - setting up Python environment...
echo.
%PYEXE% -m venv --clear .venv
if errorlevel 1 (
    echo.
    echo ERROR: could not create the virtual environment.
    echo Make sure Python 3.12 is installed and on your PATH.
    echo.
    pause
    exit /b 1
)

:packages
rem Also after a setup that was cut short, and when a newer version needs other packages.
fc /b requirements.txt ".venv\installed.txt" >nul 2>&1
if errorlevel 1 (
    echo Installing what this program needs...
    rem A setup that was cut short very early has no pip yet.
    ".venv\Scripts\python.exe" -m pip --version >nul 2>&1 || ".venv\Scripts\python.exe" -m ensurepip >nul
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo.
        echo ERROR: that did not work, see the messages above. Is this PC online?
        echo Run this again to try once more.
        echo.
        pause
        exit /b 1
    )
    copy /y requirements.txt ".venv\installed.txt" >nul
    echo.
    echo Setup complete.
    echo.
)

echo Starting... Scan the code below with your iPhone's camera, then tap START.
echo.
echo The first time, Safari warns that the page is not private. That is expected:
echo it comes from your own PC. Tap "Show Details", then "visit this website".
echo.
echo Press Ctrl+C in this window to stop.
echo.

".venv\Scripts\python.exe" server.py %*

echo.
echo Server stopped.
pause
exit /b

:get_python
where winget >nul 2>&1 || exit /b
echo This program needs Python, which is free. This PC has none, or not a fitting one.
choice /c YN /m "Download and install Python 3.12 now, from python.org through Windows' own installer"
if errorlevel 2 exit /b
call winget install -e --id Python.Python.3.12 --scope user --accept-source-agreements --accept-package-agreements
rem This window does not know the new PATH yet.
set "FOUND=%LocalAppData%\Programs\Python\Python312\python.exe"
if exist "%FOUND%" set PYEXE="%FOUND%"
echo.
exit /b
