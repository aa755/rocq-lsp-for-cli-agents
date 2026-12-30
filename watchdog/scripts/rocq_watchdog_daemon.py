#!/usr/bin/env python3
"""Cross-platform (macOS + Linux + Docker) process-sensor daemon for rocq-watchdog.

Watches live OS processes every 2 seconds to distinguish non-interactive
whole-file Rocq builds from interactive LSP sessions directly at the process
layer (zero build-system regex guessing):

1. Native host processes:
   - Detects `rocqworker --kind=compile` (and Coq 8.x `coqc`).
   - Ignores `coq-lsp` / `rocq-lsp` (in-process), `--kind=repl`, `rocqchk`,
     and `rocq-shim` cache hits (no compile worker spawned).
   - Attributes each worker to `ANTIGRAVITY_CONVERSATION_ID` (and
     `ANTIGRAVITY_APP_DATA_DIR`):
       * Linux: reads `/proc/<pid>/environ` and `/proc/<pid>/cwd` directly.
       * macOS: reads `ps eww -p <pid>` (walking PPID past SIP `/bin/sh`) and
         `lsof -a -d cwd -Fn -p <pid>`.
2. Docker containers (`docker top` + cached `docker inspect` bind mounts):
   - Runs ONLY when a live host `docker exec` process is present (0% Docker
     overhead when idle) and guards every Docker CLI call with a 2s timeout.
   - Detects `rocqworker --kind=compile` / `rocq compile` / `rocq c` / `coqc`
     inside containers (deduplicating parent `rocq compile` when child
     `rocqworker --kind=compile` is active).
   - Matches container compile trees back to host `docker exec` processes and
     maps bind-mounted `.v` paths back to host paths (stripping Docker
     Desktop's `/host_mnt` prefix on macOS) for exact `sha256` & line counts.

Writes observations and pending warnings directly into each thread's
`<appDataDir>/brain/<conversationId>/scratch/.rocq_watchdog_state.json`, which
`rocq_watchdog_hook.py pre_invocation` injects into the thread on its very next
model call.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import rocq_watchdog_common as rw  # noqa: E402

PID_FILE = os.environ.get("ROCQ_WATCHDOG_PID_FILE", "/tmp/rocq-compile-watchdog.pid")
LOG_FILE = os.environ.get("ROCQ_WATCHDOG_LOG_FILE", "/tmp/rocq-compile-watchdog.log")
MY_PID = os.getpid()
IS_LINUX = sys.platform.startswith("linux")

_ENV_CONV_RE = re.compile(r"\bANTIGRAVITY_CONVERSATION_ID=([^\s]+)")
_ENV_DATA_RE = re.compile(r"\bANTIGRAVITY_APP_DATA_DIR=([^\s]+)")
_TWO_ARG_FLAGS = {"-Q", "-R"}

_RUNNING = True


def _handle_sig(_signum: int, _frame: Any) -> None:
    global _RUNNING
    _RUNNING = False


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def parse_etime_seconds(etime: str) -> float:
    """Parse `ps` etime (`MM:SS`, `HH:MM:SS`, or `D-HH:MM:SS`) into seconds."""
    s = etime.strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            days = 0
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        return float(days * 86400 + nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0.0


def parse_proc_environ_bytes(raw: bytes) -> dict[str, str]:
    """Parse NUL-delimited Linux `/proc/<pid>/environ` bytes into a dict."""
    env: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        k, v = entry.split(b"=", 1)
        try:
            env[k.decode("utf-8", errors="ignore")] = v.decode("utf-8", errors="ignore")
        except Exception:
            continue
    return env


def extract_v_file_from_args(args: str) -> str | None:
    """Extract the compiled `.v` source file path from a rocqworker/rocq/coqc argv."""
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    v_candidates: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _TWO_ARG_FLAGS:
            i += 3
            continue
        if tok in (
            "-o", "-profile", "-I", "-top", "-topfile",
            "-coqlib", "-rocqlib", "-w", "-native-compiler",
        ):
            i += 2
            continue
        if tok.endswith(".v") and not tok.startswith("-"):
            v_candidates.append(tok)
        i += 1
    return v_candidates[-1] if v_candidates else None


def is_native_compile_worker(comm: str, args: str) -> bool:
    """Return True iff this native host process is a non-interactive Rocq compile worker."""
    base = os.path.basename(comm.strip())
    if "--kind=repl" in args or " -emacs" in args or "coq-lsp" in args or "rocq-lsp" in args:
        return False
    if "rocqchk" in base or "coqchk" in base or "coqdep" in base or "rocq dep" in args:
        return False
    if ("rocqworker" in base or "rocqworker" in args) and "--kind=compile" in args:
        return True
    if base == "coqc" or re.search(r"(?:^|/|\s)coqc\s", args):
        return True
    return False


def is_container_compile_worker(comm: str, args: str) -> tuple[bool, bool]:
    """Return (is_compile, is_leaf_worker) for a container `docker top` process.

    `is_leaf_worker` is True for `rocqworker --kind=compile` or `coqc`, and False
    for wrapper `rocq compile` / `rocq c` (used only if no child rocqworker is visible).
    """
    if "--kind=repl" in args or " -emacs" in args or "coq-lsp" in args or "rocq-lsp" in args:
        return (False, False)
    if "rocqchk" in comm or "coqchk" in comm or "coqdep" in comm or "rocq dep" in args:
        return (False, False)
    if "rocqworker" in args and "--kind=compile" in args:
        return (True, True)
    if re.search(r"(?:^|/|\s)coqc(?:\s|$)", args):
        return (True, True)
    # Also handles Rosetta prefix: `/run/rosetta/rosetta .../rocq ... compile ... theories/Foo.v`
    if re.search(r"(?:^|/|\s)rocq\s+(?:compile|c)\b", args):
        return (True, False)
    return (False, False)


def map_container_path_to_host(container_path: str, mounts: list[tuple[str, str]]) -> str | None:
    """Map an absolute container path (or relative path under a workspace mount) to host path."""
    if not mounts:
        return None
    ordered = sorted(mounts, key=lambda m: len(m[1]), reverse=True)
    if container_path.startswith("/"):
        for host_src, cont_dst in ordered:
            dst = cont_dst.rstrip("/")
            if container_path == dst or container_path.startswith(dst + "/"):
                rel = container_path[len(dst) :].lstrip("/")
                return str(Path(host_src) / rel)
        return None
    # Relative path (e.g. `theories/Foo.v`): probe under bind-mounted host roots
    for host_src, _cont_dst in ordered:
        cand = Path(host_src) / container_path
        if cand.is_file():
            return str(cand)
    return None


def normalize_docker_mount_source(src: str) -> str:
    """Normalize Docker Desktop macOS `/host_mnt/...` bind-mount sources to real host paths."""
    s = src.strip()
    if s.startswith("/host_mnt/"):
        s = s[len("/host_mnt") :]
    return s


class WatchdogDaemon:
    def __init__(self) -> None:
        self._pid_env_cache: dict[int, tuple[str | None, str | None, bool]] = {}
        self._pid_cwd_cache: dict[int, str | None] = {}
        self._docker_mounts_cache: dict[str, list[tuple[str, str]]] = {}

    def _read_single_pid_env(self, pid: int) -> tuple[str | None, str | None, bool]:
        if IS_LINUX:
            try:
                raw = Path(f"/proc/{pid}/environ").read_bytes()
                env = parse_proc_environ_bytes(raw)
                conv_id = env.get("ANTIGRAVITY_CONVERSATION_ID")
                if conv_id:
                    override = (
                        env.get("ROCQ_WATCHDOG_ALLOW") == "1"
                        or env.get("ROCQ_VO_CACHE_BYPASS") == "1"
                    )
                    return (conv_id, env.get("ANTIGRAVITY_APP_DATA_DIR"), override)
            except Exception:
                pass
            return (None, None, False)

        # macOS: `ps eww -p <pid>`
        try:
            out = subprocess.check_output(
                ["ps", "eww", "-p", str(pid)],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
        except Exception:
            out = ""
        m_conv = _ENV_CONV_RE.search(out)
        if m_conv:
            m_data = _ENV_DATA_RE.search(out)
            override = any(tok in out for tok in rw.OVERRIDE_ENV_TOKENS)
            return (
                m_conv.group(1),
                m_data.group(1) if m_data else None,
                override,
            )
        return (None, None, False)

    def _read_pid_env(
        self, pid: int, ppid_map: dict[int, int]
    ) -> tuple[str | None, str | None, bool]:
        """Return (conversation_id, app_data_dir, has_override) walking up PPIDs if needed."""
        if pid in self._pid_env_cache:
            return self._pid_env_cache[pid]

        cur = pid
        for _ in range(10):
            if cur <= 1:
                break
            res = self._read_single_pid_env(cur)
            if res[0]:
                self._pid_env_cache[pid] = res
                return res
            cur = ppid_map.get(cur, 0)

        res = (None, None, False)
        self._pid_env_cache[pid] = res
        return res

    def _read_pid_cwd(self, pid: int) -> str | None:
        if pid in self._pid_cwd_cache:
            return self._pid_cwd_cache[pid]
        cwd: str | None = None
        if IS_LINUX:
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except Exception:
                cwd = None
        else:
            try:
                out = subprocess.check_output(
                    ["lsof", "-a", "-d", "cwd", "-Fn", "-p", str(pid)],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.5,
                )
                for line in out.splitlines():
                    if line.startswith("n") and len(line) > 1:
                        cwd = line[1:]
                        break
            except Exception:
                cwd = None
        self._pid_cwd_cache[pid] = cwd
        return cwd

    def _get_docker_mounts(self, container_ref: str) -> list[tuple[str, str]]:
        if container_ref in self._docker_mounts_cache:
            return self._docker_mounts_cache[container_ref]
        mounts: list[tuple[str, str]] = []
        try:
            out = subprocess.check_output(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{range .Mounts}}{{.Source}}={{.Destination}}\n{{end}}",
                    container_ref,
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
            for line in out.splitlines():
                if "=" not in line:
                    continue
                raw_src, dst = line.split("=", 1)
                src = normalize_docker_mount_source(raw_src)
                dst = dst.strip()
                # Skip internal named docker volumes; keep real host bind mounts on macOS & Linux
                if (
                    src.startswith("/")
                    and not src.startswith("/var/lib/docker/volumes/")
                    and Path(src).exists()
                ):
                    mounts.append((src, dst))
        except Exception:
            pass
        self._docker_mounts_cache[container_ref] = mounts
        return mounts

    def _load_active_docker_registry(self, now: float) -> list[dict[str, Any]]:
        if not rw.ACTIVE_DOCKER_REGISTRY.is_file():
            return []
        try:
            raw = json.loads(rw.ACTIVE_DOCKER_REGISTRY.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return []
            return [
                v for v in raw.values()
                if isinstance(v, dict) and now - float(v.get("ts", 0.0)) < 7200
            ]
        except Exception:
            return []

    def _scan_host_ps(self) -> list[tuple[int, int, float, str, str]]:
        try:
            out = subprocess.check_output(
                ["ps", "-axo", "pid=,ppid=,etime=,comm=,args="],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
        except Exception:
            return []
        procs: list[tuple[int, int, float, str, str]] = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 4)
            if len(parts) < 5:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
            except ValueError:
                continue
            if pid == MY_PID:
                continue
            procs.append((pid, ppid, parse_etime_seconds(parts[2]), parts[3], parts[4]))
        return procs

    def _scan_docker_container(
        self,
        container: str,
        host_execs: list[dict[str, Any]],
        cfg: dict[str, Any],
        now: float,
    ) -> int:
        try:
            out = subprocess.check_output(
                ["docker", "top", container, "-eo", "pid,ppid,etime,comm,args"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
        except Exception:
            return 0

        c_procs: list[tuple[int, int, float, str, str]] = []
        c_by_pid: dict[int, tuple[int, int, float, str, str]] = {}
        children_map: dict[int, list[int]] = {}
        for line in out.splitlines()[1:]:
            parts = line.strip().split(None, 4)
            if len(parts) < 5:
                continue
            try:
                cpid = int(parts[0])
                cppid = int(parts[1])
            except ValueError:
                continue
            c_rec = (cpid, cppid, parse_etime_seconds(parts[2]), parts[3], parts[4])
            c_procs.append(c_rec)
            c_by_pid[cpid] = c_rec
            children_map.setdefault(cppid, []).append(cpid)

        active_interactive = any(
            "coq-lsp" in a or "rocq-lsp" in a or "--kind=repl" in a
            for _, _, _, _, a in c_procs
        )
        leaf_pids = {
            cpid
            for cpid, _, _, ccomm, cargs in c_procs
            if is_container_compile_worker(ccomm, cargs) == (True, True)
        }
        mounts = self._get_docker_mounts(container)
        recorded = 0

        for cpid, cppid, etime_sec, ccomm, cargs in c_procs:
            is_comp, is_leaf = is_container_compile_worker(ccomm, cargs)
            if not is_comp:
                continue
            if not is_leaf and any(ch in leaf_pids for ch in children_map.get(cpid, [])):
                continue

            v_in_cont = extract_v_file_from_args(cargs)
            if not v_in_cont:
                continue

            ancestor_args: list[str] = [cargs]
            cur = cppid
            for _ in range(12):
                rec = c_by_pid.get(cur)
                if not rec:
                    break
                ancestor_args.append(rec[4])
                if rec[1] <= 1 or rec[1] == cur:
                    break
                cur = rec[1]
            ancestor_blob = " ".join(ancestor_args)

            matched_exec: dict[str, Any] | None = None
            if len(host_execs) == 1:
                matched_exec = host_execs[0]
            else:
                stem = rw.module_stem(v_in_cont)
                best_score = -1
                for he in host_execs:
                    hcmd = he.get("cmd", "")
                    score = 0
                    if stem and stem in hcmd:
                        score += 5
                    for tok in (v_in_cont, os.path.basename(v_in_cont), "dune build", "rocq compile", "make"):
                        if tok in hcmd and tok in ancestor_blob:
                            score += 2
                    if score > best_score:
                        best_score = score
                        matched_exec = he

            if not matched_exec or not matched_exec.get("conversationId"):
                continue

            conv_id = matched_exec["conversationId"]
            app_data = matched_exec.get("appDataDir")
            allow_override = bool(matched_exec.get("allowOverride"))

            host_v_path = map_container_path_to_host(v_in_cont, mounts)
            display_path = host_v_path or v_in_cont
            sha, lines, mtime = rw.file_fingerprint(host_v_path)

            state_path = rw.state_path_for(conv_id, app_data)
            with rw.locked_state(state_path, conv_id) as state:
                warn = rw.record_compile_observation(
                    state,
                    source="daemon_docker",
                    pid_key=f"docker:{container}:{cpid}",
                    v_path=display_path,
                    stem=rw.module_stem(v_in_cont),
                    sha256=sha,
                    line_count=lines,
                    mtime=mtime,
                    elapsed_sec=etime_sec,
                    container=container,
                    active_interactive=active_interactive,
                    allow_override=allow_override,
                    cfg=cfg,
                    now=now,
                )
                if warn:
                    log(
                        f"QUEUED WARN (docker/{container}) conv={conv_id} "
                        f"file={os.path.basename(display_path)} count={warn['compileCount']} "
                        f"elapsed={etime_sec:.1f}s strike={warn['strike']}"
                    )
            recorded += 1

        return recorded

    def poll_once(self) -> dict[str, int]:
        cfg = rw.load_config()
        if not cfg.get("enabled", True):
            return {"native": 0, "docker": 0}

        now = time.time()
        procs = self._scan_host_ps()
        live_pids = {p[0] for p in procs}
        ppid_map = {p[0]: p[1] for p in procs}

        for dead in list(self._pid_env_cache.keys()):
            if dead not in live_pids:
                self._pid_env_cache.pop(dead, None)
        for dead in list(self._pid_cwd_cache.keys()):
            if dead not in live_pids:
                self._pid_cwd_cache.pop(dead, None)

        active_native_interactive = any(
            "--kind=repl" in args or "coq-lsp" in args or "rocq-lsp" in args
            for _, _, _, _, args in procs
        )

        native_count = 0
        host_docker_execs: dict[str, list[dict[str, Any]]] = {}

        for pid, _ppid, etime_sec, comm, args in procs:
            if is_native_compile_worker(comm, args):
                conv_id, app_data, allow_override = self._read_pid_env(pid, ppid_map)
                if not conv_id:
                    continue
                v_raw = extract_v_file_from_args(args)
                if not v_raw:
                    continue
                v_path = v_raw
                if not os.path.isabs(v_path):
                    cwd = self._read_pid_cwd(pid)
                    if cwd:
                        v_path = str((Path(cwd) / v_path).resolve())
                sha, lines, mtime = rw.file_fingerprint(v_path)
                state_path = rw.state_path_for(conv_id, app_data)
                with rw.locked_state(state_path, conv_id) as state:
                    warn = rw.record_compile_observation(
                        state,
                        source="daemon_native",
                        pid_key=f"native:{pid}",
                        v_path=v_path,
                        stem=rw.module_stem(v_path),
                        sha256=sha,
                        line_count=lines,
                        mtime=mtime,
                        elapsed_sec=etime_sec,
                        container=None,
                        active_interactive=active_native_interactive,
                        allow_override=allow_override,
                        cfg=cfg,
                        now=now,
                    )
                    if warn:
                        log(
                            f"QUEUED WARN (native) conv={conv_id} "
                            f"file={os.path.basename(v_path)} count={warn['compileCount']} "
                            f"elapsed={etime_sec:.1f}s strike={warn['strike']}"
                        )
                native_count += 1
                continue

            if re.search(r"(?:^|/|\s)docker\s+(?:[^\n]*\s)?exec\s", args):
                container = rw.extract_docker_container(args)
                if container:
                    conv_id, app_data, allow_override = self._read_pid_env(pid, ppid_map)
                    if conv_id:
                        host_docker_execs.setdefault(container, []).append(
                            {
                                "hostPid": pid,
                                "conversationId": conv_id,
                                "appDataDir": app_data,
                                "allowOverride": allow_override or rw.has_override(args),
                                "cmd": args,
                            }
                        )

        if host_docker_execs:
            for reg in self._load_active_docker_registry(now):
                c = reg.get("container")
                if c in host_docker_execs:
                    existing_convs = {e["conversationId"] for e in host_docker_execs[c]}
                    if reg.get("conversationId") not in existing_convs:
                        host_docker_execs[c].append(
                            {
                                "conversationId": reg["conversationId"],
                                "appDataDir": reg.get("appDataDir"),
                                "allowOverride": rw.has_override(reg.get("cmd", "")),
                                "cmd": reg.get("cmd", ""),
                            }
                        )

        docker_count = 0
        for container, execs in host_docker_execs.items():
            docker_count += self._scan_docker_container(container, execs, cfg, now)

        return {"native": native_count, "docker": docker_count}


def main() -> int:
    parser = argparse.ArgumentParser(description="Rocq incremental compile watchdog daemon")
    parser.add_argument("--once", action="store_true", help="Run a single poll and print JSON stats")
    args = parser.parse_args()

    daemon = WatchdogDaemon()
    if args.once:
        print(json.dumps(daemon.poll_once()))
        return 0

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        Path(PID_FILE).write_text(f"{MY_PID}\n", encoding="utf-8")
    except Exception:
        pass

    cfg = rw.load_config()
    poll_sec = max(0.5, float(cfg.get("pollSec", 2.0)))
    log(f"Started rocq-watchdog daemon (pid={MY_PID}, poll={poll_sec}s, os={sys.platform})")

    while _RUNNING:
        try:
            daemon.poll_once()
        except Exception as exc:
            log(f"poll error: {exc!r}")
        time.sleep(poll_sec)

    log(f"Stopped rocq-watchdog daemon (pid={MY_PID})")
    try:
        if Path(PID_FILE).is_file() and Path(PID_FILE).read_text().strip() == str(MY_PID):
            Path(PID_FILE).unlink()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
