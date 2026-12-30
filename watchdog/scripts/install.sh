#!/usr/bin/env bash
# Install rocq-watchdog as an Antigravity plugin and start its background
# process-sensor daemon (macOS LaunchAgent or Linux systemd --user service).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WATCHDOG_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLUGIN_DEST="${ANTIGRAVITY_PLUGIN_DIR:-$HOME/.gemini/config/plugins}/rocq-watchdog"
PYTHON3_BIN="${PYTHON3_BIN:-$(command -v python3)}"
DAEMON_SCRIPT="$WATCHDOG_DIR/scripts/rocq_watchdog_daemon.py"

if [ -z "$PYTHON3_BIN" ]; then
  echo "error: python3 not found in PATH" >&2
  exit 1
fi

chmod +x "$WATCHDOG_DIR"/scripts/*.py "$WATCHDOG_DIR"/scripts/*.sh

# 1. Symlink plugin into Antigravity's global plugin discovery directory
mkdir -p "$(dirname "$PLUGIN_DEST")"
if [ -L "$PLUGIN_DEST" ] || [ -e "$PLUGIN_DEST" ]; then
  rm -rf "$PLUGIN_DEST"
fi
ln -s "$WATCHDOG_DIR" "$PLUGIN_DEST"
echo "Linked Antigravity plugin: $PLUGIN_DEST -> $WATCHDOG_DIR"

# 2. Install & start OS user service
OS="$(uname -s)"
if [ "$OS" = "Darwin" ]; then
  PLIST_DIR="$HOME/Library/LaunchAgents"
  PLIST_PATH="$PLIST_DIR/com.rocq-watchdog.daemon.plist"
  mkdir -p "$PLIST_DIR"
  RUNTIME_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  sed \
    -e "s|__PYTHON3__|$PYTHON3_BIN|g" \
    -e "s|__DAEMON_SCRIPT__|$DAEMON_SCRIPT|g" \
    -e "s|__PATH__|$RUNTIME_PATH|g" \
    -e "s|__HOME__|$HOME|g" \
    "$WATCHDOG_DIR/service/launchd.plist.tmpl" > "$PLIST_PATH"
  UID_NUM="$(id -u)"
  launchctl bootout "gui/$UID_NUM/com.rocq-watchdog.daemon" 2>/dev/null || true
  launchctl bootstrap "gui/$UID_NUM" "$PLIST_PATH"
  echo "Started macOS LaunchAgent: $PLIST_PATH"
elif [ "$OS" = "Linux" ]; then
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  UNIT_PATH="$UNIT_DIR/rocq-watchdog.service"
  mkdir -p "$UNIT_DIR"
  RUNTIME_PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
  sed \
    -e "s|__PYTHON3__|$PYTHON3_BIN|g" \
    -e "s|__DAEMON_SCRIPT__|$DAEMON_SCRIPT|g" \
    -e "s|__PATH__|$RUNTIME_PATH|g" \
    "$WATCHDOG_DIR/service/systemd.service.tmpl" > "$UNIT_PATH"
  systemctl --user daemon-reload
  systemctl --user enable --now rocq-watchdog.service
  echo "Started Linux systemd --user service: $UNIT_PATH"
else
  echo "Unsupported OS '$OS': run $DAEMON_SCRIPT manually in the background." >&2
fi

echo "Done. Optional overrides can be placed in $WATCHDOG_DIR/config.json (see config.example.json)."
