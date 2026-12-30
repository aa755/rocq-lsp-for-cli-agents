#!/usr/bin/env python3
"""Antigravity lifecycle hook entrypoint for rocq-watchdog.

Modes (argv[1]):
  pre_tool       - PreToolUse matcher: edit_file|write_file|run_command
  post_tool      - PostToolUse matcher: edit_file|write_file|run_command
  pre_invocation - PreInvocation (injects pending watchdog warning once)

Strictly conforms to Antigravity protojson hook schemas and fails open on any
unexpected exception so non-Rocq workflows are never disrupted.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import rocq_watchdog_common as rw  # noqa: E402


_EXPLICIT_USER_BUILD_RE = re.compile(
    r"\b(dune\s+build|npm\s+test|make\b|rocq\s+c|rocq\s+compile|coqc|check\.sh|full\s+build|compile\s+all)\b",
    re.IGNORECASE,
)


def _emit(obj: dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
    return 0


def _resolve_path(path_str: str | None, cwd: str | None) -> str | None:
    if not path_str:
        return None
    p = Path(os.path.expanduser(path_str))
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    try:
        return str(p.resolve())
    except Exception:
        return str(p)


def _extract_edit_target(args: dict[str, Any]) -> str | None:
    target = args.get("Target")
    if isinstance(target, str) and target.strip():
        return target
    edits = args.get("Edits")
    if isinstance(edits, list) and edits:
        first = edits[0]
        if isinstance(first, dict) and isinstance(first.get("Target"), str):
            return first["Target"]
    return None


def _resolve_app_data_dir(payload: dict[str, Any]) -> str:
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and "/brain/" in art:
        return art.split("/brain/")[0]
    return os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or str(rw.DEFAULT_APP_DATA_DIR)


def handle_pre_tool(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = rw.load_config()
    if not cfg.get("enabled", True):
        return {"decision": "allow"}

    tc = payload.get("toolCall") or {}
    tool_name = str(tc.get("name") or "")
    tool_id = str(tc.get("id") or "")
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or "")
    art_dir = payload.get("artifactDirectoryPath")
    cwd = payload.get("cwd")
    step_idx = payload.get("stepIdx")
    last_user_input = str(payload.get("lastUserInput") or "")
    if not conv_id and not art_dir:
        return {"decision": "allow"}

    state_path = rw.state_path_for(conv_id, _resolve_app_data_dir(payload), art_dir)

    # 1. Track .v edits at PreToolUse (handles parallel edit_file + run_command turns)
    if tool_name in ("edit_file", "write_file"):
        raw_path = args.get("Path")
        if not isinstance(raw_path, str) or not raw_path.endswith(".v"):
            return {"decision": "allow"}
        abs_path = _resolve_path(raw_path, cwd) or raw_path
        target_text = _extract_edit_target(args) if tool_name == "edit_file" else None
        with rw.locked_state(state_path, conv_id) as state:
            rw.record_edit(
                state,
                abs_path,
                target_text=target_text,
                step_idx=step_idx if isinstance(step_idx, int) else None,
            )
            if tool_id:
                state.setdefault("pendingToolCalls", {})[tool_id] = {
                    "toolName": tool_name,
                    "vPath": abs_path,
                    "startTs": time.time(),
                }
        return {"decision": "allow"}

    # 2. Classify run_command
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if not cmd:
            return {"decision": "allow"}
        info = rw.classify_command(cmd)
        container = info.get("container") or rw.extract_docker_container(cmd)
        if container and tool_id and conv_id:
            rw.register_active_docker_exec(
                container=container,
                conversation_id=conv_id,
                app_data_dir=_resolve_app_data_dir(payload),
                cmd=cmd,
                tool_call_id=tool_id,
            )
        if info["kind"] == "other":
            return {"decision": "allow"}

        now = time.time()
        block_strike = int(cfg.get("blockOnStrike", 0))
        with rw.locked_state(state_path, conv_id) as state:
            pending = state.setdefault("pendingToolCalls", {})
            if len(pending) > 60:
                for old_k, old_v in list(pending.items()):
                    if now - float(old_v.get("startTs", 0.0)) > 3600:
                        pending.pop(old_k, None)
            if tool_id:
                pending[tool_id] = {
                    "toolName": "run_command",
                    "startTs": now,
                    "cwd": cwd,
                    "info": info,
                }

            # Optional hard-block mode (disabled by default: blockOnStrike == 0)
            if (
                block_strike >= 2
                and info["kind"] == "batch_compile"
                and not info.get("allowOverride")
                and not _EXPLICIT_USER_BUILD_RE.search(last_user_input)
            ):
                edited = state.get("edited", {})
                compiles = state.get("compiles", {})
                stamps = state.get("cleanStamps", {})
                candidate_stems = {rw.module_stem(t) for t in info.get("targets", [])}
                if not candidate_stems:
                    candidate_stems = {
                        s for s, e in edited.items() if int(e.get("editsSinceIncremental", 0)) > 0
                    }
                for stem in sorted(candidate_stems):
                    e = edited.get(stem)
                    c = compiles.get(stem)
                    if not e or not c:
                        continue
                    cur_sha = e.get("sha256")
                    if stamps.get(stem, {}).get("sha256") == cur_sha and cur_sha:
                        continue
                    unverified = int(c.get("unverifiedCount", 0))
                    if unverified >= block_strike and int(e.get("editsSinceIncremental", 0)) > 0:
                        v_path = e.get("path") or f"{stem}.v"
                        edit_line = e.get("lastEditLine")
                        lines = int(e.get("lines") or 0)
                        if edit_line:
                            sug = min(lines, int(edit_line) + 15) if lines > 0 else int(edit_line) + 15
                            line_hint = f" --line {sug}"
                        else:
                            line_hint = " --line <L>"
                        rw.log_telemetry(
                            cfg,
                            {
                                "event": "pre_tool_blocked",
                                "conversationId": conv_id,
                                "stem": stem,
                                "vPath": v_path,
                                "unverifiedCount": unverified,
                            },
                        )
                        return {
                            "decision": "deny",
                            "reason": (
                                f"ROCQ WATCHDOG BLOCKED: `{os.path.basename(v_path)}` was already whole-file "
                                f"compiled {unverified}x without an incremental check. Use `rocq-lsp-ctl` instead:\n"
                                f"  rocq-lsp-ctl check {v_path}{line_hint} --errors-only\n"
                                f"Only run batch builds after clean EOF check / `save-vo`, or prefix with "
                                f"`ROCQ_WATCHDOG_ALLOW=1` if a full build is genuinely required."
                            ),
                        }

    return {"decision": "allow"}


def handle_post_tool(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = rw.load_config()
    if not cfg.get("enabled", True):
        return {}

    tc = payload.get("toolCall") or {}
    tool_name = str(tc.get("name") or "")
    tool_id = str(tc.get("id") or "")
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        return {}

    conv_id = str(payload.get("conversationId") or "")
    art_dir = payload.get("artifactDirectoryPath")
    cwd = payload.get("cwd")
    error = payload.get("error")
    if not conv_id and not art_dir:
        return {}

    state_path = rw.state_path_for(conv_id, _resolve_app_data_dir(payload), art_dir)

    if tool_name in ("edit_file", "write_file"):
        raw_path = args.get("Path")
        if not isinstance(raw_path, str) or not raw_path.endswith(".v"):
            return {}
        abs_path = _resolve_path(raw_path, cwd) or raw_path
        stem = rw.module_stem(abs_path)
        sha, lines, _ = rw.file_fingerprint(abs_path)
        with rw.locked_state(state_path, conv_id) as state:
            pending = state.setdefault("pendingToolCalls", {}).pop(tool_id, None)
            if pending is None:
                rw.record_edit(state, abs_path)
            elif stem in state.get("edited", {}):
                entry = state["edited"][stem]
                if sha:
                    entry["sha256"] = sha
                if lines:
                    entry["lines"] = lines
                stamps = state.setdefault("cleanStamps", {})
                if stamps.get(stem, {}).get("sha256") != sha:
                    stamps.pop(stem, None)
        return {}

    if tool_name == "run_command":
        if tool_id:
            rw.unregister_active_docker_exec(tool_id)
        cmd = str(args.get("CommandLine") or "")
        info = rw.classify_command(cmd)
        if info["kind"] == "other":
            return {}

        now = time.time()
        succeeded = not bool(error)

        with rw.locked_state(state_path, conv_id) as state:
            rec = state.setdefault("pendingToolCalls", {}).pop(tool_id, None) if tool_id else None
            start_ts = float(rec.get("startTs", now)) if isinstance(rec, dict) else now
            elapsed = max(0.0, now - start_ts)

            if info["kind"] == "incremental":
                tool = info.get("tool", "rocq_lsp_other")
                v_path = _resolve_path(info.get("vPath"), cwd) if info.get("vPath") else None
                rw.record_incremental_check(
                    state,
                    tool=tool,
                    v_path=v_path,
                    line_arg=info.get("lineArg"),
                    is_eof=bool(info.get("isEof")),
                    is_restart=bool(info.get("isRestart")),
                    succeeded=succeeded,
                    cfg=cfg,
                    now=now,
                )
            elif info["kind"] == "batch_compile":
                min_fallback = float(cfg.get("minPostToolFallbackSec", 1.5))
                if elapsed < min_fallback:
                    return {}
                targets = list(info.get("targets", []))
                copied = info.get("copied", [])
                edited = state.get("edited", {})
                stems_to_paths: dict[str, str] = {}
                for src, _dst in copied:
                    stems_to_paths[rw.module_stem(src)] = _resolve_path(src, cwd) or src
                for t in targets:
                    st = rw.module_stem(t)
                    if st not in stems_to_paths:
                        if st in edited and edited[st].get("path"):
                            stems_to_paths[st] = edited[st]["path"]
                        else:
                            stems_to_paths[st] = _resolve_path(t, cwd) or t
                if not stems_to_paths:
                    for st, einfo in edited.items():
                        if int(einfo.get("editsSinceIncremental", 0)) > 0:
                            stems_to_paths[st] = einfo.get("path") or f"{st}.v"

                for st, vp in stems_to_paths.items():
                    if st in edited and int(edited[st].get("editsSinceIncremental", 0)) > 0:
                        rw.record_compile_observation(
                            state,
                            source="hook_post",
                            pid_key=f"hook:{tool_id or int(now * 1000)}:{st}",
                            v_path=vp,
                            stem=st,
                            elapsed_sec=elapsed,
                            container=info.get("container"),
                            allow_override=bool(info.get("allowOverride")),
                            cfg=cfg,
                            now=now,
                        )

    return {}


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = rw.load_config()
    if not cfg.get("enabled", True):
        return {}

    conv_id = str(payload.get("conversationId") or "")
    art_dir = payload.get("artifactDirectoryPath")
    if not conv_id and not art_dir:
        return {}

    state_path = rw.state_path_for(conv_id, _resolve_app_data_dir(payload), art_dir)
    if not state_path.is_file():
        return {}
    try:
        quick = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(quick, dict):
            return {}
        w = quick.get("warnings")
        if not isinstance(w, dict) or not w.get("pending"):
            return {}
    except Exception:
        return {}

    with rw.locked_state(state_path, conv_id) as state:
        pending = rw.pop_pending_warning(state)
    if not pending:
        return {}

    sys_msg, user_md = rw.build_warning_messages(pending, cfg=cfg)
    rw.log_telemetry(
        cfg,
        {
            "event": "warning_injected",
            "conversationId": conv_id,
            "kind": pending.get("kind"),
            "strike": pending.get("strike"),
            "stem": pending.get("stem"),
            "vPath": pending.get("vPath"),
            "compileCount": pending.get("compileCount"),
            "wastedSec": pending.get("wastedSec"),
            "container": pending.get("container"),
            "source": pending.get("source"),
        },
    )

    msg_obj: dict[str, Any] = {"systemMessage": sys_msg}
    if cfg.get("showUserBanner", True):
        msg_obj["metadata"] = {"user_markdown": user_md}
    return {"injectSteps": [{"systemMessage": msg_obj}]}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("pre_tool", "post_tool", "pre_invocation"):
        return _emit({})
    mode = sys.argv[1]
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        return _emit({"decision": "allow"} if mode == "pre_tool" else {})

    try:
        if mode == "pre_tool":
            return _emit(handle_pre_tool(payload))
        if mode == "post_tool":
            return _emit(handle_post_tool(payload))
        return _emit(handle_pre_invocation(payload))
    except Exception:
        return _emit({"decision": "allow"} if mode == "pre_tool" else {})


if __name__ == "__main__":
    raise SystemExit(main())
