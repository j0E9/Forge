#!/usr/bin/env bash
# Builds Forge for Linux x86_64 as a PyInstaller onedir bundle and packs it
# into dist/Forge-linux-x86_64.tar.gz.
#
# Run on a Linux host with Python 3.11+ and Tk (Debian/Ubuntu: python3-tk),
# or from Windows/macOS through Docker:
#   docker run --rm -v "$PWD":/src -w /src python:3.11-bookworm bash scripts/build_linux.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

APP=Forge
PY="${PYTHON:-python3}"
VENV="${BUILD_VENV:-/tmp/forge-build-venv}"
WORK="${BUILD_WORK:-/tmp/forge-build-work}"
OUT="dist/linux"

"$PY" -c "import tkinter" || { echo "tkinter missing: install python3-tk" >&2; exit 1; }

"$PY" -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip pyinstaller

# Tests run under a virtual display when one is available.
"$VENV/bin/python" -m unittest discover -s tests

rm -rf "$OUT/$APP" "$WORK"
"$VENV/bin/python" -m PyInstaller --noconfirm --clean --windowed --name "$APP" \
    --distpath "$OUT" --workpath "$WORK" --specpath "$WORK" \
    --add-data "$ROOT/src/assets:assets" \
    --paths "$ROOT/src" \
    --collect-submodules tools \
    --hidden-import config --hidden-import providers --hidden-import agent_support \
    --hidden-import task_manager --hidden-import task_planner \
    "$ROOT/src/app.py"

cp README.md "$OUT/$APP/"
tar -C "$OUT" -czf "dist/$APP-linux-x86_64.tar.gz" "$APP"
echo "Built dist/$APP-linux-x86_64.tar.gz"
