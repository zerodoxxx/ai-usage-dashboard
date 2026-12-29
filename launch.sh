#!/usr/bin/env bash
# Start the native dashboard in the foreground.
# Usage: bash launch.sh [--port 8765] [--no-browser] [--setup]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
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

server_args=(--port "$PORT" --no-reload)
if $OPEN_BROWSER; then
  server_args+=(--open)
fi

native="$SCRIPT_DIR/target/release/ai-usage-dashboard"
if [[ -x "$SCRIPT_DIR/bin/ai-usage-dashboard" ]]; then
  native="$SCRIPT_DIR/bin/ai-usage-dashboard"
fi
if $FORCE_SETUP || [[ ! -x "$native" ]]; then
  "$SCRIPT_DIR/scripts/build_native.sh"
  native="$SCRIPT_DIR/target/release/ai-usage-dashboard"
fi
[[ -x "$native" ]] || { echo "Native dashboard build did not produce an executable." >&2; exit 1; }
exec "$native" "${server_args[@]}"
