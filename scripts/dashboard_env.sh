#!/usr/bin/env bash

prepare_dashboard_environment() {
  local force_setup="$1"
  local source_root="${DASHBOARD_SOURCE_ROOT:-$SCRIPT_DIR}"
  local env_dir="$source_root/.venv"
  local legacy_base="${AI_USAGE_CONDA_BASE:-/opt/homebrew/Caskroom/miniconda/base}"
  local lock_base="$source_root"

  if [[ "${DASHBOARD_LOCAL_ONLY:-false}" != true ]]; then
    if [[ -n "${AI_USAGE_CONDA_BASE:-}" && -x "$legacy_base/envs/ai-usage-dashboard/bin/python" ]]; then
      env_dir="$legacy_base/envs/ai-usage-dashboard"
      lock_base="$legacy_base"
    elif [[ ! -x "$env_dir/bin/python" && -x "$legacy_base/envs/ai-usage-dashboard/bin/python" ]]; then
      env_dir="$legacy_base/envs/ai-usage-dashboard"
      lock_base="$legacy_base"
    fi
  fi
  [[ "$env_dir" == /* ]] || env_dir="$PWD/$env_dir"
  PYTHON="$env_dir/bin/python"
  local requirements="$source_root/requirements.txt"
  local marker="$env_dir/.ai-usage-dashboard-requirements"

  if [[ -x "$PYTHON" ]] && ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then
    echo "The Python environment at $env_dir requires Python 3.12 or newer. Recreate or update that environment and try again." >&2
    return 1
  fi

  if [[ -x "$PYTHON" && "$force_setup" != true ]] && cmp -s "$requirements" "$marker"; then
    return 0
  fi

  (
    local setup_lock="$lock_base/.ai-usage-dashboard-setup.lock"
    local lock_kind=directory
    if command -v shlock >/dev/null 2>&1; then
      lock_kind=file
      if ! shlock -f "$setup_lock" -p "$$"; then
        echo "Could not acquire the dashboard setup lock: $setup_lock" >&2
        exit 1
      fi
    elif ! mkdir "$setup_lock" 2>/dev/null; then
      echo "Could not acquire the dashboard setup lock: $setup_lock. If no setup is running, remove the stale lock directory and try again." >&2
      exit 1
    fi
    local snapshot=""
    trap '[[ -z "$snapshot" ]] || rm -f "$snapshot"; if [[ "$lock_kind" == file ]]; then rm -f "$setup_lock"; else rmdir "$setup_lock"; fi' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    if [[ ! -x "$PYTHON" ]]; then
      local candidate interpreter=""
      for candidate in python3 python3.15 python3.14 python3.13 python3.12 python; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then
          interpreter="$candidate"
          break
        fi
      done
      if [[ -z "$interpreter" ]]; then
        echo "Python 3.12 or newer is required. Install it and try again." >&2
        exit 1
      fi
      echo "Creating Python virtual environment at $env_dir..."
      if ! "$interpreter" -m venv "$env_dir"; then
        echo "Could not create the virtual environment. Ensure Python's venv module is installed." >&2
        exit 1
      fi
      force_setup=true
    fi
    if [[ "$force_setup" == true ]] || ! cmp -s "$requirements" "$marker"; then
      # A requirements edit during installation leaves the marker due for another sync.
      snapshot="$(mktemp "$env_dir/.dashboard-requirements.XXXXXX")"
      cp "$requirements" "$snapshot"
      rm -f "$marker"
      echo "Syncing dashboard dependencies..."
      "$PYTHON" -m pip install -q -r "$requirements"
      if cmp -s "$requirements" "$snapshot"; then
        mv -f "$snapshot" "$marker"
      fi
    fi
  )
}
