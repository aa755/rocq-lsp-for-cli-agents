#!/usr/bin/env bash
set -euo pipefail
CACHE_DIR="${ROCQ_VO_CACHE_DIR:-$HOME/.cache/rocq-vo-cache}"

if [ "${1:-}" = "--clear" ]; then
  rm -rf "$CACHE_DIR"
  echo "Cleared $CACHE_DIR"
  exit 0
fi

if [ ! -d "$CACHE_DIR" ]; then
  echo "Cache directory $CACHE_DIR does not exist yet."
  exit 0
fi

echo "Cache dir: $CACHE_DIR"
echo "Disk size: $(du -sh "$CACHE_DIR" | cut -f1)"
echo "Entries:   $(find "$CACHE_DIR" -name meta.json | wc -l)"
if [ -f "$CACHE_DIR/stats.log" ]; then
  HITS=$(grep -c " HIT " "$CACHE_DIR/stats.log" || true)
  MISSES=$(grep -c " MISS " "$CACHE_DIR/stats.log" || true)
  echo "Stats:     $HITS hits, $MISSES misses"
  echo "Recent:"
  tail -n 10 "$CACHE_DIR/stats.log" | sed "s/^/  /"
fi
