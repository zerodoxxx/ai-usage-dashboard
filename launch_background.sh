#!/usr/bin/env bash
# Start or reuse the dashboard and detach it from this terminal.
# Usage: bash launch_background.sh [--port 8765] [--no-browser] [--restart] [--setup]
#        bash launch_background.sh --status | --stop | --log
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
USER_HOME="${HOME:?HOME must be set}"
STATE_DIR="${AI_USAGE_DASHBOARD_STATE_DIR:-$USER_HOME/.ai-usage-dashboard}"
PID_FILE="$STATE_DIR/dashboard.pid"
LOG_FILE="$STATE_DIR/dashboard.log"
LOCK_FILE="$STATE_DIR/dashboard.lock"
CONDA_BASE="${AI_USAGE_CONDA_BASE:-/opt/homebrew/Caskroom/miniconda/base}"
PYTHON="$CONDA_BASE/envs/ai-usage-dashboard/bin/python"
PORT=""
OPEN_BROWSER=true
ACTION=start
FORCE_SETUP=false
NICE_LEVEL="${DASHBOARD_NICE:-10}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      [[ $# -ge 2 ]] || { echo "Missing value for --port" >&2; exit 2; }
      if [[ ! "$2" =~ ^[0-9]{1,5}$ ]] || ((10#$2 < 1 || 10#$2 > 65535)); then
        echo "Port must be an integer from 1 to 65535." >&2
        exit 2
      fi
      PORT=$((10#$2))
      shift 2
      ;;
    --no-browser) OPEN_BROWSER=false; shift ;;
    --restart|--stop|--status|--log)
      if [[ "$ACTION" != start ]]; then
        echo "Choose one of --restart, --stop, --status, and --log." >&2
        exit 2
      fi
      ACTION="${1#--}"
      shift
      ;;
    --setup) FORCE_SETUP=true; shift ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [[ "$ACTION" == log ]]; then
  exec tail -f "$LOG_FILE"
fi

mkdir -p "$STATE_DIR"
# macOS shlock acquires the lock atomically and clears it if the owning PID dies.
if ! shlock -f "$LOCK_FILE" -p "$$"; then
  echo "Another dashboard launcher operation is in progress. See $LOG_FILE" >&2
  exit 1
fi
trap 'rm -f "$LOCK_FILE"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

managed_process() {
  local command cwd_fields
  [[ -s "$PID_FILE" ]] || return 1
  read -r RUNNING_PID RUNNING_PORT _ <<< "$(<"$PID_FILE")"
  [[ "$RUNNING_PID" =~ ^[1-9][0-9]*$ ]] || return 1
  command="$(ps -ww -p "$RUNNING_PID" -o command= 2>/dev/null)" || return 1
  if [[ -z "$RUNNING_PORT" ]]; then
    # Older launchers store just the PID. Recover the port from the command.
    local args="${command#"$PYTHON run.py --port "}"
    RUNNING_PORT="${args% --no-reload}"
  fi
  [[ "$RUNNING_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || return 1

  PROCESS_STARTING=false
  case "$command" in
    "$PYTHON run.py --port $RUNNING_PORT --no-reload")
      cwd_fields="$(lsof -a -p "$RUNNING_PID" -d cwd -Fn 2>/dev/null)" || return 1
      [[ "$cwd_fields" == *$'\n'"n$SCRIPT_DIR"$'\n'* || "$cwd_fields" == *$'\n'"n$SCRIPT_DIR" ]]
      ;;
    "bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser"|"bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup")
      PROCESS_STARTING=true
      ;;
    *) return 1 ;;
  esac
}

healthy() {
  local pid="$1" port="$2"
  lsof -nP -a -p "$pid" -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1 &&
    curl --silent --fail --max-time 1 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1
}

show_running() {
  echo "Dashboard is running (PID $1) at http://127.0.0.1:$2"
  echo "Log: $LOG_FILE"
}

open_browser() {
  if $OPEN_BROWSER; then
    open "http://127.0.0.1:$1" 2>/dev/null || true
  fi
}

stop_dashboard() {
  local target="$RUNNING_PID" group
  if $PROCESS_STARTING; then
    # A detached startup owns its process group, including Conda and pip.
    group="$(ps -p "$RUNNING_PID" -o pgid= 2>/dev/null || true)"
    if [[ "$group" =~ ^[[:space:]]*$RUNNING_PID[[:space:]]*$ ]]; then
      target="-$RUNNING_PID"
    fi
  fi
  kill -TERM -- "$target"
  for _ in {1..20}; do
    kill -0 -- "$target" 2>/dev/null || break
    sleep 0.25
  done
  if kill -0 -- "$target" 2>/dev/null; then
    echo "Dashboard did not stop within 5 seconds (PID $RUNNING_PID). See $LOG_FILE" >&2
    exit 1
  fi
  rm -f "$PID_FILE"
  echo "Dashboard stopped"
}

if managed_process; then
  if [[ "$ACTION" == stop ]]; then
    stop_dashboard
    exit 0
  fi
  if $PROCESS_STARTING; then
    echo "Dashboard is starting (PID $RUNNING_PID). See $LOG_FILE" >&2
    exit 1
  fi
  case "$ACTION" in
    restart)
      PORT="${PORT:-$RUNNING_PORT}"
      if [[ "$PORT" != "$RUNNING_PORT" ]] && lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
        echo "Port $PORT is already in use by another process." >&2
        exit 1
      fi
      stop_dashboard
      ;;
    start|status)
      if healthy "$RUNNING_PID" "$RUNNING_PORT"; then
        show_running "$RUNNING_PID" "$RUNNING_PORT"
        if [[ "$ACTION" == start ]]; then
          if $FORCE_SETUP || [[ -n "$PORT" && "$PORT" != "$RUNNING_PORT" ]]; then
            echo "Use --restart to apply setup or change the running dashboard's port." >&2
            exit 1
          fi
          open_browser "$RUNNING_PORT"
        fi
        exit 0
      fi
      echo "Dashboard is running (PID $RUNNING_PID) but is not responding at http://127.0.0.1:$RUNNING_PORT. See $LOG_FILE" >&2
      exit 1
      ;;
  esac
else
  rm -f "$PID_FILE"
  case "$ACTION" in
    status) echo "Dashboard is not running"; exit 1 ;;
    stop) echo "Dashboard is not running"; exit 0 ;;
  esac
fi

PORT="${PORT:-8765}"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "Port $PORT is already in use by another process." >&2
  exit 1
fi

if [[ "$NICE_LEVEL" =~ ^[0-9]+$ ]]; then
  while [[ "$NICE_LEVEL" == 0* && ${#NICE_LEVEL} -gt 1 ]]; do
    NICE_LEVEL="${NICE_LEVEL#0}"
  done
fi
if [[ ! "$NICE_LEVEL" =~ ^[0-9]{1,2}$ ]] || ((10#$NICE_LEVEL > 20)); then
  echo "Invalid DASHBOARD_NICE '$NICE_LEVEL'; using 10 (expected an integer from 0 to 20)." >&2
  NICE_LEVEL=10
fi
if ! $OPEN_BROWSER; then
  export AI_USAGE_PREWARM="${AI_USAGE_PREWARM-0}"
fi

launch_args=(--port "$PORT" --no-browser)
if $FORCE_SETUP; then
  launch_args+=(--setup)
fi

: > "$LOG_FILE"
echo "Starting dashboard in the background..."
echo "Logs: $LOG_FILE"

SESSION_PYTHON="$PYTHON"
if [[ ! -x "$SESSION_PYTHON" ]]; then
  SESSION_PYTHON="$CONDA_BASE/bin/python"
fi

# A new session detaches the dashboard from the terminal and gives setup its own process group.
# launch.sh execs the server, so its PID remains the dashboard's PID.
set +m
nohup "$SESSION_PYTHON" -S -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
  nice -n "$NICE_LEVEL" "$SCRIPT_DIR/launch.sh" "${launch_args[@]}" >>"$LOG_FILE" 2>&1 < /dev/null &
pid=$!
printf '%s %s\n' "$pid" "$PORT" > "$PID_FILE"
disown "$pid" 2>/dev/null || true

for _ in {1..120}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "Dashboard failed to start. See $LOG_FILE" >&2
    rm -f "$PID_FILE"
    exit 1
  fi
  if curl --silent --fail --max-time 1 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 &&
      managed_process && ! $PROCESS_STARTING && [[ "$RUNNING_PID" == "$pid" ]] &&
      lsof -nP -a -p "$pid" -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
    show_running "$pid" "$PORT"
    open_browser "$PORT"
    exit 0
  fi
  sleep 0.5
done

echo "Dashboard did not become ready within 60 seconds. See $LOG_FILE" >&2
exit 1
