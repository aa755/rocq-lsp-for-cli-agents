#!/usr/bin/env python3
"""Unit & integration tests for vo_cache.py and rocq-shim."""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import vo_cache


def test_flag_canonicalization_matches_top_and_compile():
    ws = "/tmp/fake_ws"
    build = os.path.join(ws, "_build", "default")
    top_args = [
        "-topfile", os.path.join(build, "thy", "Foo.v"),
        "-w", "-deprecated",
        "-native-compiler", "ondemand",
        "-boot",
        "-I", "/opam/lib/base",
        "-Q", os.path.join(build, "libA"), "LibA",
        "-R", os.path.join(build, "thy"), "MyThy",
    ]
    compile_args = [
        "-q",
        "-w", "-deprecated",
        "-native-compiler", "ondemand",
        "-boot",
        "-I", "/opam/lib/base",
        "-Q", "libA", "LibA",
        "-R", "thy", "MyThy",
        "thy/Foo.v",
    ]
    c1, in1, _, _, ldir1 = vo_cache.canonicalize_rocq_args(top_args, ws)
    c2, in2, _, _, ldir2 = vo_cache.canonicalize_rocq_args(compile_args, build)
    assert c1 == c2, f"Flags diverged:\n{c1}\n!=\n{c2}"
    assert ldir1 == ldir2 == "MyThy.Foo", f"ldir diverged: {ldir1} vs {ldir2}"
    assert in1 == in2


def test_cache_verify_hit_and_dep_invalidation():
    with tempfile.TemporaryDirectory() as tmp:
        cdir = os.path.join(tmp, "cache")
        dep = os.path.join(tmp, "Dep.vo")
        src = os.path.join(tmp, "Foo.v")
        open(dep, "wb").write(b"dep-v1")
        open(src, "wb").write(b"Definition x := 1.\n")

        src_sha = vo_cache.sha256_file(src)
        key = vo_cache.compute_cache_key("T.Foo", ["-boot"], src_sha)
        edir, vo_p, glob_p, meta_p = vo_cache.cache_entry_paths(key, cdir)
        os.makedirs(edir, exist_ok=True)
        open(vo_p, "wb").write(b"VO_BYTES")
        open(glob_p, "wb").write(b"DIGEST 0\nFT.Foo\n")
        vo_cache.write_meta_atomic(meta_p, {
            "v": vo_cache.CACHE_VERSION,
            "ldir": "T.Foo",
            "src_sha256": src_sha,
            "zero_errors": True,
            "deps": [{"dirpath": "T.Dep", "path": dep, "digest": vo_cache.md5_file(dep)}],
        })

        # 1. Clean hit
        assert vo_cache.verify_cache_entry(key, "T.Foo", src_sha, cdir) is not None
        # 2. Wrong ldir -> miss
        assert vo_cache.verify_cache_entry(key, "T.Bar", src_sha, cdir) is None
        # 3. Mutated dep .vo -> miss (soundness!)
        open(dep, "wb").write(b"dep-v2")
        assert vo_cache.verify_cache_entry(key, "T.Foo", src_sha, cdir) is None
        # 4. Restored dep .vo -> hit again
        open(dep, "wb").write(b"dep-v1")
        assert vo_cache.verify_cache_entry(key, "T.Foo", src_sha, cdir) is not None
        # 5. zero_errors=False -> miss
        vo_cache.write_meta_atomic(meta_p, {
            "v": vo_cache.CACHE_VERSION,
            "ldir": "T.Foo",
            "src_sha256": src_sha,
            "zero_errors": False,
            "deps": [],
        })
        assert vo_cache.verify_cache_entry(key, "T.Foo", src_sha, cdir) is None


def test_shim_hit_and_bypass():
    with tempfile.TemporaryDirectory() as tmp:
        cdir = os.path.join(tmp, "cache")
        thy = os.path.join(tmp, "thy")
        os.makedirs(thy)
        src = os.path.join(thy, "Foo.v")
        open(src, "wb").write(b"Definition x := 1.\n")
        fake_real = os.path.join(tmp, "fake_rocq")
        open(fake_real, "w").write("#!/usr/bin/env bash\necho REAL_ROCQ_CALLED\nexit 42\n")
        os.chmod(fake_real, 0o755)

        compile_args = ["-q", "-R", "thy", "MyThy", "thy/Foo.v"]
        canon, _, _, _, ldir = vo_cache.canonicalize_rocq_args(compile_args, tmp)
        src_sha = vo_cache.sha256_file(src)
        key = vo_cache.compute_cache_key(ldir, canon, src_sha)
        edir, vo_p, glob_p, meta_p = vo_cache.cache_entry_paths(key, cdir)
        os.makedirs(edir, exist_ok=True)
        open(vo_p, "wb").write(b"CACHED_VO")
        open(glob_p, "wb").write(b"CACHED_GLOB")
        vo_cache.write_meta_atomic(meta_p, {
            "v": vo_cache.CACHE_VERSION,
            "ldir": ldir,
            "src_sha256": src_sha,
            "zero_errors": True,
            "deps": [],
        })

        env = os.environ.copy()
        env["ROCQ_VO_CACHE_DIR"] = cdir
        env["ROCQ_SHIM_REAL_ROCQ"] = fake_real
        shim = os.path.join(ROOT, "bin", "rocq-shim")

        # 1. Cache HIT
        r = subprocess.run([shim, "compile"] + compile_args, cwd=tmp, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert open(os.path.join(thy, "Foo.vo"), "rb").read() == b"CACHED_VO"
        assert open(os.path.join(thy, "Foo.glob"), "rb").read() == b"CACHED_GLOB"

        # 2. Explicit bypass falls through to fake_rocq (rc=42)
        env["ROCQ_VO_CACHE_BYPASS"] = "1"
        r2 = subprocess.run([shim, "compile"] + compile_args, cwd=tmp, env=env, capture_output=True, text=True)
        assert r2.returncode == 42 and "REAL_ROCQ_CALLED" in r2.stdout


def test_shim_skips_dune_wrapper_stub_on_path():
    """Dune places a copy of the `./rocq-shim` wrapper stub as `.bin/rocq` at the front of PATH.
    Verify `rocq-shim` skips that stub instead of self-recursing forever."""
    with tempfile.TemporaryDirectory() as tmp:
        shim = os.path.join(ROOT, "bin", "rocq-shim")
        stub_dir = os.path.join(tmp, "dune_bin")
        real_dir = os.path.join(tmp, "real_bin")
        os.makedirs(stub_dir)
        os.makedirs(real_dir)

        stub_rocq = os.path.join(stub_dir, "rocq")
        open(stub_rocq, "w").write(f"#!/usr/bin/env bash\nexec {shim} \"$@\"\n")
        os.chmod(stub_rocq, 0o755)

        real_rocq = os.path.join(real_dir, "rocq")
        open(real_rocq, "w").write("#!/usr/bin/env bash\necho REAL_DEP_OK\nexit 0\n")
        os.chmod(real_rocq, 0o755)

        env = os.environ.copy()
        env.pop("ROCQ_SHIM_REAL_ROCQ", None)
        env["PATH"] = stub_dir + os.pathsep + real_dir + os.pathsep + env.get("PATH", "")
        r = subprocess.run([stub_rocq, "dep", "Foo.v"], cwd=tmp, env=env, capture_output=True, text=True, timeout=10)
        assert r.returncode == 0 and "REAL_DEP_OK" in r.stdout, f"rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"


if __name__ == "__main__":
    test_flag_canonicalization_matches_top_and_compile()
    test_cache_verify_hit_and_dep_invalidation()
    test_shim_hit_and_bypass()
    test_shim_skips_dune_wrapper_stub_on_path()
    print("ALL UNIT TESTS PASSED!")
