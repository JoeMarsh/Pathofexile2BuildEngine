@echo off
setlocal
cd /d "%~dp0"

echo ========================================================
echo   Path of Exile 2 Build Engine - Local Web GUI Launcher
echo ========================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating Python virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo ERROR: Python 3.11+ is required. Install from https://www.python.org/downloads/
        pause
        exit /b 1
    )
    echo [2/3] Installing PoE2 Build Engine...
    ".venv\Scripts\python.exe" -m pip install -e .
    if errorlevel 1 (
        echo ERROR: Failed to install dependencies.
        pause
        exit /b 1
    )
)

if not exist "data\cache\gems.json" (
    echo [3/3] Bootstrapping Headless Path of Building 2 + game data...
    ".venv\Scripts\poe2-engine.exe" setup
    if errorlevel 1 (
        echo ERROR: Failed to set up Path of Building 2. Make sure Git is installed.
        pause
        exit /b 1
    )
)

echo Launching Web GUI at http://127.0.0.1:8765 ...
".venv\Scripts\poe2-engine.exe" ui
pause
