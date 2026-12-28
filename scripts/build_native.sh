#!/usr/bin/env bash
# Build the native dashboard using an existing Rust toolchain.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$SCRIPT_DIR"
if [[ -x "$SCRIPT_DIR/tmp/rust/bin/cargo" ]]; then
  export PATH="$SCRIPT_DIR/tmp/rust/bin:$PATH"
  export CARGO_HOME="${CARGO_HOME:-$SCRIPT_DIR/tmp/cargo}"
fi
if ! command -v cargo >/dev/null 2>&1; then
  echo "Rust cargo is required to build the native dashboard." >&2
  exit 1
fi
export CARGO_TARGET_DIR="$SCRIPT_DIR/target"
if ! cargo build --locked --release --bin ai-usage-dashboard; then
  echo "Native build failed. Ensure Rust and Cargo are installed and the required crates are available." >&2
  exit 1
fi
