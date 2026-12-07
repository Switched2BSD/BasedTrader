#!/usr/bin/env bash
# BASED TRADER desktop launcher.  Uses .venv when the user created one.
set -euo pipefail
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ] && ".venv/bin/python" -c "import PyQt6" >/dev/null 2>&1; then
    PY=".venv/bin/python"
else
    PY="python3"
fi

if ! "$PY" -c "import PyQt6" >/dev/null 2>&1; then
    echo "PyQt6 is not installed for $PY."
    echo "Read DEPENDENCIES.md, or run:"
    echo "  python3 -m venv .venv && . .venv/bin/activate && pip install PyQt6"
    exit 1
fi

exec "$PY" basedtrader_gui.py "$@"
