#!/data/data/com.termux/files/usr/bin/bash
# Android launcher for Termux:  pkg install python  then  bash android-run.sh
set -euo pipefail
cd "$(dirname "$0")/app"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python was not found. Install it with: pkg install python" >&2
  exit 1
fi

exec python3 app.py "$@"
