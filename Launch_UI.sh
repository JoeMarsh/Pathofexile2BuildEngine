#!/usr/bin/env bash
set -u
cd "$(cd "$(dirname "$0")" && pwd -P)" || exit 1

echo "========================================================"
echo "  Path of Exile 2 Build Engine - Local Web GUI Launcher"
echo "========================================================"
echo

if [ ! -x ".venv/bin/python" ]; then
    echo "[1/3] Creating Python virtual environment..."
    if ! python3 -m venv .venv; then
        echo "ERROR: Python 3.11+ with venv is required (e.g. pacman -S python / apt install python3-venv)."
        exit 1
    fi
    echo "[2/3] Installing PoE2 Build Engine..."
    if ! .venv/bin/python -m pip install -e .; then
        echo "ERROR: Failed to install dependencies."
        exit 1
    fi
fi

if [ ! -f "data/cache/gems.json" ]; then
    echo "[3/3] Bootstrapping Headless Path of Building 2 + game data..."
    if ! .venv/bin/poe2-engine setup; then
        echo "ERROR: Failed to set up Path of Building 2. Make sure Git and LuaJIT are installed"
        echo "       (Arch: pacman -S git luajit | Debian/Ubuntu: apt install git libluajit-5.1-2 | macOS: brew install git luajit)."
        exit 1
    fi
fi

echo "Launching Web GUI at http://127.0.0.1:8765 ..."
exec .venv/bin/poe2-engine ui