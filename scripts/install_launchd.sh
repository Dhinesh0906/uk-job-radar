#!/usr/bin/env bash
# Keep UK Job Radar running in the background (starts at login, restarts if it crashes).
# The server itself runs the 08:30 IST scan and catches up hourly if the Mac slept through it.
#   install:   ./scripts/install_launchd.sh
#   uninstall: ./scripts/install_launchd.sh --uninstall
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.ukjobradar.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--uninstall" ]; then
  rm -f "$PLIST"
  echo "Removed $LABEL"
  exit 0
fi

mkdir -p "$ROOT/data/logs" "$HOME/Library/LaunchAgents"
if [ ! -d "$ROOT/frontend/dist" ]; then
  (cd "$ROOT/frontend" && npm run build)
fi
sed "s#__ROOT__#$ROOT#g" "$ROOT/scripts/com.ukjobradar.server.plist.template" > "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed $LABEL -> http://127.0.0.1:8787  (logs: $ROOT/data/logs/server.log)"
