# rocq-lsp-for-cli-agents

Incremental Rocq/Coq proof development for CLI agents (and humans) powered by
[`rocq-lsp`](https://github.com/rocq-community/rocq-lsp) (Flèche + Petanque),
with **zero-recompile Dune `.vo` adoption** via a stateless filesystem cache
(`rocq-shim`) — requiring **zero changes to Rocq or Dune source code**.

## Architecture

```text
Agent / Editor
  ├── rocq-lsp-ctl check / query / save-vo
  │       └─► rocq-lsp-daemon (1 coq-lsp worker per Dune theory, 40 GiB RSS cap)
  │               └─► coq/saveVo (error-gated!) writes:
  │                     ~/.cache/rocq-vo-cache/<key[:2]>/<key>/{out.vo, out.glob, meta.json}
  │
  └── dune build target.vo
          └─► rocq-shim (stateless, ~25ms, works even after daemon stops!)
                  ├─ HIT (exact flags + sha256(src) + all dep .vo MD5s match, zero_errors=true):
                  │    copies out.vo + out.glob to Dune targets -> Dune records in _build/.db & DUNE_CACHE
                  └─ MISS (or ROCQ_VO_CACHE_BYPASS=1):
                       execs real `rocq compile "$@"`
```

## Benchmarks (Real Monad Verification Workspace, Rocq 9.4+alpha)

- `monad/asmproofs/MulBytes.v` (127 lines, 202 deps):
  - `rocq-lsp-ctl save-vo`: **158.8 ms** (0.36 GiB RSS)
  - Real `dune build` via `rocq-shim`: **CACHE HIT in 54.8 ms**; downstream `MathS.v` compiled cleanly against the cached `MulBytes.vo`; second `dune build` was a 0-compile no-op.
- `monad/asmproofs/MathS.v` (1,662 lines, Jasmin + MathComp + Iris, 724 deps):
  - Interactive check to EOF: **56.6 s** (3.18 GiB RSS)
  - `rocq-lsp-ctl save-vo`: **496.5 ms** (3.19 GiB RSS)
  - `rocq-shim` cache HIT (with daemon stopped): **337.9 ms** (**167× faster** than cold recompile).
- Soundness tests:
  - Broken `Qed.` cleanly refused (`"Document has error diagnostics; refusing to emit .vo"`).
  - Rebuilding an upstream `.vo` dependency automatically invalidated downstream cache entries and triggered a clean fallback to `rocq compile`.

## Repository Layout

- `bin/rocq-shim` — stateless `rocq` wrapper for Dune (zero pip deps, zero socket/daemon needed at `dune build` time)
- `bin/rocq-lsp-ctl` — stateless CLI (`check`, `query`, `save-vo`, `close`, `trim`, `reload`, `status`, `stop`)
- `bin/rocq-lsp-daemon` — persistent `coq-lsp` supervisor (lazy `check_only_on_request` checking, no-op `didChange` deduplication, cancel verification + wedged-worker kill/respawn, proactive RSS trimming + 40 GiB hard cap, non-blocking `status`/`stop`)
- `lib/vo_cache.py` — shared canonical flag normalization & cache verification
- `patches/rocq-lsp-save-vo-meta.patch` — minimal patch submitted upstream as [`rocq-community/rocq-lsp#1131`](https://github.com/rocq-community/rocq-lsp/pull/1131) (error-gated `coq/saveVo`, atomic `out_vo`/`out_glob`, kernel `Library.loaded_libraries` dep digests)
- `scripts/setup-dune-shim.sh` — one-command directory-scoped Dune wiring (works even with in-tree vendored Rocq!)
- `scripts/cache-inspect.sh` — inspect hit/miss stats and cache size (`--clear` to wipe)
- `skill/SKILL.md` — drop-in skill file for Antigravity / Claude Code / Codex
- `tests/test_cache_and_shim.py` — unit & integration tests for `vo_cache.py` and `rocq-shim`
- `tests/test_daemon.py` — mock-LSP end-to-end tests for daemon reliability, cancellation/wedge recovery, non-blocking `status`/`stop`, and CLI flags
- `tests/test_watchdog.py` — unit, Linux `/proc` + macOS `ps` + Docker parser, synthetic loop-replay, and protojson hook tests for `watchdog/`
- `watchdog/` — optional Antigravity plugin + macOS/Linux/Docker process-sensor daemon that detects whole-file batch recompilation loops (`rocqworker --kind=compile`, `dune`, `make`, `rocq c`, `coqc`) and automatically warns the offending agent thread via `PreInvocation` to switch back to `rocq-lsp-ctl`

## Quickstart

### 1. Apply the `coq-lsp` patch & build `coq-lsp`
```sh
git -C path/to/rocq-lsp apply /path/to/rocq-lsp-for-cli-agents/patches/rocq-lsp-save-vo-meta.patch
dune build coq-lsp
```

### 2. Wire `rocq-shim` into your Dune theory (or `$PATH` for opam workspaces)
```sh
# Composed / vendored-Rocq Dune workspace (directory-scoped — zero rebuild of vendored/ or fmdeps/):
./scripts/setup-dune-shim.sh path/to/your/theory

# Or for opam-installed Rocq:
eval "$(./scripts/setup-dune-shim.sh --path-only)"
```

### 3. Develop interactively, emit `.vo`, and let Dune adopt it
```sh
./bin/rocq-lsp-ctl check path/to/your/theory/Foo.v --line 80 --errors-only
./bin/rocq-lsp-ctl query path/to/your/theory/Foo.v --line 80 --before "Search bar."
./bin/rocq-lsp-ctl save-vo path/to/your/theory/Foo.v
./bin/rocq-lsp-ctl close path/to/your/theory/Foo.v
ROCQ_VO_CACHE_VERBOSE=1 dune build path/to/your/theory/Foo.vo
```

### Daemon Environment Variables
- `ROCQ_MAX_RAM_GB` (default `40`) — hard per-worker RSS kill limit
- `ROCQ_TRIM_RAM_GB` (default `80%` of `ROCQ_MAX_RAM_GB`) — proactive `coq/trimCaches` threshold between requests
- `ROCQ_TRIM_COOLDOWN_SEC` (default `60`) — minimum interval between automatic trims
- `ROCQ_CANCEL_GRACE_SEC` (default `5`) — grace period after `$/cancelRequest` before killing a wedged worker
- `ROCQ_LSP_EAGER=1` — opt out of lazy `check_only_on_request: true` mode

### 4. Install the Agent Skill
Copy `skill/SKILL.md` to `~/.gemini/config/skills/rocq-lsp-vo/SKILL.md` (or `.agents/skills/rocq-lsp-vo/SKILL.md`).

### 5. Install the Anti-Recompile Watchdog (Antigravity, macOS + Linux + Docker)
Long agent threads sometimes drift back into running whole-file batch builds (`dune build`, `make ... .vo`, `rocq c`, `coqc`) after every proof edit. `watchdog/` pairs a lightweight host process-sensor daemon with Antigravity lifecycle hooks (`PreToolUse`, `PostToolUse`, `PreInvocation`):

- **Process-level detection (zero build-system guessing):** Watches `rocqworker --kind=compile` and `coqc` natively (Linux `/proc/<pid>/environ` or macOS `ps eww`) and inside Docker containers (`docker top` + bind-mount path mapping) and attributes each compile directly to `ANTIGRAVITY_CONVERSATION_ID`. Ignores `coq-lsp` (in-process), `rocqchk`, `rocq-shim` cache hits, unedited upstream dependencies, and final builds after a clean `rocq-lsp-ctl save-vo` / EOF `check`.
- **Automatic in-thread warning:** When an agent compiles an edited `.v` file 2+ times via batch compiler (or runs a slow `>= 10s` batch compile on a `>= 300`-line edited file) without an incremental check, `PreInvocation` injects a debounced `systemMessage` (plus an optional inline user badge) with the exact `rocq-lsp-ctl check --line <L>` command.

```sh
./watchdog/scripts/install.sh     # symlinks plugin + installs LaunchAgent (macOS) or systemd --user unit (Linux)
./watchdog/scripts/uninstall.sh   # cleanly removes symlink and stops daemon
```

Copy `watchdog/config.example.json` to `watchdog/config.json` to tune thresholds (e.g., set `"blockOnStrike": 2` to escalate from warn-only to a `PreToolUse` hard block on repeat offenses; prefix any command with `ROCQ_WATCHDOG_ALLOW=1` for genuine cold builds).
