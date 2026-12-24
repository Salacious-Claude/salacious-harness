#!/usr/bin/env python3
"""Run the repository's test files one at a time and report only failures.

Stdlib only. Test files are discovered by glob relative to the root.
"""
import argparse
import glob
import os
import shutil
import signal
import subprocess
import sys

GLOBS = (
    "templates/harness/tests/test_*.py",
    "tests/console/test_*.py",
    "templates/console/web/*_test.mjs",
)
WEB_DIR = os.path.join("templates", "console", "web")


def discover(root):
    """Return sorted paths relative to root matching GLOBS."""
    found = set()
    for pattern in GLOBS:
        for path in glob.glob(os.path.join(glob.escape(root), pattern)):
            if os.path.isfile(path):
                found.add(os.path.relpath(path, root).replace(os.sep, "/"))
    return sorted(found)


def _run_one(cmd, cwd, timeout):
    """Run cmd in a new process group; return exit code or None on timeout."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        return None


def run(root, timeout=900, strict=False, out=print, which=shutil.which):
    """Run every discovered test file; return 0, 1 (any FAIL) or 2 (none)."""
    files = discover(root)
    if not files:
        out("selftest: no test files found under %s" % root)
        return 2
    node = which("node")
    mjs = [f for f in files if f.endswith(".mjs")]
    passed = failed = skipped = 0
    if node is None and mjs:
        out("SKIP %d web tests: node not found" % len(mjs))
        if strict:
            failed += len(mjs)
        else:
            skipped += len(mjs)
    for rel in files:
        if rel.endswith(".mjs"):
            if node is None:
                continue
            cmd = [node, os.path.basename(rel)]
            cwd = os.path.join(root, WEB_DIR)
        else:
            cmd = [sys.executable, rel]
            cwd = root
        code = _run_one(cmd, cwd, timeout)
        if code is None:
            failed += 1
            out("FAIL %s (timeout %ss)" % (rel, timeout))
        elif code != 0:
            failed += 1
            out("FAIL %s (exit %d)" % (rel, code))
        else:
            passed += 1
    out("selftest: %d passed, %d failed, %d skipped" % (passed, failed, skipped))
    return 1 if failed else 0


def main(argv=None, root=None):
    parser = argparse.ArgumentParser(description="Run all test files one at a time.")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)
    if root is None:
        root = os.getcwd()
    return run(root, timeout=args.timeout, strict=args.strict)


if __name__ == "__main__":
    sys.exit(main())
