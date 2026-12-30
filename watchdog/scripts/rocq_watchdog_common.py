#!/usr/bin/env python3
"""Shared state machine, hashing, classification, and formatting for rocq-watchdog.

Pure Python 3 stdlib, safe under concurrent access via fcntl file locking,
and strictly fail-open so hook or daemon errors never disrupt agent threads.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any, Iterator

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APP_DATA_DIR = Path.home() / ".gemini" / "antigravity"
ACTIVE_DOCKER_REGISTRY = Path("/tmp/rocq-watchdog-active-docker.json")


def _default_telemetry_log() -> str:
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return str(Path(plugin_data) / "telemetry.jsonl")
    return str(Path.home() / ".cache" / "rocq-watchdog" / "telemetry.jsonl")


DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "pollSec": 2.0,
    "repeatCompileWarnThreshold": 2,
    "slowSingleCompileSec": 10.0,
    "largeFileLines": 300,
    "minPostToolFallbackSec": 1.5,
    "blockOnStrike": 0,  # 0 = warn-only; set >= 2 to hard-block in PreToolUse
    "showUserBanner": True,
    "telemetryLog": "~/.cache/rocq-watchdog/telemetry.jsonl",
    "customHint": "",
}

OVERRIDE_ENV_TOKENS = ("ROCQ_WATCHDOG_ALLOW=1", "ROCQ_VO_CACHE_BYPASS=1")


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["telemetryLog"] = _default_telemetry_log()
    cfg_path = PLUGIN_ROOT / "config.json"
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
    except Exception:
        pass
    if isinstance(cfg.get("telemetryLog"), str) and cfg["telemetryLog"]:
        cfg["telemetryLog"] = os.path.expanduser(cfg["telemetryLog"])
    if "ROCQ_WATCHDOG_BLOCK_STRIKE" in os.environ:
        try:
            cfg["blockOnStrike"] = int(os.environ["ROCQ_WATCHDOG_BLOCK_STRIKE"])
        except ValueError:
            pass
    if "ROCQ_WATCHDOG_POLL_SEC" in os.environ:
        try:
            cfg["pollSec"] = float(os.environ["ROCQ_WATCHDOG_POLL_SEC"])
        except ValueError:
            pass
    return cfg


def state_path_for(
    conversation_id: str,
    app_data_dir: str | Path | None = None,
    artifact_dir: str | Path | None = None,
) -> Path:
    if artifact_dir:
        base = Path(artifact_dir)
    else:
        root = Path(app_data_dir) if app_data_dir else DEFAULT_APP_DATA_DIR
        base = root / "brain" / conversation_id
    return base / "scratch" / ".rocq_watchdog_state.json"


def _empty_state(conversation_id: str = "") -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "conversationId": conversation_id,
        "edited": {},
        "compiles": {},
        "cleanStamps": {},
        "pendingToolCalls": {},
        "incremental": {
            "lastTool": None,
            "lastStem": None,
            "lastCheckTs": 0.0,
            "noLineMisuseCount": {},
            "restartMisuseCount": {},
        },
        "warnings": {
            "pending": None,
            "emittedKeys": [],
            "totalEmitted": 0,
        },
    }


@contextlib.contextmanager
def locked_state(path: Path, conversation_id: str = "") -> Iterator[dict[str, Any]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with open(lock_path, "a+", encoding="utf-8") as lockf:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
        try:
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    state = loaded if isinstance(loaded, dict) else _empty_state(conversation_id)
                except Exception:
                    state = _empty_state(conversation_id)
            else:
                state = _empty_state(conversation_id)
            for k, v in _empty_state(conversation_id).items():
                state.setdefault(k, v)
            if conversation_id and not state.get("conversationId"):
                state["conversationId"] = conversation_id
            yield state
            tmp = path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


def module_stem(path_or_target: str) -> str:
    name = os.path.basename(path_or_target.strip().strip("'\""))
    for ext in (".vo", ".vos", ".vok", ".glob", ".v"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def file_fingerprint(path_str: str | None) -> tuple[str | None, int, float]:
    """Return (sha256_hex, line_count, mtime) for a local .v file, or (None, 0, 0.0)."""
    if not path_str:
        return (None, 0, 0.0)
    try:
        p = Path(path_str)
        if not p.is_file():
            return (None, 0, 0.0)
        st = p.stat()
        data = p.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        return (sha, lines, st.st_mtime)
    except Exception:
        return (None, 0, 0.0)


def estimate_edit_line(path_str: str, needle: str | None) -> int | None:
    if not path_str or not needle:
        return None
    try:
        text = Path(path_str).read_text(encoding="utf-8", errors="replace")
        idx = text.find(needle)
        if idx < 0:
            for line in needle.splitlines():
                stripped = line.strip()
                if len(stripped) >= 6:
                    idx = text.find(stripped)
                    if idx >= 0:
                        break
        if idx >= 0:
            return text[:idx].count("\n") + 1
    except Exception:
        pass
    return None


def log_telemetry(cfg: dict[str, Any], event: dict[str, Any]) -> None:
    log_path_str = cfg.get("telemetryLog")
    if not log_path_str:
        return
    try:
        p = Path(os.path.expanduser(str(log_path_str)))
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = dict(event)
        entry.setdefault(
            "ts", datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        )
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
    except Exception:
        pass


def record_edit(
    state: dict[str, Any],
    v_path: str,
    *,
    target_text: str | None = None,
    step_idx: int | None = None,
    now: float | None = None,
) -> None:
    ts = now if now is not None else time.time()
    stem = module_stem(v_path)
    if not stem:
        return
    sha, lines, _mtime = file_fingerprint(v_path)
    edit_line = estimate_edit_line(v_path, target_text)
    edited = state.setdefault("edited", {})
    prev = edited.get(stem, {})
    edited[stem] = {
        "path": v_path,
        "sha256": sha or prev.get("sha256"),
        "lines": lines or prev.get("lines", 0),
        "lastEditLine": edit_line if edit_line is not None else prev.get("lastEditLine"),
        "lastEditTs": ts,
        "lastEditStep": step_idx,
        "editSeq": int(prev.get("editSeq", 0)) + 1,
        "editsSinceIncremental": int(prev.get("editsSinceIncremental", 0)) + 1,
    }
    stamps = state.setdefault("cleanStamps", {})
    old_stamp = stamps.get(stem)
    if old_stamp and (sha is None or old_stamp.get("sha256") != sha):
        stamps.pop(stem, None)


def record_incremental_check(
    state: dict[str, Any],
    *,
    tool: str,  # "rocq_lsp_check" | "rocq_lsp_query" | "rocq_lsp_save_vo" | "rocq_lsp_stop" | "rocq_lsp_reload"
    v_path: str | None,
    line_arg: int | None,
    is_eof: bool,
    is_restart: bool,
    succeeded: bool,
    cfg: dict[str, Any],
    now: float | None = None,
) -> dict[str, Any] | None:
    ts = now if now is not None else time.time()
    inc = state.setdefault("incremental", {})
    stem = module_stem(v_path) if v_path else (inc.get("lastStem") or "")
    sha, lines, _ = file_fingerprint(v_path) if v_path else (None, 0, 0.0)
    edited = state.setdefault("edited", {})
    edit_info = edited.get(stem, {}) if stem else {}
    if not sha and edit_info.get("sha256"):
        sha = edit_info["sha256"]
    if not lines and edit_info.get("lines"):
        lines = int(edit_info["lines"])

    warning: dict[str, Any] | None = None

    # Detect misuse: repeated stop/reload between edits to the same .v file
    if tool in ("rocq_lsp_stop", "rocq_lsp_reload") and stem:
        other_edited = any(
            s != stem and float(info.get("lastEditTs", 0.0)) > float(inc.get("lastCheckTs", 0.0))
            for s, info in edited.items()
        )
        if not other_edited and inc.get("lastStem") == stem and int(edit_info.get("editsSinceIncremental", 0)) > 0:
            counts = inc.setdefault("restartMisuseCount", {})
            c = int(counts.get(stem, 0)) + 1
            counts[stem] = c
            if c >= 2:
                warning = _queue_warning(
                    state,
                    cfg,
                    dedupe_key=f"lsp_restart_misuse:{stem}:{c}",
                    kind="lsp_restart_misuse",
                    stem=stem,
                    v_path=v_path or edit_info.get("path") or f"{stem}.v",
                    lines=lines,
                    edit_line=edit_info.get("lastEditLine"),
                    compile_count=c,
                    wasted_sec=0.0,
                    container=None,
                    source="hook",
                    now=ts,
                )

    # Detect misuse: repeated rocq-lsp-ctl check WITHOUT --line while editing far above EOF
    if tool == "rocq_lsp_check" and is_eof and not succeeded and stem:
        edit_line = edit_info.get("lastEditLine")
        large_lines = int(cfg.get("largeFileLines", 300))
        if edit_line is not None and lines >= large_lines and int(edit_line) + 100 < lines:
            counts = inc.setdefault("noLineMisuseCount", {})
            c = int(counts.get(stem, 0)) + 1
            counts[stem] = c
            if c >= 2:
                warning = _queue_warning(
                    state,
                    cfg,
                    dedupe_key=f"noline_misuse:{stem}:{c}",
                    kind="noline_misuse",
                    stem=stem,
                    v_path=v_path or edit_info.get("path") or f"{stem}.v",
                    lines=lines,
                    edit_line=edit_line,
                    compile_count=c,
                    wasted_sec=0.0,
                    container=None,
                    source="hook",
                    now=ts,
                )

    if tool in ("rocq_lsp_check", "rocq_lsp_query", "rocq_lsp_save_vo"):
        if stem:
            if stem in edited:
                edited[stem]["editsSinceIncremental"] = 0
            comp_entry = state.setdefault("compiles", {}).get(stem)
            if comp_entry is not None:
                comp_entry["unverifiedCount"] = 0
            if line_arg is not None:
                inc.setdefault("noLineMisuseCount", {}).pop(stem, None)
            inc.setdefault("restartMisuseCount", {}).pop(stem, None)
            if succeeded and sha and (tool == "rocq_lsp_save_vo" or is_eof):
                state.setdefault("cleanStamps", {})[stem] = {
                    "sha256": sha,
                    "tool": tool,
                    "ts": ts,
                }
        inc["lastTool"] = tool
        if stem:
            inc["lastStem"] = stem
        inc["lastCheckTs"] = ts

    return warning


def record_compile_observation(
    state: dict[str, Any],
    *,
    source: str,  # "daemon_native" | "daemon_docker" | "hook_post"
    pid_key: str,
    v_path: str,
    stem: str | None = None,
    sha256: str | None = None,
    line_count: int = 0,
    mtime: float = 0.0,
    elapsed_sec: float = 0.0,
    container: str | None = None,
    active_interactive: bool = False,
    allow_override: bool = False,
    cfg: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    cfg = cfg if cfg is not None else load_config()
    if not cfg.get("enabled", True):
        return None
    ts = now if now is not None else time.time()
    stem = stem or module_stem(v_path)
    if not stem:
        return None

    if sha256 is None or line_count == 0:
        fp_sha, fp_lines, fp_mtime = file_fingerprint(v_path)
        sha256 = sha256 or fp_sha
        if line_count == 0:
            line_count = fp_lines
        if mtime == 0.0:
            mtime = fp_mtime

    edited = state.setdefault("edited", {})
    edit_info = edited.get(stem, {})
    if not line_count and edit_info.get("lines"):
        line_count = int(edit_info["lines"])
    if not sha256 and edit_info.get("sha256"):
        sha256 = edit_info["sha256"]

    # Clean-stamp exemption: verified EOF check / save-vo on exact current sha256
    stamps = state.setdefault("cleanStamps", {})
    stamp = stamps.get(stem)
    if stamp and sha256 and stamp.get("sha256") == sha256:
        return None
    if allow_override:
        return None

    compiles = state.setdefault("compiles", {})
    entry = compiles.setdefault(
        stem,
        {
            "pids": {},
            "hashes": [],
            "unverifiedCount": 0,
            "totalCompiles": 0,
            "wastedSec": 0.0,
            "lastCompileTs": 0.0,
            "lastPath": v_path,
            "container": container,
        },
    )

    pids = entry.setdefault("pids", {})
    prev_pid = pids.get(pid_key)
    is_new_pid = prev_pid is None

    if is_new_pid:
        if source == "hook_post":
            for existing in pids.values():
                if (
                    existing.get("source") in ("daemon_native", "daemon_docker")
                    and abs(ts - float(existing.get("lastSeenTs", 0.0))) <= 8.0
                ):
                    return None
        pids[pid_key] = {
            "source": source,
            "firstSeenTs": ts - max(0.0, elapsed_sec),
            "lastSeenTs": ts,
            "elapsedSec": max(0.0, elapsed_sec),
            "sha256": sha256,
            "path": v_path,
        }
        if len(pids) > 80:
            oldest = sorted(pids.items(), key=lambda kv: float(kv[1].get("lastSeenTs", 0.0)))
            for old_k, _ in oldest[: len(pids) - 60]:
                pids.pop(old_k, None)
        entry["totalCompiles"] = int(entry.get("totalCompiles", 0)) + 1
        entry["unverifiedCount"] = int(entry.get("unverifiedCount", 0)) + 1
        entry["wastedSec"] = round(float(entry.get("wastedSec", 0.0)) + max(0.0, elapsed_sec), 2)
    else:
        old_elapsed = float(prev_pid.get("elapsedSec", 0.0))
        new_elapsed = max(old_elapsed, float(elapsed_sec))
        delta = max(0.0, new_elapsed - old_elapsed)
        prev_pid["lastSeenTs"] = ts
        prev_pid["elapsedSec"] = round(new_elapsed, 2)
        entry["wastedSec"] = round(float(entry.get("wastedSec", 0.0)) + delta, 2)

    if sha256 and sha256 not in entry.setdefault("hashes", []):
        entry["hashes"].append(sha256)
        if len(entry["hashes"]) > 20:
            entry["hashes"] = entry["hashes"][-20:]

    entry["lastCompileTs"] = ts
    entry["lastPath"] = v_path
    if container:
        entry["container"] = container

    was_edited_by_tool = bool(edit_info) and int(edit_info.get("editsSinceIncremental", 0)) > 0
    distinct_hashes_compiled = len(entry.get("hashes", []))
    recently_modified_on_disk = mtime > 0.0 and (ts - mtime) <= 180.0
    is_edited_file = (
        was_edited_by_tool
        or distinct_hashes_compiled >= 2
        or recently_modified_on_disk
    )
    if not is_edited_file:
        return None

    unverified = int(entry.get("unverifiedCount", 0))
    cur_pid_elapsed = float(pids[pid_key].get("elapsedSec", 0.0))
    wasted_sec = float(entry.get("wastedSec", 0.0))
    repeat_thresh = int(cfg.get("repeatCompileWarnThreshold", 2))
    slow_single = float(cfg.get("slowSingleCompileSec", 10.0))
    large_lines = int(cfg.get("largeFileLines", 300))

    trigger_reason: str | None = None
    if unverified >= repeat_thresh and (was_edited_by_tool or distinct_hashes_compiled >= 2):
        trigger_reason = "repeat_batch_recompile"
    elif (
        unverified >= 1
        and (was_edited_by_tool or (recently_modified_on_disk and not active_interactive))
        and line_count >= large_lines
        and cur_pid_elapsed >= slow_single
    ):
        trigger_reason = "slow_large_file_batch_recompile"

    if not trigger_reason:
        return None

    dedupe_key = f"batch:{stem}:{unverified}"
    return _queue_warning(
        state,
        cfg,
        dedupe_key=dedupe_key,
        kind=trigger_reason,
        stem=stem,
        v_path=edit_info.get("path") or v_path,
        compiled_path=v_path,
        lines=line_count,
        edit_line=edit_info.get("lastEditLine"),
        compile_count=unverified,
        wasted_sec=max(wasted_sec, cur_pid_elapsed),
        container=container,
        source=source,
        now=ts,
    )


def _queue_warning(
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    dedupe_key: str,
    kind: str,
    stem: str,
    v_path: str,
    lines: int,
    edit_line: int | None,
    compile_count: int,
    wasted_sec: float,
    container: str | None,
    source: str,
    compiled_path: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    warnings = state.setdefault("warnings", {})
    emitted = warnings.setdefault("emittedKeys", [])
    if dedupe_key in emitted:
        return None
    pending = warnings.get("pending")
    if isinstance(pending, dict) and pending.get("dedupeKey") == dedupe_key:
        pending["wastedSec"] = round(max(float(pending.get("wastedSec", 0.0)), wasted_sec), 1)
        return pending

    strike = int(warnings.get("totalEmitted", 0)) + 1
    payload = {
        "dedupeKey": dedupe_key,
        "kind": kind,
        "strike": strike,
        "stem": stem,
        "vPath": v_path,
        "compiledPath": compiled_path or v_path,
        "lines": lines,
        "editLine": edit_line,
        "compileCount": compile_count,
        "wastedSec": round(wasted_sec, 1),
        "container": container,
        "source": source,
        "queuedAt": now if now is not None else time.time(),
    }
    warnings["pending"] = payload
    log_telemetry(
        cfg,
        {
            "event": "warning_queued",
            "conversationId": state.get("conversationId", ""),
            "kind": kind,
            "strike": strike,
            "stem": stem,
            "vPath": v_path,
            "lines": lines,
            "compileCount": compile_count,
            "wastedSec": round(wasted_sec, 1),
            "container": container,
            "source": source,
        },
    )
    return payload


def pop_pending_warning(state: dict[str, Any]) -> dict[str, Any] | None:
    warnings = state.setdefault("warnings", {})
    pending = warnings.get("pending")
    if not isinstance(pending, dict):
        return None
    dedupe_key = pending.get("dedupeKey")
    emitted = warnings.setdefault("emittedKeys", [])
    if dedupe_key and dedupe_key in emitted:
        warnings["pending"] = None
        return None
    if dedupe_key:
        emitted.append(dedupe_key)
        if len(emitted) > 200:
            warnings["emittedKeys"] = emitted[-150:]
    warnings["pending"] = None
    warnings["totalEmitted"] = int(warnings.get("totalEmitted", 0)) + 1
    pending["strike"] = warnings["totalEmitted"]
    return pending


def build_warning_messages(
    pending: dict[str, Any], cfg: dict[str, Any] | None = None
) -> tuple[str, str]:
    """Return (system_message_for_model, inline_user_markdown)."""
    cfg = cfg if cfg is not None else load_config()
    kind = pending.get("kind", "repeat_batch_recompile")
    strike = int(pending.get("strike", 1))
    stem = pending.get("stem", "file")
    v_path = pending.get("vPath") or f"{stem}.v"
    compiled_path = pending.get("compiledPath") or v_path
    lines = int(pending.get("lines") or 0)
    edit_line = pending.get("editLine")
    count = int(pending.get("compileCount") or 1)
    wasted = float(pending.get("wastedSec") or 0.0)
    container = pending.get("container")

    lines_str = f" ({lines:,} {'line' if lines == 1 else 'lines'})" if lines > 0 else ""
    time_str = f", ~{wasted:.1f}s spent" if wasted >= 1.0 else ""
    if edit_line:
        suggested_line = min(lines, int(edit_line) + 15) if lines > 0 else int(edit_line) + 15
        line_hint = f" --line {suggested_line}"
    else:
        line_hint = " --line <L>"
    target_for_lsp = (
        compiled_path if compiled_path != v_path and "_build/" in compiled_path else v_path
    )

    if kind == "lsp_restart_misuse":
        sys_msg = (
            f"[ROCQ WATCHDOG — Strike {strike}] You called `rocq-lsp-ctl stop`/`reload` "
            f"{count} times between edits to `{v_path}`{lines_str} without any upstream `.v` "
            f"dependency changing. Restarting discards Flèche's memoized prefix and forces a "
            f"full re-check from line 1. Edit the file and call `rocq-lsp-ctl check` directly."
        )
        user_md = (
            f"**Rocq Watchdog (Strike {strike}):** Warned thread against repeated "
            f"`rocq-lsp-ctl stop`/`reload` on `{stem}.v`{lines_str}."
        )
        return (sys_msg, user_md)

    if kind == "noline_misuse":
        sys_msg = (
            f"[ROCQ WATCHDOG — Strike {strike}] You ran `rocq-lsp-ctl check` to EOF (no `--line`) "
            f"{count} times in a row on `{v_path}`{lines_str} while editing around line {edit_line}. "
            f"Pass `{line_hint.strip()} --errors-only` so Flèche stops at your edit instead of "
            f"re-checking the entire tail of the file."
        )
        user_md = (
            f"**Rocq Watchdog (Strike {strike}):** Reminded thread to pass `{line_hint.strip()}` "
            f"to `rocq-lsp-ctl check` on `{stem}.v` (editing line {edit_line}/{lines:,})."
        )
        return (sys_msg, user_md)

    where = f" inside Docker `{container}`" if container else ""
    custom_hint = str(cfg.get("customHint") or "").strip()
    if custom_hint:
        how = custom_hint
    elif container:
        how = (
            f"Switch immediately to incremental checking via `rocq-lsp-ctl` (see the `rocq-lsp-vo` skill). "
            f"Inside `{container}`, iterate with:\n"
            f"  rocq-lsp-ctl check {target_for_lsp}{line_hint} --errors-only\n"
            f"  rocq-lsp-ctl query {target_for_lsp} --line <L> --before \"Show.\"\n"
            f"  rocq-lsp-ctl save-vo {target_for_lsp}   # once clean at EOF, so `dune build` adopts the cached .vo"
        )
    else:
        how = (
            f"Switch immediately to incremental checking via `rocq-lsp-ctl` (see the `rocq-lsp-vo` skill):\n"
            f"  rocq-lsp-ctl check {target_for_lsp}{line_hint} --errors-only\n"
            f"  rocq-lsp-ctl query {target_for_lsp} --line <L> --before \"Show.\"\n"
            f"  rocq-lsp-ctl save-vo {target_for_lsp}   # once clean at EOF, so `dune build` hits cache in ms\n"
            f"(For non-Dune `_CoqProject`/`make` repos, configure `ROCQ_LSP_BIN` and `ROCQ_LSP_RAW_ARGS`.)"
        )

    sys_msg = (
        f"[ROCQ WATCHDOG — Strike {strike}] Non-interactive whole-file recompilation detected{where}: "
        f"`{os.path.basename(v_path)}`{lines_str} was compiled from scratch {count}x via batch compiler "
        f"(`rocqworker --kind=compile` / `dune` / `make` / `rocq c`{time_str}) without an incremental check.\n"
        f"STOP recompiling the whole `.v` file after proof edits. {how}\n"
        f"Only run `dune build` / `make` / `rocq c` ONCE after the file passes at EOF via `rocq-lsp-ctl` "
        f"(`save-vo` or clean EOF `check`). (Prefix with `ROCQ_WATCHDOG_ALLOW=1` only for genuine cold builds.)"
    )
    user_md = (
        f"**Rocq Watchdog (Strike {strike}):** Auto-warned thread for whole-file recompile of "
        f"`{os.path.basename(v_path)}`{lines_str} ({count}x{time_str}{where})."
    )
    return (sys_msg, user_md)


# --- Command parsing helpers shared by hook & daemon ---

_BATCH_CMD_RE = re.compile(
    r"(?:^|[;&|(\n])\s*"
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)\s+)*)"
    r"(?:(?:env|time|nice|nohup)\s+)*"
    r"(?:(?:[^\s;&|]*with-rocq-memlimit|[^\s;&|]*with-build-switch)\s+)*"
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)\s+)*)"
    r"(?:opam\s+exec\s+.*?--\s+)?"
    r"(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)\s+)*)"
    r"(?:"
    r"(?:[^\s;&|]*/)?dune(?:\s+build|\s+runtest)\b|"
    r"(?:sh\s+)?[^\s;&|]*dune-rocq\.sh\s+build\b|"
    r"(?:[^\s;&|]*/)?rocq\s+(?:c|compile)\b|"
    r"(?:[^\s;&|]*/)?coqc\b|"
    r"(?:[^\s;&|]*/)?g?make\b|"
    r"npm\s+test\b|"
    r"(?:sh\s+)?[^\s;&|]*check\.sh\b"
    r")",
    re.MULTILINE,
)

_VO_OR_V_TOKEN_RE = re.compile(r"([A-Za-z0-9_./~-]+\.(?:vo|vos|vok|v))\b")
_CP_V_RE = re.compile(r"\bcp\s+(?:-[A-Za-z]+\s+)*([^\s;&|]+\.v)\s+([^\s;&|]+)")
_DOCKER_EXEC_RE = re.compile(
    r"\bdocker\s+exec\b(?:\s+(?:-[a-zA-Z]+(?:\s+[^\s]+)?|--[a-zA-Z0-9_-]+(?:=[^\s]+|\s+[^\s]+)?))*\s+([A-Za-z0-9_.-]+)"
)


def has_override(cmd: str) -> bool:
    return any(tok in cmd for tok in OVERRIDE_ENV_TOKENS)


def extract_docker_container(cmd: str) -> str | None:
    """Extract target container name from a `docker exec ... <container> ...` command."""
    if "docker" not in cmd or "exec" not in cmd:
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    for i, tok in enumerate(tokens):
        if os.path.basename(tok) == "docker" and i + 1 < len(tokens) and tokens[i + 1] == "exec":
            j = i + 2
            opts_with_arg = {
                "-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir",
                "--detach-keys",
            }
            while j < len(tokens):
                t = tokens[j]
                if t in opts_with_arg:
                    j += 2
                elif t.startswith("-"):
                    j += 1
                else:
                    return t
    m = _DOCKER_EXEC_RE.search(cmd)
    return m.group(1) if m else None


def classify_command(cmd: str) -> dict[str, Any]:
    """Classify a run_command CommandLine into incremental, batch_compile, or other."""
    if not cmd or not cmd.strip():
        return {"kind": "other"}

    has_lsp_ctl = "rocq-lsp-ctl" in cmd
    has_batch = bool(_BATCH_CMD_RE.search(cmd))
    if has_batch and re.search(r"\bg?make\b", cmd) and not re.search(
        r"\b(dune|rocq|coqc|npm\s+test|check\.sh)\b|\.vo\b|\.v\b|rocq-check|_CoqProject", cmd
    ):
        has_batch = False

    if has_lsp_ctl and not has_batch:
        m_sub = re.search(
            r"\brocq-lsp-ctl\b(?:\s+(?:--[a-zA-Z0-9_-]+(?:=\S+|\s+\S+)|-[a-zA-Z]\s+\S+))*\s+"
            r"(check|query|save-vo|stop|reload|close|status|trim)\b",
            cmd,
        )
        sub = m_sub.group(1) if m_sub else "check"
        v_files = [m for m in _VO_OR_V_TOKEN_RE.findall(cmd) if m.endswith(".v")]
        v_path = v_files[-1] if v_files else None
        m_line = re.search(r"--line\s+(\d+)", cmd)
        line_arg = int(m_line.group(1)) if m_line else None
        tool_map = {
            "check": "rocq_lsp_check",
            "query": "rocq_lsp_query",
            "save-vo": "rocq_lsp_save_vo",
            "stop": "rocq_lsp_stop",
            "reload": "rocq_lsp_reload",
        }
        return {
            "kind": "incremental",
            "tool": tool_map.get(sub, "rocq_lsp_other"),
            "vPath": v_path,
            "lineArg": line_arg,
            "isEof": (sub == "check" and line_arg is None) or sub == "save-vo",
            "isRestart": sub in ("stop", "reload"),
            "container": extract_docker_container(cmd),
        }

    if has_batch:
        targets = _VO_OR_V_TOKEN_RE.findall(cmd)
        copied = _CP_V_RE.findall(cmd)
        return {
            "kind": "batch_compile",
            "targets": targets,
            "copied": copied,
            "container": extract_docker_container(cmd),
            "allowOverride": has_override(cmd),
        }

    return {"kind": "other"}


def register_active_docker_exec(
    container: str,
    conversation_id: str,
    app_data_dir: str,
    cmd: str,
    tool_call_id: str,
    now: float | None = None,
) -> None:
    ts = now if now is not None else time.time()
    try:
        lock_path = ACTIVE_DOCKER_REGISTRY.with_suffix(".lock")
        with open(lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                data: dict[str, Any] = {}
                if ACTIVE_DOCKER_REGISTRY.is_file():
                    try:
                        data = json.loads(ACTIVE_DOCKER_REGISTRY.read_text(encoding="utf-8"))
                    except Exception:
                        data = {}
                data = {
                    k: v
                    for k, v in data.items()
                    if isinstance(v, dict) and ts - float(v.get("ts", 0.0)) < 7200
                }
                data[tool_call_id] = {
                    "container": container,
                    "conversationId": conversation_id,
                    "appDataDir": app_data_dir,
                    "cmd": cmd[:600],
                    "ts": ts,
                }
                tmp = ACTIVE_DOCKER_REGISTRY.with_suffix(f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(tmp, ACTIVE_DOCKER_REGISTRY)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def unregister_active_docker_exec(tool_call_id: str) -> None:
    try:
        if not ACTIVE_DOCKER_REGISTRY.is_file():
            return
        lock_path = ACTIVE_DOCKER_REGISTRY.with_suffix(".lock")
        with open(lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                data = json.loads(ACTIVE_DOCKER_REGISTRY.read_text(encoding="utf-8"))
                if tool_call_id in data:
                    data.pop(tool_call_id, None)
                    tmp = ACTIVE_DOCKER_REGISTRY.with_suffix(f".tmp.{os.getpid()}")
                    tmp.write_text(json.dumps(data), encoding="utf-8")
                    os.replace(tmp, ACTIVE_DOCKER_REGISTRY)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
