#!/usr/bin/env bash
# Start the dashboard in the foreground, preparing its Conda environment if needed.
# Usage: bash launch.sh [--port 8765] [--no-browser] [--setup]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CONDA_BASE="${AI_USAGE_CONDA_BASE:-/opt/homebrew/Caskroom/miniconda/base}"
ENV_NAME="ai-usage-dashboard"
CONDA_ENV="$CONDA_BASE/envs/$ENV_NAME"
PYTHON="$CONDA_ENV/bin/python"
CONDA_EXE="$CONDA_BASE/bin/conda"
REQUIREMENTS="$SCRIPT_DIR/requirements.txt"
INSTALLED_REQUIREMENTS="$CONDA_ENV/.ai-usage-dashboard-requirements"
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

needs_dependency_sync() {
  [[ -f "$REQUIREMENTS" ]] && { $FORCE_SETUP || ! cmp -s "$REQUIREMENTS" "$INSTALLED_REQUIREMENTS"; }
}

prepare_environment() (
  if [[ ! -x "$PYTHON" && ! -x "$CONDA_EXE" ]]; then
    echo "Conda not found at $CONDA_EXE." >&2
    exit 1
  fi
  setup_lock="$CONDA_BASE/.ai-usage-dashboard-setup.lock"
  if ! shlock -f "$setup_lock" -p "$$"; then
    echo "Could not acquire the dashboard Conda environment setup lock: $setup_lock" >&2
    exit 1
  fi
  requirements_snapshot=""
  trap 'rm -f "$setup_lock" ${requirements_snapshot:+"$requirements_snapshot"}' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if [[ ! -x "$PYTHON" ]]; then
    echo "Creating Conda environment '$ENV_NAME'..."
    "$CONDA_EXE" create --prefix "$CONDA_ENV" python=3.12 pip -y -q
    FORCE_SETUP=true
  fi
  if needs_dependency_sync; then
    # A requirements edit during installation leaves the marker due for another sync.
    requirements_snapshot="$(mktemp "$CONDA_ENV/.dashboard-requirements.XXXXXX")"
    cp "$REQUIREMENTS" "$requirements_snapshot"
    rm -f "$INSTALLED_REQUIREMENTS"
    echo "Syncing dashboard dependencies..."
    "$PYTHON" -m pip install -q -r "$REQUIREMENTS"
    if cmp -s "$REQUIREMENTS" "$requirements_snapshot"; then
      mv -f "$requirements_snapshot" "$INSTALLED_REQUIREMENTS"
    fi
  fi
)

if [[ ! -x "$PYTHON" ]] || needs_dependency_sync; then
  prepare_environment
fi

server_args=(--port "$PORT" --no-reload)
if $OPEN_BROWSER; then
  server_args+=(--open)
fi
exec "$PYTHON" run.py "${server_args[@]}"
