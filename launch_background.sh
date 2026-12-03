#!/usr/bin/env bash
# Start or reuse the dashboard as a launchd job so it outlives this terminal.
# Usage: bash launch_background.sh [--port 8765] [--no-browser] [--restart] [--setup]
#        bash launch_background.sh --status | --stop | --log
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
USER_HOME="${HOME:?HOME must be set}"
STATE_DIR="${AI_USAGE_DASHBOARD_STATE_DIR:-$USER_HOME/.ai-usage-dashboard}"
PID_FILE="$STATE_DIR/dashboard.pid"
LOG_FILE="$STATE_DIR/dashboard.log"
LOCK_FILE="$STATE_DIR/dashboard.lock"
LAUNCHD_LABEL="${AI_USAGE_LAUNCHD_LABEL:-com.zerodoxxx.ai-usage-dashboard.server}"
# launchd unloads jobs whose plist is outside ~/Library/LaunchAgents when the terminal app quits.
LAUNCH_AGENTS_DIR="${AI_USAGE_LAUNCH_AGENTS_DIR:-$USER_HOME/Library/LaunchAgents}"
PLIST_FILE="$LAUNCH_AGENTS_DIR/$LAUNCHD_LABEL.plist"
LAUNCHD_DOMAIN="gui/$(id -u)"
if ! launchctl print "$LAUNCHD_DOMAIN" >/dev/null 2>&1; then
  LAUNCHD_DOMAIN="user/$(id -u)"
fi
LAUNCHD_JOB="$LAUNCHD_DOMAIN/$LAUNCHD_LABEL"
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
# launchd jobs cannot read privacy-protected folders such as ~/Desktop, so the job runs a snapshot copy.
APP_DIR="$(cd "$STATE_DIR" && pwd -P)/app"
# macOS shlock acquires the lock atomically and clears it if the owning PID dies.
if ! shlock -f "$LOCK_FILE" -p "$$"; then
  echo "Another dashboard launcher operation is in progress. See $LOG_FILE" >&2
  exit 1
fi
trap 'rm -f "$LOCK_FILE"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

managed_process() {
  local command cwd_fields dir current_pid
  current_pid="$(job_pid || true)"
  if [[ -n "$current_pid" ]]; then
    # KeepAlive restarts the job under a new PID, so the loaded job is the source of truth.
    RUNNING_PID="$current_pid"
    RUNNING_PORT="$(job_port || true)"
    if [[ "$RUNNING_PORT" =~ ^[1-9][0-9]{0,4}$ ]]; then
      printf '%s %s\n' "$RUNNING_PID" "$RUNNING_PORT" > "$PID_FILE"
    fi
  else
    [[ -s "$PID_FILE" ]] || return 1
    read -r RUNNING_PID RUNNING_PORT _ <<< "$(<"$PID_FILE")"
  fi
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
    "bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser"|"bash $APP_DIR/launch.sh --port $RUNNING_PORT --no-browser --setup"|\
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

remove_job() {
  launchctl bootout "$LAUNCHD_JOB" >/dev/null 2>&1 || true
}

uninstall_job() {
  remove_job
  rm -f "$PLIST_FILE"
}

job_pid() {
  launchctl print "$LAUNCHD_JOB" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\)$/\1/p' | head -n 1
}

job_port() {
  launchctl print "$LAUNCHD_JOB" 2>/dev/null | awk '
    /^[[:space:]]*arguments = \{$/ { inargs = 1; next }
    inargs && /^[[:space:]]*\}$/ { exit }
    inargs && /^[[:space:]]*--port$/ { want = 1; next }
    inargs && want { gsub(/[[:space:]]/, ""); print; exit }
  '
}

xml_escape() {
  local value="$1"
  value="${value//&/&amp;}"
  value="${value//</&lt;}"
  value="${value//>/&gt;}"
  printf '%s' "$value"
}

write_plist() {
  local arg name names
  {
    printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
      '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
      '<plist version="1.0">' '<dict>'
    printf '<key>Label</key><string>%s</string>\n' "$(xml_escape "$LAUNCHD_LABEL")"
    printf '<key>ProgramArguments</key><array>\n'
    for arg in /usr/bin/nice -n "$NICE_LEVEL" "$APP_DIR/launch.sh" "$@"; do
      printf '<string>%s</string>\n' "$(xml_escape "$arg")"
    done
    printf '</array>\n'
    printf '<key>WorkingDirectory</key><string>%s</string>\n' "$(xml_escape "$APP_DIR")"
    printf '<key>StandardOutPath</key><string>%s</string>\n' "$(xml_escape "$LOG_FILE")"
    printf '<key>StandardErrorPath</key><string>%s</string>\n' "$(xml_escape "$LOG_FILE")"
    printf '<key>RunAtLoad</key><true/>\n<key>KeepAlive</key><true/>\n<key>ThrottleInterval</key><integer>10</integer>\n'
    printf '<key>EnvironmentVariables</key><dict>\n'
    # The job does not inherit this shell's environment; pass what launch.sh and run.py read.
    # A process substitution here would let set -e abort the script when no variable matches.
    names="$(compgen -e | grep -E '^(AI_USAGE_|DASHBOARD_)' || true)"
    for name in $names PATH HOME TMPDIR XDG_CACHE_HOME CLAUDE_CONFIG_DIR CLAUDE_DIR GEMINI_HOME T3CODE_HOME; do
      if [[ -n "${!name+set}" ]]; then
        printf '<key>%s</key><string>%s</string>\n' "$name" "$(xml_escape "${!name}")"
      fi
    done
    printf '%s\n' '</dict>' '</dict>' '</plist>'
  } > "$PLIST_FILE"
}

sync_app() {
  [[ "$SCRIPT_DIR" == "$APP_DIR" ]] && return 0
  mkdir -p "$APP_DIR"
  rsync -a --delete --exclude=/.git --exclude=/.worktrees --exclude=/.claude --exclude=/.omc \
    --exclude=/.pytest_cache --exclude=/.ruff_cache --exclude=/test --exclude=/tmp --exclude=__pycache__ \
    --exclude=node_modules --exclude=.env --exclude='*.db' --exclude='*.db-*' "$SCRIPT_DIR/" "$APP_DIR/"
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
  if launchctl print "$LAUNCHD_JOB" >/dev/null 2>&1; then
    # KeepAlive would respawn a killed process, so unload the job instead of signalling it.
    launchctl bootout "$LAUNCHD_JOB" >/dev/null 2>&1 || true
    for _ in {1..20}; do
      ps -p "$RUNNING_PID" >/dev/null 2>&1 || break
      sleep 0.25
    done
    if ps -p "$RUNNING_PID" >/dev/null 2>&1; then
      echo "Dashboard did not stop within 5 seconds (PID $RUNNING_PID). See $LOG_FILE" >&2
      exit 1
    fi
  else
    kill -TERM -- "$target"
    for _ in {1..20}; do
      kill -0 -- "$target" 2>/dev/null || break
      sleep 0.25
    done
    if kill -0 -- "$target" 2>/dev/null; then
      echo "Dashboard did not stop within 5 seconds (PID $RUNNING_PID). See $LOG_FILE" >&2
      exit 1
    fi
  fi
  uninstall_job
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
  [[ "$ACTION" == status ]] && { echo "Dashboard is not running"; exit 1; }
  uninstall_job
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

# launchd owns the job, so nothing the terminal kills on close can reach it.
# nice and launch.sh exec, so the job's PID becomes the dashboard's PID.
if ! sync_app >>"$LOG_FILE" 2>&1; then
  echo "Could not copy the dashboard to $APP_DIR. See $LOG_FILE" >&2
  exit 1
fi
# Earlier launchers kept the plist in the state directory, where launchd never loads it at login.
rm -f "$STATE_DIR/dashboard.plist"
mkdir -p "$LAUNCH_AGENTS_DIR"
remove_job
write_plist "${launch_args[@]}"
if ! launchctl bootstrap "$LAUNCHD_DOMAIN" "$PLIST_FILE"; then
  echo "Could not load launchd job $LAUNCHD_JOB. See $LOG_FILE" >&2
  uninstall_job
  exit 1
fi
pid=""
for _ in {1..50}; do
  pid="$(job_pid || true)"
  [[ -n "$pid" ]] && break
  sleep 0.1
done
if [[ -z "$pid" ]]; then
  echo "Dashboard failed to start. See $LOG_FILE" >&2
  uninstall_job
  rm -f "$PID_FILE"
  exit 1
fi
printf '%s %s\n' "$pid" "$PORT" > "$PID_FILE"

for _ in {1..120}; do
  # ps, not kill -0: until launchd's root-owned spawner execs, signalling the PID is denied.
  if ! ps -p "$pid" >/dev/null 2>&1; then
    echo "Dashboard failed to start. See $LOG_FILE" >&2
    uninstall_job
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

uninstall_job
rm -f "$PID_FILE"
echo "Dashboard did not become ready within 60 seconds. See $LOG_FILE" >&2
exit 1
