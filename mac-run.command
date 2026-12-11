#!/usr/bin/env bash
# macOS launcher. Double-click it in Finder, or run ./mac-run.command in Terminal.
set -euo pipefail
cd "$(dirname "$0")/app"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 was not found. Install it with: xcode-select --install" >&2
  exit 1
fi

exec python3 app.py "$@"
