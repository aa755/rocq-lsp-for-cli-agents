#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SHIM_BIN="$REPO_ROOT/bin/rocq-shim"

usage() {
  cat <<EOF
Usage:
  $(basename "$0") <theory-or-workspace-dir>       # Enable Dune rocq-shim in <dir>/dune
  $(basename "$0") --uninstall <dir>               # Remove rocq-shim stanza & stub from <dir>
  $(basename "$0") --path-only                     # Print PATH snippet for opam (non-vendored) workspaces

Notes:
  - Directory-scoped: placing the shim in a theory directory (e.g. monad/asmproofs)
    affects ONLY that directory and does NOT rebuild vendored/ or fmdeps/.
  - Zero edits to Rocq or Dune source code.
  - Bypass anytime with: ROCQ_VO_CACHE_BYPASS=1 dune build ...
EOF
}

if [ $# -lt 1 ]; then
  usage; exit 1
fi

if [ "$1" = "--path-only" ]; then
  echo "export PATH=\"$REPO_ROOT/bin:\$PATH\""
  echo "# Optional: ln -sf \"$SHIM_BIN\" \"$REPO_ROOT/bin/rocq\""
  exit 0
fi

UNINSTALL=0
if [ "$1" = "--uninstall" ]; then
  UNINSTALL=1
  shift
fi

TARGET_DIR="$(cd "$1" && pwd)"
DUNE_FILE="$TARGET_DIR/dune"
STUB="$TARGET_DIR/rocq-shim"
BEGIN_MARK="; >>> rocq-lsp-for-cli-agents shim >>>"
END_MARK="; <<< rocq-lsp-for-cli-agents shim <<<"

if [ "$UNINSTALL" = "1" ]; then
  rm -f "$STUB"
  if [ -f "$DUNE_FILE" ]; then
    python3 - "$DUNE_FILE" "$BEGIN_MARK" "$END_MARK" <<'PY'
import sys, os
p, b, e = sys.argv[1:4]
lines = open(p).readlines()
out, skip = [], False
for l in lines:
    if l.strip() == b:
        skip = True; continue
    if l.strip() == e:
        skip = False; continue
    if not skip:
        out.append(l)
open(p + ".tmp", "w").writelines(out)
os.replace(p + ".tmp", p)
PY
  fi
  echo "Uninstalled rocq-shim from $TARGET_DIR"
  exit 0
fi

cat > "$STUB" <<EOF
#!/usr/bin/env bash
exec "$SHIM_BIN" "\$@"
EOF
chmod +x "$STUB"

if [ ! -f "$DUNE_FILE" ] || ! grep -Fq "$BEGIN_MARK" "$DUNE_FILE"; then
  cat >> "$DUNE_FILE" <<EOF

$BEGIN_MARK
(env
 (_
  (binaries (./rocq-shim as rocq))))
$END_MARK
EOF
fi

echo "Enabled rocq-shim in $TARGET_DIR"
echo "  Stub: $STUB"
echo "  Dune: $DUNE_FILE"
echo "  Tip:  Add 'rocq-shim' to .git/info/exclude so git status stays clean."
