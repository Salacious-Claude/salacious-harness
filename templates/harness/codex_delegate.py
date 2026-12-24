#!/usr/bin/env python3
"""codex_delegate.py - hand engineering tasks to GPT-6.1 Sol through the official Codex CLI (.claude/harness/CODEX.md).

Run with ./hx codex ...   The login is the owner's ChatGPT subscription, never an API key.

  ./hx codex status                      install, login kind, queue counts, local usage, last limit hit
  ./hx codex login [--device-auth]       interactive ChatGPT login (the owner runs this once)
  ./hx codex add --mode review|implement|debug --title T [--prio 1-5] [--files a,b] [--accept TEXT]
                 [--scope S|M|L] [--milestone TEXT] [--write] [--rust] [--add-dir DIR] [--task-file F] [--run]
                                         task text from --task-file or stdin; state READY
  ./hx codex run ID|next [--timeout MIN] [--force]     one Codex run in the foreground (start it as a background command)
  ./hx codex resume ID [--prompt TEXT]   continue the task's Codex session (after a limit, a crash, or with a follow-up)
  ./hx codex list [--all] | show ID [--chars N] | diff ID [--stat]
  ./hx codex apply ID [--check]          put a reviewed patch into the main working tree (git apply, no commit)
  ./hx codex close ID [--failed]         remove the worktree, state COMPLETED (or FAILED)
  ./hx codex block ID TEXT | ready ID    park a task / make it READY again

review and debug run read-only in the repository; implement (and debug --write) run in their own git worktree
of HEAD under .claude/harness/state/codex/wt/ID. Nothing is committed or merged by this tool.
States: READY RUNNING WAITING_FOR_REVIEW COMPLETED FAILED BLOCKED LIMIT_REACHED PAUSED.
"""
import argparse, calendar, fcntl, hashlib, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

ROOT = Path(os.environ.get("HARNESS_CODEX_ROOT") or Path(__file__).resolve().parent.parent.parent)
try:
    CONFIG = json.loads((ROOT / ".claude/harness/config.json").read_text())
except (OSError, ValueError):
    CONFIG = {}
CODEX_CFG = CONFIG.get("codex") or {}
STATE = Path(os.environ.get("HARNESS_CODEX_STATE") or ROOT / ".claude" / "harness" / "state" / "codex")


def _find_bin():
    """Project-local install first, then the machine-wide one of the harness, then PATH."""
    for p in (ROOT / ".tools/codex/node_modules/.bin/codex",
              Path.home() / ".local/share/claude-harness/codex/node_modules/.bin/codex"):
        if p.exists():
            return str(p)
    return shutil.which("codex") or str(ROOT / ".tools/codex/node_modules/.bin/codex")


BIN = os.environ.get("HARNESS_CODEX_BIN") or _find_bin()
def resolve_model(configured):
    """The codex model: an owner-set id wins; a missing one or the built-in sol id follows route's effective sol id."""
    try:
        import route
    except Exception:
        return configured or "gpt-6.2-sol"
    if not configured or configured == route.BUILTIN_MODELS["sol"][1]:
        return route.MODELS["sol"][1]
    return configured


MODEL = resolve_model(CODEX_CFG.get("model"))
FORCE = ["-c", 'forced_login_method="chatgpt"']
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|OPENAI_|CODEX_(?!HOME)", re.I)
LIMIT_RE = re.compile(r"usage limit|rate limit|quota|too many requests|\b429\b|limit reached", re.I)
MODEL_RE = re.compile(r"model[^\n]{0,80}(not (found|supported|available)|does not exist|no access)|unsupported model", re.I)
AUTH_RE = re.compile(r"not logged in|unauthorized|\b401\b|login required|token (is )?expired|please (log|sign) in", re.I)
WAIT_UNKNOWN_S = 1800
# A limit recorded this many seconds ago or more no longer blocks a launch: the launch probes Codex again.
LIMIT_PROBE_AFTER = 1800
# A limit that resets later than this is not waited out in context: the session checkpoints and compacts early
# (the prompt cache does not last the wait, and Claude Code would compact the idle window by itself anyway).
LONG_WAIT_S = int(CODEX_CFG.get("long_wait_min", 60)) * 60

WEB_RULE = ("No network use from shell commands; use your web search tool. Search with generic technical terms only, never "
            "project names, file paths or personal details.")
RULES = "\n".join(["STANDING RULES (%s):" % CONFIG.get("project", ROOT.name)]
                  + ["- " + r for r in CODEX_CFG.get("rules", [])] + [
    "- Never hand-edit generated files; change their source instead.",
    "- No new dependencies, no version changes, no architectural redesign.",
    "- Stay inside this working directory. Do not open credential or config files outside it (~/.codex, ~/.config, ~/.claude*,",
    "  *.key, .env, token files) and never print or copy a secret. No network use.",
    "- Do not commit, push, merge, stash or change branches. Leave the result as edited files.",
    "- Batch related commands in one call; use targeted probes, not full checks.",
    "- Cap every command's output at the source (| tail -n 40, | grep); never cat logs or large files.",
    "- Leave full test suites to the main session unless the task names one.",
    "- Report only what you actually ran. A test you did not run is \"not run\"."])

OUT = {
    "review": "OUTPUT: findings ordered by severity, each with file:line, what goes wrong (concrete input/state -> wrong result) "
              "and the fix. No praise, no style notes, no restating the code. Say so plainly when nothing is wrong. Change no file.",
    "debug": "OUTPUT: the cause with file:line evidence, how you confirmed it, and the fix (as a diff in your answer when "
             "you are read-only, as edited files otherwise), plus a test or reproduction that shows the fix when practical.",
    "plan": "OUTPUT: an implementation plan, not code. The goal in one line; the files to change, each with what changes and "
            "why (file:line); the steps in order, each with the check that proves it; risks and edge cases (saved data, state "
            "ownership, concurrency); the tests to add; open questions that need the owner. Which steps fit a Codex implement "
            "task. Change no file.",
    "implement": "OUTPUT: working code in this directory (not a design), then a short report: files changed, tests you ran with "
                 "their result lines, known limits, what the integrator still has to do.",
}


def die(msg, rc=2):
    print(f"CODEX_ERROR {msg}", file=sys.stderr)
    sys.exit(rc)


def clean_env(extra=None):
    """Environment for every Codex call: nothing that could carry a credential or switch the login to an API key."""
    e = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k)}
    if os.environ.get("CODEX_HOME"):
        e["CODEX_HOME"] = os.environ["CODEX_HOME"]
    e.update(extra or {})
    return e


def launch():
    """Command prefix for the Codex binary.

    Under WSL the built-in resolver (10.255.255.254) makes about two of three of Codex's DNS lookups fail
    ("error sending request"), measured with 0.169.0. Codex then runs in a private mount namespace
    (bubblewrap, same user, same files) whose resolv.conf names HARNESS_CODEX_DNS (default 1.1.1.1; "off" disables)."""
    dns = os.environ.get("HARNESS_CODEX_DNS", "1.1.1.1")
    bwrap = shutil.which("bwrap")
    if os.environ.get("HARNESS_CODEX_BIN") or dns == "off" or not bwrap or "microsoft" not in os.uname().release.lower():
        return [BIN]
    STATE.mkdir(parents=True, exist_ok=True)
    rc = STATE / "resolv.conf"
    rc.write_text("".join(f"nameserver {d}\n" for d in dns.split(",")))
    return [bwrap, "--dev-bind", "/", "/", "--ro-bind", str(rc), os.path.realpath("/etc/resolv.conf"), "--", BIN]


class Store:
    """queue.json under a file lock; one dict {"next": n, "tasks": {id: task}, "limit": {...}, "runs": [...]}."""
    def __enter__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        self.lock = open(STATE / ".lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        p = STATE / "queue.json"
        self.d = json.loads(p.read_text()) if p.exists() else {"next": 1, "tasks": {}, "limit": None, "runs": []}
        reread_limit(self.d)
        return self.d

    def __exit__(self, et, ev, tb):
        if et is None:
            tmp = STATE / "queue.json.tmp"
            tmp.write_text(json.dumps(self.d, indent=1))
            tmp.replace(STATE / "queue.json")
        self.lock.close()


def now():
    return int(time.time())


SPEND_PAUSE = 4
try:
    import spend_guard
except Exception as _spend_error:   # a broken guard must not take the delegation tool down
    sys.stderr.write(f"spend guard unavailable ({_spend_error!r}); running without it\n")
    spend_guard = None


def spend_tripped(source):
    """True when the spend guard paused spending. Fails open: a guard error never stops Codex."""
    if spend_guard is None:
        return False
    try:
        return spend_guard.tripped() or spend_guard.check(source)['status'] == 'trip'
    except Exception as error:
        sys.stderr.write(f"spend guard error ({error!r}); continuing\n")
        return False


def spend_register(tid, path):
    if spend_guard is not None:
        try:
            spend_guard.register_rollout(tid, path)
        except Exception:
            pass
POLL_SECONDS = 15


def rollout_path(thread):
    if not thread or not re.fullmatch(r"[A-Za-z0-9_-]+", thread):
        return None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return next(iter(sorted((home / "sessions").glob(f"*/*/*/rollout-*{thread}.jsonl"), reverse=True)), None)


def stop_group(p):
    """Reap the leader and kill descendants even if the leader exits on TERM."""
    try:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()


def poll_codex(p, prompt, tid, events, offset, timeout_min):
    """Nonblocking stdin and incremental events; guard checks never await stdin."""
    deadline = time.monotonic() + timeout_min * 60
    next_check = 0
    data, sent, thread = prompt.encode(), 0, None
    os.set_blocking(p.stdin.fileno(), False)
    try:
        with open(events, 'rb') as stream:
            stream.seek(offset)
            while True:
                # Leave incomplete JSON in the file until the writer finishes it.
                for _ in range(256):
                    start = stream.tell()
                    line = stream.readline()
                    if not line.endswith(b'\n'):
                        stream.seek(start)
                        break
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    found = event.get('thread_id') or event.get('session_id')
                    if found and found != thread:
                        thread = found
                        with Store() as d:
                            d['tasks'][tid]['thread'] = thread
                current = time.monotonic()
                if current >= next_check or p.poll() is not None:
                    path = rollout_path(thread)
                    if path:
                        spend_register(tid, path)
                    if spend_tripped('codex:' + tid):
                        return 'pause'
                    next_check = current + POLL_SECONDS
                if p.poll() is not None:
                    return 'done'
                if current >= deadline:
                    return 'timeout'
                if not p.stdin.closed:
                    try:
                        sent += os.write(p.stdin.fileno(), data[sent:sent + 65536]) if sent < len(data) else 0
                        if sent == len(data):
                            p.stdin.close()
                    except BlockingIOError:
                        pass
                    except BrokenPipeError:
                        p.stdin.close()
                time.sleep(0.05)
    finally:
        if not p.stdin.closed:
            p.stdin.close()


def rollout_usage(thread, since):
    """Tokens a thread spent after epoch `since`, from Codex's own rollout file (token_count events carry the
    thread's running total). Bug 1.0.25: usage came only from turn.completed, so a run that timed out or hit
    the limit recorded none and status undercounted the 5-hour window (owner: "why did so much of
    codex get used so quick?"). {} when no rollout file is found."""
    if not thread:
        return {}
    path = rollout_path(thread)
    if not path:
        return {}
    base, end = {}, {}
    for line in path.read_text(errors="replace").splitlines():
        if '"token_count"' not in line:
            continue
        try:
            e = json.loads(line)
            tot = e["payload"]["info"]["total_token_usage"]
            at = calendar.timegm(time.strptime(e["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(tot, dict):
            continue
        if at <= since:
            base = tot
        end = tot
    return {k: v - base.get(k, 0) for k, v in end.items()
            if isinstance(v, int) and not isinstance(v, bool) and v - base.get(k, 0) > 0}


def rollout_context(thread):
    """Latest turn input, never the thread's cumulative token usage."""
    path = rollout_path(thread) if thread else None
    latest = None
    if path:
        with path.open(errors="replace") as lines:
            for line in lines:
                if '"token_count"' not in line:
                    continue
                try:
                    value = json.loads(line)["payload"]["info"]["last_token_usage"]["input_tokens"]
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    latest = value
    return latest


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else None


def sweep(d):
    """A RUNNING task whose process is gone was interrupted."""
    for t in d["tasks"].values():
        if t["state"] == "RUNNING" and not (t.get("pid") and Path(f"/proc/{t['pid']}").exists()):
            if spend_tripped('codex:sweep'):
                t["state"], t["note"] = "PAUSED", "interrupted while spend guard tripped; explicitly resume after ./hx spend resume"
                continue
            t["state"], t["note"] = "FAILED", "interrupted (process gone); resume ID continues it" if t.get("thread") else "interrupted before a session started; run ID again"


def installed():
    if not Path(BIN).exists():
        return None
    try:
        return subprocess.run([BIN, "--version"], capture_output=True, text=True, timeout=30, env=clean_env()).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return None


def login_kind():
    """chatgpt | apikey | none | unknown, from `codex login status`; the text itself is not shown (it may name the account)."""
    try:
        r = subprocess.run([BIN, "login", "status"], capture_output=True, text=True, timeout=30, env=clean_env())
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    s = (r.stdout + r.stderr).lower()
    if "not logged in" in s:
        return "none"
    if "chatgpt" in s:
        return "chatgpt"
    if "api key" in s or "api-key" in s:
        return "apikey"
    return "unknown"


def jobdir(tid):
    p = STATE / "jobs" / tid
    p.mkdir(parents=True, exist_ok=True)
    return p


def git(args, cwd=ROOT, **kw):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          env=dict(os.environ, GIT_LFS_SKIP_SMUDGE="1"), **kw)


def tree_mark():
    return hashlib.sha1(git(["status", "--porcelain"]).stdout.encode()).hexdigest()[:12]


def snapshot(tid, root=None):
    """Commit holding the main tree as it is on disk: tracked changes plus untracked files that are not ignored.

    Built through a scratch index, so the real index, the working tree and the branch stay untouched.
    Returns "HEAD" when nothing differs from it, None on failure."""
    root = Path(root or ROOT)
    idx = STATE / f"snapshot.{tid}.{abs(hash(str(root)))}.index"
    env = dict(os.environ, GIT_INDEX_FILE=str(idx), GIT_LFS_SKIP_SMUDGE="1")
    for k in ("AUTHOR", "COMMITTER"):
        env.setdefault(f"GIT_{k}_NAME", "harness"); env.setdefault(f"GIT_{k}_EMAIL", "harness@localhost")
    def g(*args):
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, env=env)
        return r.stdout.strip() if r.returncode == 0 else None
    try:
        real = git(["rev-parse", "--git-path", "index"], cwd=root).stdout.strip()
        if real and (root / real).exists():
            shutil.copyfile(root / real, idx)      # keeps git's stat cache: unchanged files are not hashed again
        if g("add", "-A") is None:
            return None
        tree = g("write-tree")
        if not tree:
            return None
        if tree == g("rev-parse", "HEAD^{tree}"):
            return "HEAD"
        return g("commit-tree", tree, "-p", "HEAD", "-m", f"codex {tid}: snapshot of the working tree") or None
    finally:
        idx.unlink(missing_ok=True)


def writes(t):
    return t["mode"] == "implement" or (t["mode"] == "debug" and t.get("write"))


def overlap(a, b):
    return any(x == y or x.startswith(y.rstrip("/") + "/") or y.startswith(x.rstrip("/") + "/") for x in a for y in b)


def envelope(t, body):
    work = "your own git worktree: a copy of the main tree as it was when this task started, uncommitted work " \
           "included (ignored files such as build output are not in it)" if writes(t) else \
           "the live repository, read-only (it holds uncommitted work in progress; judge what is on disk)"
    return "\n\n".join(x for x in [
        f"PROJECT: {CONFIG.get('project', ROOT.name)}. {CONFIG.get('layout', '')} "
        f"Conventions: CLAUDE.md (grep it, do not read whole).",
        f"MODE: {t['mode']}. You work in {work}.",
        f"TASK ({t['id']}): {t['title']}\n{body.strip()}",
        "FILES: " + ", ".join(t["files"]) if t["files"] else "",
        "ACCEPTANCE: " + t["accept"] if t["accept"] else "",
        RULES.replace("No network use.", WEB_RULE) if t.get("web") else RULES, OUT[t["mode"]] + " Final report: 15 lines or fewer."] if x)


def classify(text):
    if LIMIT_RE.search(text):
        return "LIMIT_REACHED"
    if MODEL_RE.search(text) or AUTH_RE.search(text):
        return "BLOCKED"
    return "FAILED"


def retry_after(text, ref=None):
    """Seconds until Codex says the limit resets: "try again in 2 hours 5 minutes" or "try again at 11:23 AM"
    (a clock time is local time, its next occurrence after ref). None when the text names neither."""
    ref = ref or now()
    m = re.search(r"try again in\s+((?:\d+\s*(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)[ ,and]*)+)", text, re.I)
    if m:
        mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        return sum(int(n) * mult[u[0].lower()] for n, u in re.findall(r"(\d+)\s*([a-zA-Z]+)", m.group(1)))
    # A weekly limit names a date: "try again at Nov 22nd, 2026 4:27 PM" (local time).
    m = re.search(r"try again (?:at|after)\s+([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4}),?\s+"
                  r"(\d{1,2}):(\d{2})\s*([ap])\.?\s?m\b", text, re.I)
    if m:
        months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
        mon = m.group(1).lower()
        if mon not in months:
            return None
        h = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "p" else 0)
        t = time.mktime((int(m.group(3)), months.index(mon) + 1, int(m.group(2)), h, int(m.group(5)), 0, 0, 0, -1))
        return max(0, int(t - ref))
    m = (re.search(r"try again (?:at|after)\s+(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*([ap])\.?\s?m\b\.?", text, re.I)
         or re.search(r"try again (?:at|after)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?()(?!\d)", text, re.I))
    if not m:
        return None
    h, mi, se = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
    if m.group(4):
        h = h % 12 + (12 if m.group(4).lower() == "p" else 0)
    if h > 23 or mi > 59 or se > 59:
        return None
    lt = time.localtime(ref)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, se, 0, 0, -1))
    while t <= ref:
        lt = time.localtime(t + 86400)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, se, 0, 0, -1))
    return int(t - ref)


def limit_line(problem, note):
    """Codex's own limit message (the last line of the problem text that names the limit), not the stderr tail
    after it: 'text' is what a later read parses the reset time from, so it must keep "try again ..."."""
    hits = [x for x in problem.splitlines() if LIMIT_RE.search(x)]
    return re.sub(r"\s+", " ", hits[-1] if hits else note).strip()[-400:]


def reread_limit(d):
    """A limit stored with a guessed reset (known False) is read again from its own text and from the notes of
    the tasks that hit it, so a record written by an older parser (1.0.19 read only "try again in N", and so
    guessed 30 min for "try again at 11:23 AM") gets Codex's real reset time instead of opening the gate early."""
    lim = d.get("limit")
    if not lim or lim.get("known"):
        return
    tid = lim.get("id") or next((r["id"] for r in reversed(d.get("runs", []))   # older records name no task: the
                                 if r.get("at") == lim["at"] and r.get("state") == "LIMIT_REACHED"), None)  # run that set it
    srcs = [lim.get("text", ""), d["tasks"].get(tid, {}).get("note", "")]
    for s in srcs:
        ra = retry_after(s or "", lim["at"])
        if ra is not None:
            lim.update(until=lim["at"] + ra, known=True)
            return


def limit_blocks(limit, now):
    """True only when limit is a dict whose until is in the future and whose 'at' is less than
    LIMIT_PROBE_AFTER seconds before now; a missing 'at' counts as old."""
    if not isinstance(limit, dict):
        return False
    until, at = limit.get("until"), limit.get("at")
    if until is None or not now < until:
        return False
    if at is None:
        return False
    return now - at < LIMIT_PROBE_AFTER


CODEX_WAIT_CHOICE = ('run ./hx compact --codex-wait last if Codex is next (continue waits for the reset), '
                     'else plain ./hx compact.')
# Bug 1.0.71: outside tmux ./hx compact cannot type /compact.
CODEX_WAIT_NO_TMUX = 'write "checkpoint current, safe to /compact" (not in tmux: ./hx compact cannot compact here).'


def codex_wait_choice():
    return CODEX_WAIT_CHOICE if os.environ.get('TMUX_PANE') else CODEX_WAIT_NO_TMUX


def long_wait_note(d):
    """One line when the active limit resets more than LONG_WAIT_S from now and a task waits on Codex, else ''."""
    lim = d.get("limit")
    left = lim["until"] - now() if lim else 0
    waiting = sorted(t["id"] for t in d["tasks"].values() if t["state"] in ("LIMIT_REACHED", "READY"))
    if left <= LONG_WAIT_S or not waiting:
        return ""
    return (f"LONG CODEX WAIT: resets {stamp(lim['until'])} (in {left // 60} min); {', '.join(waiting)} waiting. "
            "Don't wait in context: checkpoint (ids, reset, next step), then " + codex_wait_choice())


NESTED_DEPTH = 3
NESTED_SKIP = {".git", ".claude", "node_modules", ".tools"}


def nested_repos():
    """Project-relative dirs (depth <= NESTED_DEPTH) holding their own git repository that the outer repo does not track
    as a submodule (for example a git-ignored sub-repo). The outer snapshot leaves them out, so a write task
    gets each one as its own snapshot worktree and its diff goes into changes.patch with the dir as path prefix."""
    found = []
    def walk(d, depth):
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return
        for e in entries:
            if e.name in NESTED_SKIP or not e.is_dir(follow_symlinks=False):
                continue
            rel = Path(e.path).relative_to(ROOT).as_posix()
            if os.path.lexists(os.path.join(e.path, ".git")):
                if not git(["ls-files", "-s", "--", rel]).stdout.startswith("160000"):
                    found.append(rel)
                continue
            if depth < NESTED_DEPTH:
                walk(e.path, depth + 1)
    walk(ROOT, 1)
    return found


def project_rel(f):
    """A --files entry as a project-relative posix path: absolute paths under ROOT (as projects often pass them,
    /home/u/proj/host/X.cs) lose the ROOT prefix; relative ones lose a leading ./ or /."""
    s = str(f).strip()
    p = Path(s)
    if p.is_absolute():
        for root in (ROOT, Path(os.path.realpath(ROOT))):
            for cand in (p, Path(os.path.realpath(p))):
                try:
                    return cand.relative_to(root).as_posix()
                except ValueError:
                    pass
    s = s.lstrip("/")
    while s.startswith("./"):
        s = s[2:]
    return s


def nested_named(files):
    """The nested repos that --files entries point into."""
    names = [project_rel(f) for f in files or ()]
    return [r for r in nested_repos() if any(n == r or n.startswith(r + "/") for n in names)]


def nested_setup(tid, work, files=()):
    """Each nested repo the task's files name (or codex.nested_repos lists, "all" for every one) becomes a detached
    worktree of its own snapshot at the same path in `work`. Returns the dirs set up."""
    done, want = [], CODEX_CFG.get("nested_repos", [])
    names = [project_rel(f) for f in files or ()]
    for rel in nested_repos():
        named = any(n == rel or n.startswith(rel + "/") for n in names)
        if not (named or want == "all" or rel in want):
            continue
        dst = work / rel
        if (dst / ".git").exists():
            done.append(rel)
            continue
        if dst.exists() or dst.is_symlink():
            continue
        base = snapshot(tid, ROOT / rel)
        if not base:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if git(["worktree", "add", "--detach", str(dst), base], cwd=ROOT / rel).returncode == 0:
            done.append(rel)
    return done


def nested_patch(work, rels):
    """(patch text, stat lines) of the edits in each nested repo worktree, paths prefixed with its dir."""
    out, stats = [], []
    for rel in rels:
        d = work / rel
        if not (d / ".git").exists():
            continue
        git(["add", "-A"], cwd=d)
        out.append(git(["diff", "--cached", "--binary", f"--src-prefix=a/{rel}/", f"--dst-prefix=b/{rel}/", "HEAD"], cwd=d).stdout)
        last = git(["diff", "--cached", "--stat", "HEAD"], cwd=d).stdout.strip().splitlines()[-1:]
        stats += [f"{rel}: {x.strip()}" for x in last]
    return "".join(out), stats


def nested_remove(work):
    for rel in nested_repos():
        if (work / rel / ".git").is_file():
            git(["worktree", "remove", "--force", str(work / rel)], cwd=ROOT / rel)


def job_dirs(t):
    """Absolute dirs Codex may use beside its work dir: the task's --add-dir entries, given relative to the repository
    root (resolved there, not against the worktree), plus, for a write task, codex.link_dirs: project tools in
    git-ignored dirs (DemoGame .tools/godot) that the worktree copy lacks. Project-relative, default [".tools"];
    a missing one is skipped."""
    dirs = [str(Path(x) if Path(x).is_absolute() else (ROOT / x).resolve()) for x in (t.get("add_dirs") or [])]
    if writes(t):
        for x in CODEX_CFG.get("link_dirs", [".tools"]):
            p = str((ROOT / x).resolve())
            if Path(p).is_dir() and p not in dirs:
                dirs.append(p)
    return dirs


IGNORED_COPY_MAX = 5 * 1024 * 1024


def ignored_refs(body):
    """Project-relative paths the task text names that exist on disk but are git-ignored, so the implement worktree
    copy lacks them (bug 1.0.174, cx-051: a brief under .superpowers/ was absent and Codex changed nothing)."""
    cands = []
    for tok in re.findall(r"[\w./~@+-]+", body):
        tok = tok.rstrip(".,:;")
        if "/" not in tok and not tok.startswith("."):
            continue
        p = Path(tok)
        if p.is_absolute():
            if not p.is_relative_to(ROOT):
                continue
            p = p.relative_to(ROOT)
        rel = os.path.normpath(str(p))
        if rel.startswith("..") or rel in (".", "") or rel in cands or not (ROOT / rel).exists():
            continue
        cands.append(rel)
    if not cands:
        return []
    r = git(["check-ignore", "--stdin"], cwd=ROOT, input="\n".join(cands) + "\n")
    hit = set(r.stdout.split("\n"))
    return [c for c in cands if c in hit]


def copy_ignored(work, rels):
    """Copy the named git-ignored files (or small dirs) into the worktree; returns those copied (excluded from the
    patch). Paths already present (a link dir) and anything past IGNORED_COPY_MAX in all are skipped."""
    import shutil
    done, size = [], 0
    for rel in rels:
        src, dst = ROOT / rel, work / rel
        if dst.exists() or dst.is_symlink():
            continue
        n = src.stat().st_size if src.is_file() else sum(f.stat().st_size for f in src.rglob("*") if f.is_file())
        if size + n > IGNORED_COPY_MAX:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copy2 if src.is_file() else shutil.copytree)(src, dst)
        size += n
        done.append(rel)
    return done


def blocked_answer(last, changed):
    """First line of an answer that starts 'Blocked' when the job changed nothing, else ''."""
    text = last.read_text().strip() if last.exists() else ""
    return text.splitlines()[0][:300] if changed == ["no changes"] and re.match(r"\W*blocked\b", text, re.I) else ""


def execute(tid, prompt, resume=False, timeout_min=45, force=False):
    if spend_tripped('codex:launch'):
        die('spend guard tripped; launch refused; release with ./hx spend resume', SPEND_PAUSE)
    with Store() as d:
        sweep(d)
        t = d["tasks"].get(tid) or die(f"unknown task {tid}")
        if t['state'] == 'PAUSED' and not resume:
            die(f"{tid} is PAUSED; explicitly resume it after ./hx spend resume", SPEND_PAUSE)
        lim = d.get("limit")
        if limit_blocks(lim, now()) and not force:
            note = long_wait_note(d)
            die(f"subscription limit hit at {stamp(lim['at'])}; no launch before {stamp(lim['until'])} "
                f"({'reported by Codex' if lim['known'] else 'reset time unknown, waiting 30 min'}); --force to try anyway"
                + ("\n" + note if note else ""), 3)
        if t["state"] == "RUNNING":
            die(f"{tid} is already running (pid {t['pid']})")
        if resume and not t.get("thread"):
            die(f"{tid} has no Codex session to resume; use run")
        if resume:
            maximum = CODEX_CFG.get("resume_max_context", 150000)
            if t.get("latest_context_tokens", 0) > maximum and not force:
                die(f"{tid} context exceeds codex.resume_max_context ({maximum}); queue a fresh task "
                    "with a short summary, or use --force to resume")
            prompt = "\n\n".join([prompt, RULES.replace("No network use.", WEB_RULE) if t.get("web") else RULES,
                                    OUT[t["mode"]], "Final report: 15 lines or fewer."])
        if writes(t):
            busy = [o["id"] for o in d["tasks"].values() if o["id"] != tid and o["state"] == "RUNNING" and writes(o)
                    and (not t["files"] or not o["files"] or overlap(t["files"], o["files"]))]
            if busy:
                die(f"{tid} would edit files that running task {busy[0]} also covers (or one of them names no files)")
        t.update(state="RUNNING", pid=os.getpid(), started=now(), note="")
    kind = login_kind() if installed() else "missing"
    if kind != "chatgpt":
        why = {"missing": "Codex CLI not installed (see .claude/harness/CODEX.md)", "none": "not logged in: the owner runs ./hx codex login",
               "apikey": "Codex is logged in with an API key; refusing (subscription login only)"}.get(kind, "login state unknown")
        return finish(tid, "BLOCKED", why, 0, {}, None)
    jd = jobdir(tid)
    work, extra_env, links, nested = ROOT, {}, [], []
    dirs = job_dirs(t)
    missing = [x for x in dirs if not Path(x).exists()]
    if missing:
        return finish(tid, "FAILED", "--add-dir does not exist: " + ", ".join(missing), 0, {}, None)
    if writes(t):
        work = STATE / "wt" / tid
        if not work.exists():
            base = snapshot(tid)
            if not base:
                return finish(tid, "FAILED", "could not snapshot the working tree (git add / write-tree failed)", 0, {}, None)
            r = git(["worktree", "add", "-b", f"codex/{tid}", str(work), base])
            if r.returncode:
                return finish(tid, "FAILED", "git worktree add failed: " + r.stderr.strip()[-300:], 0, {}, None)
        # an ignored directory inside the repo (sources, deps) is absent from the worktree copy:
        # link it in so the task's relative paths still work; the bind of the real path comes from --add-dir
        for x in dirs:
            p = Path(x)
            if p.is_relative_to(ROOT):
                dst = work / p.relative_to(ROOT)
                if not dst.exists() and not dst.is_symlink():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.symlink_to(p)
                if dst.is_symlink():
                    links.append(str(p.relative_to(ROOT)))
        # nested repos before the ignored-file copy: a copied file inside one (a bug) made its dir
        # exist, so the nested worktree was skipped and the edit never reached changes.patch
        nested = nested_setup(tid, work, t.get("files") or [])
        links += nested     # outer `git add` must not record a nested repo as a gitlink
        lost = [r for r in nested_named(t.get("files") or []) if r not in nested]
        if lost:
            return finish(tid, "FAILED", "edits in nested repo " + ", ".join(lost) + " could not be captured (no snapshot worktree)", 0, {}, None)
        # git-ignored files the task text names (a brief under .superpowers/): copied in, kept out of the patch
        task_md = jd / "task.md"
        links += copy_ignored(work, ignored_refs(task_md.read_text() if task_md.exists() else prompt))
        if t.get("rust"):
            tgt = STATE / "target"
            tgt.mkdir(exist_ok=True)
            extra_env = {"CARGO_TARGET_DIR": str(tgt), "CARGO_NET_OFFLINE": "true"}
            extra_env["PATH"] = str(Path.home() / ".cargo/bin") + os.pathsep + os.environ.get("PATH", "")
            dirs += [str(tgt), str(Path.home() / ".cargo")]
    sandbox = "workspace-write" if writes(t) else "read-only"
    before = None if writes(t) else tree_mark()
    last = jd / "last.md"
    if resume:
        cmd = [*launch(), "exec", "resume", t["thread"], "-m", t["model"], *FORCE, "-c", f'sandbox_mode="{sandbox}"']
    else:
        cmd = [*launch(), "exec", "-m", t["model"], "-s", sandbox, "-C", str(work), *FORCE]
        for x in dirs:
            cmd += ["--add-dir", x]
    # Both config keys are present in the installed CLI; null/false/0 disables an override.
    for option, key, default in (("auto_compact_tokens", "model_auto_compact_token_limit", 120000),
                                 ("tool_output_tokens", "tool_output_token_limit", 2500)):
        value = CODEX_CFG.get(option, default)
        if value:
            cmd += ["-c", f"{key}={int(value)}"]
    if t.get("web"):
        cmd += ["-c", 'web_search="live"']           # the model's own web search tool; shell commands stay without network
    cmd += ["--json", "-o", str(last), "-"]
    t0 = now()
    off = [(jd / n).stat().st_size if (jd / n).exists() else 0 for n in ("events.jsonl", "stderr.log")]
    with open(jd / "events.jsonl", "a") as ev, open(jd / "stderr.log", "a") as er:
        if spend_tripped('codex:launch'):
            return finish(tid, 'PAUSED', 'spend guard tripped before launch; ./hx spend resume', 0, {}, t.get('thread'))
        last.unlink(missing_ok=True)
        p = subprocess.Popen(cmd, cwd=work, stdin=subprocess.PIPE, stdout=ev, stderr=er, text=True,
                             env=clean_env(extra_env), start_new_session=True)
        outcome, poll_problem = 'done', ''
        try:
            outcome = poll_codex(p, prompt, tid, jd / 'events.jsonl', off[0], timeout_min)
        except (KeyboardInterrupt, SystemExit) as error:
            outcome, poll_problem = 'pause', type(error).__name__
        except Exception as error:
            # A polling bug is a failure, not a spend pause.
            outcome, poll_problem = 'error', repr(error)[:200]
            # Owner 2026-12-02 (task stoppage): a bug in the poller is no reason to kill a live job; let it
            # finish within its own time limit, and stop it only when that limit passes.
            # The spend guard still pauses it (checked every 10 s).
            try:
                while p.poll() is None:
                    if now() >= t0 + int(timeout_min or 0) * 60:
                        outcome = 'timeout'
                        break
                    if spend_tripped('codex:run'):
                        outcome = 'pause'
                        break
                    try:
                        p.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                else:
                    outcome = 'done' if p.returncode == 0 else 'error'
            except (KeyboardInterrupt, SystemExit) as stop:
                outcome, poll_problem = 'pause', type(stop).__name__
        finally:
            if outcome != 'done' or p.poll() is None:
                try:
                    stop_group(p)
                except (KeyboardInterrupt, SystemExit):
                    outcome, poll_problem = 'pause', 'interrupted cleanup'
        rc = -9 if outcome == 'timeout' else p.returncode
    thread, usage, errs = t.get("thread"), {}, []
    partial_answer = ""
    latest_context = None
    for line in (jd / "events.jsonl").read_bytes()[off[0]:].decode(errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        item = e.get('item') or {}
        if isinstance(item, dict) and item.get('type') == 'agent_message':
            partial_answer = item.get('text') or partial_answer
        thread = e.get("thread_id") or e.get("session_id") or thread
        if isinstance(e.get("usage"), dict):
            value = e["usage"].get("input_tokens")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                latest_context = value
            for k, v in e["usage"].items():
                if isinstance(v, int):
                    usage[k] = usage.get(k, 0) + v
        if "rate_limits" in e:
            usage["rate_limits"] = e["rate_limits"]
        if "error" in str(e.get("type", "")) or "failed" in str(e.get("type", "")):
            errs.append(json.dumps(e)[:600])
    if outcome == 'pause' and partial_answer and not last.exists():
        last.write_text(partial_answer)
    spent = rollout_usage(thread, t0)
    if spent.get("input_tokens", 0) > usage.get("input_tokens", 0):   # covers turns that never completed
        usage.update(spent)
        usage["usage_from"] = "rollout"
    context = rollout_context(thread)
    # Only the rollout's last_token_usage is a context size; a turn's usage sums every request
    # in the turn (hundreds of thousands), so it is never used as the resume threshold input.
    if context is not None:
        usage["latest_context_tokens"] = context
    tail = (jd / "stderr.log").read_bytes()[off[1]:].decode(errors="replace")[-2000:] if rc else ""
    problem = "\n".join(errs[-3:]) + "\n" + tail
    if outcome == 'pause':
        state, note = 'PAUSED', 'spend pause' + (': ' + poll_problem if poll_problem else '') + '; release with ./hx spend resume, then explicitly resume this job'
    elif outcome == 'error':
        state, note = "FAILED", f"poll error: {poll_problem}; resume {tid} continues"
    elif rc == -9:
        state, note = "FAILED", f"timeout after {timeout_min} min; resume {tid} continues"
    elif rc == 0 and not errs and last.exists() and last.read_text().strip():
        state, note = "WAITING_FOR_REVIEW", ""
    else:
        state = classify(problem)
        note = re.sub(r"\s+", " ", problem).strip()[-400:] or f"exit {rc} without a final message"
    if before is not None:
        usage["tree_unchanged"] = before == tree_mark()
    if writes(t) and work.exists():
        git(["add", "-A", "--", ".", *[f":!{x}" for x in links]], cwd=work)
        extra, nstat = nested_patch(work, nested)
        (jd / "changes.patch").write_text(git(["diff", "--cached", "--binary", "HEAD"], cwd=work).stdout + extra)
        usage["changed"] = (git(["diff", "--cached", "--stat", "HEAD"], cwd=work).stdout.strip().splitlines()[-1:] + nstat) or ["no changes"]
        why = blocked_answer(last, usage["changed"]) if state == "WAITING_FOR_REVIEW" else ""
        if why:
            state, note = "BLOCKED", "empty patch, Codex answered: " + why
    return finish(tid, state, note, now() - t0, usage, thread, problem)


def finish(tid, state, note, secs, usage, thread, problem=""):
    with Store() as d:
        t = d["tasks"][tid]
        t.update(state=state, note=note, pid=None, secs=t.get("secs", 0) + secs)
        if thread:
            t["thread"] = thread
        if "latest_context_tokens" in usage:
            t["latest_context_tokens"] = usage["latest_context_tokens"]
        t["last_usage"] = usage
        if secs:
            d["runs"] = (d["runs"] + [{"id": tid, "at": now(), "secs": secs, "state": state, "model": t["model"],
                                       "tokens": {k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}}])[-200:]
        if state == "LIMIT_REACHED":
            ra = retry_after(problem)
            d["limit"] = {"at": now(), "until": now() + (ra if ra is not None else WAIT_UNKNOWN_S), "known": ra is not None,
                          "id": tid, "text": limit_line(problem, note)}
        elif state == "WAITING_FOR_REVIEW":
            d["limit"] = None
        out = {"id": tid, "state": state, "secs": secs, "note": note, "usage": usage,
               "result": str(jobdir(tid) / "last.md") if state in ("WAITING_FOR_REVIEW", "PAUSED") else None}
        if state == "LIMIT_REACHED":
            out["retry_at"] = stamp(d["limit"]["until"])
            out["wait_min"] = (d["limit"]["until"] - now()) // 60
        long_note = long_wait_note(d) if state == "LIMIT_REACHED" else ""
    print(json.dumps({k: v for k, v in out.items() if v not in (None, "", {})}, indent=1))
    if long_note:
        print(long_note)
    return 0 if state == "WAITING_FOR_REVIEW" else 3 if state == "LIMIT_REACHED" else SPEND_PAUSE if state == "PAUSED" else 1


def cmd_status(a):
    ver = installed()
    with Store() as d:
        sweep(d)
        counts = {}
        for t in d["tasks"].values():
            counts[t["state"]] = counts.get(t["state"], 0) + 1
        recent = [r for r in d["runs"] if r["at"] > now() - 5 * 3600]
        week = [r for r in d["runs"] if r["at"] > now() - 7 * 86400]
        lim = d.get("limit")
        res = {
            "codex": ver or "not installed", "model": MODEL, "login": login_kind() if ver else "missing",
            "api_key_in_environment": "present, withheld from Codex" if os.environ.get("OPENAI_API_KEY") else "absent",
            "queue": counts, "running": [t["id"] for t in d["tasks"].values() if t["state"] == "RUNNING"],
            "local_usage": {"note": "runs started by this tool only; the account's remaining allowance is not exposed by codex exec",
                            "last_5h": {"runs": len(recent), "minutes": sum(r["secs"] for r in recent) // 60,
                                        "tokens": sum(sum(r["tokens"].values()) for r in recent)},
                            "last_7d": {"runs": len(week), "minutes": sum(r["secs"] for r in week) // 60}},
            "limit": None if not lim else {"hit": stamp(lim["at"]), "no_launch_before": stamp(lim["until"]),
                                           "reset_time": "reported by Codex" if lim["known"] else "unknown (30 min wait)",
                                           "active": now() < lim["until"], "text": lim["text"]},
        }
    print(json.dumps(res, indent=1))


def live_session_model(max_age=6 * 3600):
    """Model of this project's most recently active main session, from ctx_guard's state/sessions records."""
    d = Path(os.environ.get("HARNESS_STATE_DIR") or ROOT / ".claude" / "harness" / "state") / "sessions"
    best = (0, "")
    try:
        for f in d.glob("*.json"):
            try:
                r = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(r, dict):
                continue
            t = r.get("time") or 0
            if r.get("model") and t > best[0] and time.time() - t < max_age:
                best = (t, str(r["model"]))
    except OSError:
        pass
    return best[1]


def session_model(given=""):
    """The main session's model: the hook's value, else the newest live session record (it follows /model),
    else the harness model mode, else the project's local setting."""
    if given:
        return given
    live = live_session_model()
    if live:
        return live
    for f in (Path(os.environ.get("HARNESS_MODE_STATE") or Path(__file__).resolve().parent / "state" / "mode.json"),
              Path(os.environ.get("HARNESS_LOCAL_SETTINGS") or ROOT / ".claude" / "settings.local.json")):
        try:
            st = json.loads(f.read_text())
            m = None if st.get("until") and time.time() >= st["until"] else st.get("model")
        except (OSError, ValueError):
            m = None
        if m:
            return m
    return ""


def cmd_longwait(a):
    """Prints the LONG CODEX WAIT line when the active limit is a long one and a task waits on it."""
    with Store() as d:
        sweep(d)
        note = long_wait_note(d)
    if note:
        print(note)
    return 0


def cmd_retry_after(a):
    """./hx verify: a Codex limit message on stdin -> seconds until it resets, or "none"."""
    ra = retry_after(sys.stdin.read(), a.ref or None)
    print("none" if ra is None else ra)
    return 0


def cmd_notice(a):
    """One line for the session-start hook: is Codex ready to take work. Prints nothing when it is switched off."""
    if CODEX_CFG.get("enabled") is False:
        return
    ver = installed()
    kind = login_kind() if ver else "missing"
    with Store() as d:
        lim = d.get("limit")
        waiting = sorted(t["id"] for t in d["tasks"].values() if t["state"] == "WAITING_FOR_REVIEW")
    if kind != "chatgpt":
        why = {"missing": "the Codex CLI is not installed", "none": "not logged in (the owner runs `./hx codex login --device-auth`)",
               "apikey": "it is logged in with an API key, which the harness refuses"}.get(kind, "its login state is unknown")
        print(f"CODEX: not available, {why}. Carry on without it; setup is in .claude/harness/CODEX.md.")
        return
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import providers
        off = providers.why("openai")
    except Exception:   # a broken switch file turns nothing off  # noqa: BLE001
        off = ""
    if off:
        print(f"CODEX: off, {off}. Do not use Codex; ./hx route skips it and uses the next model with no Fallback ask.")
        return
    if lim and now() < lim["until"]:
        print(f"CODEX: subscription limit active, no launch before {stamp(lim['until'])}. Keep queued tasks, carry on without it.")
        with Store() as d:
            note = long_wait_note(d)
        if note:
            print(note)
        return
    print(f"CODEX: available ({MODEL}, ChatGPT subscription). Slice routing, Codex included, is decided by `./hx route`. "
          "Review and debug read the live tree; implement works in a worktree copy of the tree as it is on disk, "
          "uncommitted work included, so no commit is needed first. Its answer is a claim: review the patch and run the checks yourself."
          + (f" Waiting for your review: {', '.join(waiting)}." if waiting else ""))


def cmd_add(a):
    body = Path(a.task_file).read_text() if a.task_file else sys.stdin.read()
    if not body.strip():
        die("empty task text (give --task-file or pipe it in)")
    try:
        from tool_rules import gpu_launch
        if gpu_launch(body, ROOT, CONFIG):
            body = "Local GPU commands go through ./hx gpu run -- <cmd>.\n" + body
    except Exception:
        pass
    with Store() as d:
        tid = f"cx-{d['next']:03d}"
        d["next"] += 1
        d["tasks"][tid] = dict(id=tid, mode=a.mode, title=a.title, prio=a.prio, files=[f for f in (a.files or "").split(",") if f],
                               accept=a.accept or "", scope=a.scope, milestone=a.milestone or "", write=a.write, rust=a.rust,
                               add_dirs=a.add_dir or [], web=a.web, model=a.model or MODEL, state="READY", created=now(), note="")
    (jobdir(tid) / "task.md").write_text(body)
    print(tid)
    ign = ignored_refs(body) if writes(d["tasks"][tid]) else []
    if ign:
        print(f"note: the task names git-ignored path(s) {', '.join(ign)}: the worktree lacks them, so run copies "
              f"them in (up to {IGNORED_COPY_MAX // 1048576} MB, kept out of the patch); inline anything larger",
              file=sys.stderr)
    return execute(tid, envelope(d["tasks"][tid], body), timeout_min=a.timeout) if a.run else 0


def pick(d, tid):
    if tid != "next":
        return tid
    ready = sorted((t for t in d["tasks"].values() if t["state"] in ("READY", "LIMIT_REACHED")), key=lambda t: (t["prio"], t["created"]))
    return ready[0]["id"] if ready else die("no READY task", 0)


def cmd_run(a):
    with Store() as d:
        tid = pick(d, a.id)
        t = d["tasks"].get(tid) or die(f"unknown task {tid}")
    if t.get("thread") and t["state"] in ("LIMIT_REACHED", "FAILED"):
        return execute(tid, "Continue the task from where you stopped and finish it; report as specified.", True, a.timeout, a.force)
    return execute(tid, envelope(t, (jobdir(tid) / "task.md").read_text()), False, a.timeout, a.force)


def cmd_resume(a):
    return execute(a.id, a.prompt or "Continue the task from where you stopped and finish it; report as specified.", True, a.timeout, a.force)


def cmd_list(a):
    with Store() as d:
        sweep(d)
        for t in sorted(d["tasks"].values(), key=lambda t: (t["state"] in ("COMPLETED",), t["prio"], t["created"])):
            if t["state"] == "COMPLETED" and not a.all:
                continue
            print(f"{t['id']} P{t['prio']} {t['state']:<18} {t['mode']:<9} {t['scope']} {t['title'][:60]}"
                  + (f" | {t['milestone']}" if t["milestone"] else "") + (f" | {t['note'][:70]}" if t["note"] else ""))


def task(tid):
    with Store() as d:
        sweep(d)
        return d["tasks"].get(tid) or die(f"unknown task {tid}")


def cmd_show(a):
    t = task(a.id)
    p = jobdir(a.id) / "last.md"
    print(json.dumps({k: t[k] for k in ("id", "state", "mode", "title", "files", "accept", "note", "secs", "last_usage") if t.get(k)}, indent=1))
    if p.exists():
        with p.open() as answer:
            s = answer.read(max(0, a.chars))
        print("\n".join(s.splitlines()[:15]))
        print(f"[Full answer: {p}]")


def cmd_diff(a):
    p = jobdir(a.id) / "changes.patch"
    if not p.exists() or not p.read_text():
        die(f"{a.id} has no patch")
    r = git(["apply", "--stat", str(p)]) if a.stat else None
    print(r.stdout if r else str(p))


def cmd_apply(a):
    t = task(a.id)
    p = jobdir(a.id) / "changes.patch"
    if not p.exists() or not p.read_text():
        die(f"{a.id} has no patch")
    r = git(["apply", "--check", str(p)])
    if r.returncode:
        die("patch does not apply to the main working tree (nothing changed):\n" + r.stderr.strip()[-800:], 1)
    if a.check:
        print("applies cleanly")
        return
    if t["state"] != "WAITING_FOR_REVIEW":
        die(f"{a.id} is {t['state']}, not WAITING_FOR_REVIEW")
    r = git(["apply", str(p)])
    print("applied to the working tree (not committed)" if r.returncode == 0 else r.stderr[-400:])
    return r.returncode


def cmd_close(a):
    with Store() as d:
        t = d["tasks"].get(a.id) or die(f"unknown task {a.id}")
        if t["state"] == "PAUSED" and a.cmd == "ready":
            die("PAUSED jobs require explicit resume after ./hx spend resume", SPEND_PAUSE)
        if t["state"] == "RUNNING":
            die("task is running")
        wt = STATE / "wt" / a.id
        if wt.exists():
            nested_remove(wt)
            git(["worktree", "remove", "--force", str(wt)])
            git(["branch", "-D", f"codex/{a.id}"])
        t["state"] = "FAILED" if a.failed else "COMPLETED"


def cmd_set(a):
    with Store() as d:
        t = d["tasks"].get(a.id) or die(f"unknown task {a.id}")
        if t["state"] == "PAUSED" and a.cmd == "ready":
            die("PAUSED jobs require explicit resume after ./hx spend resume", SPEND_PAUSE)
        if t["state"] == "RUNNING":
            die("task is running")
        t["state"], t["note"] = ("BLOCKED", a.text) if a.cmd == "block" else ("READY", "")


def cmd_login(a):
    if not installed():
        die("Codex CLI not installed (.claude/harness/CODEX.md)")
    cmd = [*launch(), "login", *FORCE, *(["--device-auth"] if a.device_auth else [])]
    os.execve(cmd[0], cmd, clean_env())


def main():
    if sys.argv[1:2] in (["add"], ["run"], ["resume"]):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import freeze
        freeze.guard("./hx codex " + sys.argv[1])
        try:
            import disk_guard
            disk_guard.guard("./hx codex " + sys.argv[1])
        except Exception:
            pass
        import providers
        providers.guard("codex", "./hx codex " + sys.argv[1])   # 1.0.206: the owner's manual Codex off
    ap = argparse.ArgumentParser(prog="hx codex", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    c = sub.add_parser("longwait"); c.set_defaults(fn=cmd_longwait)
    c = sub.add_parser("retry-after"); c.add_argument("--ref", type=int, default=0); c.set_defaults(fn=cmd_retry_after)
    c = sub.add_parser("notice"); c.add_argument("--model", default=""); c.set_defaults(fn=cmd_notice)
    c = sub.add_parser("login"); c.add_argument("--device-auth", action="store_true"); c.set_defaults(fn=cmd_login)
    c = sub.add_parser("add"); c.set_defaults(fn=cmd_add)
    c.add_argument("--mode", required=True, choices=("review", "plan", "implement", "debug")); c.add_argument("--title", required=True)
    c.add_argument("--prio", type=int, default=3, choices=range(1, 6)); c.add_argument("--files"); c.add_argument("--accept")
    c.add_argument("--scope", default="M", choices=("S", "M", "L")); c.add_argument("--milestone"); c.add_argument("--task-file")
    c.add_argument("--write", action="store_true"); c.add_argument("--rust", action="store_true")
    c.add_argument("--add-dir", action="append"); c.add_argument("--model"); c.add_argument("--run", action="store_true")
    c.add_argument("--timeout", type=int, default=45)
    c.add_argument("--web", action="store_true", help="give the model live web search (research tasks)")
    for name, fn in (("run", cmd_run), ("resume", cmd_resume)):
        c = sub.add_parser(name); c.add_argument("id"); c.add_argument("--timeout", type=int, default=45)
        c.add_argument("--force", action="store_true"); c.set_defaults(fn=fn)
        if name == "resume":
            c.add_argument("--prompt")
    c = sub.add_parser("list"); c.add_argument("--all", action="store_true"); c.set_defaults(fn=cmd_list)
    c = sub.add_parser("show"); c.add_argument("id"); c.add_argument("--chars", type=int, default=3000); c.set_defaults(fn=cmd_show)
    c = sub.add_parser("diff"); c.add_argument("id"); c.add_argument("--stat", action="store_true"); c.set_defaults(fn=cmd_diff)
    c = sub.add_parser("apply"); c.add_argument("id"); c.add_argument("--check", action="store_true"); c.set_defaults(fn=cmd_apply)
    c = sub.add_parser("close"); c.add_argument("id"); c.add_argument("--failed", action="store_true"); c.set_defaults(fn=cmd_close)
    c = sub.add_parser("block"); c.add_argument("id"); c.add_argument("text"); c.set_defaults(fn=cmd_set)
    c = sub.add_parser("ready"); c.add_argument("id"); c.set_defaults(fn=cmd_set)
    a = ap.parse_args()
    return a.fn(a) or 0


if __name__ == "__main__":
    sys.exit(main())
