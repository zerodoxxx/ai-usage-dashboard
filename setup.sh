#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$SCRIPT_DIR"
DASHBOARD_LOCAL_ONLY=true
DASHBOARD_SOURCE_ROOT="$SCRIPT_DIR"
source "$SCRIPT_DIR/scripts/dashboard_env.sh"
prepare_dashboard_environment true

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

echo
echo "Are you planning to use the model routing simulator? It can help you understand how your spends would change specific to your usage if you were to switch from one model to another."
echo "A free Artificial Analysis (AA) API key is sufficient for task-based estimates. Without a key, the simulator uses token-pricing estimates."
if ask_yes_no "Configure the simulator key?"; then
  "$PYTHON" scripts/configure_artificial_analysis.py
fi

echo
echo "Hook installation changes the configuration of each selected tool."
if ask_yes_no "Install Codex usage hooks?"; then
  "$PYTHON" scripts/install_codex_usage_hooks.py
  echo "In Codex CLI, open /hooks and approve the installed definitions. Start a fresh Codex session or reopen Codex Desktop before relying on capture."
fi
if ask_yes_no "Install Claude Code usage hooks?"; then
  "$PYTHON" scripts/install_claude_usage_hooks.py
fi
echo "AGY hook installation replaces the agy-token-tracker entry and saves a timestamped configuration backup."
if ask_yes_no "Install AGY usage hooks?"; then
  "$PYTHON" scripts/install_agy_usage_hooks.py
fi

echo
echo "You can import local usage history for each tool."
if ask_yes_no "Import Codex history?"; then
  "$PYTHON" scripts/codex_usage_writer.py --backfill
fi
if ask_yes_no "Import Claude Code history?"; then
  "$PYTHON" scripts/claude_usage_writer.py --backfill
fi
if ask_yes_no "Import AGY history?"; then
  "$PYTHON" scripts/agy_usage_writer.py --backfill
fi

echo
echo "Setup complete. Run ./launch.sh to start the dashboard."
echo "On macOS, use ./launch_background.sh to run it in the background."
