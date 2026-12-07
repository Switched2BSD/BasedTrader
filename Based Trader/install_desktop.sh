#!/usr/bin/env bash
# Install the menu entry for the current user, with paths rewritten for this
# checkout (the repository may live anywhere, including a path with spaces).
set -euo pipefail
APPDIR="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.local/share/applications"
mkdir -p "$DEST"

sed \
  -e "s|^Exec=.*|Exec=\"$APPDIR/run_gui.sh\"|" \
  -e "s|^Path=.*|Path=$APPDIR|" \
  -e "s|^Icon=.*|Icon=$APPDIR/data/icon.png|" \
  "$APPDIR/basedtrader.desktop" > "$DEST/basedtrader.desktop"
chmod 644 "$DEST/basedtrader.desktop"
echo "Installed: $DEST/basedtrader.desktop"
echo "Launch BASED TRADER from the applications menu, or run: $APPDIR/run_gui.sh"
