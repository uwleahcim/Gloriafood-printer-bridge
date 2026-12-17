#!/bin/bash
# Starts the phone scanner: open the link it shows on a phone or tablet on the
# restaurant Wi-Fi and scan order tickets with the camera.
# Safe to run next to the order printer, on this computer or another one:
# it only marks scanned orders ready and never polls GloriaFood or prints.
# Add --dry-run to try it without saving anything.
cd "$(dirname "$0")" || exit 1
export PYTHONWARNINGS=ignore
PY="$HOME/gloriafood-venv/bin/python"
[ -x "$PY" ] || PY=python3
exec "$PY" scan_server.py "$@"
