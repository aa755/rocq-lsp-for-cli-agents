#!/usr/bin/env python3
"""Unit & integration tests for rocq-lsp-daemon and rocq-lsp-ctl using a mock LSP server."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
CTL = os.path.join(ROOT, "bin", "rocq-lsp-ctl")

MOCK_LSP_SRC = r'''#!/usr/bin/env python3
"""Minimal mock coq-lsp JSON-RPC server over stdio for testing rocq-lsp-daemon."""
import json
import os
import sys
import threading
import time

log_path = os.environ["MOCK_LSP_LOG"]
mode = os.environ.get("MOCK_LSP_MODE", "normal")  # normal | slow_cancel | wedge
io_lock = threading.Lock()
cancelled = set()
cancelled_lock = threading.Lock()


def log_event(ev):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev) + "\n")


def send(msg):
    body = json.dumps(msg).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    with io_lock:
        sys.stdout.buffer.write(header + body)
        sys.stdout.buffer.flush()


def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        s = line.decode("ascii", errors="replace").strip()
        if not s:
            break
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    cl = int(headers.get("content-length", "0"))
    if cl <= 0:
        return None
    body = sys.stdin.buffer.read(cl)
    return json.loads(body.decode("utf-8"))


def handle_goals(rid, params):
    pos = params.get("position", {})
    uri = params.get("textDocument", {}).get("uri", "")
    # Behavior controlled by mode or file content marker
    req_mode = mode
    if uri.startswith("file://"):
        try:
            txt = open(uri[len("file://"):], "r", encoding="utf-8").read()
            if "TRIGGER_SLOW_CANCEL" in txt:
                req_mode = "slow_cancel"
            elif "TRIGGER_WEDGE" in txt:
                req_mode = "wedge"
        except Exception:
            pass

    if req_mode == "slow_cancel":
        for _ in range(100):
            with cancelled_lock:
                if rid in cancelled:
                    send({
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32800, "message": "Cancelled by client"},
                    })
                    return
            time.sleep(0.05)
    elif req_mode == "wedge":
        # Deliberately ignore $/cancelRequest forever
        while True:
            time.sleep(0.2)

    big_ty = "A" * 500
    send({
        "jsonrpc": "2.0",
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "diagnostics": []},
    })
    send({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "goals": {
                "goals": [{"ty": big_ty, "hyps": []}],
                "stack": [],
                "shelf": [],
                "given_up": [],
            },
            "messages": [{"level": 4, "text": f"line={pos.get('line')} col={pos.get('character')}"}],
        },
    })


while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params")
    log_event({"method": method, "id": rid, "params": params})

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"capabilities": {}}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": rid, "result": None})
    elif method == "exit":
        break
    elif method == "$/cancelRequest":
        cid = (params or {}).get("id")
        with cancelled_lock:
            cancelled.add(cid)
    elif method == "proof/goals":
        threading.Thread(target=handle_goals, args=(rid, params or {}), daemon=True).start()
    elif method == "petanque/run_at_point":
        pos = (params or {}).get("position", {})
        cmd = (params or {}).get("command", "")
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "feedback": [[4, f"cmd={cmd} line={pos.get('line')} col={pos.get('character')} " + ("B" * 300)]],
                "proof_finished": False,
            },
        })
    elif method in ("initialized", "textDocument/didOpen", "textDocument/didChange",
                    "textDocument/didClose", "coq/trimCaches", "coq/workspace_update"):
        pass
'''


def run_ctl(env, server, *args, check=False):
    r = subprocess.run(
        [sys.executable, CTL, "--server", server, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check and r.returncode != 0:
        raise AssertionError(f"ctl failed ({r.returncode}): {r.stdout}\n{r.stderr}")
    return r.returncode, json.loads(r.stdout)


def read_events(log_path):
    if not os.path.exists(log_path):
        return []
    with open(log_path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_daemon_end_to_end():
    with tempfile.TemporaryDirectory(prefix="rlsp_", dir="/tmp") as tmp:
        mock_bin = os.path.join(tmp, "mock_coq_lsp")
        with open(mock_bin, "w", encoding="utf-8") as f:
            f.write(MOCK_LSP_SRC)
        os.chmod(mock_bin, 0o755)

        log_path = os.path.join(tmp, "events.jsonl")
        ws = os.path.join(tmp, "ws")
        thy = os.path.join(ws, "thy")
        os.makedirs(thy)
        open(os.path.join(ws, "dune-project"), "w").write("(lang dune 3.8)\n")
        open(os.path.join(thy, "dune"), "w").write("(rocq.theory (name Test))\n")
        vfile = os.path.join(thy, "Foo.v")
        open(vfile, "w").write("Lemma a : True.\nProof.\n  exact I.\nQed.\n")

        server = f"t{os.getpid()}"
        env = os.environ.copy()
        env["TMPDIR"] = tmp
        env["ROCQ_LSP_BIN"] = mock_bin
        env["ROCQ_LSP_RAW_ARGS"] = f"-R {thy} Test"
        env["MOCK_LSP_LOG"] = log_path
        env["ROCQ_CANCEL_GRACE_SEC"] = "1.0"
        env["ROCQ_TRIM_COOLDOWN_SEC"] = "0"

        try:
            # 1. Check: verifies check_only_on_request=True & EOF line position
            rc, res = run_ctl(env, server, "check", vfile, check=True)
            assert res["ok"] is True
            assert res["version"] == 1
            assert res["goals"] is not None
            events = read_events(log_path)
            init_evs = [e for e in events if e["method"] == "initialize"]
            assert len(init_evs) == 1
            assert init_evs[0]["params"]["initializationOptions"]["check_only_on_request"] is True

            # 2. Repeated check on UNCHANGED file must NOT send didChange or bump version
            rc, res2 = run_ctl(env, server, "check", vfile, "--line", "3", "--errors-only", check=True)
            assert res2["ok"] is True
            assert res2["version"] == 1, f"Expected version 1 on unchanged file, got {res2['version']}"
            assert res2["goals"] is None, "--errors-only should omit goals"
            events = read_events(log_path)
            assert len([e for e in events if e["method"] == "textDocument/didChange"]) == 0

            # 3. --max-goal-chars truncates long goal strings
            rc, res3 = run_ctl(env, server, "check", vfile, "--line", "3", "--max-goal-chars", "40", check=True)
            ty = res3["goals"]["goals"][0]["ty"]
            assert "[truncated, 500 chars total]" in ty and len(ty) < 100

            # 4. Modified file DOES send didChange and bumps version
            open(vfile, "w").write("Lemma a : True.\nProof.\n  trivial.\nQed.\n")
            rc, res4 = run_ctl(env, server, "check", vfile, "--line", "3", "--errors-only", check=True)
            assert res4["version"] == 2
            events = read_events(log_path)
            assert len([e for e in events if e["method"] == "textDocument/didChange"]) == 1

            # 5. query supports positional + --line + --before (col 0) + --max-goal-chars
            rc, q1 = run_ctl(env, server, "query", vfile, "3", "Check I.", check=True)
            assert q1["position"] == {"line": 3, "col": 10}
            rc, q2 = run_ctl(env, server, "query", vfile, "--line", "3", "--before", "Check I.", "--max-goal-chars", "50", check=True)
            assert q2["position"] == {"line": 3, "col": 0}
            assert "[truncated," in q2["result"]["feedback"][0][1]
            rc, q3 = run_ctl(env, server, "query", vfile, "3", "--before", "Check I.", check=True)
            assert q3["position"] == {"line": 3, "col": 0}

            # 6. close sends textDocument/didClose and removes doc from status
            rc, cl = run_ctl(env, server, "close", vfile, check=True)
            assert cl["closed"] is True
            rc, st = run_ctl(env, server, "status", check=True)
            assert st["workers"][0]["open_docs"] == []
            events = read_events(log_path)
            assert any(e["method"] == "textDocument/didClose" for e in events)
            pid_before_cancel = st["workers"][0]["pid"]

            # 7. Non-blocking status while slow check is in flight + clean cancel preserves PID
            open(vfile, "w").write("(* TRIGGER_SLOW_CANCEL *)\nLemma a : True.\nProof. exact I. Qed.\n")
            slow_out = {}

            def run_slow():
                slow_out["res"] = run_ctl(env, server, "check", vfile, "--timeout", "1.0")

            t = threading.Thread(target=run_slow)
            t.start()
            time.sleep(0.3)
            t0 = time.monotonic()
            rc_st, st_busy = run_ctl(env, server, "status", check=True)
            dt_st = time.monotonic() - t0
            assert dt_st < 0.8, f"status blocked during slow check ({dt_st:.2f}s)"
            assert st_busy["workers"][0]["busy"] is True
            assert st_busy["workers"][0]["current_action"] == "check"
            t.join(timeout=10)
            rc_slow, res_slow = slow_out["res"]
            assert rc_slow != 0 and "cancelled cleanly" in res_slow["error"]
            rc, st_after = run_ctl(env, server, "status", check=True)
            assert st_after["workers"][0]["pid"] == pid_before_cancel, "clean cancel should preserve worker PID"

            # 8. Wedged worker (ignores $/cancelRequest) gets killed and next call respawns with worker_restarted=True
            open(vfile, "w").write("(* TRIGGER_WEDGE *)\nLemma a : True.\nProof. exact I. Qed.\n")
            rc_w, res_w = run_ctl(env, server, "check", vfile, "--timeout", "0.5")
            assert rc_w != 0
            assert res_w.get("worker_killed") is True, f"Expected worker_killed=True, got {res_w}"

            open(vfile, "w").write("Lemma a : True.\nProof. exact I. Qed.\n")
            rc_rec, res_rec = run_ctl(env, server, "check", vfile, "--errors-only", check=True)
            assert res_rec["ok"] is True
            assert res_rec.get("worker_restarted") is True
            assert res_rec.get("restart_reason") == "wedged"
            rc, st_rec = run_ctl(env, server, "status", check=True)
            assert st_rec["workers"][0]["pid"] != pid_before_cancel
            assert st_rec["workers"][0]["restarts"] == 1
            assert st_rec["workers"][0]["last_restart_reason"] == "wedged"

            # 9. Non-blocking stop kills a busy worker immediately
            open(vfile, "w").write("(* TRIGGER_WEDGE *)\nLemma a : True.\nProof. exact I. Qed.\n")
            t2 = threading.Thread(target=lambda: run_ctl(env, server, "check", vfile, "--timeout", "30"))
            t2.start()
            time.sleep(0.3)
            t0 = time.monotonic()
            rc_stop, res_stop = run_ctl(env, server, "stop", check=True)
            dt_stop = time.monotonic() - t0
            assert res_stop["ok"] is True
            assert dt_stop < 2.5, f"stop blocked on busy worker ({dt_stop:.2f}s)"
            t2.join(timeout=5)
        finally:
            try:
                run_ctl(env, server, "stop")
            except Exception:
                pass


def test_auto_trim_on_linux():
    if not os.path.isdir("/proc"):
        print("Skipping auto-trim /proc test on non-Linux host")
        return
    with tempfile.TemporaryDirectory(prefix="rtrim_", dir="/tmp") as tmp:
        mock_bin = os.path.join(tmp, "mock_coq_lsp")
        with open(mock_bin, "w", encoding="utf-8") as f:
            f.write(MOCK_LSP_SRC)
        os.chmod(mock_bin, 0o755)

        log_path = os.path.join(tmp, "events.jsonl")
        ws = os.path.join(tmp, "ws")
        thy = os.path.join(ws, "thy")
        os.makedirs(thy)
        open(os.path.join(ws, "dune-project"), "w").write("(lang dune 3.8)\n")
        open(os.path.join(thy, "dune"), "w").write("(rocq.theory (name Test))\n")
        vfile = os.path.join(thy, "Foo.v")
        open(vfile, "w").write("Lemma a : True. Proof. exact I. Qed.\n")

        server = f"tr{os.getpid()}"
        env = os.environ.copy()
        env["TMPDIR"] = tmp
        env["ROCQ_LSP_BIN"] = mock_bin
        env["ROCQ_LSP_RAW_ARGS"] = f"-R {thy} Test"
        env["MOCK_LSP_LOG"] = log_path
        env["ROCQ_TRIM_RAM_GB"] = "0.0001"
        env["ROCQ_TRIM_COOLDOWN_SEC"] = "60"

        try:
            rc, res = run_ctl(env, server, "check", vfile, "--errors-only", check=True)
            assert res.get("auto_trimmed") is True, f"Expected auto_trimmed=True, got {res}"
            events = read_events(log_path)
            assert len([e for e in events if e["method"] == "coq/trimCaches"]) == 1

            # Second check within cooldown must NOT auto-trim again
            rc, res2 = run_ctl(env, server, "check", vfile, "--errors-only", check=True)
            assert not res2.get("auto_trimmed")
            events = read_events(log_path)
            assert len([e for e in events if e["method"] == "coq/trimCaches"]) == 1
        finally:
            try:
                run_ctl(env, server, "stop")
            except Exception:
                pass


if __name__ == "__main__":
    test_daemon_end_to_end()
    test_auto_trim_on_linux()
    print("ALL DAEMON TESTS PASSED!")
