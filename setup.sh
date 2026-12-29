#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$SCRIPT_DIR"
: "${HOME:?HOME must be set}"
"$SCRIPT_DIR/scripts/build_native.sh"
NATIVE="$SCRIPT_DIR/target/release/ai-usage-dashboard"
[[ -x "$NATIVE" ]] || { echo "The Rust build did not produce $NATIVE" >&2; exit 1; }

ask_yes_no() {
  local answer
  while true; do
    printf '%s [y/N] ' "$1"
    if ! IFS= read -r answer; then
      printf '\n'
      return 1
    fi
    case "$answer" in
      [yY]|[yY][eE][sS]) return 0 ;;
      ''|[nN]|[nN][oO]) return 1 ;;
      *) echo "Please answer yes or no." ;;
    esac
  done
}

# Match the native installers and keep paths stable when the background app changes directory.
absolute_path() {
  case "$1" in
    '~') printf '%s\n' "$HOME" ;;
    '~/'*) printf '%s/%s\n' "$HOME" "${1:2}" ;;
    /*) printf '%s\n' "$1" ;;
    *) printf '%s/%s\n' "$PWD" "$1" ;;
  esac
}

CODEX_HOME="$(absolute_path "${CODEX_HOME:-$HOME/.codex}")"
CLAUDE_CONFIG_DIR="$(absolute_path "${CLAUDE_CONFIG_DIR:-${CLAUDE_DIR:-$HOME/.claude}}")"
GEMINI_HOME="$(absolute_path "${GEMINI_HOME:-$HOME/.gemini}")"
export CODEX_HOME CLAUDE_CONFIG_DIR GEMINI_HOME
if [[ -n "${AI_USAGE_DB_PATH:-}" ]]; then
  AI_USAGE_DB_PATH="$(absolute_path "$AI_USAGE_DB_PATH")"
  export AI_USAGE_DB_PATH
fi
database="${AI_USAGE_DB_PATH:-$HOME/.local/share/ai-usage/usage.db}"
legacy="$GEMINI_HOME/antigravity-cli/token_usage.db"
launcher="$SCRIPT_DIR/launch_background.sh"
state="${AI_USAGE_DASHBOARD_STATE_DIR:-$HOME/.ai-usage-dashboard}"

echo
echo "Built the Rust dashboard. Python is not required for setup, capture or launch."
if [[ -f .venv/.ai-usage-dashboard-requirements || -f "$state/app/run.py" ]]; then
  echo "Found a previous Python installation. Setup keeps its environment and frozen releases for rollback."
fi
echo "Usage database: $database"
echo "Setup keeps existing usage and saves a verified backup before any in-place schema upgrade."
echo "The model routing simulator can use an optional Artificial Analysis key for task-based estimates."
echo "Without a key it uses token prices. Skip this step to keep an existing key."
if ask_yes_no "Configure the simulator key?"; then
  "$NATIVE" configure-aa
fi

select_harnesses() {
  local answer term codex claude agy valid
  local -a terms
  while true; do
    printf 'Select harnesses by number or name (e.g. 1,3), all, or none [none] '
    if ! IFS= read -r answer; then
      echo
      return 0
    fi
    answer="$(printf '%s' "$answer" | tr '[:upper:]' '[:lower:]')"
    answer="${answer//claude code/claude-code}"
    read -r -a terms <<< "${answer//,/ }"
    case "${terms[*]-}" in
      all) selected=(codex claude agy); return 0 ;;
      ''|n|no|none) return 0 ;;
    esac
    codex=false claude=false agy=false valid=true
    for term in "${terms[@]}"; do
      case "$term" in
        1|codex) codex=true ;;
        2|claude|claude-code) claude=true ;;
        3|gemini|agy|antigravity) agy=true ;;
        *) echo "Unknown harness '$term'. Please choose from the list."; valid=false; break ;;
      esac
    done
    if $valid; then
      $codex && selected+=(codex)
      $claude && selected+=(claude)
      $agy && selected+=(agy)
      return 0
    fi
  done
}

echo
echo "Which harnesses do you use?"
echo "  1  Codex                       $CODEX_HOME/hooks.json"
echo "  2  Claude Code                 $CLAUDE_CONFIG_DIR/settings.json"
echo "  3  Antigravity (AGY)           $GEMINI_HOME/config/hooks.json"
echo "Unselected hooks stay as they are, including any that still use Python."
selected=()
imports=()
install=false
pinned=""
if [[ "$CODEX_HOME" != "$HOME/.codex" && -d "$HOME/.codex/usage-publisher" && ! "$CODEX_HOME" -ef "$HOME/.codex" ]]; then
  echo "CODEX_HOME overrides the previous publisher in ~/.codex. That installation will stay unchanged."
fi
if [[ "$CLAUDE_CONFIG_DIR" != "$HOME/.claude" && -d "$HOME/.claude/usage-publisher" && ! "$CLAUDE_CONFIG_DIR" -ef "$HOME/.claude" ]]; then
  echo "The configured Claude directory overrides the previous publisher in ~/.claude. That installation will stay unchanged."
fi
select_harnesses
if (( ${#selected[@]} )); then
  echo "Installation replaces selected Python publishers with native hooks and backs up changed settings."
  if [[ " ${selected[*]} " == *" agy "* ]]; then
    echo "AGY replaces the agy-token-tracker entry."
  fi
  if ask_yes_no "Install or migrate usage hooks for ${selected[*]}?"; then
    install=true
    pinned="$("$NATIVE" __setup-check "${selected[@]}")"
  fi
  echo "Existing SQLite history is kept. Import local transcripts only if you want to backfill history."
  for provider in "${selected[@]}"; do
    case "$provider" in
      codex) label=Codex ;;
      claude) label="Claude Code" ;;
      agy) label=AGY ;;
    esac
    if ask_yes_no "Import $label history?"; then
      imports+=("$provider")
    fi
  done
fi

pid=""
restart=""
if [[ -s "$state/dashboard.pid" && -x "$launcher" ]] && command -v shlock >/dev/null 2>&1; then
  pid="$("$launcher" __setup-status)"
  if [[ -n "$pid" ]]; then
    echo "A managed Python dashboard is running. A restart uses the current environment and $database."
    if ask_yes_no "Replace it with Rust on the same port?"; then
      restart="$pid"
    else
      echo "The Python dashboard is still running. Switch later with ./launch_background.sh --restart."
    fi
  fi
fi

prepare=false
if $install || (( ${#imports[@]} )) || [[ -n "$restart" ]]; then
  prepare=true
fi
if [[ -n "$pinned" ]]; then
  echo "Selected hooks currently use a different database:"
  printf '%s\n' "$pinned"
  echo "To keep a custom path, export AI_USAGE_DB_PATH before running setup and launching the dashboard."
  if [[ ! -e "$database" && -f "$pinned" ]]; then
    legacy="$pinned"
  elif [[ -z "${AI_USAGE_DB_PATH:-}" ]]; then
    echo "No database or hook was changed. Choose the active file with AI_USAGE_DB_PATH and rerun setup." >&2
    exit 1
  elif ! ask_yes_no "Redirect selected hooks to $database without merging the old databases?"; then
    echo "Setup stopped before changing the database or hooks."
    exit 1
  fi
fi
if [[ -f "$legacy" && ! "$legacy" -ef "$database" && ! -e "$database" ]]; then
  echo "Found earlier usage history at $legacy. Close active writers before copying."
  if ask_yes_no "Copy and verify this history at $database, keeping the original?"; then
    "$NATIVE" __setup-db "$legacy"
    echo "Copied and verified usage history at $database. The original stays at $legacy."
    prepare=false
  elif $prepare && ! ask_yes_no "Start a new empty database at $database instead?"; then
    echo "Setup stopped before changing the database or hooks."
    exit 1
  fi
elif [[ -e "$database" ]]; then
  if [[ -f "$legacy" && ! "$legacy" -ef "$database" ]]; then
    echo "Keeping the existing shared database. History at $legacy will stay separate."
  fi
  if ! $prepare && ask_yes_no "Check the existing database and upgrade it if needed, with a backup?"; then
    prepare=true
  fi
fi
if $prepare; then
  "$NATIVE" __setup-db
  echo "Usage database ready at $database."
fi
if $install; then
  for provider in "${selected[@]}"; do
    "$NATIVE" install-hooks "$provider"
  done
fi
if (( ${#imports[@]} )); then
  for provider in "${imports[@]}"; do
    if [[ "$provider" == agy ]]; then
      "$NATIVE" agy-hook __setup-backfill
    else
      "$NATIVE" "$provider-hook" --backfill
    fi
  done
fi

echo
if [[ -n "$restart" ]]; then
  "$launcher" __setup-restart "$restart"
  echo "Setup complete. The Rust dashboard is running."
elif [[ -n "$pid" ]]; then
  echo "Setup complete. The running Python dashboard was left in place."
else
  echo "Setup complete. Run ./launch.sh to start the dashboard."
  echo "On macOS, use ./launch_background.sh to run it in the background."
fi
