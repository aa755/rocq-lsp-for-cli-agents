---
name: rocq-lsp-vo
description: >-
  Use for incremental Rocq/Coq proof development via `coq-lsp` (Flèche + Petanque)
  with direct `.vo` emission into `~/.cache/rocq-vo-cache` so `dune build` reuses
  interactively checked `.vo` files in milliseconds without recompiling.
---

# Rocq LSP + Dune `.vo` Cache Workflow (`rocq-lsp-ctl`)

Replaces Emacs + Proof General (`rocqagent`) with a persistent `coq-lsp` daemon
plus a stateless filesystem `.vo` cache (`rocq-shim`) recognized natively by Dune.

## Commands

All commands read `.v` files straight from disk (no `save-file` precondition) and
run `coq-lsp` in lazy `check_only_on_request: true` mode so checking `--line L`
never wastes CPU/RAM on broken proofs below `L` (and unchanged files skip redundant
`didChange` notifications):

- **Incremental check & goal inspection:**
  ```sh
  rocq-lsp-ctl check /abs/path/File.v                                 # check to EOF
  rocq-lsp-ctl check /abs/path/File.v --line 120 --col 4              # check up to line:col, return goals + errors
  rocq-lsp-ctl check /abs/path/File.v --line 120 --errors-only        # omit goals (compact output for large contexts)
  rocq-lsp-ctl check /abs/path/File.v --line 120 --max-goal-chars 400 # truncate huge goal/error strings
  ```
- **Side-effect-free query at point (Petanque):**
  ```sh
  rocq-lsp-ctl query /abs/path/File.v 120 "Search u256R."               # end of line 120 (after tactic on line 120)
  rocq-lsp-ctl query /abs/path/File.v --line 120 --before "Search foo." # col 0 of line 120 (before tactic on line 120)
  ```
- **Emit verified `.vo` + `.glob` into `~/.cache/rocq-vo-cache`:**
  ```sh
  rocq-lsp-ctl save-vo /abs/path/File.v
  ```
  Refuses to emit if any sentence has an error diagnostic (even under error recovery).
  Subsequent `dune build path/File.vo` (with `rocq-shim` enabled) hits the cache in
  milliseconds and registers `File.vo` + `File.glob` in Dune's `_build/.db` and `DUNE_CACHE`.
- **Memory & dependency maintenance:**
  ```sh
  rocq-lsp-ctl close /abs/path/File.v # textDocument/didClose (free a finished file's memoized states)
  rocq-lsp-ctl trim                   # coq/trimCaches (auto-runs at 80% of ROCQ_MAX_RAM_GB too)
  rocq-lsp-ctl reload                 # coq/workspace_update (pick up newly built upstream .vo files)
  rocq-lsp-ctl status                 # non-blocking: worker PIDs, RSS (GiB), busy state, restarts, open docs
  rocq-lsp-ctl stop                   # non-blocking: clean shutdown (cached .vo files persist on disk!)
  ```

## Recommended Agent Loop

1. Edit `.v` directly on disk and call `rocq-lsp-ctl check FILE --line L` (add `--errors-only` when you only need pass/fail).
   Flèche memoizes unchanged prefixes automatically and stops at line `L`.
2. Use `rocq-lsp-ctl query FILE --line L --before "Check ..."` to inspect or test tactics *before* a failing tactic on line `L`, without modifying the file.
3. Once `rocq-lsp-ctl check FILE` returns `"ok": true` at EOF, run:
   ```sh
   rocq-lsp-ctl save-vo FILE
   rocq-lsp-ctl close FILE   # free memory before switching to another large file
   ```
4. Run `dune build` as normal — `rocq-shim` verifies `(ldir, canonical_flags, sha256(FILE), all dep .vo md5s)`
   and hands the cached `.vo` + `.glob` straight to Dune in milliseconds.
5. For cold CI/final audits without the cache, run `ROCQ_VO_CACHE_BYPASS=1 dune build ...`.
