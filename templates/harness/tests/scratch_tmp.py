"""Import first in a harness test file, before any tempfile call. Every temporary directory of the run (mkdtemp,
TemporaryDirectory, and child processes through TMPDIR) goes under one scratch directory that is removed when the
test process exits, so a crashed or forgotten cleanup no longer leaves dirs in /tmp. /tmp is often a tmpfs with a
fixed inode count: thousands of leftover test repos filled it and ./hx verify failed with ENOSPC.
On import it also sweeps leftovers of earlier runs (known test prefixes, owned by this user, older than 6 hours)."""
import atexit
import os
import shutil
import tempfile
import time

PREFIXES = ('hx-test-', 'route_run', 'route_ev_', 'route_kill_', 'rr-test-', 'agy_home_', 'codex_home_',
            'hx-aug-selftest-')
MAX_AGE = 6 * 3600


def sweep(base, now=None, max_age=MAX_AGE):
    """Remove old test leftovers directly under base; returns how many were removed. Never raises."""
    now, removed = now or time.time(), 0
    try:
        names = os.listdir(base)
    except OSError:
        return 0
    uid = os.getuid() if hasattr(os, 'getuid') else None
    for name in names:
        if not name.startswith(PREFIXES):
            continue
        path = os.path.join(base, name)
        try:
            st = os.lstat(path)
            if not os.path.isdir(path) or os.path.islink(path) or (uid is not None and st.st_uid != uid):
                continue
            if now - st.st_mtime < max_age:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += not os.path.exists(path)
        except OSError:
            continue
    return removed


def _install():
    base = tempfile.gettempdir()
    sweep(base)
    root = tempfile.mkdtemp(prefix='hx-test-', dir=base)
    owner = os.getpid()
    tempfile.tempdir = root
    os.environ['TMPDIR'] = root
    # Proposer isolation: no test (or child process of one) may touch the real proposer home.
    os.environ.setdefault('HX_PROPOSER_HOME', os.path.join(root, 'proposer-home'))
    os.environ['HX_TEST_RUN'] = '1'

    def _cleanup():
        if os.getpid() == owner:               # a forked child must not remove the parent's scratch dir
            shutil.rmtree(root, ignore_errors=True)
    atexit.register(_cleanup)
    return root


ROOT = _install()
