#!/usr/bin/env python3
"""Always-on machine-wide Proposer daemon with CPU/GPU yield and inbox writeback."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import announce  # noqa: E402
import disk_guard  # noqa: E402
import proposer_inbox  # noqa: E402
import proposer_profile  # noqa: E402
import providers  # noqa: E402
import spend_guard  # noqa: E402

ENV_HOME = "HX_PROPOSER_HOME"
DEFAULT_HOME = "~/.claude/harness-proposer"
DAEMON_LOCK = "daemon.lock"
DAEMON_JSON = "daemon.json"
PROJECTS_LOCK = "projects.lock"
PROJECTS_JSON = "projects.json"
STATUS_JSON = "status.json"
LOG_FILE = "proposer.log"
TAKEOVER_FILE = "takeover"

VALID_MODES = ("bugfix", "consolidate")
DEFAULT_CPU_BUSY_PCT = 60.0
TAKEOVER_WAIT_S = 10.0
SCOUT_TIMEOUT_S = 900
REVIEW_TIMEOUT_S = 900
WIN_CPU_CACHE_S = 60.0
OLLAMA_GENERATE_URL = "http://127.0.0.1:11434/api/generate"

ENV_TEST_RUN = "HX_TEST_RUN"
REPORTED_JSON = "reported.json"
REPORT_CAP = 5
REPORT_WINDOW_S = 24 * 3600
REPORT_RETRY_S = 3600
FILER_TIMEOUT_S = 30
DETAIL_MAX_BYTES = 4096
DETAIL_LOG_LINES = 20
STUCK_AFTER_S = {"no_scout": 30 * 60, "child_crash": 30 * 60, "yield_cpu": 6 * 3600}

_SCOUT_MOD_CACHE = {}
CHILD_TERM_WAIT_S = 10
STOPPED_LAST = "stopped by owner/console"


class _DaemonStopped(Exception):
    """Raised inside a tick when SIGTERM/SIGINT ended the running child; not a fault."""


def _same_path(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, RuntimeError):
        return str(a) == str(b)


def _is_default_home(home=None, env=None):
    """True when the home (explicit, or from env) is the real default proposer home."""
    default = os.path.expanduser(DEFAULT_HOME)
    if home is None:
        src = os.environ if env is None else env
        override = src.get(ENV_HOME)
        if not override:
            return True
        home = os.path.expanduser(override)
    return _same_path(home, default)


def _test_run(env=None):
    src = os.environ if env is None else env
    return bool(src.get(ENV_TEST_RUN) or os.environ.get(ENV_TEST_RUN))


def _is_temp_root(root):
    """True for a root under tempfile.gettempdir() or /tmp."""
    try:
        p = Path(root).resolve()
    except (OSError, RuntimeError):
        return False
    for base in (tempfile.gettempdir(), "/tmp"):
        try:
            b = Path(base).resolve()
        except (OSError, RuntimeError):
            continue
        if p == b or b in p.parents:
            return True
    return False


def home_dir(home=None, env=None):
    src = os.environ if env is None else env
    if home is not None:
        h = Path(home)
    elif src.get(ENV_HOME):
        h = Path(os.path.expanduser(src.get(ENV_HOME)))
    else:
        h = Path(os.path.expanduser(DEFAULT_HOME))
    if _test_run(src) and _is_default_home(h):
        raise RuntimeError(
            "%s is set: refusing the real proposer home %s; set %s to a temp dir" % (ENV_TEST_RUN, h, ENV_HOME))
    return h


def incident_key(cls, fingerprint_src):
    """proposer:<class>:<sha1(class, exception type, top traceback file:line or digit-stripped message)[:12]>."""
    if isinstance(fingerprint_src, BaseException):
        etype = type(fingerprint_src).__name__
        frames = traceback.extract_tb(fingerprint_src.__traceback__)
        if frames:
            where = "%s:%s" % (os.path.basename(frames[-1].filename), frames[-1].lineno)
        else:
            where = re.sub(r"\d+", "", str(fingerprint_src))
    else:
        etype = ""
        where = re.sub(r"\d+", "", str(fingerprint_src or ""))
    digest = hashlib.sha1("\n".join((str(cls), etype, where)).encode("utf-8", "replace")).hexdigest()[:12]
    return "proposer:%s:%s" % (cls, digest)


def _exc_top(exc):
    """'Type: message (file:line)' of an exception: the traceback top, never source text."""
    text = "%s: %s" % (type(exc).__name__, exc)
    frames = traceback.extract_tb(getattr(exc, "__traceback__", None))
    if frames:
        text += " (%s:%s in %s)" % (os.path.basename(frames[-1].filename), frames[-1].lineno, frames[-1].name)
    return text


def make_filer(runner=None, harness_path=None, timeout=FILER_TIMEOUT_S):
    """The real fault filer: runs the daemon's own harness.py harness-bug as reporter 'proposer'."""
    run = subprocess.run if runner is None else runner
    script = str(_HERE / "harness.py") if harness_path is None else str(harness_path)

    def _file(title, detail, key):
        cmd = ["python3", script, "harness-bug", title, "--detail", detail,
               "--reporter", "proposer", "--incident", key, "--no-wait"]
        proc = run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        rc = getattr(proc, "returncode", 1)
        if rc != 0:
            out = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            raise RuntimeError("harness-bug rc=%s: %s" % (rc, out[-300:]))
        return rc

    return _file


def parse_version(version):
    parts = []
    for piece in str(version or "").strip().split("."):
        m = re.match(r"^(\d+)", piece.strip())
        parts.append(int(m.group(1)) if m else 0)
    return tuple(parts)


def _atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {} if default is None else default


def _log_line(home, message, ts=None):
    try:
        home = Path(home)
        home.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() if ts is None else ts))
        with open(home / LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (stamp, message))
    except OSError:
        pass


def load_projects(home):
    data = _read_json(Path(home) / PROJECTS_JSON, default={})
    return data if isinstance(data, dict) else {}


def update_projects(home, mutator):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    lock_path = home / PROJECTS_LOCK
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            projects = load_projects(home)
            result = mutator(projects)
            _atomic_json(home / PROJECTS_JSON, projects)
            return result
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _project_root(root):
    """A root inside a .claude dir (e.g. <proj>/.claude) is the project above it."""
    p = Path(root)
    parts = p.parts
    if ".claude" in parts:
        return str(Path(*parts[:parts.index(".claude")]))
    return str(root)


def register_project(root, *, home=None, env=None, clock=None):
    root = _project_root(root)
    if _is_temp_root(root) and _is_default_home(home, env):
        return None                            # a temp root never enters the real registry: silent no-op
    now = (time.time if clock is None else clock)()
    h = home_dir(home, env)
    key = str(Path(root).resolve())

    def _mutate(projects):
        if key not in projects or not isinstance(projects[key], dict):
            projects[key] = {
                "registered": now,
                "last_pass": None,
                "sig": None,
                "mode_next": "bugfix",
                "written_back": [],
            }
        else:
            entry = projects[key]
            entry.setdefault("registered", now)
            entry.setdefault("last_pass", None)
            entry.setdefault("sig", None)
            if entry.get("mode_next") not in VALID_MODES:
                entry["mode_next"] = "bugfix"
            if not isinstance(entry.get("written_back"), list):
                entry["written_back"] = []
        return projects[key]

    return update_projects(h, _mutate)


def write_status(home, state, *, project=None, mode=None, last=None, updated=None):
    payload = {
        "state": state,
        "project": project,
        "mode": mode,
        "last": last,
        "updated": time.time() if updated is None else updated,
    }
    _atomic_json(Path(home) / STATUS_JSON, payload)
    return payload


def _lock_is_free(home):
    lock_path = Path(home) / DAEMON_LOCK
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return True


def _lock_is_held(home):
    lock_path = Path(home) / DAEMON_LOCK
    if not lock_path.exists():
        return False
    return not _lock_is_free(home)


def _default_spawn(cmd, log_path, env=None):
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
            env=env,
        )


def _default_http_post(url, payload, timeout=15):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def ensure(root, version, *, home=None, clock=None, sleep=None, spawn=None, env=None):
    """Register root and ensure a daemon of at least `version` is running."""
    clk = time.time if clock is None else clock
    slp = time.sleep if sleep is None else sleep
    spn = _default_spawn if spawn is None else spawn
    root = _project_root(root)
    if _is_temp_root(root) and _is_default_home(home, env):
        return "skipped"                       # temp root on the default home: no write, no log, no spawn
    h = home_dir(home, env)
    h.mkdir(parents=True, exist_ok=True)
    register_project(root, home=h, env=env, clock=clk)
    if spawn is None and _test_run(env):
        return "test_run"                      # a test run never starts a real daemon process

    child_env = dict(os.environ if env is None else env)
    child_env[ENV_HOME] = str(h)
    cmd = ["python3", str(Path(__file__).resolve()), "run", "--version", str(version)]
    log_path = h / LOG_FILE

    if _lock_is_free(h):
        spn(cmd, log_path=log_path, env=child_env)
        return "started"

    info = _read_json(h / DAEMON_JSON, default={})
    live_ver = info.get("version") if isinstance(info, dict) else None
    if live_ver and parse_version(live_ver) < parse_version(version):
        _atomic_json(h / TAKEOVER_FILE, {"version": str(version), "requested": clk()})
        deadline = clk() + TAKEOVER_WAIT_S
        for _ in range(50):
            if _lock_is_free(h):
                break
            if clk() >= deadline:
                break
            slp(0.2)
        spn(cmd, log_path=log_path, env=child_env)
        return "takeover"

    return "running"


def _project_config(root):
    if not root:
        return {}
    data = _read_json(Path(root) / ".claude" / "harness" / "config.json", default={})
    return data if isinstance(data, dict) else {}


def _cpu_busy_threshold(root):
    cfg = _project_config(root)
    proposer_cfg = cfg.get("proposer")
    if isinstance(proposer_cfg, dict) and isinstance(proposer_cfg.get("cpu_busy_pct"), (int, float)):
        return float(proposer_cfg["cpu_busy_pct"])
    return DEFAULT_CPU_BUSY_PCT


def find_code_scout(root=None, env=None):
    """Locate code_scout.py in contract order: HARNESS_SOURCE, config source, setup-harness skill, ../console."""
    src_env = os.environ if env is None else env
    cfg = _project_config(root)
    candidates = []
    if src_env.get("HARNESS_SOURCE"):
        candidates.append(Path(os.path.expanduser(src_env["HARNESS_SOURCE"])) / "templates" / "console" / "code_scout.py")
    if isinstance(cfg.get("source"), str) and cfg["source"]:
        candidates.append(Path(os.path.expanduser(cfg["source"])) / "templates" / "console" / "code_scout.py")
    candidates.append(Path(os.path.expanduser("~/.claude/skills/setup-harness/templates/console/code_scout.py")))
    candidates.append(_HERE.parent / "console" / "code_scout.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def load_code_scout(scout_path=None):
    if scout_path is not None:
        p = Path(scout_path).resolve()
        if not p.is_file():
            return None
        key = str(p)
        if key in _SCOUT_MOD_CACHE:
            return _SCOUT_MOD_CACHE[key]
        existing = sys.modules.get("code_scout")
        if existing is not None and getattr(existing, "__file__", None):
            try:
                if Path(existing.__file__).resolve() == p:
                    _SCOUT_MOD_CACHE[key] = existing
                    return existing
            except OSError:
                pass
        spec = importlib.util.spec_from_file_location("code_scout", key)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SCOUT_MOD_CACHE[key] = mod
        return mod
    try:
        import code_scout
        return code_scout
    except ImportError:
        return None


def build_scout_cmd(scout_path, root, mode, which=shutil.which):
    cmd = ["nice", "-n", "19"]
    if which("chrt"):
        cmd.extend(["chrt", "--idle", "0"])
    if which("ionice"):
        cmd.extend(["ionice", "-c3"])
    cmd.extend([
        "python3", str(scout_path),
        "--project", str(root),
        "--mode", str(mode),
        "--once",
        "--phase", "scout",
    ])
    return cmd


def build_review_cmd(scout_path, root, mode):
    return [
        str(Path(root) / "hx"),
        "gpu", "run", "--yield", "--",
        "python3", str(scout_path),
        "--project", str(root),
        "--mode", str(mode),
        "--once",
        "--phase", "review",
    ]


def _cmd_phase(cmd):
    cmd = list(cmd or [])
    if "--phase" in cmd and cmd.index("--phase") + 1 < len(cmd):
        return str(cmd[cmd.index("--phase") + 1])
    return ""


def _parse_last_json(stdout):
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _is_no_model(result, stderr=""):
    if isinstance(result, dict):
        if result.get("state") == "waiting_ollama":
            return True
        detail = str(result.get("detail") or "")
        sf = result.get("step_failure")
        sf_err = str(sf.get("error") or "") if isinstance(sf, dict) else ""
        blob = "%s\n%s\n%s" % (detail, sf_err, stderr or "")
    else:
        blob = str(stderr or "")
    low = blob.lower()
    if "not found" in low and ("model" in low or "404" in low):
        return True
    if isinstance(result, dict) and result.get("state") == "error" and "not found" in low:
        return True
    return False


def _first_line(lines):
    if isinstance(lines, int):
        return lines
    if isinstance(lines, str):
        m = re.search(r"\d+", lines)
        if m:
            return int(m.group(0))
    return lines


def _has_reviewable_candidates(snapshot):
    if not isinstance(snapshot, dict):
        return False
    for p in snapshot.get("proposals") or ():
        if isinstance(p, dict) and p.get("status") == "candidate" and "step_failure" not in p:
            return True
    return False


def _read_proc_stat(path="/proc/stat"):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            first = fh.readline()
    except OSError:
        return None
    parts = first.split()
    if len(parts) < 5 or parts[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in parts[1:]]
    except ValueError:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals[:8])
    return total, idle


def _parse_typeperf_pct(stdout):
    for line in (stdout or "").splitlines():
        m = re.match(r'^"[^"]+","([0-9.]+)"', line.strip())
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                return 0.0
    return 0.0


DRIVE_JSON = "drive.json"
VALID_DRIVES = ("auto", "manual")


def get_drive(*, home=None, env=None):
    """Stored drive ('auto' or 'manual') under the proposer home; 'auto' when nothing is stored."""
    data = _read_json(home_dir(home, env) / DRIVE_JSON, default={})
    value = data.get("drive") if isinstance(data, dict) else None
    return value if value in VALID_DRIVES else "auto"


def halted(*, home=None, env=None):
    """True when the drive is manual, or the daemon was stopped by the owner/console and is not running."""
    if get_drive(home=home, env=env) != "auto":
        return True
    h = home_dir(home, env)
    status = _read_json(h / STATUS_JSON, default={})
    if not isinstance(status, dict) or status.get("state") != "stopped":
        return False
    return not _lock_is_held(h)


def set_drive(value, *, home=None, env=None):
    if value not in VALID_DRIVES:
        raise ValueError("drive must be 'auto' or 'manual': %r" % (value,))
    h = home_dir(home, env)
    h.mkdir(parents=True, exist_ok=True)
    _atomic_json(h / DRIVE_JSON, {"drive": value})
    return value


def _default_archived_roots():
    """Project roots of the live sessions whose names are archived in announce."""
    names = set(announce.read_archived())
    if not names:
        return set()
    roots = set()
    for s in announce.live_sessions():
        if isinstance(s, dict) and s.get("tmux") in names and s.get("project"):
            roots.add(str(s["project"]))
    return roots


def _default_cpu_clock():
    import resource
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return ru.ru_utime + ru.ru_stime


def _usage_tokens(usage):
    total = 0
    if not isinstance(usage, dict):
        return 0
    for part in usage.values():
        if isinstance(part, dict):
            for key in ("input", "output"):
                v = part.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    total += v
    return total


class ProposerDaemon:
    def __init__(
        self,
        version="0.0.0",
        *,
        home=None,
        env=None,
        clock=None,
        sleep=None,
        runner=None,
        spawn=None,
        http_post=None,
        cpu_sampler=None,
        proposer_enabled=None,
        spend_tripped=None,
        disk_tripped=None,
        scout_factory=None,
        scout_locator=None,
        review_model=None,
        which=None,
        filer=None,
        archived_roots=None,
        cpu_clock=None,
    ):
        self.archived_roots = _default_archived_roots if archived_roots is None else archived_roots
        self.cpu_clock = _default_cpu_clock if cpu_clock is None else cpu_clock
        self._pass = None
        self.filer = filer                    # None = faults are logged only, never a subprocess
        self._stuck = {}                       # root -> [state, since, filed]
        self._leak_filed = set()
        self._filer_failed = {}
        self._cap_logged = None
        self._ctx = (None, None)
        self.version = str(version)
        self.env = os.environ if env is None else env
        self.home = home_dir(home, self.env)
        self.clock = time.time if clock is None else clock
        self._stop_event = threading.Event()
        self._child = None                     # (Popen, kind, scout_path) while a default-runner child runs
        self._stopped_kind = None
        self._stopped_scout = None
        self.sleep = self._wait_sleep if sleep is None else sleep
        self.runner = subprocess.run if runner is None else runner
        self.spawn = _default_spawn if spawn is None else spawn
        self.http_post = _default_http_post if http_post is None else http_post
        self._cpu_sampler = cpu_sampler
        self.proposer_enabled = providers.proposer_enabled if proposer_enabled is None else proposer_enabled
        self.spend_tripped = spend_guard.tripped if spend_tripped is None else spend_tripped
        self.disk_tripped = disk_guard.tripped if disk_tripped is None else disk_tripped
        self.scout_factory = scout_factory
        self.scout_locator = scout_locator
        self._review_model_override = review_model
        self.which = shutil.which if which is None else which
        self._win_cpu_cache = (None, 0.0)
        self._item_modes = {}

    def _log(self, msg):
        _log_line(self.home, msg, ts=self.clock())

    def _set_status(self, state, project=None, mode=None, last=None):
        return write_status(self.home, state, project=project, mode=mode, last=last, updated=self.clock())

    def _fault_detail(self, cls, detail):
        root, mode = self._ctx
        tail = []
        try:
            with open(self.home / LOG_FILE, "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.read().splitlines()[-DETAIL_LOG_LINES:]
        except OSError:
            pass
        lines = [
            "class: %s" % cls,
            "daemon version: %s" % self.version,
            "project root: %s" % (root or "-"),
            "mode: %s" % (mode or "-"),
            "",
            str(detail),
            "",
            "last %d log lines:" % DETAIL_LOG_LINES,
        ] + tail
        return "\n".join(lines).encode("utf-8", "replace")[:DETAIL_MAX_BYTES].decode("utf-8", "ignore")

    def report_fault(self, cls, fingerprint_src, title, detail):
        """Log a daemon fault and, with a filer, file it once per incident key (at most REPORT_CAP new
        tickets per 24 h, state in <home>/reported.json). Returns the key when filed. Never raises."""
        try:
            key = incident_key(cls, fingerprint_src)
            self._log("fault %s %s: %s" % (cls, key, title))
            if self.filer is None:
                return None
            now = self.clock()
            path = self.home / REPORTED_JSON
            state = _read_json(path, default={})
            if not isinstance(state, dict):
                state = {}
            state = {k: v for k, v in state.items()
                     if isinstance(v, (int, float)) and not isinstance(v, bool) and now - v < REPORT_WINDOW_S}
            if key in state:
                return None
            failed_at = self._filer_failed.get(key)
            if failed_at is not None and now - failed_at < REPORT_RETRY_S:
                return None
            if len(state) >= REPORT_CAP:
                if self._cap_logged is None or now - self._cap_logged >= REPORT_WINDOW_S:
                    self._cap_logged = now
                    self._log("fault cap reached (%d tickets per 24 h); not filed: %s" % (REPORT_CAP, key))
                return None
            try:
                self.filer(title, self._fault_detail(cls, detail), key)
            except Exception as exc:
                self._filer_failed[key] = now
                self._log("fault filer failed for %s: %s: %s" % (key, type(exc).__name__, exc))
                return None
            state[key] = now
            _atomic_json(path, state)
            return key
        except Exception as exc:
            try:
                self._log("report_fault error: %s: %s" % (type(exc).__name__, exc))
            except Exception:
                pass
            return None

    def _child_crash(self, phase, rc, result, stderr):
        msg = ""
        for line in reversed(str(stderr or "").splitlines()):
            if line.strip():
                msg = line.strip()[:200]
                break
        if not msg and isinstance(result, dict):
            msg = str(result.get("detail") or result.get("state") or "")[:200]
        self.report_fault(
            "child_crash", "%s %s" % (phase, msg),
            "proposer daemon: %s child exited rc=%s" % (phase, rc),
            "%s child rc=%s: %s" % (phase, rc, msg or "no output"))

    def _track(self, root, state):
        """In-memory stuck tracking: the same non-ok state for one project for STUCK_AFTER_S or more."""
        try:
            if state not in STUCK_AFTER_S:
                self._stuck.pop(root, None)
                return
            now = self.clock()
            cur = self._stuck.get(root)
            if cur is None or cur[0] != state:
                self._stuck[root] = [state, now, False]
                return
            if not cur[2] and now - cur[1] >= STUCK_AFTER_S[state]:
                cur[2] = True
                mins = int((now - cur[1]) // 60)
                self.report_fault(
                    "stuck", "stuck %s" % state,
                    "proposer daemon: stuck in %s" % state,
                    "state %s for %d min (limit %d min)" % (state, mins, STUCK_AFTER_S[state] // 60))
        except Exception as exc:
            self._log("stuck tracking error: %s: %s" % (type(exc).__name__, exc))

    def takeover_requested(self):
        p = self.home / TAKEOVER_FILE
        if not p.exists():
            return False
        info = _read_json(p, default=None)
        if isinstance(info, dict) and info.get("version"):
            return parse_version(info["version"]) > parse_version(self.version)
        return True

    def _clear_stale_takeover(self):
        p = self.home / TAKEOVER_FILE
        if not p.exists():
            return
        info = _read_json(p, default=None)
        if not isinstance(info, dict) or not info.get("version") or parse_version(info["version"]) <= parse_version(self.version):
            try:
                p.unlink()
            except OSError:
                pass

    def _wsl_cpu_pct(self):
        s1 = _read_proc_stat()
        if s1 is None:
            return 0.0
        self.sleep(1.0)
        s2 = _read_proc_stat()
        if s2 is None:
            return 0.0
        dt = s2[0] - s1[0]
        di = s2[1] - s1[1]
        if dt <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * (dt - di) / dt))

    def _windows_cpu_pct(self):
        now = self.clock()
        cached_at, cached_val = self._win_cpu_cache
        if cached_at is not None and 0 <= now - cached_at < WIN_CPU_CACHE_S:
            return cached_val
        pct = 0.0
        try:
            proc = self.runner(
                ["typeperf.exe", r"\Processor(_Total)\% Processor Time", "-sc", "1"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if getattr(proc, "returncode", 1) == 0:
                pct = _parse_typeperf_pct(getattr(proc, "stdout", ""))
        except Exception:
            pct = 0.0
        self._win_cpu_cache = (now, pct)
        return pct

    def _sample_cpu(self):
        if self._cpu_sampler is not None:
            return float(self._cpu_sampler())
        return max(self._wsl_cpu_pct(), self._windows_cpu_pct())

    def _git_sig(self, root):
        try:
            head_proc = self.runner(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if getattr(head_proc, "returncode", 1) != 0:
                return None
            head = (getattr(head_proc, "stdout", "") or "").strip()
            if not head:
                return None
            st_proc = self.runner(
                ["git", "-C", str(root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if getattr(st_proc, "returncode", 1) != 0:
                return None
            porcelain = getattr(st_proc, "stdout", "") or ""
            digest = hashlib.sha256(porcelain.encode("utf-8")).hexdigest()
            return "%s:%s" % (head, digest)
        except Exception:
            return None

    def _make_scout(self, root, mode, scout_path):
        if self.scout_factory is not None:
            return self.scout_factory(root, mode=mode)
        mod = load_code_scout(scout_path)
        if mod is None:
            raise RuntimeError("unable to load code_scout from %s" % scout_path)
        return mod.Scout(root, mode=mode)

    def _review_model(self, scout_path):
        if self._review_model_override is not None:
            return self._review_model_override
        mod = load_code_scout(scout_path)
        if mod is not None and hasattr(mod, "REVIEW_MODEL"):
            return mod.REVIEW_MODEL
        return ""

    def _unload_reviewer(self, scout_path):
        model = self._review_model(scout_path)
        try:
            self.http_post(OLLAMA_GENERATE_URL, {"model": model, "keep_alive": 0})
        except Exception:
            pass

    def _sync_inbox(self, root, mode, snapshot):
        if not isinstance(snapshot, dict):
            return
        open_ids = {str(f.get("id")) for f in proposer_inbox.open(root)}
        for p in snapshot.get("proposals") or ():
            if not isinstance(p, dict):
                continue
            owner = p.get("owner")
            decision = owner.get("decision") if isinstance(owner, dict) else None
            if p.get("status") != "kept" or decision is not None:
                continue
            paths = p.get("paths") or []
            lines = p.get("lines")
            p_mode = p.get("mode") if p.get("mode") in VALID_MODES else mode
            first_file = paths[0] if isinstance(paths, list) and paths else (str(paths) if paths else "")
            finding = {
                "id": p["id"],
                "title": p.get("title", ""),
                "kind": p.get("kind", ""),
                "paths": paths,
                "lines": lines,
                "mode": p_mode,
                "file": first_file,
                "line": _first_line(lines),
            }
            if proposer_inbox.logged(root, p["id"]):
                if str(p["id"]) in open_ids:
                    self._item_modes[(str(root), str(p["id"]))] = p_mode
                continue
            ok, why = proposer_inbox.verify(root, finding, evidence=p.get("review_evidence"))
            if not ok:
                proposer_inbox.reject(root, finding, why)
                continue
            self._item_modes[(str(root), str(p["id"]))] = p_mode
            proposer_inbox.add(
                root, finding,
                category=p.get("category"),
                confidence=p.get("confidence"),
                evidence=p.get("review_evidence"),
                score=p.get("score"),
                model=p.get("review_model"),
            )

    def _sync_writebacks(self, root, current_mode, scout_path):
        inbox_path = proposer_inbox.path(root)
        if not inbox_path.is_file():
            return
        projects = load_projects(self.home)
        entry = projects.get(str(root)) if isinstance(projects.get(str(root)), dict) else {}
        written = set(str(x) for x in (entry.get("written_back") or []))

        add_modes = {}
        pending = []
        seen_pending = set()
        try:
            with open(inbox_path, "r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    kind = ev.get("ev")
                    fid = str(ev.get("id") or "")
                    if not fid:
                        continue
                    if kind == "add" and ev.get("mode") in VALID_MODES:
                        add_modes[fid] = ev["mode"]
                    elif kind in ("done", "drop") and fid not in written and fid not in seen_pending:
                        decision = "agreed" if kind == "done" else "dismissed"
                        ev_mode = ev.get("mode") if ev.get("mode") in VALID_MODES else add_modes.get(fid)
                        pending.append((fid, decision, ev_mode))
                        seen_pending.add(fid)
        except OSError:
            return

        if not pending:
            return

        mode_by_id = {}
        if any(m not in VALID_MODES for _, _, m in pending):
            for m in VALID_MODES:
                try:
                    snap = self._make_scout(root, m, scout_path).snapshot()
                except Exception:
                    continue
                for p in (snap.get("proposals") or ()) if isinstance(snap, dict) else ():
                    if isinstance(p, dict) and p.get("id") is not None:
                        pm = p.get("mode") if p.get("mode") in VALID_MODES else m
                        mode_by_id[str(p["id"])] = pm

        newly_written = []
        for fid, decision, ev_mode in pending:
            item_mode = (
                ev_mode if ev_mode in VALID_MODES
                else mode_by_id.get(fid)
                or self._item_modes.get((str(root), fid))
                or (current_mode if current_mode in VALID_MODES else "bugfix")
            )
            try:
                scout = self._make_scout(root, item_mode, scout_path)
                scout.decide(fid, decision, revision=10**9)
            except Exception as exc:
                self._log("writeback error root=%s id=%s mode=%s: %s" % (root, fid, item_mode, exc))
                self._ctx = (root, item_mode)
                self.report_fault(
                    "writeback", exc,
                    "proposer daemon: writeback failed (%s)" % type(exc).__name__, _exc_top(exc))
                continue
            newly_written.append(fid)

        if newly_written:
            def _record(projs):
                ent = projs.get(str(root))
                if isinstance(ent, dict):
                    wb = list(ent.get("written_back") or [])
                    for fid in newly_written:
                        if fid not in wb:
                            wb.append(fid)
                    ent["written_back"] = wb
            update_projects(self.home, _record)

    def _drop_missing_roots(self):
        dropped = []
        default_home = _is_default_home(self.home)

        def _prune(projects):
            for root in list(projects.keys()):
                if default_home and _is_temp_root(root):
                    cause = "under the temp dir"
                elif not (Path(root) / ".claude" / "harness").is_dir():
                    cause = "without .claude/harness/"
                else:
                    continue
                del projects[root]
                dropped.append((root, cause))
            return dict(projects)

        remaining = update_projects(self.home, _prune)
        for root, cause in dropped:
            self._log("dropped registry root %s: %s" % (cause, root))
            if cause in self._leak_filed:
                continue
            self._leak_filed.add(cause)        # filed once per cause; the key holds the cause, not the path
            self._ctx = (root, None)
            self.report_fault(
                "registry_leak", "registry_leak %s" % cause,
                "proposer daemon: registry leak (root %s)" % cause,
                "cause: root %s\nroot: %s" % (cause, root))
        return remaining

    def _pick_root(self, projects):
        def _sort_key(item):
            root, meta = item
            lp = meta.get("last_pass") if isinstance(meta, dict) else None
            reg = meta.get("registered") if isinstance(meta, dict) else 0.0
            return (0 if lp is None else 1, float(lp) if lp is not None else 0.0, float(reg or 0.0), root)

        try:
            archived = set(str(r) for r in (self.archived_roots() or ()))
        except Exception as exc:
            self._log("archived roots unavailable: %s" % _exc_top(exc))
            archived = set()
        for root, entry in sorted(projects.items(), key=_sort_key):
            if str(root) in archived:
                continue
            if not isinstance(entry, dict):
                entry = {}
            sig = self._git_sig(root)
            if entry.get("sig") is not None and sig is not None and sig == entry.get("sig"):
                continue
            return root, entry, sig
        return None, None, None

    def _run_child(self, cmd, timeout):
        if self._pass is not None and self._pass.get("t0") is None:
            try:
                self._pass["cpu0"] = self.cpu_clock()
                self._pass["t0"] = self.clock()
            except Exception as exc:
                self._log("pass profile start failed: %s" % _exc_top(exc))
        if self.runner is subprocess.run:
            return self._run_child_popen(cmd, timeout)
        try:
            proc = self.runner(cmd, capture_output=True, text=True, timeout=timeout)
            return getattr(proc, "returncode", 1), getattr(proc, "stdout", "") or "", getattr(proc, "stderr", "") or ""
        except Exception as exc:
            return 1, "", str(exc)

    def _run_child_popen(self, cmd, timeout):
        """Default runner: own process group so SIGTERM/SIGINT can end the whole child tree."""
        if self._stop_event.is_set():
            raise _DaemonStopped()
        kind = "review" if _cmd_phase(cmd) == "review" else "scout"
        scout_path = self._pass.get("scout_path") if isinstance(self._pass, dict) else None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, start_new_session=True)
        except Exception as exc:
            return 1, "", str(exc)
        self._child = (proc, kind, scout_path)
        try:
            if self._stop_event.is_set():
                self._stopped_kind, self._stopped_scout = kind, scout_path
                self._terminate_child()
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                self._terminate_child()
                try:
                    proc.communicate(timeout=CHILD_TERM_WAIT_S)
                except Exception:
                    pass
                if self._stop_event.is_set():
                    raise _DaemonStopped()
                return 1, "", str(exc)
            except Exception as exc:
                if self._stop_event.is_set():
                    raise _DaemonStopped()
                return 1, "", str(exc)
        finally:
            self._child = None
        if self._stop_event.is_set():
            raise _DaemonStopped()
        return proc.returncode, out or "", err or ""

    def _terminate_child(self):
        """SIGTERM the running child's process group, wait up to 10 s, then SIGKILL it."""
        child = self._child
        if child is None:
            return
        proc = child[0]
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            return
        try:
            proc.wait(timeout=CHILD_TERM_WAIT_S)
        except Exception:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def _wait_sleep(self, seconds):
        """Default sleep: returns early when SIGTERM/SIGINT sets the stop event."""
        self._stop_event.wait(seconds)

    def tick(self):
        self._pass = None
        try:
            return self._tick()
        finally:
            ctx, self._pass = self._pass, None
            if ctx is not None and ctx.get("t0") is not None:
                self._record_pass(ctx)

    def _pass_snap(self, scout):
        snap = scout.snapshot()
        if self._pass is not None:
            self._pass["after"] = snap
        return snap

    def _pass_tokens(self, ctx, ids):
        usage = {}
        for p in (ctx.get("after") or {}).get("proposals") or ():
            if isinstance(p, dict) and str(p.get("id")) in ids and isinstance(p.get("usage"), dict):
                usage[str(p.get("id"))] = p["usage"]
        directory = getattr(ctx.get("scout"), "directory", None)
        if directory is not None:
            try:
                state = json.loads((Path(directory) / "queue.json").read_text(encoding="utf-8"))
                for p in state.get("proposals") or ():
                    if isinstance(p, dict) and str(p.get("id")) in ids and isinstance(p.get("usage"), dict):
                        usage[str(p.get("id"))] = p["usage"]
            except (OSError, ValueError, AttributeError):
                pass
        return sum(_usage_tokens(u) for u in usage.values())

    def _record_pass(self, ctx):
        try:
            def _by_id(snap):
                out = {}
                for p in (snap.get("proposals") if isinstance(snap, dict) else None) or ():
                    if isinstance(p, dict) and p.get("id") is not None:
                        out[str(p["id"])] = p
                return out

            before = _by_id(ctx.get("before"))
            after = _by_id(ctx.get("after"))
            touched = [pid for pid, p in after.items()
                       if pid not in before or before[pid].get("status") != p.get("status")]
            kept = [after[pid] for pid in touched if after[pid].get("status") == "kept"]
            dropped = [pid for pid in touched if after[pid].get("status") == "dropped"]
            scout_model = ""
            try:
                mod = load_code_scout(ctx.get("scout_path"))
                scout_model = getattr(mod, "SCOUT_MODEL", "") if mod is not None else ""
            except Exception:
                scout_model = ""
            try:
                review_model = self._review_model(ctx.get("scout_path"))
            except Exception:
                review_model = ""
            t1 = self.clock()
            cpu1 = self.cpu_clock()
            record = {
                "ts": t1,
                "project": str(ctx.get("root")),
                "mode": ctx.get("mode"),
                "scout_model": scout_model,
                "review_model": review_model,
                "wall_s": t1 - ctx["t0"],
                "tokens": self._pass_tokens(ctx, set(touched)),
                "cpu_s": cpu1 - ctx["cpu0"],
                "candidates": len(touched),
                "kept": len(kept),
                "dropped": len(dropped),
                "scores": [p.get("score") for p in kept],
            }
            proposer_profile.append(self.home, record)
        except Exception as exc:
            try:
                self._log("profile write failed: %s" % _exc_top(exc))
            except Exception:
                pass

    def _tick(self):
        self._ctx = (None, None)
        if self.takeover_requested():
            self._log("takeover requested; exiting daemon %s" % self.version)
            return {"state": "takeover", "project": None, "mode": None, "last": "takeover", "updated": self.clock()}

        if not self.proposer_enabled():
            st = self._set_status("off", last="proposer switch off")
            self.sleep(60)
            return st

        if self.spend_tripped() or self.disk_tripped():
            st = self._set_status("tripped", last="spend or disk guard tripped")
            self.sleep(60)
            return st

        if get_drive(home=self.home) == "manual":
            st = self._set_status("manual", last="drive manual")
            self.sleep(60)
            return st

        projects = self._drop_missing_roots()
        if not projects:
            st = self._set_status("idle", last="no registered projects")
            self.sleep(60)
            return st

        root, entry, sig = self._pick_root(projects)
        if root is None:
            for reg_root, reg_entry in sorted(projects.items()):
                if proposer_inbox.path(reg_root).is_file():
                    sp = self.scout_locator(reg_root) if self.scout_locator is not None else find_code_scout(reg_root, env=self.env)
                    if sp is not None:
                        m = reg_entry.get("mode_next") if isinstance(reg_entry, dict) and reg_entry.get("mode_next") in VALID_MODES else "bugfix"
                        self._sync_writebacks(reg_root, m, sp)
            st = self._set_status("idle", last="all projects unchanged")
            self.sleep(60)
            return st

        mode = entry.get("mode_next") if entry.get("mode_next") in VALID_MODES else "bugfix"
        self._ctx = (root, mode)
        threshold = _cpu_busy_threshold(root)
        busy = self._sample_cpu()
        if busy > threshold:
            st = self._set_status("yield_cpu", project=root, mode=mode, last="cpu busy %.1f%% > %.1f%%" % (busy, threshold))
            self._track(root, "yield_cpu")
            self.sleep(30)
            return st

        scout_path = self.scout_locator(root) if self.scout_locator is not None else find_code_scout(root, env=self.env)
        if scout_path is None:
            st = self._set_status("no_scout", project=root, mode=mode, last="code_scout.py not found")
            self._track(root, "no_scout")
            self.sleep(60)
            return st

        scout = self._make_scout(root, mode, scout_path)
        snap = scout.snapshot()
        self._pass = {"root": root, "mode": mode, "scout": scout, "scout_path": scout_path,
                      "before": snap, "after": snap, "t0": None, "cpu0": None}
        full_pass = False
        last_msg = ""
        crashed = False

        if not _has_reviewable_candidates(snap):
            self._set_status("running", project=root, mode=mode, last="scouting")
            rc, out, err = self._run_child(build_scout_cmd(scout_path, root, mode, which=self.which), SCOUT_TIMEOUT_S)
            res = _parse_last_json(out) or {}
            if _is_no_model(res, err):
                st = self._set_status("no_model", project=root, mode=mode, last=res.get("detail") or err.strip() or "no model")
                self._track(root, None)
                self.sleep(600)
                return st
            if rc != 0 and res.get("state") != "preempted":
                crashed = True
                self._child_crash("scout", rc, res, err)
            detail = str(res.get("detail") or "")
            full_pass = res.get("state") == "idle" and "No eligible code" in detail
            last_msg = detail or str(res.get("state") or ("scout rc=%d" % rc))
            snap = self._pass_snap(scout)

        if _has_reviewable_candidates(snap):
            self._set_status("running", project=root, mode=mode, last="reviewing")
            rc, out, err = self._run_child(build_review_cmd(scout_path, root, mode), REVIEW_TIMEOUT_S)
            rev_res = _parse_last_json(out) or {}
            if _is_no_model(rev_res, err):
                st = self._set_status("no_model", project=root, mode=mode, last=rev_res.get("detail") or err.strip() or "no model")
                self._track(root, None)
                self.sleep(600)
                return st
            if rev_res.get("state") == "preempted" or rc != 0:
                if rc != 0 and rev_res.get("state") != "preempted":
                    self._child_crash("review", rc, rev_res, err)
                    self._track(root, "child_crash")
                else:
                    self._track(root, None)
                self._unload_reviewer(scout_path)
                st = self._set_status("yield_gpu", project=root, mode=mode, last=rev_res.get("detail") or ("review rc=%d" % rc))
                self.sleep(30)
                return st
            last_msg = str(rev_res.get("detail") or rev_res.get("state") or "reviewed")
            snap = self._pass_snap(scout)

        self._sync_inbox(root, mode, snap)
        self._sync_writebacks(root, mode, scout_path)

        finished_at = self.clock()
        next_mode = "consolidate" if mode == "bugfix" else "bugfix"

        def _commit(projs):
            ent = projs.get(root)
            if isinstance(ent, dict):
                ent["last_pass"] = finished_at
                ent["mode_next"] = next_mode
                ent["sig"] = sig if full_pass else None

        update_projects(self.home, _commit)
        self._track(root, "child_crash" if crashed else None)
        return self._set_status("running", project=root, mode=mode, last=last_msg)

    def _finish_stop(self):
        """Stop path after SIGTERM/SIGINT: unload a reviewer that was running, mark status stopped."""
        if self._stopped_kind == "review":
            try:
                self._unload_reviewer(self._stopped_scout)
            except Exception as exc:
                self._log("reviewer unload on stop failed: %s" % _exc_top(exc))
        try:
            write_status(self.home, "stopped", last=STOPPED_LAST, updated=self.clock())
        except Exception as exc:
            self._log("stopped status write failed: %s" % _exc_top(exc))
        self._log("daemon %s stopped by signal" % self.version)

    def run(self, max_ticks=None):
        self.home.mkdir(parents=True, exist_ok=True)
        lock_path = self.home / DAEMON_LOCK
        lock_fh = open(lock_path, "a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._log("daemon lock already held; exiting")
                return 0
            _atomic_json(self.home / DAEMON_JSON, {
                "pid": os.getpid(),
                "version": self.version,
                "started": self.clock(),
            })
            self._clear_stale_takeover()
            stop = [False]

            def _on_signal(_signum, _frame):
                stop[0] = True
                self._stop_event.set()
                child = self._child
                if child is not None:
                    self._stopped_kind, self._stopped_scout = child[1], child[2]
                    self._terminate_child()

            try:
                signal.signal(signal.SIGTERM, _on_signal)
                signal.signal(signal.SIGINT, _on_signal)
            except ValueError:
                pass

            ticks = 0
            while not stop[0]:
                if max_ticks is not None and ticks >= max_ticks:
                    break
                try:
                    res = self.tick()
                except _DaemonStopped:         # SIGTERM/SIGINT ended the child: a stop, not a fault
                    break
                except Exception as exc:       # one bad tick must not stop the daemon: log, file, sleep
                    if stop[0]:
                        break
                    res = None
                    self._log("tick exception: %s" % _exc_top(exc))
                    self.report_fault(
                        "exception", exc,
                        "proposer daemon: tick raised %s" % type(exc).__name__, _exc_top(exc))
                    try:
                        self.sleep(60)
                    except Exception:
                        pass
                ticks += 1
                if isinstance(res, dict) and res.get("state") == "takeover":
                    break
            if stop[0]:
                self._finish_stop()
            return 0
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def get_status(*, home=None, env=None):
    h = home_dir(home, env)
    st = _read_json(h / STATUS_JSON, default={})
    if not isinstance(st, dict):
        st = {}
    out = {
        "state": st.get("state", "idle"),
        "project": st.get("project"),
        "mode": st.get("mode"),
        "last": st.get("last"),
        "updated": st.get("updated"),
    }
    daemon_info = _read_json(h / DAEMON_JSON, default={})
    out["daemon"] = {
        "alive": _lock_is_held(h),
        "pid": daemon_info.get("pid") if isinstance(daemon_info, dict) else None,
        "version": daemon_info.get("version") if isinstance(daemon_info, dict) else None,
        "started": daemon_info.get("started") if isinstance(daemon_info, dict) else None,
    }
    projects = load_projects(h)
    summary = {}
    for root, entry in sorted(projects.items()):
        if not isinstance(entry, dict):
            entry = {}
        try:
            open_count = len(proposer_inbox.open(root))
        except OSError:
            open_count = 0
        summary[root] = {
            "last_pass": entry.get("last_pass"),
            "mode_next": entry.get("mode_next"),
            "open_inbox": open_count,
            "written_back": len(entry.get("written_back") or []),
        }
    out["projects"] = summary
    out["project_count"] = len(summary)
    out["drive"] = get_drive(home=home, env=env)
    return out


def stop(home=None, env=None, timeout=30):
    """Stop a running daemon: SIGTERM the pid in DAEMON_JSON only while DAEMON_LOCK is held."""
    h = home_dir(home, env)
    if not _lock_is_held(h):
        return {"stopped": True, "pid": None, "was_running": False}
    info = _read_json(h / DAEMON_JSON, default={})
    pid = info.get("pid") if isinstance(info, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        pid = None
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + float(timeout)
    while _lock_is_held(h) and time.monotonic() < deadline:
        time.sleep(0.1)
    return {"stopped": not _lock_is_held(h), "pid": pid, "was_running": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run the proposer daemon loop")
    p_run.add_argument("--version", required=True)

    p_ensure = sub.add_parser("ensure", help="Register a project and ensure the daemon is running")
    p_ensure.add_argument("root")
    p_ensure.add_argument("--version", required=True)

    sub.add_parser("status", help="Print daemon status and registry summary as JSON")

    p_stop = sub.add_parser("stop", help="SIGTERM the running daemon and wait for its lock; print JSON")
    p_stop.add_argument("--timeout", type=float, default=30)

    args = parser.parse_args(argv)
    if args.cmd == "run":
        return ProposerDaemon(version=args.version, filer=make_filer(timeout=FILER_TIMEOUT_S)).run()
    if args.cmd == "ensure":
        print(ensure(args.root, args.version))
        return 0
    if args.cmd == "status":
        print(json.dumps(get_status(), sort_keys=True))
        return 0
    if args.cmd == "stop":
        print(json.dumps(stop(timeout=args.timeout), sort_keys=True))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
