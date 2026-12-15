#!/usr/bin/env bash
# Start the dashboard in the foreground, preparing its Python environment if needed.
# Usage: bash launch.sh [--port 8765] [--no-browser] [--setup]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
source "$SCRIPT_DIR/scripts/dashboard_env.sh"
PORT=8765
OPEN_BROWSER=true
FORCE_SETUP=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      [[ $# -ge 2 ]] || { echo "Missing value for --port" >&2; exit 2; }
      PORT="$2"
      shift 2
      ;;
    --no-browser) OPEN_BROWSER=false; shift ;;
    --setup) FORCE_SETUP=true; shift ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [[ ! "$PORT" =~ ^[0-9]{1,5}$ ]] || ((10#$PORT < 1 || 10#$PORT > 65535)); then
  echo "Port must be an integer from 1 to 65535." >&2
  exit 2
fi
PORT=$((10#$PORT))

cd "$SCRIPT_DIR"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "Port $PORT is already in use. Visit http://127.0.0.1:$PORT or choose a different port." >&2
  exit 1
fi

prepare_dashboard_environment "$FORCE_SETUP"

server_args=(--port "$PORT" --no-reload)
if $OPEN_BROWSER; then
  server_args+=(--open)
fi
exec "$PYTHON" run.py "${server_args[@]}"
