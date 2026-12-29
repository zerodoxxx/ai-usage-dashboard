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

SETUP_PID=""
if [[ "${1:-}" == __setup-status ]]; then
  [[ $# == 1 ]] || { echo "Invalid setup status arguments." >&2; exit 2; }
  ACTION=setup-status
  shift
elif [[ "${1:-}" == __setup-restart ]]; then
  [[ $# == 2 && "$2" =~ ^[1-9][0-9]*$ ]] || { echo "Invalid setup restart arguments." >&2; exit 2; }
  ACTION=setup-restart
  SETUP_PID="$2"
  OPEN_BROWSER=false
  shift 2
fi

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
PLIST_FILE="$STATE_DIR/dashboard.plist"
APP_DIR="$STATE_DIR/app"
RUNNER_APP="$STATE_DIR/runner.app"
REQUEST_FILE=""
if [[ "$CONDA_BASE" != /* && -d "$CONDA_BASE" ]]; then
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
trap 'rm -f "$LOCK_FILE" ${REQUEST_FILE:+"$REQUEST_FILE"}' EXIT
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
    local args="${command##* run.py --port }"
    RUNNING_PORT="${args% --no-reload}"
  fi
  [[ "$RUNNING_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || return 1

  PROCESS_STARTING=false
  RUNNING_BACKEND=""
  case "$command" in
    "$APP_DIR/bin/ai-usage-dashboard --port $RUNNING_PORT --no-reload")
      cwd_fields="$(lsof -a -p "$RUNNING_PID" -d cwd -Fn 2>/dev/null)" || return 1
      [[ "$cwd_fields" == *$'\n'"n$APP_DIR"$'\n'* || "$cwd_fields" == *$'\n'"n$APP_DIR" ]] || return 1
      RUNNING_BACKEND=rust
      return 0
      ;;
    *"/envs/ai-usage-dashboard/bin/python run.py --port $RUNNING_PORT --no-reload"|\
    *"/Resources/Python.app/Contents/MacOS/Python run.py --port $RUNNING_PORT --no-reload"|\
    "$APP_DIR/.venv/bin/python run.py --port $RUNNING_PORT --no-reload"|\
    "$SCRIPT_DIR/.venv/bin/python run.py --port $RUNNING_PORT --no-reload")
      RUNNING_BACKEND=python
      cwd_fields="$(lsof -a -p "$RUNNING_PID" -d cwd -Fn 2>/dev/null)" || return 1
      # Dashboards started by older launchers run from the checkout instead of the copy.
      for dir in "$APP_DIR" "$SCRIPT_DIR"; do
        [[ "$cwd_fields" == *$'\n'"n$dir"$'\n'* || "$cwd_fields" == *$'\n'"n$dir" ]] || continue
        [[ "$command" == "$PYTHON run.py --port $RUNNING_PORT --no-reload" ||
           "$command" == "$SCRIPT_DIR/.venv/bin/python run.py --port $RUNNING_PORT --no-reload" ||
           ( "$dir" == "$APP_DIR" && "$command" == "$APP_DIR/.venv/bin/python run.py --port $RUNNING_PORT --no-reload" ) ]] && return 0
        [[ "$dir" == "$APP_DIR" ]] || return 1

        # LaunchServices keeps the runner's identity after it execs Python, even if Conda changes.
        local app_info bundle_path_pattern=$'\n[[:blank:]]*bundle path="([^\n]+)"\n'
        app_info="$(/usr/bin/lsappinfo info -only bundleID,bundlepath "#$RUNNING_PID" 2>/dev/null)" || return 1
        [[ "$app_info" == *$'\n    bundleID="com.zerodoxxx.ai-usage-dashboard.runner"\n'* &&
           "$app_info" =~ $bundle_path_pattern && "${BASH_REMATCH[1]}" -ef "$RUNNER_APP" ]]
        return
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
    curl -q --noproxy '*' --silent --fail --max-time 1 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1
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
}

sync_app() {
  [[ "$SCRIPT_DIR" == "$APP_DIR" ]] && return 0
  mkdir -p "$APP_DIR"
  cp -p "$SCRIPT_DIR/launch.sh" "$APP_DIR/launch.sh"
}

prepare_native_binary() {
  NATIVE_SOURCE="$SCRIPT_DIR/target/release/ai-usage-dashboard"
  if [[ "$SCRIPT_DIR" == "$APP_DIR" ]]; then
    NATIVE_SOURCE="$APP_DIR/bin/ai-usage-dashboard"
  fi
  if $FORCE_SETUP || [[ ! -x "$NATIVE_SOURCE" ]]; then
    if [[ "$SCRIPT_DIR" == "$APP_DIR" ]]; then
      echo "Native dashboard executable is missing. Start from the source checkout." >&2
      return 1
    fi
    "$SCRIPT_DIR/scripts/build_native.sh" || return 1
    FORCE_SETUP=false
  fi
  [[ -x "$NATIVE_SOURCE" ]] || { echo "Native dashboard build did not produce an executable." >&2; return 1; }
}

stage_native_binary() {
  [[ "$SCRIPT_DIR" != "$APP_DIR" ]] || return 0
  local staged
  mkdir -p "$APP_DIR/bin"
  staged="$(mktemp "$APP_DIR/bin/.ai-usage-dashboard.XXXXXX")"
  if ! cp -p "$NATIVE_SOURCE" "$staged" || ! mv -f "$staged" "$APP_DIR/bin/ai-usage-dashboard"; then
    rm -f "$staged"
    return 1
  fi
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
  cleanup_owned_markers "$RUNNING_PID"
  bootout_legacy_job
  echo "Dashboard stopped"
}

if [[ "$ACTION" == setup-status ]]; then
  if managed_process; then
    if ! $PROCESS_STARTING && [[ "$RUNNING_BACKEND" == python ]]; then
      printf '%s\n' "$RUNNING_PID"
    elif $PROCESS_STARTING; then
      echo "Dashboard is starting (PID $RUNNING_PID). See $LOG_FILE" >&2
    fi
  elif [[ -s "$PID_FILE" ]]; then
    echo "Could not identify the dashboard process in $PID_FILE. See $LOG_FILE" >&2
  fi
  exit 0
fi

if [[ "$ACTION" == setup-restart ]]; then
  if ! managed_process || $PROCESS_STARTING || [[ "$RUNNING_BACKEND" != python || "$RUNNING_PID" != "$SETUP_PID" ]]; then
    echo "The previously identified Python dashboard is no longer running. See $LOG_FILE" >&2
    exit 1
  fi
  PORT="$RUNNING_PORT"
  prepare_native_binary
  # Building can take time; check the marker and process identity again before signalling.
  if ! managed_process || $PROCESS_STARTING || [[ "$RUNNING_BACKEND" != python || "$RUNNING_PID" != "$SETUP_PID" || "$RUNNING_PORT" != "$PORT" ]]; then
    echo "The previously identified Python dashboard changed during preparation. See $LOG_FILE" >&2
    exit 1
  fi
  stop_dashboard
elif managed_process; then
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
      prepare_native_binary
      stop_dashboard
      ;;
    start|status)
      if healthy "$RUNNING_PID" "$RUNNING_PORT"; then
        show_running "$RUNNING_PID" "$RUNNING_PORT"
        if [[ "$ACTION" == start ]]; then
          if [[ "$RUNNING_BACKEND" == python ]]; then
            echo "Use --restart to replace the running legacy dashboard with the native dashboard." >&2
            exit 1
          fi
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
prepare_native_binary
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
: > "$LOG_FILE"
echo "Starting dashboard in the background..."
echo "Logs: $LOG_FILE"

if ! sync_app >>"$LOG_FILE" 2>&1; then
  echo "Could not copy the dashboard to $APP_DIR. See $LOG_FILE" >&2
  exit 1
fi
if ! stage_native_binary >>"$LOG_FILE" 2>&1; then
  echo "Could not stage the native dashboard executable. See $LOG_FILE" >&2
  exit 1
fi
ensure_runner_app

REQUEST_FILE="$(mktemp "$STATE_DIR/dashboard.start.XXXXXX")"

# Launch via a minimal LSBackgroundOnly runner.app so LaunchServices assigns its own coalition.
# The worker writes $$ and port to the transient request file, waits for the controller to
# atomically move it to PID_FILE, and then execs nice/staged launch.sh.
worker_script='
set -euo pipefail
controller_pid="$1"
request_file="$2"
pid_file="$3"
log_file="$4"
port="$5"
nice_level="$6"
launch_script="$7"
shift 7

[[ -f "$request_file" ]] || exit 0
exec </dev/null >>"$log_file" 2>&1
trap "rm -f \"\$request_file\"" EXIT
trap "exit 130" INT
trap "exit 143" TERM

printf "%s %s\n" "$$" "$port" > "$request_file"

ack=false
for _ in {1..100}; do
  if [[ ! -e "$request_file" ]]; then
    file_pid=""
    file_port=""
    if [[ -s "$pid_file" ]]; then
      read -r file_pid file_port _ < "$pid_file" || true
    fi
    [[ "$file_pid" == "$$" && "$file_port" == "$port" ]] || exit 1
    ack=true
    break
  fi
  kill -0 "$controller_pid" 2>/dev/null || exit 1
  sleep 0.1
done
$ack || exit 1

trap - EXIT INT TERM
shopt -s execfail
exec nice -n "$nice_level" "$launch_script" "$@"
'

# LaunchServices inherits open's environment unless cleared; pass only dashboard settings.
if [[ -n "${AI_USAGE_DB_PATH:-}" && "$AI_USAGE_DB_PATH" != /* &&
      "$AI_USAGE_DB_PATH" != '~' && "$AI_USAGE_DB_PATH" != '~/'* ]]; then
  export AI_USAGE_DB_PATH="$SCRIPT_DIR/$AI_USAGE_DB_PATH"
fi
open_env=(/usr/bin/env -i)
while IFS= read -r name; do
  if [[ -n "${!name+set}" ]]; then
    open_env+=("$name=${!name}")
  fi
done < <(compgen -e | grep -E '^(AI_USAGE_|DASHBOARD_)' || true; printf '%s\n' PATH HOME TMPDIR XDG_CACHE_HOME \
  CLAUDE_CONFIG_DIR CLAUDE_DIR CODEX_HOME GEMINI_HOME T3CODE_HOME)

if ! "${open_env[@]}" /usr/bin/open -n -g -j --env BASH_ENV= "$RUNNER_APP" --args -c "$worker_script" \
  runner-worker "$$" "$REQUEST_FILE" "$PID_FILE" "$LOG_FILE" "$PORT" "$NICE_LEVEL" "$APP_DIR/launch.sh" "${launch_args[@]}" >>"$LOG_FILE" 2>&1; then
  echo "Dashboard failed to start. See $LOG_FILE" >&2
  exit 1
fi

pid=""
published_pid=""
published_port=""
for _ in {1..100}; do
  if [[ -s "$REQUEST_FILE" ]] && IFS=' ' read -r published_pid published_port _ < "$REQUEST_FILE"; then
    if [[ "$published_pid" =~ ^[1-9][0-9]*$ && "$published_port" == "$PORT" ]]; then
      mv -f "$REQUEST_FILE" "$PID_FILE"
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

readiness_started=$SECONDS
readiness_attempt=0
while (( SECONDS - readiness_started < 60 )); do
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
  if (( readiness_attempt < 8 )); then
    sleep 0.05
  elif (( readiness_attempt < 16 )); then
    sleep 0.1
  elif (( readiness_attempt < 24 )); then
    sleep 0.25
  else
    sleep 0.5
  fi
  readiness_attempt=$((readiness_attempt + 1))
done

echo "Dashboard did not become ready within 60 seconds. See $LOG_FILE" >&2
exit 1
