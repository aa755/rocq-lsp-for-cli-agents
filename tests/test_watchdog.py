#!/usr/bin/env python3
"""Unit, cross-platform parser, and synthetic loop-replay tests for rocq-watchdog."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_DIR = REPO_ROOT / "watchdog"
SCRIPTS_DIR = WATCHDOG_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import rocq_watchdog_common as rw  # noqa: E402
import rocq_watchdog_daemon as rwd  # noqa: E402
import rocq_watchdog_hook as rwh  # noqa: E402


class TestProcessDetection(unittest.TestCase):
    def test_native_compile_vs_repl_vs_lsp(self) -> None:
        compile_args = (
            "/opt/opam/switch/lib/rocq-runtime/rocqworker "
            "--kind=compile -R runtime Lib -Q theories Proj theories/MainProof.v"
        )
        repl_args = (
            "/opt/opam/switch/lib/rocq-runtime/rocqworker "
            "--kind=repl -topfile /work/proj/theories/MainProof.v -emacs"
        )
        lsp_args = "/opt/opam/switch/bin/coq-lsp --stdio"
        chk_args = "rocqchk -silent -o Proj.MainProof"

        self.assertTrue(rwd.is_native_compile_worker("/opt/opam/switch", compile_args))
        self.assertEqual(rwd.extract_v_file_from_args(compile_args), "theories/MainProof.v")
        self.assertFalse(rwd.is_native_compile_worker("/opt/opam/switch", repl_args))
        self.assertFalse(rwd.is_native_compile_worker("coq-lsp", lsp_args))
        self.assertFalse(rwd.is_native_compile_worker("rocqchk", chk_args))

    def test_linux_proc_environ_parser(self) -> None:
        raw = (
            b"PATH=/usr/bin\x00"
            b"ANTIGRAVITY_CONVERSATION_ID=conv-linux-42\x00"
            b"ANTIGRAVITY_APP_DATA_DIR=/home/alice/.gemini/antigravity\x00"
            b"ROCQ_WATCHDOG_ALLOW=1\x00"
        )
        env = rwd.parse_proc_environ_bytes(raw)
        self.assertEqual(env["ANTIGRAVITY_CONVERSATION_ID"], "conv-linux-42")
        self.assertEqual(env["ANTIGRAVITY_APP_DATA_DIR"], "/home/alice/.gemini/antigravity")
        self.assertEqual(env["ROCQ_WATCHDOG_ALLOW"], "1")

    def test_docker_rosetta_compile_and_v_extraction(self) -> None:
        rosetta_compile = (
            "/run/rosetta/rosetta proj/.bin/rocq proj/.bin/rocq compile "
            "-q -native-compiler ondemand -R proj/theories Proj "
            "proj/theories/sub/LemmaStep.v "
            "-profile proj/theories/sub/.rocq-summary-abc123.json"
        )
        self.assertEqual(rwd.is_container_compile_worker("rocq", rosetta_compile), (True, False))
        self.assertEqual(
            rwd.extract_v_file_from_args(rosetta_compile),
            "proj/theories/sub/LemmaStep.v",
        )
        worker_args = (
            "/run/rosetta/rosetta /opt/lib/rocq-runtime/rocqworker --kind=compile "
            "-R proj/theories Proj proj/theories/sub/LemmaStep.v"
        )
        self.assertEqual(rwd.is_container_compile_worker("rocqworker", worker_args), (True, True))

    def test_docker_mount_mapping_and_host_mnt_normalization(self) -> None:
        self.assertEqual(
            rwd.normalize_docker_mount_source("/host_mnt/Users/alice/repo"),
            "/Users/alice/repo",
        )
        self.assertEqual(
            rwd.normalize_docker_mount_source("/home/alice/repo"),
            "/home/alice/repo",
        )
        with tempfile.TemporaryDirectory() as td:
            vfile = Path(td) / "theories" / "Foo.v"
            vfile.parent.mkdir(parents=True)
            vfile.write_text("Lemma x : True. Proof. exact I. Qed.\n", encoding="utf-8")
            mounts = [(td, "/workspace/repo")]
            self.assertEqual(
                rwd.map_container_path_to_host("/workspace/repo/theories/Foo.v", mounts),
                str(vfile),
            )
            self.assertEqual(
                rwd.map_container_path_to_host("theories/Foo.v", mounts),
                str(vfile),
            )

    def test_extract_docker_container(self) -> None:
        self.assertEqual(
            rw.extract_docker_container("docker exec rocq-dev-x86 bash -lc 'dune build'"),
            "rocq-dev-x86",
        )
        self.assertEqual(
            rw.extract_docker_container("docker exec -i -e FOO=1 -w /work rocq-dev-x86 dune build"),
            "rocq-dev-x86",
        )


class TestCommandClassification(unittest.TestCase):
    def test_wrapped_make_vo_is_batch_compile(self) -> None:
        cmd = (
            "cd /work/repo && cp proofs/Foo.v _build/check/proofs/ && "
            "cd _build/check && ROCQ_TIMEOUT_SEC=900 "
            "/opt/tools/with-rocq-memlimit opam exec --switch=/work/.opam-switch -- "
            "make -j1 proofs/Foo.vo proofs/Bar.vo"
        )
        info = rw.classify_command(cmd)
        self.assertEqual(info["kind"], "batch_compile")
        self.assertIn("proofs/Foo.vo", info["targets"])
        self.assertEqual(info["copied"][0][0], "proofs/Foo.v")

    def test_lsp_ctl_with_server_flag(self) -> None:
        cmd = (
            "cp /a/BigProof.v /b/BigProof.v && "
            "rocq-lsp-ctl --server track-a check /b/BigProof.v --line 2600 --errors-only"
        )
        info = rw.classify_command(cmd)
        self.assertEqual(info["kind"], "incremental")
        self.assertEqual(info["tool"], "rocq_lsp_check")
        self.assertEqual(info["lineArg"], 2600)
        self.assertFalse(info["isEof"])

    def test_lsp_stop_followed_by_make_is_batch(self) -> None:
        cmd = "rocq-lsp-ctl --server track-a stop ; make -C _build/check proofs/BigProof.vo"
        info = rw.classify_command(cmd)
        self.assertEqual(info["kind"], "batch_compile")

    def test_cpp_make_is_not_rocq_batch(self) -> None:
        info = rw.classify_command("cd /tmp/mycpp && make -j8 libfoo.a")
        self.assertEqual(info["kind"], "other")


class TestStateMachineAndHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.art = self.root / "brain" / "conv-test"
        self.v_src = self.root / "proofs" / "Helper.v"
        self.v_stage = self.root / "_build" / "check" / "proofs" / "Helper.v"
        self.v_src.parent.mkdir(parents=True)
        self.v_stage.parent.mkdir(parents=True)
        self.v_src.write_text("Lemma a : True.\nProof.\n  exact I.\nQed.\n", encoding="utf-8")
        self.v_stage.write_text(self.v_src.read_text(encoding="utf-8"), encoding="utf-8")
        self.cfg = dict(rw.DEFAULT_CONFIG)
        self.cfg["telemetryLog"] = str(self.root / "telemetry.jsonl")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_repeat_batch_warns_then_eof_lsp_allows_final_make(self) -> None:
        state_path = rw.state_path_for("conv-test", artifact_dir=self.art)
        t0 = 1000.0

        # Edit 1 + batch compile 1 (short file, 4s -> no warning yet)
        with rw.locked_state(state_path, "conv-test") as st:
            rw.record_edit(st, str(self.v_src), target_text="exact I.", now=t0)
            w1 = rw.record_compile_observation(
                st,
                source="daemon_native",
                pid_key="native:101",
                v_path=str(self.v_stage),
                elapsed_sec=4.0,
                cfg=self.cfg,
                now=t0 + 4.0,
            )
            self.assertIsNone(w1)

        # Edit 2 + batch compile 2 -> Strike 1 warning queued
        self.v_src.write_text("Lemma a : True.\nProof.\n  trivial.\nQed.\n", encoding="utf-8")
        self.v_stage.write_text(self.v_src.read_text(encoding="utf-8"), encoding="utf-8")
        with rw.locked_state(state_path, "conv-test") as st:
            rw.record_edit(st, str(self.v_src), target_text="trivial.", now=t0 + 10.0)
            w2 = rw.record_compile_observation(
                st,
                source="daemon_native",
                pid_key="native:102",
                v_path=str(self.v_stage),
                elapsed_sec=4.0,
                cfg=self.cfg,
                now=t0 + 14.0,
            )
            self.assertIsNotNone(w2)
            self.assertEqual(w2["compileCount"], 2)

        # PreInvocation injects warning ONCE, then clears
        res1 = rwh.handle_pre_invocation(
            {"conversationId": "conv-test", "artifactDirectoryPath": str(self.art), "invocationNum": 1}
        )
        self.assertIn("injectSteps", res1)
        msg = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Helper.v", msg)
        self.assertIn("rocq-lsp-ctl", msg)
        self.assertIn("user_markdown", res1["injectSteps"][0]["systemMessage"]["metadata"])

        # Second PreInvocation is debounced to {}
        res2 = rwh.handle_pre_invocation(
            {"conversationId": "conv-test", "artifactDirectoryPath": str(self.art), "invocationNum": 2}
        )
        self.assertEqual(res2, {})

        # Thread checks cleanly to EOF with rocq-lsp-ctl on staged copy -> clean stamp
        with rw.locked_state(state_path, "conv-test") as st:
            rw.record_incremental_check(
                st,
                tool="rocq_lsp_check",
                v_path=str(self.v_stage),
                line_arg=None,
                is_eof=True,
                is_restart=False,
                succeeded=True,
                cfg=self.cfg,
                now=t0 + 20.0,
            )
            # Final `make` on exact same sha256 -> allowed silently
            w3 = rw.record_compile_observation(
                st,
                source="daemon_native",
                pid_key="native:103",
                v_path=str(self.v_stage),
                elapsed_sec=25.0,
                cfg=self.cfg,
                now=t0 + 45.0,
            )
            self.assertIsNone(w3)

    def test_slow_large_file_warns_on_first_compile(self) -> None:
        big = self.root / "BigTheory.v"
        big.write_text("(* line *)\n" * 450, encoding="utf-8")
        state_path = rw.state_path_for("conv-big", artifact_dir=self.root / "brain" / "conv-big")
        t0 = 2000.0
        with rw.locked_state(state_path, "conv-big") as st:
            rw.record_edit(st, str(big), now=t0)
            self.assertIsNone(
                rw.record_compile_observation(
                    st, source="daemon_native", pid_key="native:201",
                    v_path=str(big), elapsed_sec=2.0, cfg=self.cfg, now=t0 + 2.0
                )
            )
            w = rw.record_compile_observation(
                st, source="daemon_native", pid_key="native:201",
                v_path=str(big), elapsed_sec=11.0, cfg=self.cfg, now=t0 + 11.0
            )
            self.assertIsNotNone(w)
            self.assertEqual(w["kind"], "slow_large_file_batch_recompile")
            self.assertEqual(w["compileCount"], 1)

    def test_synthetic_edit_make_loop_then_switch_to_lsp(self) -> None:
        """Simulates a 10-iteration make loop followed by rocq-lsp-ctl + clean final make."""
        art = self.root / "brain" / "conv-loop"
        state_path = rw.state_path_for("conv-loop", artifact_dir=art)
        src = self.root / "proofs" / "Core.v"
        stage = self.root / "_build" / "check" / "proofs" / "Core.v"
        t = 5000.0
        strikes = []

        for i in range(1, 6):
            src.write_text(f"(* iter {i} *)\nLemma l : True. Proof. exact I. Qed.\n", encoding="utf-8")
            stage.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            with rw.locked_state(state_path, "conv-loop") as st:
                rw.record_edit(st, str(src), now=t)
                w = rw.record_compile_observation(
                    st, source="daemon_native", pid_key=f"native:{6000 + i}",
                    v_path=str(stage), elapsed_sec=6.0, cfg=self.cfg, now=t + 6.0,
                )
            if w:
                res = rwh.handle_pre_invocation({"conversationId": "conv-loop", "artifactDirectoryPath": str(art)})
                if res.get("injectSteps"):
                    strikes.append(i)
            t += 20.0

        # Must warn on iteration 2 (and escalate on 3, 4, 5)
        self.assertEqual(strikes, [2, 3, 4, 5])

        # Switch to rocq-lsp-ctl check --line, then EOF check, then final make -> 0 warnings!
        src.write_text("(* final *)\nLemma l : True. Proof. exact I. Qed.\n", encoding="utf-8")
        stage.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        with rw.locked_state(state_path, "conv-loop") as st:
            rw.record_edit(st, str(src), now=t)
            rw.record_incremental_check(
                st, tool="rocq_lsp_check", v_path=str(stage), line_arg=2,
                is_eof=False, is_restart=False, succeeded=True, cfg=self.cfg, now=t + 1.0,
            )
            rw.record_incremental_check(
                st, tool="rocq_lsp_check", v_path=str(stage), line_arg=None,
                is_eof=True, is_restart=False, succeeded=True, cfg=self.cfg, now=t + 2.0,
            )
            w_final = rw.record_compile_observation(
                st, source="daemon_native", pid_key="native:7000",
                v_path=str(stage), elapsed_sec=30.0, cfg=self.cfg, now=t + 35.0,
            )
            self.assertIsNone(w_final)

    def test_hook_cli_strict_json_contract(self) -> None:
        hook = str(SCRIPTS_DIR / "rocq_watchdog_hook.py")
        for mode, payload in [
            ("pre_tool", {"conversationId": "cli-test", "artifactDirectoryPath": str(self.art),
                          "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "ls"}}}),
            ("post_tool", {"conversationId": "cli-test", "artifactDirectoryPath": str(self.art),
                           "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "ls"}}}),
            ("pre_invocation", {"conversationId": "cli-test", "artifactDirectoryPath": str(self.art),
                                "invocationNum": 0}),
        ]:
            proc = subprocess.run(
                [sys.executable, hook, mode],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                check=True,
                timeout=5,
            )
            out = json.loads(proc.stdout)
            if mode == "pre_tool":
                self.assertEqual(out, {"decision": "allow"})
            else:
                self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
