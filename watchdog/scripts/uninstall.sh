#!/usr/bin/env bash
# Uninstall rocq-watchdog plugin symlink and stop its background daemon.
set -euo pipefail

PLUGIN_DEST="${ANTIGRAVITY_PLUGIN_DIR:-$HOME/.gemini/config/plugins}/rocq-watchdog"
if [ -L "$PLUGIN_DEST" ]; then
  rm -f "$PLUGIN_DEST"
  echo "Removed plugin symlink: $PLUGIN_DEST"
fi

OS="$(uname -s)"
if [ "$OS" = "Darwin" ]; then
  PLIST_PATH="$HOME/Library/LaunchAgents/com.rocq-watchdog.daemon.plist"
  UID_NUM="$(id -u)"
  launchctl bootout "gui/$UID_NUM/com.rocq-watchdog.daemon" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  echo "Stopped and removed macOS LaunchAgent: $PLIST_PATH"
elif [ "$OS" = "Linux" ]; then
  UNIT_PATH="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/rocq-watchdog.service"
  systemctl --user disable --now rocq-watchdog.service 2>/dev/null || true
  rm -f "$UNIT_PATH"
  systemctl --user daemon-reload 2>/dev/null || true
  echo "Stopped and removed Linux systemd --user service: $UNIT_PATH"
fi
