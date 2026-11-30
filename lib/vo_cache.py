#!/usr/bin/env python3
"""Shared content-addressed cache key and metadata verification for rocq-lsp -> Dune .vo reuse."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CACHE_VERSION = 1


def default_cache_dir() -> str:
    return os.environ.get(
        "ROCQ_VO_CACHE_DIR",
        os.path.join(os.path.expanduser("~"), ".cache", "rocq-vo-cache"),
    )


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def canonicalize_rocq_args(
    args: List[str],
    cwd: str,
    exclude_paths: Optional[set] = None,
) -> Tuple[List[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """
    Canonicalize `rocq compile` or `dune rocq top` arguments into a deterministic
    flag list so both produce the EXACT same key.

    Returns: (canonical_flags, input_v, out_vo, out_glob, top_ldir)
    """
    exclude_paths = exclude_paths or set()
    canonical: List[str] = []
    input_v: Optional[str] = None
    out_vo: Optional[str] = None
    out_glob: Optional[str] = None
    # Track -Q / -R mappings (real_dir, logical_path, recursive) to derive ldir if needed
    mappings: List[Tuple[str, str, bool]] = []

    def norm_path(p: str) -> str:
        ap = p if os.path.isabs(p) else os.path.join(cwd, p)
        return os.path.realpath(ap)

    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        # Ignore compile-only or repl-only flags that do not affect .vo semantics
        if a in ("-q", "-quiet", "-time", "-color"):
            if a == "-color" and i + 1 < n:
                i += 2
            else:
                i += 1
            continue
        if a == "-topfile" and i + 1 < n:
            input_v = norm_path(args[i + 1])
            i += 2
            continue
        if a == "-o" and i + 1 < n:
            out_vo = norm_path(args[i + 1])
            i += 2
            continue
        if a == "-dump-glob" and i + 1 < n:
            out_glob = norm_path(args[i + 1])
            i += 2
            continue
        if a == "-no-glob":
            out_glob = None
            i += 1
            continue
        if a == "-I" and i + 1 < n:
            p = norm_path(args[i + 1])
            canonical.extend(["-I", p])
            i += 2
            continue
        if a in ("-Q", "-R") and i + 2 < n:
            p = norm_path(args[i + 1])
            lp = args[i + 2]
            if p not in exclude_paths:
                canonical.extend([a, p, lp])
            mappings.append((p, lp, a == "-R"))
            i += 3
            continue
        if a in ("-w", "-native-compiler", "-coqlib", "-rocqlib", "-rifrom", "-impredicative-set"):
            if a == "-impredicative-set":
                canonical.append(a)
                i += 1
            elif a == "-rifrom" and i + 2 < n:
                canonical.extend([a, args[i + 1], args[i + 2]])
                i += 3
            elif i + 1 < n:
                val = args[i + 1]
                if a in ("-coqlib", "-rocqlib"):
                    val = norm_path(val)
                canonical.extend([a, val])
                i += 2
            else:
                canonical.append(a)
                i += 1
            continue
        if a.startswith("-"):
            canonical.append(a)
            i += 1
            continue
        # Positional .v file
        if a.endswith(".v"):
            input_v = norm_path(a)
        else:
            canonical.append(a)
        i += 1

    # Derive logical dirpath from input_v and -Q/-R mappings (longest directory prefix match)
    ldir: Optional[str] = None
    if input_v:
        vdir = os.path.dirname(input_v)
        vstem = os.path.splitext(os.path.basename(input_v))[0]
        best_len = -1
        for mdir, lp, _ in mappings:
            if vdir == mdir or vdir.startswith(mdir + os.sep):
                if len(mdir) > best_len:
                    best_len = len(mdir)
                    rel = os.path.relpath(vdir, mdir)
                    parts = []
                    if lp and lp != "":
                        parts.append(lp)
                    if rel != ".":
                        parts.extend(rel.split(os.sep))
                    parts.append(vstem)
                    ldir = ".".join(parts)

    return canonical, input_v, out_vo, out_glob, ldir


def compute_cache_key(ldir: str, canonical_flags: List[str], src_sha256: str) -> str:
    payload = json.dumps(
        {
            "v": CACHE_VERSION,
            "ldir": ldir,
            "flags": canonical_flags,
            "src_sha256": src_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def cache_entry_paths(key: str, cache_dir: Optional[str] = None) -> Tuple[str, str, str, str]:
    root = cache_dir or default_cache_dir()
    d = os.path.join(root, key[:2], key)
    return d, os.path.join(d, "out.vo"), os.path.join(d, "out.glob"), os.path.join(d, "meta.json")


def verify_cache_entry(
    key: str,
    expected_ldir: str,
    expected_src_sha256: str,
    cache_dir: Optional[str] = None,
) -> Optional[Tuple[str, str, Dict]]:
    """Verify a cache entry on disk. Returns (vo_path, glob_path, meta) on strict hit, else None."""
    _, vo_path, glob_path, meta_path = cache_entry_paths(key, cache_dir)
    if not (os.path.isfile(meta_path) and os.path.isfile(vo_path) and os.path.isfile(glob_path)):
        return None
    try:
        with open(meta_path, "r") as f:
            meta = json.load(f)
    except Exception:
        return None
    if meta.get("v") != CACHE_VERSION:
        return None
    if not meta.get("zero_errors", False):
        return None
    if meta.get("ldir") != expected_ldir:
        return None
    if meta.get("src_sha256") != expected_src_sha256:
        return None
    # Verify every loaded .vo dependency still matches its exact MD5 digest on disk
    for dep in meta.get("deps", []):
        dep_path = dep.get("path")
        dep_digest = dep.get("digest")
        if not dep_path or not dep_digest or not os.path.isfile(dep_path):
            return None
        if md5_file(dep_path) != dep_digest:
            return None
    return vo_path, glob_path, meta


def write_meta_atomic(meta_path: str, meta: Dict) -> None:
    os.makedirs(os.path.dirname(meta_path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".meta.", dir=os.path.dirname(meta_path))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(meta, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, meta_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
