#!/usr/bin/env bash
# Start or reuse the dashboard as a macOS background app.
# Usage: bash launch_background.sh [--port 8765] [--no-browser] [--restart] [--setup]
#        bash launch_background.sh --status | --stop | --log
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
USER_HOME="${HOME:?HOME must be set}"
STATE_DIR="${AI_USAGE_DASHBOARD_STATE_DIR:-$USER_HOME/.ai-usage-dashboard}"
PID_FILE="$STATE_DIR/dashboard.pid"
LOG_FILE="$STATE_DIR/dashboard.log"
LOCK_FILE="$STATE_DIR/dashboard.lock"
PLIST_FILE="$STATE_DIR/dashboard.plist"
LAUNCHD_LABEL="${AI_USAGE_LAUNCHD_LABEL:-com.zerodoxxx.ai-usage-dashboard.server}"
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
STATE_DIR="$(cd "$STATE_DIR" && pwd -P)"
PID_FILE="$STATE_DIR/dashboard.pid"
LOG_FILE="$STATE_DIR/dashboard.log"
LOCK_FILE="$STATE_DIR/dashboard.lock"
RUNNER_LOCK_FILE="$STATE_DIR/dashboard.runner.lock"
PLIST_FILE="$STATE_DIR/dashboard.plist"
APP_DIR="$STATE_DIR/app"
RUNNER_APP="$STATE_DIR/runner.app"
if [[ -d "$CONDA_BASE" ]]; then
  CONDA_BASE="$(cd "$CONDA_BASE" && pwd -P)"
  if [[ -n "${AI_USAGE_CONDA_BASE+set}" ]]; then
    export AI_USAGE_CONDA_BASE="$CONDA_BASE"
  fi
  PYTHON="$CONDA_BASE/envs/ai-usage-dashboard/bin/python"
fi
# macOS shlock acquires the lock atomically and clears it if the owning PID dies.
if ! shlock -f "$LOCK_FILE" -p "$$"; then
  echo "Another dashboard launcher operation is in progress. See $LOG_FILE" >&2
  exit 1
fi
trap 'rm -f "$LOCK_FILE"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

managed_process() {
  local command cwd_fields dir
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
      # Dashboards started by older launchers run from the checkout instead of the copy.
      for dir in "$APP_DIR" "$SCRIPT_DIR"; do
        [[ "$cwd_fields" == *$'\n'"n$dir"$'\n'* || "$cwd_fields" == *$'\n'"n$dir" ]] && return 0
      done
      return 1
      ;;
    "bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
    "/usr/bin/env bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "/usr/bin/env bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
    "nice -n "[0-9]" $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "nice -n "[0-9]" $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
    "nice -n "[0-9][0-9]" $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "nice -n "[0-9][0-9]" $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
    "$RUNNER_APP/Contents/MacOS/runner -c "*|\
    "bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
    "/usr/bin/env bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser"|\
    "/usr/bin/env bash $SCRIPT_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup")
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

cleanup_owned_markers() {
  local owner_pid="$1" file_pid=""
  if [[ -s "$PID_FILE" ]]; then
    read -r file_pid _ < "$PID_FILE" || true
    if [[ "$file_pid" == "$owner_pid" ]]; then
      rm -f "$PID_FILE"
    fi
  fi
  if [[ -s "$RUNNER_LOCK_FILE" ]]; then
    read -r file_pid _ < "$RUNNER_LOCK_FILE" || true
    if [[ "$file_pid" == "$owner_pid" ]]; then
      rm -f "$RUNNER_LOCK_FILE"
    fi
  fi
}

sync_app() {
  [[ "$SCRIPT_DIR" == "$APP_DIR" ]] && return 0
  mkdir -p "$APP_DIR"
  /usr/bin/rsync -a --delete \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='.DS_Store' \
    --exclude='.env' \
    --exclude='.env.*' \
    --exclude='*.db' \
    --exclude='*.db-*' \
    --include='/launch.sh' \
    --include='/run.py' \
    --include='/requirements.txt' \
    --include='/src/' \
    --include='/src/**' \
    --exclude='*' \
    "$SCRIPT_DIR/" "$APP_DIR/"
}

ensure_runner_app() {
  local macos_dir="$RUNNER_APP/Contents/MacOS"
  local plist_path="$RUNNER_APP/Contents/Info.plist"
  local exe_path="$macos_dir/runner"
  local plist_tmp

  mkdir -p "$macos_dir"
  if [[ ! -L "$exe_path" || "$(readlink "$exe_path" 2>/dev/null || true)" != "/bin/bash" ]]; then
    ln -sfn /bin/bash "$exe_path"
  fi

  plist_tmp="$(mktemp "$RUNNER_APP/Contents/Info.plist.XXXXXX")"
  cat > "$plist_tmp" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key>
  <string>com.zerodoxxx.ai-usage-dashboard.runner</string>
  <key>CFBundleName</key>
  <string>runner</string>
  <key>CFBundleExecutable</key>
  <string>runner</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>LSBackgroundOnly</key>
  <true/>
</dict>
</plist>
EOF
  if [[ -f "$plist_path" ]] && cmp -s "$plist_tmp" "$plist_path"; then
    rm -f "$plist_tmp"
  else
    mv -f "$plist_tmp" "$plist_path"
  fi
}

bootout_legacy_job() {
  [[ -f "$PLIST_FILE" ]] || return 0
  local uid domain print_out line service_path
  uid="$(id -u)"
  for domain in "gui/$uid" "user/$uid"; do
    print_out="$(launchctl print "$domain/$LAUNCHD_LABEL" 2>/dev/null)" || continue
    service_path=""
    while IFS= read -r line; do
      if [[ "$line" =~ ^[[:space:]]*path\ =\ (.+)$ ]]; then
        service_path="${BASH_REMATCH[1]}"
        break
      fi
    done <<< "$print_out"
    if [[ -n "$service_path" && "$service_path" -ef "$PLIST_FILE" ]]; then
      if ! launchctl bootout "$domain/$LAUNCHD_LABEL" >/dev/null; then
        echo "Could not unload legacy launchd job $domain/$LAUNCHD_LABEL. See $LOG_FILE" >&2
        return 1
      fi
    fi
  done
}

terminate_pid_or_pgid() {
  local pid="$1" use_pgid="$2" target="$1" group
  if $use_pgid; then
    # A detached startup owns its process group, including Conda and pip.
    group="$(ps -p "$pid" -o pgid= 2>/dev/null || true)"
    if [[ "$group" =~ ^[[:space:]]*$pid[[:space:]]*$ ]]; then
      target="-$pid"
    fi
  fi
  kill -TERM -- "$target"
  for _ in {1..20}; do
    kill -0 -- "$target" 2>/dev/null || break
    sleep 0.25
  done
  if kill -0 -- "$target" 2>/dev/null; then
    echo "Dashboard did not stop within 5 seconds (PID $pid). See $LOG_FILE" >&2
    exit 1
  fi
  cleanup_owned_markers "$pid"
  bootout_legacy_job
  echo "Dashboard stopped"
}

stop_dashboard() {
  terminate_pid_or_pgid "$RUNNING_PID" "$PROCESS_STARTING"
}

recover_or_handle_active_worker() {
  local lock_pid="" command="" cwd_fields="" dir
  [[ -s "$RUNNER_LOCK_FILE" ]] || return 1
  read -r lock_pid _ < "$RUNNER_LOCK_FILE" || true
  if [[ ! "$lock_pid" =~ ^[1-9][0-9]*$ ]] || ! kill -0 "$lock_pid" 2>/dev/null; then
    rm -f "$RUNNER_LOCK_FILE"
    return 1
  fi
  command="$(ps -ww -p "$lock_pid" -o command= 2>/dev/null || true)"
  case "$command" in
    "$RUNNER_APP/Contents/MacOS/runner -c "*|\
    "bash $APP_DIR/launch.sh "*|"/usr/bin/env bash $APP_DIR/launch.sh "*|\
    "nice -n "[0-9]" $APP_DIR/launch.sh "*|"nice -n "[0-9][0-9]" $APP_DIR/launch.sh "*)
      ;;
    "$PYTHON run.py --port "*)
      cwd_fields="$(lsof -a -p "$lock_pid" -d cwd -Fn 2>/dev/null || true)"
      local matched=false
      for dir in "$APP_DIR" "$SCRIPT_DIR"; do
        if [[ "$cwd_fields" == *$'\n'"n$dir"$'\n'* || "$cwd_fields" == *$'\n'"n$dir" ]]; then
          matched=true
          break
        fi
      done
      if ! $matched; then
        echo "Dashboard worker lock is held by PID $lock_pid. See $LOG_FILE" >&2
        exit 1
      fi
      ;;
    *)
      echo "Dashboard worker lock is held by PID $lock_pid. See $LOG_FILE" >&2
      exit 1
      ;;
  esac
  # Live worker holds RUNNER_LOCK_FILE; give it a moment to finish publishing PID_FILE.
  for _ in {1..20}; do
    if managed_process; then
      return 0
    fi
    if ! kill -0 "$lock_pid" 2>/dev/null; then
      rm -f "$RUNNER_LOCK_FILE"
      return 1
    fi
    sleep 0.1
  done
  if [[ "$ACTION" == stop ]]; then
    terminate_pid_or_pgid "$lock_pid" true
    exit 0
  fi
  echo "Dashboard is starting (PID $lock_pid). See $LOG_FILE" >&2
  exit 1
}

if managed_process || recover_or_handle_active_worker; then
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
  [[ "$ACTION" == status ]] && { echo "Dashboard is not running"; exit 1; }
  bootout_legacy_job
  [[ "$ACTION" == stop ]] && { echo "Dashboard is not running"; exit 0; }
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

if ! sync_app >>"$LOG_FILE" 2>&1; then
  echo "Could not copy the dashboard to $APP_DIR. See $LOG_FILE" >&2
  exit 1
fi
ensure_runner_app

# Launch via a minimal LSBackgroundOnly runner.app so LaunchServices assigns its own coalition.
# The worker acquires RUNNER_LOCK_FILE, publishes PID+port, and execs nice/staged launch.sh.
worker_script='
set -euo pipefail
runner_lock_file="$1"
pid_file="$2"
log_file="$3"
port="$4"
nice_level="$5"
launch_script="$6"
shift 6

exec </dev/null >>"$log_file" 2>&1
if ! shlock -f "$runner_lock_file" -p "$$"; then
  exit 0
fi

pid_tmp=""
cleanup_worker() {
  local file_pid=""
  if [[ -s "$pid_file" ]]; then
    read -r file_pid _ < "$pid_file" || true
    if [[ "$file_pid" == "$$" ]]; then
      rm -f "$pid_file"
    fi
  fi
  rm -f "$runner_lock_file" ${pid_tmp:+"$pid_tmp"}
}
trap cleanup_worker EXIT
trap "exit 130" INT
trap "exit 143" TERM

pid_tmp="$(mktemp "$pid_file.XXXXXX")"
printf "%s %s\n" "$$" "$port" > "$pid_tmp"
mv -f "$pid_tmp" "$pid_file"
pid_tmp=""

shopt -s execfail
exec nice -n "$nice_level" "$launch_script" "$@"
'

if ! /usr/bin/open -n -g -j --env BASH_ENV= "$RUNNER_APP" --args -c "$worker_script" \
  runner-worker "$RUNNER_LOCK_FILE" "$PID_FILE" "$LOG_FILE" "$PORT" "$NICE_LEVEL" "$APP_DIR/launch.sh" "${launch_args[@]}" >>"$LOG_FILE" 2>&1; then
  echo "Dashboard failed to start. See $LOG_FILE" >&2
  exit 1
fi

pid=""
published_pid=""
published_port=""
for _ in {1..100}; do
  if [[ -s "$PID_FILE" ]]; then
    read -r published_pid published_port _ < "$PID_FILE" || true
    if [[ "$published_pid" =~ ^[1-9][0-9]*$ && "$published_port" =~ ^[1-9][0-9]{0,4}$ ]]; then
      if [[ "$published_port" != "$PORT" ]]; then
        echo "Dashboard is starting on port $published_port (PID $published_pid). See $LOG_FILE" >&2
        exit 1
      fi
      pid="$published_pid"
      break
    fi
  fi
  sleep 0.1
done
if [[ -z "$pid" ]]; then
  echo "Dashboard failed to start. See $LOG_FILE" >&2
  exit 1
fi

for _ in {1..120}; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "Dashboard failed to start. See $LOG_FILE" >&2
    cleanup_owned_markers "$pid"
    exit 1
  fi
  if healthy "$pid" "$PORT" && managed_process && ! $PROCESS_STARTING && [[ "$RUNNING_PID" == "$pid" ]]; then
    show_running "$pid" "$PORT"
    open_browser "$PORT"
    exit 0
  fi
  sleep 0.5
done

echo "Dashboard did not become ready within 60 seconds. See $LOG_FILE" >&2
exit 1
