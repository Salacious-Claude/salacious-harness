#!/usr/bin/env python3
"""Harness driver (installed by the setup-harness skill). Run as ./hx <command> from the project root.

  hx console [--session NAME] [--check]  native Windows tmux console\n  hx console update [--dry-run] [--web-only] [--no-restart]  update the Windows console
  hx status            context size and verdict, agents, Codex login and queue, idle-compaction flag, MemPalace writer lease
  hx statusline [full|min|show]  Claude Code status line of this project: min (default) is empty, full shows context,
                       quotas and park state
  hx compact           the session compacts itself: types /compact into its own tmux pane when the turn ends
  hx park-override [MIN|off|status]  owner only: let external sessions lift parks for MIN minutes (default 30)
  hx unpark --remote [--only NAME]  unpark the parked sessions of other projects while the override is active
  hx verify            self-test of the installed harness; ends with "harness verify: PASS|FAIL"
  hx tabs              one tmux tab per agent role (live feeds, no token cost); needs to run inside tmux
  hx panes             the same feeds as panes beside the current pane
  hx update            pull the harness repository and re-run its installer here when a newer version exists
  hx start [args]      tmux session for this project: Claude Code in the main tab plus the agent tabs
  hx restart [--no-update] [--dry-run]  update Claude Code, then restart this session in its tmux pane and
                       resume the same conversation (the /update command)
  hx updates [--refresh] [--apply [codex|gemini]]  Claude Code, Codex CLI and Gemini CLI: installed vs running or
                       latest (no tokens); Codex / Gemini update at session start while idle, Claude Code restarts
                       and resumes at the next self-compaction (tool_updates.py)
  hx mode              show the model mode; `hx mode opus [--for 5h | --until 18:00]` runs the main session on
                       another model for a while (the usual model's allowance is short); `hx mode normal` ends it
  hx models            per-role model, effort and fallback chain (main, planner, explorer, worker, tester);
                       `hx models set <role> --model M --effort E --fallback A,B`, `hx models fallback on|off <role|all>`
  hx route run "<request>" [--test CMD] [--apply] | status | scout "<query>" PATTERN
                       | web "<question>" URL|--search Q (Firecrawl Local page or search, read by free Flash-Lite)
                       multi-model routing across Claude, Codex and Gemini (ROUTING.md); headless driver
  hx explore "<q>"     read-only repository question for Gemini Flash (free-tier key in .env); exit 3 = use the
                       Claude explorer agent
  hx digest <file|-> "<question>"  ask Gemini Flash-Lite about a large file or stdin; exit 2 = read in parts
  hx spend status|resume|calibrate  spend measurements, owner release, suggested limits
  hx gemini-cap [PCT [--until "YYYY-MM-DD HH:MM"] | off]  owner only: show, set or clear a temporary Gemini week line
                       (default end: the week reset)
  hx gpu run [--vram N] [--eta T] [--] cmd... | status [--json]  machine-wide local GPU queue
  hx cpu run [--eta T] [--] cmd... | status [--json]  machine-wide CPU/RAM admission queue for heavy jobs
  hx disk [status [--json]] | allow-copy [--min N] | cap on|off  machine-wide disk claims and the kernel cap
  hx colab status|usage|jobs|request|allow|deny|run|stop|resume|log  manage Colab jobs (see hx colab --help)
  hx codex ...         Codex delegation queue (see .claude/harness/CODEX.md)
  hx rename NEW_NAME [--apply]  move the project to a new folder and name (dry run first; --undo)
  hx harness-bug "<title>" [--detail "<text>"] | list | close <id> --note "<text>" | status [--clear]  file, list, close or check harness bugs
  hx graph [--check]   build or refresh the graphify knowledge graph in the background (--check: report only)
  hx freeze [--reason TEXT] | status, hx unfreeze   stop (or allow again) new route and Codex work in every project
  hx selftest [args]   harness self-test (selftest.py; see hx selftest --help)
  hx release [args]    harness release helper (release.py; see hx release --help)
  hx announce "<text>" [--hold] | list | clear [ID]  send, list or clear global announcements
  hx proposer status [--json] | done ID --why TEXT | drop ID --why TEXT  proposer daemon status and open findings
  hx proposer stats [--days N] | mode [auto|manual]  proposer cost/yield stats; show or set the drive
"""
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import session_api  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(HERE))
ROLES = ['explorer', 'worker', 'tester', 'planner', 'codex']
# Feed tabs/panes: one per agent role, plus the machine-wide GPU and CPU queue tab 'queue' (owner 2026-12-16;
# it was named 'gpu' before 1.0.416, OLD_QUEUE_FEED, and cmd_tabs renames such a window).
FEEDS = ROLES + ['queue']
OLD_QUEUE_FEED = 'gpu'
GPU_FEED_SECONDS = 20
GUARD = os.path.join(HERE, 'ctx_guard.py')
WATCH = os.path.join(HERE, 'agent_watch.py')


def _median(xs):
    """Median of timing samples; verify timing checks judge it, not the max (one spike is load, not a bug)."""
    xs = sorted(xs)
    return xs[len(xs) // 2]


def _timing_budget(ms):
    """A verify timing budget scaled by host load: busy sibling sessions slow every sample, not the code under test.
    1 + load/cores, between 1x and 3x; a host where load cannot be read keeps the plain budget."""
    try:
        factor = 1 + os.getloadavg()[0] / (os.cpu_count() or 1)
    except (OSError, AttributeError):
        factor = 1
    return ms * min(3.0, max(1.0, factor))


def _host_busy():
    """Load at half the cores or more, or IO stalls (PSI io some avg10 >= 10%): timing samples measure the host."""
    try:
        if os.getloadavg()[0] >= (os.cpu_count() or 1) / 2:
            return True
    except (OSError, AttributeError):
        pass
    try:
        with open('/proc/pressure/io') as f:
            return float(f.readline().split('avg10=')[1].split()[0]) >= 10
    except (OSError, IndexError, ValueError):
        return False


def _timing_check(c, times, ms, what):
    """Median of times (ms) against the load-scaled budget. Over budget fails on a quiet host, warns on a busy one."""
    budget, median = _timing_budget(ms), _median(times)
    report = c.warn if median >= budget and _host_busy() else c.ok
    report(median < budget, '%s: median %.2f ms (max %.2f, budget %.0f)' % (what, median, max(times), budget))


CODEX = os.path.join(HERE, 'codex_delegate.py')


def config():
    try:
        return json.load(open(os.path.join(HERE, 'config.json')))
    except Exception:
        return {}


def source_tree_without_config(here=HERE):
    """True only for the harness source tree (templates/harness inside the repo that holds
    install.py) with no config.json: install.py writes that file into a project's .claude/harness,
    and the source tree never has one. An installed copy never matches, so its check stays strict."""
    parent = os.path.dirname(here)
    return (os.path.basename(here) == 'harness' and os.path.basename(parent) == 'templates'
            and os.path.isfile(os.path.join(os.path.dirname(parent), 'install.py'))
            and not os.path.exists(os.path.join(here, 'config.json')))


def _tmux_output_runner(argv, **_kwargs):
    # The harness reads stdout even when tmux exits nonzero, with no time limit.
    _, stdout, _ = session_api.raw(*argv[1:], timeout=None)
    return subprocess.CompletedProcess(argv, 0, stdout)


def tmux(*args):
    if args[:2] == ('display', '-p'):
        if len(args) == 3:
            return session_api.display(None, args[2], run=_tmux_output_runner).strip()
        if len(args) == 5 and args[2] == '-t' and args[3] is not None:
            return session_api.display(args[3], args[4], run=_tmux_output_runner).strip()
    if len(args) == 3 and args[:2] == ('list-panes', '-F'):
        return session_api.list_panes(args[2], all_sessions=False, run=_tmux_output_runner).strip()
    _, stdout, _ = session_api.raw(*args, timeout=None)
    return stdout.strip()


def watch_cmd(role):
    if role in ('queue', OLD_QUEUE_FEED):
        # Live `./hx gpu status`, then `./hx cpu status` below it in the same tab: reads the lease files,
        # nvidia-smi and /proc only, no tokens.
        hx = os.path.join(HERE, 'harness.py')
        return ("sh -c 'while :; do out=$(nice -n 19 python3 \"%s\" gpu status 2>&1); cpu=$(nice -n 19 python3 \"%s\" cpu status 2>&1); "
                "printf \"\\033[H\\033[2J\"; date +%%H:%%M:%%S; echo \"$out\"; echo; echo \"$cpu\"; sleep %d; done'"
                % (hx, hx, GPU_FEED_SECONDS))
    return "python3 '%s' %s" % (WATCH, role)


def cmd_tabs(missing=False):
    """Open a feed window per agent role that is not open yet. missing=True (`tabs --missing`, run by the
    session-start hook): only add those windows, never rename or retune the current one."""
    if not os.environ.get('TMUX'):
        print('not inside tmux; run: ./hx start')
        return 1
    have = tmux('list-windows', '-F', '#{window_name}').split('\n')
    if OLD_QUEUE_FEED in have and 'queue' not in have:
        # Owner 2026-12-16: the 'gpu' tab is now 'queue' and shows the CPU queue too; rename it and restart its loop.
        old = tmux('list-windows', '-F', '#{window_name} #{window_id}').split('\n')
        wid = next(line.split()[1] for line in old if line.split()[:1] == [OLD_QUEUE_FEED])
        tmux('rename-window', '-t', wid, 'queue')
        tmux('respawn-pane', '-k', '-t', wid, watch_cmd('queue'))
        have.append('queue')
    for r in FEEDS:
        if r in have:
            continue
        w = tmux('new-window', '-d', '-n', r, '-P', '-F', '#{window_id}', watch_cmd(r))
        tmux('set-option', '-w', '-t', w, 'automatic-rename', 'off')
    if missing:
        return 0
    tmux('rename-window', '-t', tmux('display', '-p', '#{window_id}'), 'main')
    tmux('set-option', '-w', 'automatic-rename', 'off')
    tmux('set-option', '-w', 'allow-rename', 'off')
    return 0


def cmd_panes():
    if not os.environ.get('TMUX'):
        print('not inside tmux; run: ./hx start')
        return 1
    if 'harness-agent-' in tmux('list-panes', '-F', '#{pane_title}'):
        print('agent panes already open')
        return 0
    main = tmux('display', '-p', '#{pane_id}')
    p = None
    for r in FEEDS:
        if p is None:
            p = tmux('split-window', '-h', '-d', '-l', '42%', '-t', main, '-P', '-F', '#{pane_id}', watch_cmd(r))
        else:
            p = tmux('split-window', '-v', '-d', '-t', p, '-P', '-F', '#{pane_id}', watch_cmd(r))
        tmux('select-pane', '-t', p, '-T', 'harness-agent-' + r)
    tmux('select-layout', '-t', main, 'main-vertical')
    tmux('select-pane', '-t', main)
    return 0


def session_config_dir(sid, home=None):
    """The Claude config dir (account) the recorded session lives in: the one the SessionStart hook saved,
    else the ~/.claude* folder whose projects/ holds <sid>.jsonl; '' when unknown or the default."""
    import glob
    try:
        d = open(os.path.join(HERE, 'state', 'session_config_dir')).read().strip()
        if d and os.path.isdir(d):
            return d
    except OSError:
        pass
    if sid and re.match(r'^[0-9a-fA-F-]{8,}$', sid):
        hits = glob.glob(os.path.join(home or os.path.expanduser('~'), '.claude*', 'projects', '*', sid + '.jsonl'))
        if hits:
            return hits[0].split(os.sep + 'projects' + os.sep)[0]
    if not sid:
        # A new project has no session yet: take the account with the newest transcript, never silently
        # ~/.claude (a project on 2026-11-23 ran on ~/.claude: other login, fullscreen renderer, no scrollback).
        newest = max(glob.glob(os.path.join(home or os.path.expanduser('~'), '.claude*', 'projects', '*', '*.jsonl')),
                     key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0, default='')
        if newest:
            return newest.split(os.sep + 'projects' + os.sep)[0]
    return ''


def recorded_sid():
    try:
        return open(os.path.join(HERE, 'state', 'session')).read().strip()
    except OSError:
        return ''


def pick_session(env=None, home=None, state_dir=None, root=None):
    """(sid, config_dir, reason) of the conversation `./hx start` resumes, chosen by session_pick.pick for
    root (default ROOT) with its state dir (default this harness's state/).
    Fails open: a broken pick falls back to the sid in state/session with no picked config dir."""
    env = os.environ if env is None else env
    state_dir = state_dir or os.path.join(HERE, 'state')
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import session_pick
        p = session_pick.pick(state_dir, root or ROOT, env, home or os.path.expanduser('~'))
        return p['sid'], p['config_dir'], p['reason']
    except Exception:  # noqa: BLE001 - a broken pick never blocks a start
        try:
            sid = open(os.path.join(env.get('HARNESS_STATE_DIR') or state_dir, 'session')).read().strip()
        except OSError:
            sid = ''
        return sid, None, 'recorded session' if sid else 'no earlier conversation found: starting new'


def config_dir_prefix(sid, env=None, home=None, config_dir=None):
    """'CLAUDE_CONFIG_DIR=<dir> ' when the shell lacks it and the session lives outside ~/.claude. A console
    restore types `./hx start` into a fresh shell: without this `claude --resume` looked in ~/.claude and
    said "No conversation found with session ID" (owner 2026-11-22). config_dir: the account of the
    transcript session_pick chose; when given, `claude --resume` must look there whatever the shell has."""
    import shlex
    env = os.environ if env is None else env
    if config_dir:
        current = env.get('CLAUDE_CONFIG_DIR') or os.path.join(home or os.path.expanduser('~'), '.claude')
        if os.path.realpath(config_dir) == os.path.realpath(current):
            return ''
        return 'CLAUDE_CONFIG_DIR=%s ' % shlex.quote(config_dir)
    if env.get('CLAUDE_CONFIG_DIR'):
        return ''
    d = session_config_dir(sid, home)
    if not d or os.path.realpath(d) == os.path.realpath(os.path.join(home or os.path.expanduser('~'), '.claude')):
        return ''
    return 'CLAUDE_CONFIG_DIR=%s ' % shlex.quote(d)


def ensure_harness_window(clone: str) -> str:
    """Make sure the current tmux session has a window named `harness` running Claude in the public clone.
    Returns 'exists', 'started', or the command to run by hand (`cd <clone> && ./hx start`) when tmux is not
    in use or fails. Never raises."""
    manual = 'cd %s && ./hx start' % shlex.quote(clone)
    try:
        if 'TMUX' not in os.environ:
            return manual
        rc, stdout, _ = session_api.raw('list-windows', '-F', '#{window_name}', timeout=10)
        if rc != 0:
            return manual
        if 'harness' in (stdout or '').split('\n'):
            return 'exists'
        # The window runs Claude in the clone: pick the clone's own transcript (its state, not ours).
        env = {k: v for k, v in os.environ.items() if k != 'HARNESS_STATE_DIR'}
        sid, picked_dir, reason = pick_session(env=env, state_dir=os.path.join(
            clone, '.claude', 'harness', 'state'), root=clone)
        print('harness window: picked %s (%s)' % (sid, reason) if sid else 'harness window: ' + reason,
              file=sys.stderr)
        base = config().get('claude_cmd') or 'claude'
        if 'CLAUDE_CONFIG_DIR' not in base and os.path.basename(base.split()[0]) == 'claude':
            base = config_dir_prefix(sid, config_dir=picked_dir) + base
        rc, _, _ = session_api.raw('new-window', '-d', '-n', 'harness', '-c', clone, base, timeout=10)
        if rc != 0:
            return manual
        return 'started'
    except Exception:  # noqa: BLE001 - starting the window is best effort; the caller prints the command
        return manual


def _start_harness_window():
    """cmd_start in a project: open the harness window in the public home. Nothing here may break start."""
    try:
        h = home()
        if not os.path.exists(os.path.join(h, 'PUBLIC_RELEASE')) or os.path.realpath(ROOT) == os.path.realpath(h):
            return
        res = ensure_harness_window(h)
        if res not in ('exists', 'started'):
            print(res)
    except Exception:  # noqa: BLE001
        pass


RESUME_PROMPT = ('Session restored after a crash or restart. '
                 'Continue from the injected checkpoint: carry out its Next step.')


def _resume_crash_report(state_dir, transcript):
    import fcntl
    from pathlib import Path
    import crash_recovery

    boot = crash_recovery.boot_id()
    if not boot:
        return None
    state = Path(os.environ.get('HARNESS_STATE_DIR') or state_dir)
    try:
        lock = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = crash_recovery._read_json(state / 'boot.json')
        report = crash_recovery.stored(state)
        if report and report.get('boot_id') != boot:
            report = None
        previous_boot = previous.get('boot_id')
        if not previous_boot or previous_boot == boot:
            return report

        import ctx_guard
        turn_state = ctx_guard.open_text(state / 'turn_state')
        codex_state = Path(os.environ.get('HARNESS_CODEX_STATE') or state / 'codex')
        tasks = crash_recovery._read_json(codex_state / 'queue.json').get('tasks')
        bt = crash_recovery.boot_time()
        shells = []
        try:
            sid = ctx_guard.open_text(state / 'session')
            if re.fullmatch(r'[A-Za-z0-9_-]{1,80}', sid):
                record = crash_recovery._read_json(state / 'sessions' / (sid + '.json'))
                transcript = record.get('transcript') or transcript
            turn = turn_state.split()
            at = int(turn[1]) if turn[:1] == ['busy'] and len(turn) > 1 and turn[1].isdigit() else bt
            shells = ctx_guard._live_bg_task_ids(transcript, now=at, shells_only=True)
        except Exception:
            pass
        recent_h = config().get('crash_recent_h', crash_recovery.DEFAULT_RECENT_H)

        # detect advances boot.json. Stage its inputs so SessionStart can still
        # consume the saved report and advance the real marker exactly once.
        live_runs = list(crash_recovery._live_runs(state / 'route' / 'runs'))
        with tempfile.TemporaryDirectory(prefix='.resume-crash-', dir=state) as tmp:
            scratch = Path(tmp)
            crash_recovery._write_json(scratch / 'boot.json', previous)
            if report:
                crash_recovery._write_json(scratch / 'crash_report.json', report)
            for path, _ in live_runs:
                target = scratch / path.relative_to(state)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            state_override = os.environ.pop('HARNESS_STATE_DIR', None)
            try:
                report = crash_recovery.detect(scratch, boot, turn_state, tasks, background_tasks=shells,
                                               boot_time=bt, recent_h=recent_h)
            finally:
                if state_override is not None:
                    os.environ['HARNESS_STATE_DIR'] = state_override
        if report and report.get('boot_id') == boot:
            crash_recovery._write_json(state / 'crash_report.json', report)
            ids = ({run['id'] for run in report.get('route_runs') or ()} | set(report.get('stale_runs') or ()))
            crash_recovery._interrupt([(path, data) for path, data in live_runs if path.parent.name in ids],
                                      report['interrupted_at'])
            return report
        return None
    finally:
        os.close(lock)


def resume_prep(sid, config_dir, root=None, state_dir=None):
    """Before `claude --resume <sid>`: repair the picked transcript (transcript_repair.repair, backups in
    <state>/transcript_backups) and return the continue prompt when transcript_repair.needs_continue is
    true or the current boot's crash report indicates lost work."""
    prompt, path = '', ''
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import session_pick
        import transcript_repair
        state_dir = state_dir or _state_dir()
        path = os.path.join(config_dir, 'projects', session_pick.mangle(root or ROOT), sid + '.jsonl')
        if os.path.isfile(path):
            dropped = transcript_repair.repair(path, os.path.join(state_dir, 'transcript_backups'))
            if dropped:
                print('repaired transcript %s: dropped %d line(s)' % (path, dropped), file=sys.stderr)
            if transcript_repair.needs_continue(path):
                prompt = RESUME_PROMPT
    except Exception as ex:  # noqa: BLE001 - a broken repair never blocks a start
        print('transcript repair skipped: %s' % ex, file=sys.stderr)
    if not path:
        return prompt
    try:
        import crash_recovery
        if crash_recovery.lost_work(_resume_crash_report(state_dir, path)):
            prompt = RESUME_PROMPT
    except Exception as ex:
        print('crash recovery skipped: %s' % ex, file=sys.stderr)
    return prompt


def cmd_start(args):
    if not shutil.which('tmux'):
        print('hx start needs tmux, which is not installed. Install it (Debian/Ubuntu: sudo apt install tmux) and retry.')
        return 1
    name = config().get('tmux_session') or re.sub(r'\W', '-', os.path.basename(ROOT))
    prompt = ''
    if args:   # explicit args bypass the pick
        sid, picked_dir = recorded_sid(), None
    else:
        sid, picked_dir, reason = pick_session()
        if sid:
            print('resuming %s (%s)' % (sid, reason), file=sys.stderr)
            if picked_dir:
                prompt = resume_prep(sid, picked_dir)
        else:
            print('no earlier conversation found: starting new', file=sys.stderr)
    base = config().get('claude_cmd') or 'claude'   # config.json claude_cmd: alias or env-prefixed command
    if 'CLAUDE_CONFIG_DIR' not in base and os.path.basename(base.split()[0]) == 'claude':   # an alias sets its own
        base = config_dir_prefix(sid, config_dir=picked_dir) + base
    cmd = base + ' ' + ' '.join(args) if args else (
        base + ' --resume ' + sid + (' ' + shlex.quote(prompt) if prompt else '') if sid else base)
    if os.environ.get('TMUX'):
        # Already inside tmux: open the feeds, then type the command into this pane. The shell
        # reads it once this script has exited, so an alias or env prefix works as typed.
        cmd_tabs()
        _start_harness_window()
        pane = os.environ.get('TMUX_PANE')
        if pane:
            tmux('send-keys', '-t', pane, cmd, 'Enter')
        else:
            print('agent tabs open; run: ' + cmd)
        return 0
    rc, _, _ = session_api.raw('has-session', '-t', name, timeout=None)
    fresh = bool(rc)
    if fresh:
        tmux('new-session', '-d', '-s', name, '-n', 'main', '-c', ROOT)
        tmux('set-option', '-w', '-t', name + ':main', 'automatic-rename', 'off')
        tmux('set-option', '-w', '-t', name + ':main', 'allow-rename', 'off')
        for r in FEEDS:
            w = tmux('new-window', '-d', '-t', name + ':', '-n', r, '-P', '-F', '#{window_id}', watch_cmd(r))
            tmux('set-option', '-w', '-t', w, 'automatic-rename', 'off')
    _start_harness_window()
    # A new pane reports 'tmux' (or a profile command) until its shell is up: wait for the shell
    # instead of reading once. In a session made just now the keys are sent in any case; the
    # terminal keeps them until the shell reads. On an existing session a busy pane gets no keys
    # and the attach says so (it used to skip the launch silently).
    send, note = start_decision(lambda: tmux('display', '-p', '-t', name + ':main', '#{pane_current_command}'),
                                fresh, cmd)
    if send:
        tmux('send-keys', '-t', name + ':main', cmd, 'Enter')
    if note:
        print(note, file=sys.stderr)
        os.execvp('tmux', ['tmux', 'attach', '-t', name, ';', 'select-window', '-t', name + ':main',
                           ';', 'display-message', '-d', '8000', note])
    os.execvp('tmux', ['tmux', 'attach', '-t', name])


def start_decision(read, fresh, cmd, sleep=time.sleep):
    """(send_keys, note) for the main pane. read() gives #{pane_current_command}; polls up to 5 s."""
    shells, at_shell, current = ('bash', 'zsh', 'sh', 'fish', 'dash', 'ksh'), False, ''
    for i in range(50):
        current = read()
        at_shell = current in shells
        if at_shell or (not fresh and current in ('claude', 'node')) or (fresh and i >= 39):
            break
        sleep(0.1)
    if at_shell or fresh:
        return True, ''
    if current in ('claude', 'node'):
        return False, 'hx start: Claude already runs in the main pane; not started again'
    return False, 'hx start: main pane busy (%s); Claude NOT started. Run: %s' % (current or '?', cmd)


# ---------------------------------------------------------------- model mode

def _mode_paths():
    return (os.environ.get('HARNESS_MODE_STATE') or os.path.join(HERE, 'state', 'mode.json'),
            os.environ.get('HARNESS_LOCAL_SETTINGS') or os.path.join(ROOT, '.claude', 'settings.local.json'))


def _load(path, strict=False):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2)
        f.write('\n')
    os.replace(tmp, path)


def _when(ts):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))


def mode_state():
    """The active model mode ({'model', 'since', 'until', 'prev'}) or {}."""
    st = _load(_mode_paths()[0])
    return st if st.get('model') else {}


def mode_end():
    """Put the project's local model setting back as it was and forget the mode. Returns the old state."""
    state, local = _mode_paths()
    st = mode_state()
    if st:
        cfg = _load(local)
        if cfg.get('model') == st['model']:        # leave a value somebody changed by hand since
            if st.get('prev'):
                cfg['model'] = st['prev']
            else:
                cfg.pop('model', None)
            _save(local, cfg)
    try:
        os.remove(state)
    except OSError:
        pass
    return st


def mode_line():
    """One line for a session's context: the active mode, or that it has just run out. '' when none."""
    st = mode_state()
    if not st:
        return ''
    if st.get('until') and time.time() >= st['until']:
        mode_end()
        return ('MODEL MODE ENDED (%s, set until %s): new sessions start on the usual model again. Tell the user in one '
                'line; a running session goes back with /model.' % (st['model'], _when(st['until'])))
    return ('MODEL MODE: main session on %s%s, because the allowance of the usual model is short. Spawn no agent on a '
            'model above %s: pass model "%s" when spawning planner, and no fork on the usual model. '
            'Ends with ./hx mode normal.' % (st['model'], ' until ' + _when(st['until']) if st.get('until') else '',
                                             st['model'], st['model']))


def cmd_mode(args):
    state, local = _mode_paths()
    if not args:
        st = mode_state()
        if st and st.get('until') and time.time() >= st['until']:
            print(mode_line())
        elif st:
            print('model mode: %s since %s%s' % (st['model'], _when(st['since']),
                                                  ', until ' + _when(st['until']) if st.get('until') else ', until ./hx mode normal'))
        else:
            print('model mode: normal')
        return 0
    if args[0] == 'notice':
        line = mode_line()
        if line:
            print(line)
        return 0
    if args[0] in ('normal', 'off', 'default'):
        st = mode_end()
        print('model mode: normal%s. New sessions start on the usual model; in a running session type /model.' % (
            ' (was %s)' % st['model'] if st else ''))
        return 0
    model, until, rest = args[0], 0, args[1:]
    if not re.match(r'^[A-Za-z0-9][\w.\[\]-]*$', model) or (rest and (len(rest) != 2 or rest[0] not in ('--for', '--until'))):
        print('usage: hx mode [<model> [--for 5h|90m|2d | --until HH:MM] | normal]')
        return 1
    if rest and rest[0] == '--for':
        m = re.match(r'^(\d+(?:\.\d+)?)([mhd])$', rest[1])
        if not m:
            print('hx mode: --for takes a number and m, h or d (for example 5h)')
            return 1
        until = time.time() + float(m.group(1)) * {'m': 60, 'h': 3600, 'd': 86400}[m.group(2)]
    elif rest:
        m = re.match(r'^(\d{1,2}):(\d{2})$', rest[1])
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            print('hx mode: --until takes a time of day, HH:MM')
            return 1
        now = time.localtime()
        until = time.mktime(now[:3] + (int(m.group(1)), int(m.group(2)), 0) + now[6:])
        if until <= time.time():
            until += 86400                         # that time has passed today: tomorrow
    old = mode_state()
    cfg = _load(local)
    prev = old.get('prev') if old else cfg.get('model')
    cfg['model'] = model
    _save(local, cfg)
    _save(state, {'model': model, 'since': int(time.time()), 'until': int(until), 'prev': prev})
    print('model mode: %s%s. New sessions in this project start on it; in a running session type: /model %s' % (
        model, ' until ' + _when(until) if until else '', model))
    print('Back to the usual model: ./hx mode normal')
    return 0


# ---------------------------------------------------------------- per-role models

MODEL_ROLES = ['main', 'planner', 'explorer', 'worker', 'tester']
EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']
MODEL_RANK = {'haiku': 1, 'sonnet': 2, 'opus': 3, 'fable': 4}
MODELS_USAGE = ('usage: hx models [show]\n'
                '       hx models set <role> [--model M] [--effort low|medium|high|xhigh|max|none] [--fallback A,B|none]\n'
                '       hx models fallback on|off <role ...|all>\n'
                '       hx models apply\n'
                '       hx models pitched ID\n'
                '       hx models adopted ID [--note TEXT]\n'
                '       hx models skip ID [--note TEXT]\n'
                'roles: ' + ', '.join(MODEL_ROLES))


def _models_paths():
    return (os.environ.get('HARNESS_CONFIG') or os.path.join(HERE, 'config.json'),
            os.environ.get('HARNESS_AGENTS_DIR') or os.path.join(ROOT, '.claude', 'agents'))


def _claude_model(name, role):
    """'' when NAME can run ROLE in Claude Code, else the reason it cannot."""
    if name == 'inherit':
        return '' if role != 'main' else 'main cannot inherit'
    if re.match(r'^(haiku|sonnet|opus|fable|opusplan|claude-[a-z0-9][\w.-]*)(\[1m\])?$', name):
        return ''
    return ('%s is not a Claude model: Claude Code runs only Claude models for its roles (other providers run as '
            'outside jobs, like ./hx codex)' % name)


def _rank(name):
    for k, v in MODEL_RANK.items():
        if k in (name or ''):
            return v
    return 0


def _front(path):
    """(lines, end) of an agent file: its lines and the index of the closing '---' of the frontmatter."""
    lines = open(path).read().split('\n')
    if not lines or lines[0].strip() != '---':
        raise ValueError('%s has no frontmatter' % path)
    for i in range(1, len(lines)):
        if lines[i].strip() == '---':
            return lines, i
    raise ValueError('%s: frontmatter not closed' % path)


def _front_get(path, key):
    try:
        lines, end = _front(path)
    except (OSError, ValueError):
        return None
    for ln in lines[1:end]:
        m = re.match(r'^%s:\s*(.*?)\s*$' % key, ln)
        if m:
            return m.group(1) or None
    return None


def _front_set(path, values):
    """Set or remove (value None) frontmatter keys; the rest of the file stays byte for byte. True when it changed."""
    lines, end = _front(path)
    old = '\n'.join(lines)
    for key, val in values.items():
        idx = [i for i in range(1, end) if re.match(r'^%s:' % key, lines[i])]
        if val is None:
            for i in reversed(idx):
                del lines[i]
                end -= 1
        elif idx:
            lines[idx[0]] = '%s: %s' % (key, val)
        else:
            lines.insert(end, '%s: %s' % (key, val))
            end += 1
    new = '\n'.join(lines)
    if new != old:
        with open(path, 'w') as f:
            f.write(new)
    return new != old


def models_table():
    """{'roles': {role: {model, effort, fallback}}, 'on_fallback': [roles]}; first use reads it from the files."""
    cpath, adir = _models_paths()
    tab = _load(cpath).get('models')
    if tab and tab.get('roles'):
        return tab
    local = _load(_mode_paths()[1])
    st = mode_state()
    roles = {'main': {'model': (st.get('prev') if st else local.get('model')) or None,
                      'effort': local.get('effortLevel'), 'fallback': list(local.get('fallbackModel') or [])}}
    for r in MODEL_ROLES[1:]:
        p = os.path.join(adir, r + '.md')
        roles[r] = {'model': _front_get(p, 'model'), 'effort': _front_get(p, 'effort'), 'fallback': []}
    return {'roles': roles, 'on_fallback': []}


def models_effective(tab, role):
    """(model, effort, chain left after it) that ROLE runs on now."""
    r = tab['roles'].get(role, {})
    chain = list(r.get('fallback') or [])
    if role in tab.get('on_fallback', []) and chain:
        return chain[0], r.get('effort'), chain[1:]
    return r.get('model'), r.get('effort'), chain


def models_apply(tab):
    """Write the table to config.json, the agent files and the local settings. Returns lines to print."""
    cpath, adir = _models_paths()
    cfg = _load(cpath)
    cfg['models'] = tab
    _save(cpath, cfg)
    out = []
    for role in MODEL_ROLES[1:]:
        p = os.path.join(adir, role + '.md')
        if not os.path.exists(p):
            out.append('%s: no agent file %s, skipped' % (role, p))
            continue
        model, effort, _ = models_effective(tab, role)
        if _front_set(p, {'model': model, 'effort': effort}):
            out.append('%s: %s, effort %s (agent file updated)' % (role, model or 'inherit', effort or 'default'))
    state, local = _mode_paths()
    model, effort, chain = models_effective(tab, 'main')
    lc = _load(local)
    before = json.dumps(lc, sort_keys=True)
    st = mode_state()
    if st:                                         # hx mode holds the model; the table's model returns when it ends
        st['prev'] = model
        _save(state, st)
        if model != st['model']:
            out.append('main: model mode %s is on; %s takes over at ./hx mode normal' % (st['model'], model))
    elif model:
        lc['model'] = model
    else:
        lc.pop('model', None)
    for key, val in (('effortLevel', effort), ('fallbackModel', chain or None)):
        if val:
            lc[key] = val
        else:
            lc.pop(key, None)
    if json.dumps(lc, sort_keys=True) != before:
        _save(local, lc)
        out.append('main: %s, effort %s, overload fallback %s (settings.local.json updated; a running session takes '
                   'the model with /model, the effort with /effort)' % (lc.get('model', 'default'), effort or 'default',
                                                                      ' > '.join(chain) or 'none'))
    if st:
        cap = _rank(st['model'])
        for role in MODEL_ROLES[1:]:
            m = models_effective(tab, role)[0]
            if cap and _rank(m) > cap:
                out.append('WARNING: %s is set to %s, above model mode %s; pass model "%s" when spawning it' % (
                    role, m, st['model'], st['model']))
    return out


def _live_main_model(max_age=6 * 3600):
    """Model of this project's most recently active main session (ctx_guard's state/sessions records), or ''."""
    d = os.path.join(_state_dir(), 'sessions')
    best = (0, '')
    try:
        names = os.listdir(d)
    except OSError:
        return ''
    for n in names:
        if not n.endswith('.json'):
            continue
        r = _load(os.path.join(d, n))
        t = (r.get('time') or 0) if isinstance(r, dict) else 0
        if t and r.get('model') and t > best[0] and time.time() - t < max_age:
            best = (t, str(r['model']))
    return best[1]


def models_show(tab):
    _, adir = _models_paths()
    rows = [('role', 'model', 'effort', 'fallback chain', 'now')]
    for role in MODEL_ROLES:
        r = tab['roles'].get(role, {})
        now, _, _ = models_effective(tab, role)
        note = (now or 'default') + (' (fallback)' if role in tab.get('on_fallback', []) and r.get('fallback') else '')
        if role != 'main':
            disk = _front_get(os.path.join(adir, role + '.md'), 'model')
            if disk != now:
                note += ' [agent file: %s, run ./hx models apply]' % (disk or 'inherit')
        rows.append((role, r.get('model') or 'default', r.get('effort') or 'default',
                     ' > '.join(r.get('fallback') or []) or '-', note))
    w = [max(len(x[i]) for x in rows) for i in range(4)]
    lines = ['  '.join(x[i].ljust(w[i]) for i in range(4)) + '  ' + x[4] for x in rows]
    live = _live_main_model()
    if live:
        saved = (tab['roles'].get('main') or {}).get('model') or ''
        lines.append('main session now runs on %s (seen in its transcript)' % live
                     + ('' if not saved or saved.lower() in live.lower() else
                        '; the saved main model is %s, which a restart brings back: '
                        './hx models set main --model <name> keeps the new one' % saved))
    st = mode_state()
    if st:
        lines.append('model mode %s is on: it holds the main session model until ./hx mode normal' % st['model'])
    lines.append('main fallback = Claude Code fallbackModel (overload or unavailable model only, not usage limits); '
                 'agent fallback = manual: ./hx models fallback on <role>')
    return '\n'.join(lines)


def cmd_models(args):
    if args and args[0] == 'pitched':
        if len(args) != 2 or not args[1]:
            print('usage: hx models pitched ID')
            return 2
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import route
        mid, pins = args[1], route.read_pins()
        new = pins.get('new') if isinstance(pins.get('new'), dict) else {}
        if not isinstance(pins.get('pitched'), dict):
            pins['pitched'] = {}
        pins['pitched'][mid] = time.strftime('%Y-%m-%d %H:%M', time.localtime())
        route.write_pins(pins)
        if mid not in new:
            print('hx models: warning: %s is not in pins new; recorded anyway' % mid)
        print('pitched: %s (the NEW MODEL note stops)' % mid)
        print('note: projects keep waiting for %s until ./hx models adopted %s or ./hx models skip %s' % (mid, mid, mid))
        return 0
    if args and args[0] in ('adopted', 'skip'):
        word = args[0]
        rest = args[2:]
        if len(rest) == 0:
            note = ''
        elif len(rest) == 2 and rest[0] == '--note':
            note = rest[1]
        elif len(rest) == 1 and rest[0].startswith('--note='):
            note = rest[0][len('--note='):]
        else:
            rest = None
        if len(args) < 2 or not args[1] or args[1].startswith('-') or rest is None:
            print('usage: hx models %s ID [--note TEXT]' % word)
            return 2
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import route
        mid, pins = args[1], route.read_pins()
        how = 'adopted' if word == 'adopted' else 'skipped'
        now = time.strftime('%Y-%m-%d %H:%M', time.localtime())
        if not isinstance(pins.get('decided'), dict):
            pins['decided'] = {}
        pins['decided'][mid] = {'how': how, 'at': now, 'note': note}
        if not isinstance(pins.get('pitched'), dict):
            pins['pitched'] = {}
        if mid not in pins['pitched']:
            pins['pitched'][mid] = now
        route.write_pins(pins)
        print('%s: %s (recorded in pins decided)' % (how, mid))
        if (os.path.isfile(os.path.join(ROOT, 'install.py'))
                and os.path.isfile(os.path.join(ROOT, 'templates', 'harness', 'harness.py'))):
            inbox = os.path.join(ROOT, 'docs', 'inbox')
            tid = None
            if os.path.isdir(inbox):
                for name in sorted(os.listdir(inbox)):
                    if not name.endswith('.md'):
                        continue
                    try:
                        t = _read_ticket(os.path.join(inbox, name))
                    except (OSError, ValueError):
                        continue
                    if t.get('status') == 'open' and t.get('incident') == 'model:' + mid:
                        tid = name[:-3]
                        break
            if tid:
                rc = cmd_harness_bug(['close', tid, '--note', how + ': ' + note])
                print('%s ticket %s for model:%s (rc %s)' % ('closed' if rc == 0 else 'could not close', tid, mid, rc))
            else:
                print('no open ticket for incident model:%s' % mid)
        return 0
    tab = models_table()
    if not args or args == ['show']:
        print(models_show(tab))
        return 0
    if args == ['apply']:
        print('\n'.join(models_apply(tab)) or 'hx models: files already match the table')
        return 0
    if args[0] == 'fallback' and len(args) >= 3 and args[1] in ('on', 'off'):
        roles = MODEL_ROLES if args[2:] == ['all'] else args[2:]
        bad = [r for r in roles if r not in MODEL_ROLES]
        if bad:
            print('hx models: unknown role %s\n%s' % (', '.join(bad), MODELS_USAGE))
            return 1
        on = set(tab.get('on_fallback', []))
        for r in roles:
            if args[1] == 'off':
                on.discard(r)
            elif tab['roles'].get(r, {}).get('fallback'):
                on.add(r)
            elif args[2:] != ['all']:
                print('hx models: %s has no fallback chain; set one with ./hx models set %s --fallback A,B' % (r, r))
                return 1
        tab['on_fallback'] = [r for r in MODEL_ROLES if r in on]
        out = models_apply(tab)
        print('\n'.join(out + [models_show(tab)]))
        return 0
    if args[0] == 'set' and len(args) >= 4 and args[1] in MODEL_ROLES and len(args[2:]) % 2 == 0:
        role, r = args[1], dict(tab['roles'].get(args[1], {}))
        for flag, val in zip(args[2::2], args[3::2]):
            if flag == '--model':
                why = _claude_model(val, role)
                if why:
                    print('hx models: ' + why)
                    return 1
                r['model'] = None if val == 'inherit' else val
            elif flag == '--effort':
                if val not in EFFORTS + ['none']:
                    print('hx models: effort is one of %s or none' % ', '.join(EFFORTS))
                    return 1
                r['effort'] = None if val == 'none' else val
            elif flag == '--fallback':
                chain = [] if val == 'none' else [x for x in val.split(',') if x]
                for x in chain:
                    why = _claude_model(x, role)
                    if why or x == 'inherit':
                        print('hx models: fallback ' + (why or 'cannot be inherit'))
                        return 1
                r['fallback'] = chain
            else:
                print(MODELS_USAGE)
                return 1
        tab['roles'][role] = r
        if not r.get('fallback'):
            tab['on_fallback'] = [x for x in tab.get('on_fallback', []) if x != role]
        out = models_apply(tab)
        print('\n'.join(out + [models_show(tab)]))
        return 0
    print(MODELS_USAGE)
    return 1


# ---------------------------------------------------------------- explorer on Gemini (free-tier key)

# The one user-level key file (route_run.USER_ENV), read when the project's .env has no such key.
USER_ENV = os.path.expanduser('~/.claude/harness.env')


def _dotenv(name, files=None):
    """NAME from the environment, the project's git-ignored .env, then USER_ENV; '' when absent. Never printed."""
    if os.environ.get(name):
        return os.environ[name]
    for path in files or (os.path.join(ROOT, '.env'), USER_ENV):
        try:
            for ln in open(path):
                m = re.match(r'^\s*(?:export\s+)?%s\s*=\s*["\']?([^"\'\s#]+)' % re.escape(name), ln)
                if m:
                    return m.group(1)
        except OSError:
            pass
    return ''


def _route():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import route
    return route


def _gemini_setup(key, state_dir):
    """Own GEMINI_CLI_HOME, settings.json, child env (GOOGLE_API_KEY removed) and usage.json path under state_dir."""
    home = os.path.join(state_dir, 'gemini')          # own CLI home: never the user's ~/.gemini login
    os.makedirs(home, exist_ok=True)
    sp = os.path.join(home, '.gemini', 'settings.json')  # GEMINI_CLI_HOME is the user home; the CLI reads <home>/.gemini/
    if not os.path.exists(sp):
        _save(sp, {'security': {'auth': {'selectedType': 'gemini-api-key'}}, 'privacy': {'usageStatisticsEnabled': False}})
    env = dict(os.environ, GEMINI_API_KEY=key, GEMINI_CLI_HOME=home,
               GEMINI_CLI_TRUST_WORKSPACE="true")  # headless needs trust, else plan mode drops to default
    env.pop('GOOGLE_API_KEY', None)
    usage = os.path.join(home, 'usage.json')  # read by the console's Gemini meters
    return home, env, usage


def _gemini_count(usage, model, limited=False, requests=1, label='hx explore'):
    try:
        _route().gemini_log(usage, model, limited, requests=requests)
    except Exception as ex:  # a broken counter must never block the answer
        print('%s: usage not recorded: %r' % (label, ex), file=sys.stderr)


def _free_lane_off():
    """./hx provider off gemini_free (owner 2026-12-03): digest and explore make no Gemini call."""
    try:
        import providers
        return providers.free_lane_off()
    except Exception:  # noqa: BLE001 - a broken switch turns nothing off
        return False


def cmd_explore(args):
    """Read-only repository question for Gemini Flash. Exit 0 answer, 2 not set up, 3 quota/limit (use the Claude explorer)."""
    g = config().get('gemini', {})
    model, key_name = g.get('explore_model', 'gemini-3.8-flash'), g.get('key_env', 'GEMINI_FREE_API_KEY')
    chain = [model] + list(g.get('explore_fallback', []))   # free-tier daily quotas are per model
    if args[:1] == ['--model'] and len(args) > 2:
        chain, args = [args[1]], args[2:]
    if not args:
        print('usage: hx explore [--model M] "<question>"   (read-only: Gemini plan mode, no shell, no writes)')
        return 1
    if _free_lane_off():
        print('hx explore: the free lane is turned off (./hx provider on gemini_free); use the Claude explorer agent')
        return 2
    exe, key = shutil.which('gemini') or os.path.expanduser('~/.local/bin/gemini'), _dotenv(key_name)
    if not os.path.exists(exe) or not key:
        print('hx explore: not set up (%s); use the Claude explorer agent' % (
            'gemini CLI missing' if not os.path.exists(exe) else '%s not in the environment or .env' % key_name))
        return 2
    _, env, usage = _gemini_setup(key, os.path.join(HERE, 'state'))
    prompt = (' '.join(args) + '\n\nYou locate things in this repository. Answer with file paths and line numbers and '
              'a short verdict, 15 lines at most; no file dumps. Never read private design documents, .env or credential files.')

    def count(model, limited=False, requests=1):
        _gemini_count(usage, model, limited, requests=requests, label='hx explore')
    for model in chain:
        try:
            r = subprocess.run([exe, '-m', model, '--approval-mode', 'plan', '-o', 'json', '-p', prompt], cwd=ROOT,
                               env=env, capture_output=True, text=True, timeout=int(g.get('timeout', 300)),
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            count(model)
            print('hx explore: timed out (%s); use the Claude explorer agent' % model)
            return 3
        try:
            out = json.loads(r.stdout[r.stdout.index('{'):])
            text = out.get('response') or ''
        except ValueError:
            out, text = {}, ''
        try:   # each tool step is one API request; the CLI reports them per model
            per_model = {k: int(v['api']['totalRequests']) for k, v in out['stats']['models'].items()}
        except (KeyError, TypeError, ValueError, AttributeError):
            per_model = {}
        for other, n in per_model.items():
            if other != model and n:
                count(other, requests=n)
        if r.returncode == 0 and text:                   # success; stderr may still log a retried 429
            count(model, requests=per_model.get(model, 1))
            print(text.strip())
            return 0
        err = (r.stderr or '') + (r.stdout or '')
        m = re.findall(r'[^\n]*(?:exhausted your daily quota|RESOURCE_EXHAUSTED|429|quota|rate.?limit)[^\n]*', err, re.I)
        count(model, limited=bool(m), requests=per_model.get(model, 1))
        if not m:
            print('hx explore: failed (%s, exit %d): %s' % (model, r.returncode, err.strip().replace(key, '***')[-400:]))
            return 2
        print('hx explore: %s free-tier limit: %s' % (model, m[0].strip().replace(key, '***')[:200]), file=sys.stderr)
    print('hx explore: Gemini free-tier limit on %s; use the Claude explorer agent' % ', '.join(chain))
    return 3


DIGEST_RULE = ("Answer in 15 lines or fewer. Cite line numbers as L<n>. "
               "Quote at most one short line per finding. Say 'not in the input' when the answer is not there.")


def cmd_digest(args):
    """Ask Gemini Flash-Lite (free-tier key) about a large file or stdin. Exit 0 answer, 1 usage, 2 read in parts."""
    path = args[0] if args else ''
    question = ' '.join(args[1:]).strip()
    if not path or not question:
        print('usage: hx digest <file|-> "<question>"')
        return 1
    g = config().get('gemini', {})
    model = g.get('digest_model') or 'gemini-3.5-flash-lite'
    key_name = g.get('key_env') or 'GEMINI_FREE_API_KEY'
    key = _dotenv(key_name)

    def mask(s):
        return s.replace(key, '***') if key else s

    def fail(reason):
        msg = ' '.join(mask(str(reason)).splitlines()).strip()
        print('hx digest: %s; read it in parts with grep/tail' % msg)
        return 2

    if _free_lane_off():
        return fail('the free lane is turned off (./hx provider on gemini_free)')
    exe = shutil.which('gemini') or os.path.expanduser('~/.local/bin/gemini')
    if not os.path.exists(exe):
        return fail('gemini CLI not on PATH')
    if not key:
        return fail('%s not in the environment or .env' % key_name)
    rt = _route()
    if path != '-':
        if rt.is_secret_path(path):
            return fail('secret path refused (%s)' % path)
        if not os.path.isfile(path):
            return fail('file not found (%s)' % path)
    max_bytes = int(g.get('digest_max_bytes', 800000))
    if path == '-':
        text = sys.stdin.read()
    else:
        try:
            fsize = os.path.getsize(path)
            if fsize > max_bytes:
                return fail('input exceeds %d bytes (%d)' % (max_bytes, fsize))
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                text = f.read()
        except OSError as ex:
            return fail('cannot read %s (%s)' % (path, ex))
    encoded_size = len(text.encode('utf-8'))
    if encoded_size > max_bytes:
        return fail('input exceeds %d bytes (%d)' % (max_bytes, encoded_size))
    if rt.has_secret_text(text):
        return fail('input contains a secret')
    state = _state_dir()
    usage_info = rt.gemini_usage(state, limits=g.get('daily_limits'))
    for entry in usage_info.get('models', []):
        if entry.get('model') == model and entry.get('limit') is not None and entry.get('used', 0) >= entry['limit']:
            return fail('daily limit reached for %s (%d/%d)' % (model, entry['used'], entry['limit']))
    _, env, usage = _gemini_setup(key, state)
    empty_cwd = os.path.join(state, 'digest_cwd')
    os.makedirs(empty_cwd, exist_ok=True)
    numbered = '\n'.join('%d: %s' % (i, ln) for i, ln in enumerate(text.splitlines(), 1))
    prompt = '%s\n\n%s\n\n%s\n' % (question, DIGEST_RULE, numbered)
    argv = [exe, '-m', model, '--approval-mode', 'plan', '-o', 'json',
            '-p', 'Answer the request given on standard input.']
    try:
        r = subprocess.run(argv, input=prompt, cwd=empty_cwd, env=env,
                           capture_output=True, text=True, timeout=int(g.get('timeout', 300)))
    except subprocess.TimeoutExpired:
        _gemini_count(usage, model, label='hx digest')
        return fail('timed out (%s)' % model)
    except OSError as ex:
        _gemini_count(usage, model, label='hx digest')
        return fail('failed to start gemini (%s)' % ex)
    try:
        out = json.loads(r.stdout[r.stdout.index('{'):])
        resp = out.get('response') if isinstance(out, dict) else ''
        answer = resp if isinstance(resp, str) else ''
    except ValueError:
        out, answer = {}, ''
    try:
        per_model = {k: int(v['api']['totalRequests']) for k, v in out['stats']['models'].items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        per_model = {}
    for other, n in per_model.items():
        if other != model and n:
            _gemini_count(usage, other, requests=n, label='hx digest')
    if r.returncode == 0 and answer.strip():
        _gemini_count(usage, model, requests=per_model.get(model, 1), label='hx digest')
        print(mask(answer.strip()))
        return 0
    err = (r.stderr or '') + (r.stdout or '')
    m = re.findall(r'[^\n]*(?:exhausted your daily quota|RESOURCE_EXHAUSTED|429|quota|rate.?limit|\blimit\b)[^\n]*',
                   err, re.I)
    if m:
        _gemini_count(usage, model, limited=True, requests=per_model.get(model, 1), label='hx digest')
        return fail('%s limit: %s' % (model, m[0].strip()[:200]))
    _gemini_count(usage, model, limited=False, requests=per_model.get(model, 1), label='hx digest')
    if r.returncode == 0:
        return fail('empty or invalid JSON response (%s)' % model)
    detail = err.strip()[-400:]
    return fail('failed (%s, exit %d)%s' % (model, r.returncode, ': ' + detail if detail else ''))


def cmd_status():
    subprocess.run([sys.executable, GUARD, 'status'])
    cmd_mode([])
    try:
        sys.path.insert(0, HERE)
        import freeze
        d = freeze.state()
        if d:
            print('harness freeze: ' + freeze.line(d) + ' (route run and codex add/run/resume refused)')
    except Exception as ex:
        print('freeze: status error: %r' % ex)
    try:
        import disk_guard
        disk_line = disk_guard.line(disk_guard.check(config=config(), root=ROOT))
        try:
            disk_line += ', ' + _disk_status_summary()
        except Exception as ex:
            disk_line += ', disk cap: status error: %r' % ex
        print('disk: ' + disk_line)
    except Exception as ex:
        print('disk: status error: %r' % ex)
    try:
        gpu = _gpu_status()
        used = gpu['memory_used_mib']
        memory = 'unknown' if used is None else f'{used} MiB'
        print(f"gpu: holders {len(gpu['holders'])}, queued {len(gpu['queue'])}, "
              f"external pids {len(gpu['external_pids'])}, memory used {memory}")
    except Exception as ex:
        print('gpu: status error: %r' % ex)
    try:
        import web_route
        if os.path.exists(web_route.LOG):
            calls, results = web_route.month_count()
            print('firecrawl search: %d calls, %d results this month (no cap)' % (calls, results))
    except ImportError:
        pass   # web route not installed: no line
    except Exception as ex:
        print('firecrawl: status error: %r' % ex)
    if shutil.which('colab'):
        try:
            import colab
            import colab_job
            colab_job.sweep(root=ROOT)
            sample = colab.usage(root=ROOT)
            balance, rate = sample['balance'], sample['rate']
            balance = 'unknown' if balance is None else f'{balance:g} CU'
            rate = 'unknown' if rate is None else f'{rate:g} CU/hr'
            running = sum(job['status'] == 'running' for job in colab.jobs(ROOT).values())
            tripped = 'yes' if colab.tripped(ROOT) else 'no'
            note = '' if sample['signed_in'] else f', {colab.NOT_SET_UP}'
            print(f'colab: balance {balance}, rate {rate}, running {running}, tripped {tripped}{note}')
        except Exception as ex:
            print('colab: status error: %r' % ex)
    try:
        import crash_recovery
        report = crash_recovery.stored(os.path.join(HERE, 'state'))
        if report:
            print('crash: ' + crash_recovery.note(report, '').replace('\n', '; '))
    except Exception as ex:
        print('crash: status error: %r' % ex)
    try:
        import providers
        print('providers: ' + providers.line())
    except Exception as ex:
        print('providers: status error: %r' % ex)
    try:
        cmd_spend(['status'], summary=True)
    except Exception as ex:  # a broken spend guard must not hide the rest of the status
        print('spend: status error: %r' % ex)
    try:   # MemPalace writer lease (prints nothing when MemPalace is not in use)
        r = subprocess.run([sys.executable, os.path.join(HERE, 'mempalace_lease.py'), 'status'],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            print(line)
    except Exception as ex:
        print('mempalace: status error: %r' % ex)
    agents = os.path.join(ROOT, '.claude', 'agents')
    print('agents: ' + ', '.join(r for r in ROLES[:4] if os.path.exists(os.path.join(agents, r + '.md'))))
    if config().get('codex', {}).get('enabled', True):
        r = subprocess.run([sys.executable, CODEX, 'status'], capture_output=True, text=True)
        print('codex: ' + ' '.join((r.stdout or r.stderr).split())[:300])
    else:
        print('codex: disabled in config.json')
    return 0


def cmd_colab(args):
    import colab
    return colab.main(args)


CALLER_CWD = None      # the directory ./hx was called from; main() moves to ROOT


def _to_caller_cwd(args):
    """bug 20261216-155948: 'cpu run' / 'gpu run' run the job in the caller's directory, so a
    relative command (cd tools/train && ../../hx cpu run -- .venv/bin/python x.py) finds its files."""
    if args and args[0] == 'run' and CALLER_CWD and os.path.isdir(CALLER_CWD):
        os.chdir(CALLER_CWD)


def cmd_gpu(args):
    import gpu_lease
    _to_caller_cwd(args)
    return gpu_lease.main(args)


def cmd_cpu(args):
    import cpu_lease
    _to_caller_cwd(args)
    return cpu_lease.main(args)


DISK_USAGE = 'usage: hx disk [status [--json]] | allow-copy [--min N] | cap on|off'


def _disk_gib(value):
    return 'unknown' if value is None else '%.1f GiB' % (value / 1024 ** 3)


def _disk_cap_text(cap, event=None, frsize=None):
    """Cap state in words: off / applied N GiB reserve / partial ... / unavailable: <reason> / failed: <reason>."""
    live = str((event or {}).get('status') or '')
    if live.startswith(('unavailable', 'error')):
        return live
    text, failure = str(cap.get('status') or 'off'), cap.get('failure')
    if failure:
        if not text.startswith('failed'):
            text = 'failed: %s' % failure.get('error')
        retry = cap.get('retry_in_s')
        return text + ('' if retry is None else ' (sudo not retried for %d s)' % retry)
    if text == 'applied':
        blocks = cap.get('reserved_blocks')
        if isinstance(blocks, int) and frsize:
            return 'applied %.1f GiB reserve' % (blocks * frsize / 1024 ** 3)
    return text


def disk_report(cfg, directory=None, statvfs=os.statvfs, run=subprocess.run, clock=time.time, env=None,
                mountinfo=None):
    """One `./hx disk` event (reap claims, apply the cap when it is on), then the drives, claims and cap state."""
    import disk_cap, disk_guard, disk_ledger
    env = os.environ if env is None else env
    directory = disk_ledger.disk_dir() if directory is None else str(directory)
    ledger = disk_ledger.Ledger(directory, cfg, statvfs=statvfs, clock=clock)
    cache = {'host_mount': disk_ledger._read_json(os.path.join(directory, 'cap.json')).get('host_mount')}
    host = disk_guard.resolve_host_mount(ledger.config, cache, env, run)
    event = disk_cap.on_event('disk', cfg, ROOT, ledger=ledger, host_mount=host, statvfs=statvfs, run=run,
                              clock=clock, env=env, mountinfo=mountinfo)
    listed = ledger.status()
    claims = listed['claims']
    names = ['/'] + ([host] if host else [])
    names += sorted(name for name in listed['drives'] if name not in names)
    drives = []
    for name in names:
        try:
            free = ledger._free_ext4() if name == '/' else ledger._free(name)
        except OSError:
            free = None
        if name == '/' and host:   # WSL ext4: the claims whose destination is inside the vhdx
            claimed = sum(c.get('bytes') or 0 for c in claims if c.get('via') == 'wsl')
        else:
            claimed = sum(c.get('bytes') or 0 for c in claims if c.get('drive') == name)
        drives.append(dict(drive=name, free=free, claimed=claimed,
                           effective_free=None if free is None else free - claimed))
    cap = disk_cap.status(directory, clock)
    try:
        frsize = statvfs('/').f_frsize
    except OSError:
        frsize = None
    return dict(dir=directory, drives=drives, claims=claims, cap=dict(cap, text=_disk_cap_text(cap, event, frsize)),
                event=event.get('status'))


def cmd_disk(args, directory=None, statvfs=os.statvfs, run=subprocess.run, clock=time.time, env=None,
             state_dir=None, cfg=None, mountinfo=None):
    """./hx disk [status [--json]] | allow-copy [--min N] | cap on|off (the last two are owner-only)."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import disk_cap, disk_ledger, disk_preflight
    args = list(args)
    sub = args.pop(0) if args else 'status'
    if sub == 'status' and all(a == '--json' for a in args):
        report = disk_report(config() if cfg is None else cfg, directory, statvfs, run, clock, env, mountinfo)
        if args:
            print(json.dumps(report, indent=1, sort_keys=True))
            return 0
        for d in report['drives']:
            print('drive %s: free %s, claimed %s, effective free %s' % (
                d['drive'], _disk_gib(d['free']), _disk_gib(d['claimed']), _disk_gib(d['effective_free'])))
        for claim in report['claims']:
            pid = claim.get('pid')
            print('claim %s: %s, %s, project %s, cmd %s' % (
                claim.get('id'), 'pending' if pid is None else 'pid %s' % pid, _disk_gib(claim.get('bytes') or 0),
                claim.get('project'), claim.get('cmd')))
        if not report['claims']:
            print('claims: none')
        print('disk cap: ' + report['cap']['text'])
        return 0
    if sub == 'allow-copy' and (not args or (len(args) == 2 and args[0] == '--min')):
        try:
            minutes = int(args[1]) if args else disk_preflight.ALLOW_DEFAULT_MIN
        except ValueError:
            minutes = 0
        if minutes >= 1:
            marker = disk_preflight.allow_copy(_state_dir() if state_dir is None else state_dir, minutes,
                                               now=clock())
            print('disk allow-copy: the next refused bulk copy of this project may pass once, within %d min '
                  '(until %s)' % (marker['minutes'], time.strftime('%H:%M:%S', time.localtime(marker['until']))))
            return 0
    if sub == 'cap' and args in (['on'], ['off']):
        result = disk_cap.set_enabled(args[0] == 'on', disk_ledger.disk_dir() if directory is None else directory,
                                      statvfs=statvfs, run=run, clock=clock)
        if args[0] == 'on':
            print('disk cap: on (machine-wide config.json; the next disk event applies the reserve)')
            return 0
        print('disk cap: ' + str(result.get('status')) +
              (' (baseline reserve restored)' if result.get('restored') else ''))
        return 1 if result.get('failure') else 0
    print(DISK_USAGE, file=sys.stderr)
    return 2


def _disk_status_summary(directory=None, statvfs=os.statvfs, clock=time.time):
    """`disk cap: ..., claims: ...` for the disk: line of ./hx status. Read-only: no reap, no command."""
    import disk_cap, disk_ledger
    directory = disk_ledger.disk_dir() if directory is None else str(directory)
    cap = disk_cap.status(directory, clock)
    try:
        frsize = statvfs('/').f_frsize
    except OSError:
        frsize = None
    claims = disk_ledger._read_json(os.path.join(directory, 'claims.json')).get('claims') or []
    claims = [c for c in claims if isinstance(c, dict)]
    total = sum(c.get('bytes') or 0 for c in claims)
    return 'disk cap: %s, claims: %s' % (
        _disk_cap_text(cap, None, frsize), '%d (%s)' % (len(claims), _disk_gib(total)) if claims else 'none')


def _gpu_status(env=None):
    result = subprocess.run([sys.executable, os.path.join(HERE, 'harness.py'), 'gpu', 'status', '--json'],
                            env=env, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def _gemini_line(default):
    """provider_week.gemini_line(default), or default when the module is missing or broken."""
    try:
        import provider_week
        return provider_week.gemini_line(default)
    except Exception:
        return default


GEMINI_CAP_USAGE = 'usage: hx gemini-cap [PCT [--until "YYYY-MM-DD HH:MM"] | off]   (PCT 1..100, --until in the future)'


def _gemini_cap_until(provider_week, reading, now):
    """Default expiry: the reset time of the Gemini week reading, or now + 7 days when it is missing or past."""
    resets = provider_week._parse_ts(reading.get('resets')) if reading else None
    return resets if resets is not None and resets > now else now + 7 * 86400


def cmd_gemini_cap(args):
    """hx gemini-cap [PCT [--until T] | off]: the owner's temporary Gemini week line."""
    import spend_guard as sg
    guard = sg._guard()
    now = time.time()
    try:
        import provider_week
        cap = provider_week.read_cap(now)
    except Exception as exc:
        if args:
            print('gemini-cap: provider_week is not available: %s' % exc)
            return 1
        cap = None
    if not args:
        print('gemini-cap: line %g%%' % _gemini_line(guard.config['week_percent']))
        print('override: %g%% until %s' % (cap['percent'], _local_minute(cap['until'])) if cap else 'override: none set')
        reading = guard.gemini_week()
        print('gemini/week=%g%% (resets %s)' % (reading['used'], reading.get('resets') or 'unknown')
              if reading else 'gemini/week=no reading')
        return 0
    try:
        if args == ['off']:
            provider_week.clear_cap()
            print('gemini-cap: override cleared; line %g%%' % _gemini_line(guard.config['week_percent']))
            return 0
        percent = float(args[0]) if re.fullmatch(r'[0-9]+(\.[0-9]+)?', args[0]) else 0
        until = None
        if len(args) == 3 and args[1] == '--until':
            try:
                until = datetime.strptime(args[2], '%Y-%m-%d %H:%M').timestamp()    # local time
            except (ValueError, OverflowError, OSError):
                until = 0
        if not 1 <= percent <= 100 or len(args) not in (1, 3) or (len(args) == 3 and not (until and until > now)):
            print(GEMINI_CAP_USAGE)
            return 1
        if until is None:
            until = _gemini_cap_until(provider_week, guard.gemini_week(), now)
        provider_week.write_cap(int(percent) if percent.is_integer() else percent, until)
    except OSError as exc:
        print('gemini-cap: cannot change the override file: %s' % exc)
        return 1
    print('gemini-cap: line %g%% until %s' % (percent, _local_minute(until)))
    return 0


def _local_minute(epoch):
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))
    except (ValueError, OverflowError, OSError):    # a hand-written expiry beyond the calendar
        return 'epoch %g' % epoch


def cmd_spend(args, summary=False):
    import spend_guard as sg
    guard = sg._guard()
    command = args[0] if args else 'status'
    if command == 'status':
        result = sg.status(guard)
        latch = result['latch']
        age = result['scan_age']
        print('spend: %s; %s; scan age %s; watcher %s' % (
            'PAUSED' if guard.tripped() else result['status'],
            latch.get('reason', result['reason']),
            'unknown' if age is None else '%.1fs' % age,
            'alive' if result['watcher'] else 'stopped'))
        rates = []
        for kind in ('claude', 'codex'):
            for window, (warn, trip) in result['thresholds'][kind].items():
                rates.append('%s/%ss=%g (warn %s trip %s)' % (
                    kind, window, result['numbers'].get(kind + '_' + window, 0), warn, trip))
        print(('spend: ' if summary else '') + '; '.join(rates))
        gw = result.get('gemini_week')
        prefix = 'spend: ' if summary else ''
        if isinstance(gw, dict) and gw.get('used') is not None:
            week_line = _gemini_line(result['thresholds'].get('week_percent', 90))
            suffix = '; Neon writes paused' if gw.get('high') else ''
            print('%sgemini/week=%g%% (line %g%%)%s' % (prefix, gw['used'], week_line, suffix))
        else:
            print(prefix + 'gemini/week=no reading')
        try:
            sys.path.insert(0, HERE)
            import week_notice
            n = week_notice.notice(guard, cfg=guard.config)
            if n:
                print(prefix + week_notice.text(n))
        except Exception:
            pass
        if not summary:
            print(sg.waste_line(guard))     # owner 2026-11-30, 1.0.250 audit item 1: report only, no cap
        return 0
    if command == 'resume':
        import getpass
        guard.resume(getpass.getuser())
        queue = sg._json(guard.root / '.claude/harness/state/codex/queue.json')
        paused = [str(ident) for ident, task in queue.get('tasks', {}).items() if task.get('state') == 'PAUSED']
        print('spend: released by owner; no Codex jobs restarted.')
        print('PAUSED jobs: ' + (', '.join(paused) if paused else 'none') +
              '; each needs ./hx codex resume ID')
        return 0
    if command == 'calibrate':
        sg.calibrate(guard)
        return 0
    print('usage: ./hx spend status|resume|calibrate')
    return 1


# ---------------------------------------------------------------- verify

class Check:
    def __init__(self):
        self.fails, self.warns, self.passes = 0, 0, 0
        self.failed = []

    def ok(self, cond, what):
        if cond:
            self.passes += 1
            print('PASS ' + what)
        else:
            self.fails += 1
            self.failed.append(what)
            print('FAIL ' + what)
        return cond

    def warn(self, cond, what):
        if cond:
            self.passes += 1
            print('PASS ' + what)
        else:
            self.warns += 1
            print('WARN ' + what)


def frontmatter(path):
    try:
        text = open(path).read()
    except OSError:
        return None
    m = re.match(r'---\n(.*?)\n---\n', text, re.S)
    if not m:
        return None
    return dict((k.strip(), v.strip()) for k, v in (l.split(':', 1) for l in m.group(1).split('\n') if ':' in l))


def hook(mode, payload, env=None):
    # bug 1.0.75: a test hook never reaches the caller's tmux pane (its stop hooks flagged it "waiting")
    e = dict(os.environ, TMUX_PANE='')
    e.update(env or {})
    r = subprocess.run([sys.executable, GUARD, mode], input=json.dumps(payload), capture_output=True, text=True,
                       timeout=20, env=e)
    return r.returncode, r.stdout, r.stderr


def fake_transcript(path, tokens, work, when, call=None):
    """A transcript the guard can read: one assistant turn with a usage block and, optionally, an edit
    (or the given tool_use dict)."""
    content = [{'type': 'text', 'text': 'x'}]
    if work:
        content.append(call or {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'src/example.txt'}})
    line = {'type': 'assistant', 'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(when)) + '.000Z',
            'message': {'usage': {'input_tokens': tokens, 'cache_creation_input_tokens': 0,
                                  'cache_read_input_tokens': 0}, 'content': content}}
    open(path, 'w').write(json.dumps(line, separators=(',', ':')) + '\n')


def verify_spend_gates(c):
    """Isolated gate group: no real transcripts, quotas, hooks or notifications."""
    import contextlib
    import io
    from pathlib import Path
    from concurrent.futures import ThreadPoolExecutor
    from unittest import mock
    import spend_guard as sg
    import ctx_guard as ctx
    with tempfile.TemporaryDirectory(prefix='harness-gates-') as tmp:
        root = Path(tmp)
        (root / 'tree space').mkdir()
        (root / 'small').write_text('x')
        with open(root / 'big', 'wb') as f:
            f.truncate(2 * 1024 * 1024 + 1)
        now = [10000.0]
        def fresh(label):
            return sg.Guard(root / label, config={'usage_cache': '', 'alert_methods': []},
                            transcripts=root / 'transcripts', clock=lambda: now[0])
        def payload(name, ident, data=None):
            return {'tool_name': name, 'tool_use_id': ident, 'tool_input': data or {},
                    'session_id': 'gates', 'cwd': tmp}
        cases = [
            ('find .', True), ('find "tree space" | tail -n 30', False),
            ('rg pattern .', True), ('rg pattern small', False),
            ('rg pattern . -m 3', False), ('rg pattern . --max-count=3', False),
            ('grep -r x . -c', False), ('grep -r x .', True),
            ('ls -laR "tree space"', True), ('du "tree space"', True), ('du -a', True), ('ls --recursive .', True),
            ('cat "tree space"/*', True), ('cat small', False),
            ('find .; echo "| head"', True), ('find . | tail -f', True),
            ('echo head; find .', True), ('find . | wc -l', False),
            ("rg -g '*.py' pattern", True),
            ('find . | head small', True), ('find . | tail -n +2', True),
            ('find . | head -n -1', True), ('find . | head -n 0', False),
            ('rg x . -m 0', True), ('find . -c', True),
            ('find . | head; rg x .', True), ('find . -name head', True),
            ('bash -c "find ."', True), ('bash -c "find . | head -n 2"', False),
        ]
        for command, expected in cases:
            c.ok(sg.uncapped_tree(command, tmp) == expected, 'spend shell: ' + command)
        for name, data, expected in [
            ('Read', {'file_path': 'big'}, True),
            ('Read', {'file_path': 'big', 'offset': 5}, True),
            ('Read', {'file_path': 'big', 'limit': 10}, False),
            ('Read', {'file_path': 'small'}, False),
            ('mcp__x__Workflow', {}, True),
            ('mcp__x__ctx_execute', {'command': 'find .'}, True),
            ('ctx_execute', {'code': 'find . | head -n 2'}, False),
        ]:
            c.ok(bool(sg.gate_reason(payload(name, 'x', data), root)) == expected,
                 'spend static gate: ' + name + ' ' + str(data))
        g = fresh('agents')
        for n in range(5):
            reason = sg.gate_event(g, 'pre', payload('Task' if n == 1 else 'mcp__x__Agent', str(n)))
            c.ok(bool(reason) == (n == 4), 'spend live agent reservation %d' % (n + 1))
        c.ok('live agents' in sg.gate_event(g, 'pre', payload('Agent', '4')), 'spend retry retains ask')
        c.ok(not sg.gate_event(g, 'pre', dict(payload('Agent', 'other'), session_id='second')),
             'spend live agents counted per session')
        now[0] += 121
        c.ok(not sg.gate_event(g, 'pre', payload('Agent', '5')), 'spend sixth spawn in 10 minutes allowed')
        c.ok('spawns' in sg.gate_event(g, 'pre', payload('Agent', '6')), 'spend seventh spawn after stale reservations')
        c.ok(not sg.gate_event(g, 'pre', dict(payload('Agent', 'other2'), session_id='second')),
             'spend spawns counted per session')
        now[0] += 601
        c.ok(not sg.gate_event(g, 'pre', payload('Agent', '7')), 'spend spawn window expires')
        g = sg.Guard(root / 'gatecfg', config={'usage_cache': '', 'alert_methods': [],
                                                'gates': {'live_agents': 1, 'web_60s': 1}},
                     transcripts=root / 'transcripts', clock=lambda: now[0])
        sg.gate_event(g, 'pre', payload('Agent', 'a'))
        c.ok('live agents' in sg.gate_event(g, 'pre', payload('Agent', 'b')), 'spend gate limits read from config')
        sg.gate_event(g, 'pre', payload('WebFetch', 'w1'))
        c.ok(bool(sg.gate_event(g, 'pre', payload('WebFetch', 'w2'))), 'spend web gate limit read from config')
        g = fresh('web')
        for n in range(5):
            c.ok(bool(sg.gate_event(g, 'pre', payload('mcp__x__WebSearch', str(n)))) == (n == 4),
                 'spend project web reservation %d' % (n + 1))
        now[0] += 61
        c.ok(not sg.gate_event(g, 'pre', payload('WebFetch', 'later')), 'spend web window expires')
        g = fresh('concurrent')
        with ThreadPoolExecutor(max_workers=6) as pool:
            reasons = list(pool.map(lambda n: sg.gate_event(g, 'pre', payload('Agent', str(n))), range(6)))
        c.ok(sum(bool(r) for r in reasons) == 2, 'spend concurrent spawn reservations serialized')
        g = fresh('lifecycle')
        sg.gate_event(g, 'pre', payload('Agent', 'spawn'))
        sg.gate_event(g, 'tool', payload('Agent', 'spawn'))
        with g._transaction() as state:
            c.ok(not state['gates']['agents'], 'spend synchronous completion releases agent')
        sg.gate_event(g, 'agentstart', dict(payload('', 'start'), agent_id='child'))
        sg.gate_event(g, 'agentstop', dict(payload('', 'stop'), agent_id='child'))
        with g._transaction() as state:
            c.ok(not state['gates']['agents'], 'spend explicit stop releases agent')
        sg.gate_event(g, 'pre', payload('Agent', 'background', {'run_in_background': True}))
        sg.gate_event(g, 'tool', dict(payload('Agent', 'background', {'run_in_background': True}),
                                     tool_response={'agentId': 'background-child'}))
        with g._transaction() as state:
            c.ok(len(state['gates']['agents']) == 1, 'spend background result retains one live agent')
        now[0] += 1801
        sg.gate_event(g, 'agentstop', dict(payload('', 'stop'), agent_id='missing'))
        with g._transaction() as state:
            c.ok(not state['gates']['agents'], 'spend stale live lease reconciled')
        g = fresh('transcripts')
        g.transcripts.mkdir()
        events = [{'type': 'assistant', 'timestamp': now[0], 'sessionId': 'gates', 'message': {'content': [
            {'type': 'tool_use', 'id': 'w%d' % n, 'name': 'WebSearch'} for n in range(5)]}}]
        (g.transcripts / 'main.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n')
        g.check('test')
        c.ok('web calls' in sg.gate_event(g, 'pre', payload('WebSearch', 'w4')),
             'spend current transcript call excluded from prior count')
        state_dir = root / 'hook-state'
        state_dir.mkdir()
        g = fresh('hooks')
        def run(mode, name='Read', data=None, result=None):
            output = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(sg, '_default', g))
                stack.enter_context(mock.patch.object(sg, 'start_watcher'))
                stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', mode]))
                stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload(name, mode + name, data)))))
                stack.enter_context(mock.patch.object(ctx, 'inspect', return_value=(150000, 1)))
                stack.enter_context(mock.patch.object(ctx, 'set_turn'))
                # The real record would land in this project's state/sessions as a fake 'gates' session.
                stack.enter_context(mock.patch.object(ctx, 'write_session_record'))
                # The Stop case would write 'no transcript_path ... session gates' into the real compact.log.
                stack.enter_context(mock.patch.object(ctx, 'clog'))
                stack.enter_context(mock.patch.object(ctx, 'codex_long_wait', return_value=('', 0)))
                # A live CPU overload (other projects busy) would add a 'CPU OVERLOAD' note and renice real processes.
                stack.enter_context(mock.patch.object(ctx, 'cpu_overload_note', return_value=''))
                for attr in ('COMPACT_REQ', 'COMPACT_CONTINUE', 'DEFERRED', 'NOTES_SAID', 'PARKED'):
                    stack.enter_context(mock.patch.object(ctx, attr, str(state_dir / attr)))
                if result:
                    stack.enter_context(mock.patch.object(sg, 'check', return_value=result))
                stack.enter_context(contextlib.redirect_stdout(output))
                rc = ctx.main()
            return rc, json.loads(output.getvalue()) if output.getvalue() else {}
        c.ok(run('pre')[1] == {}, 'spend allow emits no competing context output')
        out = run('pre', 'Workflow')[1]
        c.ok(out['hookSpecificOutput']['permissionDecision'] == 'ask', 'spend ask hook payload')
        # Force a new zone notice without touching a real session marker.
        with mock.patch.object(ctx.os.path, 'join', wraps=ctx.os.path.join) as join:
            original_join = join._mock_wraps
            join.side_effect = lambda *parts: str(root / 'zone') if parts[-1] == 'harness_ctx_zone_gates' else original_join(*parts)
            out = run('tool', result={'status': 'warn', 'reason': 'fixture'})[1]
            again = run('tool', result={'status': 'warn', 'reason': 'fixture'})[1]
        note = out['hookSpecificOutput']['additionalContext']
        c.ok('SPEND WARNING' in note and ctx.zone_note(150000) in note, 'spend warning merged with zone output')
        c.ok('SPEND WARNING' not in again.get('hookSpecificOutput', {}).get('additionalContext', ''),
             'second spend warning suppressed')
        # bug 1.0.33: a continue prompt typed as a compaction ends is dropped; it is confirmed and retyped
        turn_file = root / 'turn_state'
        turn_file.write_text('idle 0\n')
        sent = []
        def keys(cmd, **kw):
            sent.append(cmd[-1])
            if cmd[-1] == 'Enter' and sent.count('Enter') == 2:
                turn_file.write_text('busy 1\n')       # the second typing is taken by the prompt hook
            return subprocess.CompletedProcess(cmd, 0, '', '')
        with mock.patch.object(ctx, 'TURN_STATE', str(turn_file)), mock.patch.object(ctx, 'clog'), \
                mock.patch.object(ctx, 'pane_real', return_value=True), \
                mock.patch.object(ctx, 'pane_screen', return_value=''), \
                mock.patch.object(ctx, 'input_draft', return_value=(True, '')), \
                mock.patch('subprocess.run', side_effect=keys), mock.patch('time.sleep'), \
                mock.patch.object(sg, 'tripped', return_value=False), \
                mock.patch.dict(os.environ, HARNESS_CONFIRM_WAIT='0'):
            got = ctx._type_loop('%1', 'go on', 'continue prompt', time.time() + 30, 30, '', confirm=True)
        c.ok(got and sent.count('go on') == 2 and sent.count('Enter') == 2,
             'a dropped continue prompt is typed again until the prompt hook confirms it (%s)' % sent)
        # bug 1.0.34: every /compact is checked to finish (SessionStart writes idle), else typed again
        turn_file.write_text('busy 1\n')
        # Acme 2026-12-18: with time.sleep mocked, a turn_state mtime that reads as newer than the typing
        # (WSL clock skew) made the wait loop spin for HARNESS_HELPER_MAX (6 h); date it back and cap the helper.
        os.utime(turn_file, (time.time() - 60, time.time() - 60))
        typed = []
        def typer(pane, text, what, **kw):
            typed.append((text, kw.get('confirm')))
            if len(typed) == 2:
                turn_file.write_text('idle 2\n')       # the second compaction finishes
                ctx.write_epoch(ctx.COMPACT_DONE)
            return True
        with mock.patch.object(ctx, 'TURN_STATE', str(turn_file)), mock.patch.object(ctx, 'clog'), \
                mock.patch.object(ctx, 'COMPACT_CONTINUE', str(root / 'compact_continue')), \
                mock.patch.object(ctx, 'type_when_idle', side_effect=typer), mock.patch('time.sleep'), \
                mock.patch.object(ctx, 'give_up'), \
                mock.patch.dict(os.environ, HARNESS_COMPACT_DONE_WAIT='0', HARNESS_HELPER_MAX='0'):   # give_up mocked: a failing run must not alert the live session
            rc = ctx.send_compact('%1')
        c.ok(rc == 0 and typed == [('/compact ', True)] * 2,
             'a /compact that never finishes is typed again, each one confirmed (%s)' % typed)
        with mock.patch.object(sg, 'gate_event', side_effect=ValueError('fixture')):
            c.ok(run('stop')[1].get('decision') == 'block', 'spend broken gate state preserves checkpoint Stop gate')
        c.ok(run('stop')[1].get('decision') == 'block', 'spend ok preserves checkpoint Stop gate')
        g.trip('fixture', {}, 'test')
        for name in ('Read', 'Bash', 'Workflow', 'mcp__x__Agent', 'Unknown'):
            out = run('pre', name)[1]['hookSpecificOutput']
            c.ok(out['permissionDecision'] == 'deny' and './hx spend resume' in out['permissionDecisionReason'],
                 'spend trip denies ' + name)
        (state_dir / 'COMPACT_REQ').write_text('%fixture')
        out = run('stop')[1]
        c.ok('decision' not in out and './hx spend resume' in out.get('systemMessage', '') and
             not (state_dir / 'COMPACT_REQ').exists(), 'spend trip Stop reports pause and cancels compaction')
        c.ok('SPEND PAUSED' in run('start')[1].get('systemMessage', ''), 'spend trip beats startup continuation')
        wd = root / 'waste-route'
        (wd / 'runs').mkdir(parents=True)
        recs = [{'event': 'attempt', 'run': 'r1', 'slice': 's1', 'attempt': 1, 'ts': 5000, 'status': 'done',
                 'route_reason': 'table', 'tokens': {'fresh': 100, 'out': 10, 'cached': 0}},
                {'event': 'attempt', 'run': 'r1', 'slice': 's2', 'attempt': 1, 'ts': 5000, 'status': 'retry',
                 'route_reason': 'table', 'tokens': {'fresh': 7, 'out': 0, 'cached': 0}}]
        (wd / 'route_log.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in recs))
        w = sg._route_waste(wd, 0, 10000)
        c.ok(w['failed'] == 7 and w['fallback'] == 0, 'spend waste: a done attempt is kept, not failed (%r)' % w)
        g = fresh('latency')
        g.transcripts.mkdir(exist_ok=True)
        for n in range(200):
            (g.transcripts / ('%d.jsonl' % n)).write_text('')
        g.check('warmup')
        elapsed = []
        for n in range(20):
            started = time.perf_counter()
            run('pre', 'Read')
            elapsed.append(1000 * (time.perf_counter() - started))
        # Median, not max: one scheduler spike under ordinary load must not fail verify (Acme
        # 20261201-083602); a real slow path still moves the median.
        _timing_check(c, elapsed, 50, 'spend warm PreToolUse with 200 transcripts')

    print('spend gates verify: %s (%d passes, %d failures)' % ('PASS' if not c.fails else 'FAIL', c.passes, c.fails))
    return 1 if c.fails else 0


def verify_codex_thrift(c):
    """Exercise exec with a local fake CLI and synthetic rollout telemetry only."""
    import contextlib
    import io
    from pathlib import Path
    from types import SimpleNamespace
    from unittest import mock
    import codex_delegate as cd
    with tempfile.TemporaryDirectory(prefix='harness-thrift-') as tmp:
        root = Path(tmp)
        fake = root / 'fake-codex'
        capture = root / 'capture.json'
        fake.write_text('#!' + sys.executable + '\n' +
                        'import json,sys,pathlib\n' +
                        'pathlib.Path(' + repr(str(capture)) + ').write_text(json.dumps([sys.argv[1:],sys.stdin.read()]))\n' +
                        'pathlib.Path(sys.argv[sys.argv.index("-o")+1]).write_text("done")\n' +
                        'print(json.dumps({"thread_id":"fake-thread"}))\n' +
                        'print(json.dumps({"type":"turn.completed","usage":{"input_tokens":123}}))\n')
        fake.chmod(0o755)
        rollout = root / 'rollout.jsonl'
        def token(total, last):
            return json.dumps({'payload': {'type': 'token_count', 'info': {
                'total_token_usage': {'input_tokens': total},
                'last_token_usage': {'input_tokens': last}}}}) + '\n'
        rollout.write_text(token(900000, 170000) + token(950000, 140000))
        with contextlib.ExitStack() as stack:
            for name, value in [('ROOT', root), ('STATE', root / 'queue'), ('BIN', str(fake)),
                                ('CODEX_CFG', {})]:
                stack.enter_context(mock.patch.object(cd, name, value))
            for name, value in [('launch', [str(fake)]), ('installed', True), ('login_kind', 'chatgpt'),
                                ('spend_tripped', False), ('spend_register', None), ('tree_mark', 'same'),
                                ('rollout_path', rollout), ('rollout_usage', {'input_tokens': 950000})]:
                stack.enter_context(mock.patch.object(cd, name, return_value=value))
            def seed(context=None, state='READY', thread=None):
                t = dict(id='j', state=state, mode='review', title='fixture', model='fake',
                         files=[], accept='', thread=thread, secs=0, add_dirs=[])
                if context is not None:
                    t['latest_context_tokens'] = context
                with cd.Store() as d:
                    d['tasks']['j'] = t
                    d['limit'] = None
                cd.jobdir('j').joinpath('task.md').write_text('fixture')
                return t
            def quiet(call):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    try:
                        rc = call()
                    except SystemExit as exc:
                        rc = exc.code
                return rc, out.getvalue()
            def run(resume=False, force=False):
                return quiet(lambda: cd.execute('j', 'continue' if resume else cd.envelope(t, 'fixture'),
                                                resume=resume, force=force))
            t = seed()
            c.ok(run()[0] == 0, 'codex thrift fresh fake exec')
            argv, prompt = json.loads(capture.read_text())
            for text in ('Batch related commands', 'targeted probes', 'Cap every command',
                         'never cat logs or large files', 'Leave full test suites', '15 lines or fewer'):
                c.ok(text in prompt, 'codex thrift envelope: ' + text)
            def overrides(argv, compact=120000, output=2500):
                return all(argv[i-1] == '-c' for i, arg in enumerate(argv)
                           if arg in (f'model_auto_compact_token_limit={compact}', f'tool_output_token_limit={output}')) and \
                       f'model_auto_compact_token_limit={compact}' in argv and f'tool_output_token_limit={output}' in argv
            c.ok(overrides(argv) and argv[0] == 'exec' and argv[1] != 'resume', 'codex thrift fresh argv defaults')
            with cd.Store() as d:
                saved = d['tasks']['j']
                c.ok(saved['latest_context_tokens'] == 140000 and saved['last_usage']['input_tokens'] == 950000,
                     'codex thrift latest rollout context separate from cumulative usage')
            for context in (149999, 150000, 150001, None):
                t = seed(context, 'FAILED', 'fake-thread')
                capture.unlink(missing_ok=True)
                rc, message = run(True)
                allowed = context is None or context <= 150000
                c.ok((rc == 0) == allowed and capture.exists() == allowed,
                     'codex thrift resume threshold ' + str(context))
                if not allowed:
                    c.ok('fresh task' in message and 'short summary' in message,
                         'codex thrift refusal suggests fresh summary')
            t = seed(150001, 'FAILED', 'fake-thread')
            a = SimpleNamespace(id='j', timeout=1, force=False)
            c.ok(quiet(lambda: cd.cmd_run(a))[0] == 2, 'codex thrift implicit run resume refused')
            with cd.Store() as d:
                c.ok(d['tasks']['j']['state'] == 'FAILED', 'codex thrift refusal preserves state')
            c.ok(run(True, True)[0] == 0, 'codex thrift force overrides context')
            argv, prompt = json.loads(capture.read_text())
            c.ok(argv[:3] == ['exec', 'resume', 'fake-thread'] and overrides(argv), 'codex thrift resume argv defaults')
            c.ok('Batch related commands' in prompt and '15 lines or fewer' in prompt, 'codex thrift resume standing rules')
            t = seed(150001, 'FAILED', 'fake-thread')
            capture.unlink(missing_ok=True)
            with mock.patch.object(cd, 'spend_tripped', return_value=True):
                c.ok(run(True, True)[0] == 4 and not capture.exists(),
                     'codex thrift spend latch beats force and context without launch')
            t = seed(150000, 'FAILED', 'fake-thread')
            c.ok(quiet(lambda: cd.cmd_run(a))[0] == 0, 'codex thrift implicit resume at threshold allowed')
            t = seed(101, 'FAILED', 'fake-thread')
            with mock.patch.object(cd, 'CODEX_CFG', {'resume_max_context': 100}):
                c.ok(run(True)[0] == 2, 'codex thrift configurable context threshold')
            t = seed()
            with mock.patch.object(cd, 'CODEX_CFG', {'auto_compact_tokens': 42, 'tool_output_tokens': 43}):
                c.ok(run()[0] == 0 and overrides(json.loads(capture.read_text())[0], 42, 43),
                     'codex thrift configurable exec overrides')
            t = seed()
            with mock.patch.object(cd, 'CODEX_CFG', {'auto_compact_tokens': None, 'tool_output_tokens': 0}):
                run()
                c.ok(not any('token_limit=' in arg for arg in json.loads(capture.read_text())[0]),
                     'codex thrift overrides can be disabled')
            for answer in ('\n'.join('answer-%d' % i for i in range(100)), 'x' * 100000):
                cd.jobdir('j').joinpath('last.md').write_text(answer)
                ceiling = 5000 if '\n' in answer else 80
                _, shown = quiet(lambda: cd.cmd_show(SimpleNamespace(id='j', chars=ceiling)))
                _, end = json.JSONDecoder().raw_decode(shown)
                report = shown[end:].lstrip('\n').splitlines()
                c.ok(len(report[:-1]) <= 15 and len('\n'.join(report[:-1])) <= ceiling and
                     (len(report[:-1]) == 15 if '\n' in answer else len(report[0]) == ceiling) and
                     report[-1] == '[Full answer: %s]' % (cd.jobdir('j') / 'last.md'),
                     'codex thrift show bounds ' + ('multiline' if '\n' in answer else 'huge line'))
            rollout.write_text(token(1000000, 0))
            c.ok(cd.rollout_context('fake-thread') == 0, 'codex thrift zero context retained')
            rollout.write_text('{bad json}\n' + json.dumps({'payload': {'type': 'token_count', 'info': {
                'total_token_usage': {'input_tokens': 999999}}}}) + '\n')
            c.ok(cd.rollout_context('fake-thread') is None, 'codex thrift legacy rollout has no context')
            t = seed()
            with mock.patch.object(cd, 'rollout_path', return_value=None):
                run()
            with cd.Store() as d:
                c.ok('latest_context_tokens' not in d['tasks']['j'],
                     'codex thrift turn usage is never taken as context (no rollout, resume allowed)')
    print('codex thrift verify: %s (%d passes, %d failures)' % ('PASS' if not c.fails else 'FAIL', c.passes, c.fails))
    return 1 if c.fails else 0


def verify_spend_codex(c):
    """Fake CLI processes and rollouts only; never launch Codex."""
    import contextlib
    import io
    import signal
    from pathlib import Path
    from unittest import mock
    import codex_delegate as cd
    import spend_guard as sg
    real_popen = subprocess.Popen
    with tempfile.TemporaryDirectory(prefix='harness-codex-') as tmp:
        root = Path(tmp)
        guard = sg.Guard(root, config={'usage_cache': '', 'job_input': 100,
                                      'alert_methods': []}, transcripts=root / 'transcripts')
        state = root / 'queue'
        with mock.patch.object(cd, 'STATE', state), mock.patch.object(sg, '_default', guard), \
             mock.patch.object(cd, 'BIN', str(root / 'no-real-codex')):
            def task():
                with cd.Store() as d:
                    d['tasks']['j'] = dict(id='j', state='READY', mode='review', model='fake',
                                           files=[], thread=None, secs=0, add_dirs=[])
            task()
            events = root / 'events'
            events.write_text('')
            def fake_process(script):
                return real_popen([sys.executable, '-c', script], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True, text=True)
            # A pipe that never reads must not prevent polling or timeout cleanup.
            p = fake_process('import time; time.sleep(60)')
            try:
                result = cd.poll_codex(p, 'x' * 2000000, 'j', events, 0, .002)
                c.ok(result == 'timeout', 'spend codex blocked stdin respects timeout')
            finally:
                cd.stop_group(p)
            c.ok(p.returncode is not None, 'spend codex timeout reaps leader')
            # Missing rollout does not hide the durable latch, including an early trip.
            guard.trip('early', {}, 'fixture')
            p = fake_process('import time; time.sleep(60)')
            try:
                c.ok(cd.poll_codex(p, 'x', 'j', events, 0, 1) == 'pause',
                     'spend codex early latch with missing rollout')
            finally:
                cd.stop_group(p)
            guard.resume('fixture')
            rollout = root / 'rollout.jsonl'
            def tokens(n):
                return {'timestamp': __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(), 'type': 'event_msg', 'payload': {
                    'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': n}}}}
            rollout.write_text(json.dumps(tokens(101)) + '\n')
            events.write_text(json.dumps({'thread_id': 'fake-thread'}) + '\n')
            p = fake_process('import time; time.sleep(60)')
            try:
                with mock.patch.object(cd, 'rollout_path', return_value=rollout):
                    c.ok(cd.poll_codex(p, 'x', 'j', events, 0, 1) == 'pause',
                         'spend codex incremental rollout job backstop')
            finally:
                cd.stop_group(p)
            with cd.Store() as d:
                c.ok(d['tasks']['j']['thread'] == 'fake-thread', 'spend codex persists live thread')
            def refused(call, code=4):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        call()
                    except SystemExit as exc:
                        return exc.code == code
                return False
            with mock.patch.object(cd.subprocess, 'Popen') as launch:
                c.ok(refused(lambda: cd.execute('j', 'x', force=True)), 'spend codex tripped launch refused despite force')
                c.ok(not launch.called, 'spend codex refusal never launches subprocess')
            guard.resume('fixture')
            with cd.Store() as d:
                d['tasks']['j']['state'] = 'PAUSED'
            c.ok(refused(lambda: cd.execute('j', 'x')), 'spend codex paused run requires explicit resume')
            from types import SimpleNamespace
            c.ok(refused(lambda: cd.cmd_set(SimpleNamespace(id='j', cmd='ready'))),
                 'spend codex ready cannot restart paused job')
            with cd.Store() as d:
                cd.sweep(d)
                c.ok(d['tasks']['j']['state'] == 'PAUSED', 'spend codex sweep preserves pause')
            # Full execute lifecycle, with a fake CLI writing events and a partial answer.
            task()
            jd = cd.jobdir('j')
            wt = state / 'wt' / 'j'
            wt.mkdir(parents=True)
            (wt / 'edit.txt').write_text('retained edit')
            with cd.Store() as d:
                d['tasks']['j']['mode'] = 'implement'
            def cli(*args, **kwargs):
                return real_popen([sys.executable, '-c',
                    'import json,time; print(json.dumps({"thread_id":"fake-thread"}), flush=True); '
                    'print(json.dumps({"item":{"type":"agent_message","text":"partial answer"}}), flush=True); '
                    'time.sleep(60)'], **kwargs)
            checks = [0]
            def trip_after_launch(source):
                # bug 20261202-122049: tripping on the 4th poll (0.3 s) raced the fake CLI's start under
                # load (no thread or answer yet, a flaky FAIL); trip once its output is on disk (cap: 30 s of polls)
                checks[0] += 1
                ev = jd / 'events.jsonl'
                seen = ev.exists() and 'partial answer' in ev.read_text(errors='replace')
                return {'status': 'trip' if (checks[0] >= 4 and seen) or checks[0] >= 300 else 'ok'}
            with mock.patch.object(cd, 'installed', return_value=True), \
                 mock.patch.object(cd, 'login_kind', return_value='chatgpt'), \
                 mock.patch.object(cd, 'git', return_value=SimpleNamespace(stdout='fake patch', returncode=0)), \
                 mock.patch.object(cd, 'now', return_value=int(time.time()) - 2), \
                 mock.patch.object(cd, 'POLL_SECONDS', .1), \
                 mock.patch.object(cd, 'rollout_path', return_value=rollout), \
                 mock.patch.object(cd.subprocess, 'Popen', side_effect=cli), \
                 mock.patch.object(sg, 'check', side_effect=trip_after_launch), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = cd.execute('j', 'fake task')
            with cd.Store() as d:
                t = d['tasks']['j']
                c.ok(rc == 4 and t['state'] == 'PAUSED' and t['thread'] == 'fake-thread',
                     'spend codex execute pause exit and retained session')
                c.ok(t['last_usage'].get('input_tokens') == 101 and (jd / 'last.md').read_text() == 'partial answer',
                     'spend codex partial usage and answer retained')
            c.ok((jd / 'changes.patch').read_text() == 'fake patch' and (wt / 'edit.txt').read_text() == 'retained edit',
                 'spend codex pause retains worktree and captures patch')
            with mock.patch.object(cd, 'installed', return_value=False), contextlib.redirect_stdout(io.StringIO()):
                c.ok(cd.execute('j', 'continue', resume=True) == 1,
                     'spend codex explicit resume reaches ordinary launch checks after release')
                c.ok(cd.finish('j', 'FAILED', 'timeout fixture', 0, {}, None) == 1,
                     'spend codex timeout exit remains one')
                c.ok(cd.finish('j', 'LIMIT_REACHED', 'usage limit', 0, {}, None) == 3,
                     'spend codex subscription exit remains three')
            # Aggregate accounting includes multiple registered jobs.
            other = root / 'other.jsonl'
            other.write_text(json.dumps(tokens(80)) + '\n')
            guard.resume('fixture')
            guard.config['codex'] = {'120': [None, 50]}
            event = tokens(30)
            event['timestamp'] = time.time()
            other.write_text(json.dumps(event) + '\n')
            third = root / 'third.jsonl'
            third.write_text(json.dumps(event) + '\n')
            guard.register_rollout('other', other)
            guard.register_rollout('third', third)
            aggregate = guard.check('fixture')
            c.ok(aggregate['status'] == 'trip' and aggregate['numbers']['codex_120'] == 60,
                 'spend codex aggregate two individually below-threshold jobs trip')
            main = root / 'main'
            linked = root / 'linked'
            gitdir = main / '.git' / 'worktrees' / 'linked'
            gitdir.mkdir(parents=True)
            linked.mkdir()
            (linked / '.git').write_text('gitdir: ' + str(gitdir))
            (gitdir / 'commondir').write_text('../..')
            with mock.patch.dict(os.environ, {'HARNESS_SPEND_ROOT': str(linked)}):
                c.ok(sg._root() == main, 'spend codex linked worktree uses canonical project state')
            # A leader exiting on TERM must not leave a TERM-resistant descendant.
            childpid = root / 'childpid'
            script = ('import os,signal,time; child=os.fork(); '
                      'signal.signal(signal.SIGTERM, signal.SIG_IGN) if child == 0 else None; '
                      f'open({str(childpid)!r},"w").write(str(child)) if child else None; time.sleep(60)')
            p = fake_process(script)
            try:
                deadline = time.monotonic() + 3
                # open() creates the file before write() fills it: wait for the digits.
                while time.monotonic() < deadline and not (
                        childpid.exists() and childpid.read_text().strip()):
                    time.sleep(.01)
                child = int(childpid.read_text())
                time.sleep(.05)
                cd.stop_group(p)
                time.sleep(.05)
                proc = Path('/proc') / str(child) / 'stat'
                c.ok(not proc.exists() or proc.read_text().split()[2] == 'Z',
                     'spend codex kills TERM-resistant descendant after leader exits')
            finally:
                if p.poll() is None:
                    cd.stop_group(p)
            fake = mock.Mock(pid=99999999)
            fake.wait.side_effect = [KeyboardInterrupt(), 0]
            with mock.patch.object(cd.os, 'killpg') as kill:
                try:
                    cd.stop_group(fake)
                except KeyboardInterrupt:
                    pass
                c.ok(kill.call_args_list[-1].args[1] == signal.SIGKILL and fake.wait.call_count == 2,
                     'spend codex interrupted cleanup still kills and reaps')
    print('spend codex verify: %s (%d passes, %d failures)' % ('PASS' if not c.fails else 'FAIL', c.passes, c.fails))
    return 1 if c.fails else 0


def verify_perm_popup(c):
    """The permission pop-up hook: files, hook wiring and the decision JSON, never a real dialog."""
    for f in ('perm_popup.py', 'perm_popup_ask.py', 'perm_popup.ps1'):
        c.ok(os.path.isfile(os.path.join(HERE, f)), 'file .claude/harness/' + f)
    try:
        hooks = json.load(open(os.path.join(ROOT, '.claude', 'settings.json'))).get('hooks', {})
    except (OSError, ValueError):
        hooks = {}
    wired = [h for g in hooks.get('PermissionRequest', []) for h in g.get('hooks', [])
             if 'ctx_guard.py' in h.get('command', '') and h.get('command', '').rstrip().endswith('permission')]
    c.ok(bool(wired) and all(h.get('timeout') == 600 for h in wired),
         'settings.json: PermissionRequest hook runs ctx_guard.py permission with timeout 600')
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        import perm_popup
    except Exception as ex:
        c.ok(False, 'perm_popup imports (%r)' % ex)
        return
    bash = {'tool_name': 'Bash', 'tool_input': {'command': 'git status'}}

    def dec(answer, payload=bash):
        out = perm_popup.handle(payload, lambda *a, **k: answer)
        return json.loads(out)['hookSpecificOutput']['decision'] if out else None
    d = dec('once')
    c.ok(bool(d) and d.get('behavior') == 'allow' and 'updatedPermissions' not in d, 'pop-up: once -> allow, no saved rule')
    d = dec('forever')
    rule = (d or {}).get('updatedPermissions', [{}])[0]
    c.ok(bool(d) and d.get('behavior') == 'allow' and rule.get('destination') == 'localSettings'
         and rule.get('rules', [{}])[0].get('ruleContent') == 'git status *',
         'pop-up: forever -> addRules "git status *" in localSettings')
    d = dec('deny')
    c.ok(bool(d) and d.get('behavior') == 'deny', 'pop-up: deny -> deny')
    c.ok(perm_popup.handle({'tool_name': 'AskUserQuestion', 'tool_input': {'questions': []}},
                           lambda *a, **k: 'once') == '', 'pop-up: AskUserQuestion -> no opinion')
    env = dict(os.environ, HX_NO_POPUP='1')
    r = subprocess.run([sys.executable, os.path.join(HERE, 'ctx_guard.py'), 'permission'], input=json.dumps(bash),
                       capture_output=True, text=True, timeout=30, env=env)
    c.ok(r.returncode == 0 and r.stdout == '', 'ctx_guard permission with HX_NO_POPUP=1: exit 0, empty stdout')


def verify_restart_after_compact(c):
    """A newer Claude Code installed than the one running: the stop hook hands sendcompact a restart, which then
    writes no continue prompt and, after the compaction is confirmed, runs send_restart on the new version."""
    from pathlib import Path
    from unittest import mock
    import ctx_guard as ctx
    import tool_updates as tu
    with mock.patch.object(tu, 'claude_state', return_value=(os.getpid(), '2.1.329', '2.1.330')):
        r = tu.claude_restart('S1')
    j = json.loads(r) if r else {}
    c.ok(j.get('version') == '2.1.330' and j.get('pid') == str(os.getpid()) and j.get('command', '').endswith('--resume S1'),
         'running 2.1.329, installed 2.1.330: restart JSON names the new version and --resume (%s)' % r[:120])
    with mock.patch.object(tu, 'claude_state', return_value=(os.getpid(), '2.1.330', '2.1.330')):
        c.ok(tu.claude_restart('S1') == '', 'running = installed: no restart')
    with tempfile.TemporaryDirectory(prefix='harness-restart-verify-') as d:
        turn_file, cont = Path(d) / 'turn_state', Path(d) / 'compact_continue'
        turn_file.write_text('busy 1\n')
        typed, restarted = [], []

        def typer(pane, text, what, **kw):
            typed.append(text)
            turn_file.write_text('idle 2\n')
            ctx.write_epoch(ctx.COMPACT_DONE)
            return True
        with mock.patch.object(ctx, 'TURN_STATE', str(turn_file)), mock.patch.object(ctx, 'clog'), \
                mock.patch.object(ctx, 'COMPACT_CONTINUE', str(cont)), \
                mock.patch.object(ctx, 'COMPACT_DONE', str(Path(d) / 'compact_done')), \
                mock.patch.object(ctx, 'type_when_idle', side_effect=typer), mock.patch('time.sleep'), \
                mock.patch.object(ctx, 'give_up'), \
                mock.patch.object(ctx, 'wait_compaction_saved', return_value=True), \
                mock.patch.object(ctx, 'send_restart', side_effect=lambda *a, **k: restarted.append((a, k)) or 0), \
                mock.patch.dict(os.environ, HARNESS_COMPACT_DONE_WAIT='0'):
            rc = ctx.send_compact('%1', '', r)
            c.ok(rc == 0 and typed == ['/compact '] and not cont.exists() and len(restarted) == 1
                 and restarted[0][0][1:4] == (j.get('pid'), j.get('command'), '2.1.330') and restarted[0][1] == {'auto': True},
                 'restart flag: no continue prompt, send_restart after the confirmed compaction (%s)' % restarted)
            typed.clear()
            restarted.clear()
            turn_file.write_text('busy 3\n')
            rc = ctx.send_compact('%1')
            c.ok(rc == 0 and cont.exists() and not restarted, 'no restart flag: continue prompt written, no restart')


def verify_spend_watch(c):
    """Only temporary projects, fake clock and fake local notification programs."""
    import contextlib
    import io
    import signal
    from pathlib import Path
    from concurrent.futures import ThreadPoolExecutor
    from unittest import mock
    import spend_guard as sg
    import ctx_guard as ctx
    with tempfile.TemporaryDirectory(prefix='harness-spend-watch-') as tmp:
        root = Path(tmp)
        transcripts = root / 'transcripts'
        transcripts.mkdir()
        now = [10000.0]
        machine = str(root / 'machine-alerts')
        g = sg.Guard(root, config={'usage_cache': '', 'gemini_plan_cache': False, 'alert_methods': [], 'alerts_dir': machine},
                     transcripts=transcripts, clock=lambda: now[0])
        g.scan()
        # Exercise inherited flock across actual detached starts, including races.
        config_path = root / '.claude/harness/config.json'
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({'spend': {'usage_cache': '', 'alert_methods': [], 'alerts_dir': machine}}))
        processes = []
        def pid_ready(previous=None):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pid = sg._json(g.directory / 'watcher.json').get('pid')
                if pid and pid != previous:
                    processes.append(pid)
                    return pid
                time.sleep(.01)
            raise AssertionError('watcher did not start')
        def stop(pid):
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 5
            while sg.watcher_alive(g) and time.monotonic() < deadline:
                time.sleep(.01)
            # Popen may already have been collected; reap when still our child.
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        try:
            with ThreadPoolExecutor(2) as pool:
                starts = list(pool.map(lambda _: sg.start_watcher(g), range(2)))
            pid = pid_ready()
            c.ok(sum(starts) == 1 and sg.watcher_alive(g), 'spend watch singleton race: one detached watcher')
            # Warm hook includes real singleton lookup, not a mocked starter.
            g.trip('warm fixture', {}, 'test')
            times = []
            for _ in range(8):
                out = io.StringIO()
                with mock.patch.object(sg, '_default', g), mock.patch.object(sys, 'argv', ['ctx_guard.py', 'start']), \
                     mock.patch.object(sys, 'stdin', io.StringIO('{}')), contextlib.redirect_stdout(out):
                    before = time.perf_counter()
                    ctx.main()
                    times.append((time.perf_counter()-before)*1000)
            _timing_check(c, times, 50, 'spend warm SessionStart')
            g.resume('warm fixture owner')
            for i in range(200):
                (transcripts / ('warm-%d.jsonl' % i)).write_text('{}\n')
            with g._transaction() as state:
                state['discovered'] = 0  # switch back from the detached child's real clock
            g.scan()
            times = []
            # Stub unrelated startup helpers; exercise the complete real spend dispatch.
            for _ in range(8):
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(sg, '_default', g))
                    stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', 'start']))
                    stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO('{}')))
                    stack.enter_context(mock.patch.object(ctx, 'CONFIG', {'codex': {'enabled': False}}))
                    for name in ('set_turn', 'start_continue', 'start_screen_check'):
                        stack.enter_context(mock.patch.object(ctx, name))
                    stack.enter_context(mock.patch.object(ctx, 'last_cp', return_value=('', '')))
                    stack.enter_context(mock.patch.object(ctx, 'mode_note', return_value=''))
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    before = time.perf_counter()
                    ctx.main()
                    times.append((time.perf_counter()-before)*1000)
            _timing_check(c, times, 50, 'spend warm unlatched SessionStart dispatch, 200 transcripts')
            stop(pid)
            (g.directory / 'watch.lock').write_text('stale pid 999999999')
            c.ok(sg.start_watcher(g), 'spend watch stale-lock takeover')
            pid2 = pid_ready(pid)
            c.ok(pid2 != pid and sg.watcher_alive(g), 'spend watch restart after exit')
            stop(pid2)
        finally:
            for pid in processes:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        with g._transaction() as state:
            state['discovered'] = 0  # detached lifecycle tests used a real clock
        # The real watch loop, with fake time and an injected wait, exits on idle.
        results = []
        g.config['claude']['120'] = [50, 100]
        def tick(seconds):
            now[0] += seconds
            if len(results) == 0:
                g.record({'type': 'assistant', 'timestamp': now[0],
                          'message': {'id': 'before-resume', 'usage': {'input_tokens': 200}}})
                results.append(g.check('watch fixture')['status'])
            elif len(results) == 1:
                c.ok(sg.watcher_alive(g), 'spend resume while watcher holds singleton lock')
                g.resume('test owner')
                results.append(g.check('test')['status'])
        sg.watch(g, interval=30, idle=90, wait=tick)
        c.ok(results == ['trip', 'ok'] and not sg.watcher_alive(g),
             'spend watch idle exit and resume without old-usage retrip')
        c.ok(sg.watch(g, interval=30, idle=0) == 0 and not sg.watcher_alive(g), 'spend watch restart after idle exit')
        growth_start = now[0]
        growing = transcripts / 'growing.jsonl'
        growing.write_text('{}\n')
        def grow(seconds):
            now[0] += seconds
            if now[0] - growth_start in (60, 120):
                with growing.open('a') as out:
                    out.write('{}\n')
        sg.watch(g, interval=30, idle=90, wait=grow)
        c.ok(now[0] - growth_start == 210, 'spend transcript growth extends idle deadline: elapsed %gs' % (now[0] - growth_start))
        # Fake executables record attempts; no real toast/tmux can run.
        binary = root / 'bin'; binary.mkdir()
        log = root / 'alerts.log'
        for program in ('powershell.exe', 'tmux'):
            path = binary / program
            path.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$ALERT_LOG"\n')
            path.chmod(0o755)
        config_path.write_text(json.dumps({'tmux_session': 'fixture'}))
        g.config['alert_methods'] = ['toast', 'tmux', 'bell']
        with mock.patch.dict(os.environ, {'PATH': str(binary), 'ALERT_LOG': str(log)}):
            g.trip('alert fixture', {}, 'test')
            result = g.check('test')
            sg.alert(g, result); sg.alert(g, result)
            c.ok(len(log.read_text().splitlines()) == 2, 'spend trip alerts deduplicated by latch time')
            g.resume('owner'); now[0] += 1
            g.trip('second trip', {}, 'test'); sg.alert(g, g.check('test'))
            c.ok(len(log.read_text().splitlines()) == 4, 'spend fresh latch alerts again')
            warn = {'status': 'warn', 'reason': 'one; two'}
            sg.alert(g, warn); sg.alert(g, warn)
            c.ok(len(log.read_text().splitlines()) == 8, 'spend warnings once per reason per hour')
            now[0] += 3601; sg.alert(g, warn)
            c.ok(len(log.read_text().splitlines()) == 12, 'spend warnings alert after hour')
            # One alert record per machine: another project on the same machine stays quiet.
            count = lambda: len(log.read_text().splitlines())
            other = sg.Guard(root / 'other', config={'usage_cache': '', 'alert_methods': ['toast'],
                             'alerts_dir': machine}, clock=lambda: now[0])
            sg.alert(other, warn)
            c.ok(count() == 12, 'spend warnings once per machine across projects')
            week = lambda pct: {'status': 'warn', 'reason': 'cached week allowance above threshold (%d%%)' % pct}
            sg.alert(g, week(97)); now[0] += 7200; sg.alert(other, week(97)); sg.alert(g, week(97))
            c.ok(count() == 14, 'spend week warning not repeated while the percent is unchanged')
            sg.alert(other, week(98))
            c.ok(count() == 15, 'spend week warning repeats when the percent changes')
            other.trip('other trip', {}, 'test'); sg.alert(other, other.check('test'))
            sg.alert(g, g.check('test'))
            c.ok(count() == 16, 'spend trips keyed per project in the machine record')
        read_fd, write_fd = os.pipe()
        try:
            with mock.patch.object(sg, '_bell_fd', write_fd), mock.patch.dict(g.config, {'alert_methods': ['bell']}):
                sg.send_alert(g, 'bell fixture')
            os.close(write_fd)
            write_fd = None
            c.ok(os.read(read_fd, 10) == bytes([7]), 'spend detached bell uses inherited terminal descriptor')
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)
        empty = root / 'empty'; empty.mkdir()
        with mock.patch.dict(os.environ, {'PATH': str(empty)}):
            sg.send_alert(g, 'missing programs')
        c.ok(True, 'spend missing alert programs skipped')
        with mock.patch.object(sg.subprocess, 'run', side_effect=subprocess.TimeoutExpired('fake', 5)) as run, \
             mock.patch.object(sg, '_bell_fd', 2), \
             mock.patch.object(sg.shutil, 'which', return_value='/fake'):
            sg.send_alert(g, 'bounded')
            c.ok(run.call_count == 3 and all(call.kwargs['timeout'] == 5 for call in run.call_args_list),
                 'spend every alert attempt bounded to five seconds')
        g.resume('owner')
        for tool, data in [('Bash', {'command': './hx spend resume'}),
                           ('mcp__context_mode__ctx_execute', {'code': 'subprocess.run(["./hx", "spend", "resume"])'})]:
            out = io.StringIO()
            # A parked live project must not turn this into a PARKED deny.
            with mock.patch.object(sg, '_default', g), mock.patch.object(sys, 'argv', ['ctx_guard.py', 'pre']), \
                 mock.patch.object(ctx, 'PARKED', str(root / 'no-park')), \
                 mock.patch.object(ctx, 'cpu_overload_note', return_value=''), \
                 mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'tool_name': tool, 'tool_input': data}))), \
                 contextlib.redirect_stdout(out):
                ctx.main()
            payload = json.loads(out.getvalue())['hookSpecificOutput']
            c.ok(payload['permissionDecision'] == 'deny' and '! ./hx spend resume' in payload['permissionDecisionReason'],
                 'spend owner-only resume deny: ' + tool)
        for command in ('grep -n "spend resume" spend_guard.py', 'git commit -m "document spend resume"',
                        'python3 .claude/harness/harness.py spend status'):
            c.ok(not sg.owner_resume_command({'tool_name': 'Bash', 'tool_input': {'command': command}}),
                 'spend resume words alone are not a release: ' + command)
        for command in ('python3 .claude/harness/harness.py spend resume', 'bash -c "cd x && ./hx spend resume"',
                        './hg spend resume'):
            c.ok(sg.owner_resume_command({'tool_name': 'Bash', 'tool_input': {'command': command}}),
                 'spend resume invocation denied: ' + command)
        # Historical fixtures, duplicate Claude usage, registered cumulative rollout.
        event = {'type': 'assistant', 'timestamp': now[0]-7200,
                 'message': {'id': 'a', 'usage': {'input_tokens': 100}}}
        (transcripts / 'a.jsonl').write_text((json.dumps(event)+'\n')*2)
        rollout = root / 'rollout.jsonl'
        rollout.write_text(''.join(json.dumps({'timestamp': now[0]-7200+i,
            'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': value}}}})+'\n'
            for i, value in enumerate((50, 100))))
        g.register_rollout('fixture', rollout)
        before = (g.directory / 'accounting.json').read_bytes()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sg.calibrate(g)
        c.ok('claude 120s: p50=100 p99=100 max=100 suggested warn=100 trip=200' in out.getvalue()
             and 'codex 120s: p50=50 p99=100 max=100' in out.getvalue(), 'spend calibration fixture percentiles and suggestions')
        c.ok(before == (g.directory / 'accounting.json').read_bytes(), 'spend calibration never changes accounting/config')
        queue = root / '.claude/harness/state/codex/queue.json'
        queue.parent.mkdir(parents=True, exist_ok=True)
        queue.write_text(json.dumps({'tasks': {'job1': {'state': 'PAUSED'}, 'job2': {'state': 'DONE'}}}))
        prior = queue.read_bytes()
        out = io.StringIO()
        with mock.patch.object(sg, '_default', g), contextlib.redirect_stdout(out):
            cmd_spend(['resume']); cmd_spend(['status'])
        c.ok('PAUSED jobs: job1' in out.getvalue() and './hx codex resume ID' in out.getvalue()
             and prior == queue.read_bytes(), 'spend resume reports paused jobs and leaves queue unchanged')
        c.ok('watcher stopped' in out.getvalue() and 'warn ' in out.getvalue() and 'scan age' in out.getvalue(),
             'spend status rates thresholds freshness and watcher')
    print('spend watch verify: %s (%d passes, %d failures)' % ('PASS' if not c.fails else 'FAIL', c.passes, c.fails))
    return int(bool(c.fails))


def verify_imports(c):
    """Check installed imports using the source repository's checker."""
    import importlib.util

    src = _find_source()
    if not src:
        c.warns += 1
        print('imports: WARN harness repository not found; local-import check skipped')
        return 0
    installer = os.path.abspath(os.path.join(src, 'install.py'))
    old_bytecode = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec = importlib.util.spec_from_file_location('_harness_verify_installer', installer)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        errors = checker._run_import_checks(ROOT, planned=False)
    except Exception as why:
        installed = config().get('harness_version', 'unknown')
        source = _read_version(installer) or 'unknown'
        c.fails += 1
        print('imports: FAIL checker unavailable (installed version %s, source version %s): %s'
              % (installed, source, why))
    else:
        if errors:
            for error in errors:
                c.fails += 1
                print('imports: FAIL ' + error)
        else:
            c.passes += 1
            print('imports: PASS local imports and loader targets')
    finally:
        sys.dont_write_bytecode = old_bytecode
    return int(bool(c.fails))


def verify_model_pins(c):
    """Offline: every model id written in the scanned files is a pinned one (release_watch.pin_mismatches)."""
    sys.path.insert(0, HERE)
    import release_watch
    bad = release_watch.pin_mismatches(ROOT)
    c.ok(not bad, 'model pins agree')
    for line in bad[:10]:
        print('  ' + str(line))


def verify_disk_guard(c):
    """disk_guard ok/warn/trip decision on a fake statvfs in a temp state dir, and guard refusal while tripped."""
    import contextlib, io, types
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import disk_guard
    except Exception as ex:  # noqa: BLE001
        c.ok(False, 'disk guard importable (%r)' % ex)
        return
    cfg = {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_check_s': 0, 'spend': {'alert_methods': []}}
    with tempfile.TemporaryDirectory(prefix='hx-verify-disk-') as tmp:
        def at(gib):
            fake = lambda path: types.SimpleNamespace(f_bavail=int(gib * 1024), f_frsize=1024 * 1024)
            return disk_guard.check(tmp, cfg, statvfs=fake, root=tmp, env={})['status']
        c.ok(at(100) == 'ok', 'disk guard: 100 GiB free is ok')
        c.ok(at(30) == 'warn', 'disk guard: 30 GiB free warns (below disk_warn_gib 50)')
        c.ok(at(10) == 'trip', 'disk guard: 10 GiB free trips (below disk_trip_gib 20)')
        c.ok(at(30) == 'trip', 'disk guard: stays tripped until free space reaches disk_warn_gib')
        fake = lambda path: types.SimpleNamespace(f_bavail=10 * 1024, f_frsize=1024 * 1024)
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                disk_guard.guard('route run', tmp, cfg, statvfs=fake, root=tmp, env={})
            code = 0
        except SystemExit as ex:
            code = ex.code
        c.ok(code == disk_guard.EXIT_DISK_TRIPPED and 'GiB' in err.getvalue(),
             'disk guard: guard refuses new work while tripped, with the free-space numbers')
        c.ok(at(60) == 'ok', 'disk guard: clears by itself once free space reaches disk_warn_gib')


def verify_disk_ledger(c):
    """disk_ledger grant rule and dead-pid reap, disk_cap compute and apply: a temp dir, a fake statvfs, a fake
    process table and a fake runner. Never the real harness-disk dir, never sudo."""
    import types
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import disk_cap, disk_ledger
    except Exception as ex:  # noqa: BLE001
        c.ok(False, 'disk ledger importable (%r)' % ex)
        return
    gib, frsize = 1024 ** 3, 4096
    blocks = lambda n: n * gib // frsize
    cfg = {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_bulk_min_gib': 1, 'disk_claim_grace_s': 120,
           'disk_cap_step_gib': 2, 'disk_cap_min_avail_gib': 5, 'disk_cap_retry_s': 600}
    live = {4242: 7}
    process = lambda pid: types.SimpleNamespace(state='R', start_time=live[pid]) if pid in live else None
    statvfs = lambda path: types.SimpleNamespace(f_frsize=frsize, f_blocks=blocks(1000), f_bfree=blocks(110),
                                                 f_bavail=blocks(100))
    calls, answer = [], {'returncode': 0, 'stderr': ''}

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(stdout='', **answer)
    try:
        with tempfile.TemporaryDirectory(prefix='hx-verify-ledger-') as tmp:
            ledger = disk_ledger.Ledger(tmp, cfg, statvfs=statvfs, process=process, cmdlines=lambda: {},
                                        clock=lambda: 1000.0)
            c.ok(ledger.claim('/mnt/x', gib // 2, 'verify', 'cp -r a b', pid=4242) is None,
                 'disk ledger: a size under disk_bulk_min_gib passes with no claim')
            first = ledger.claim('/mnt/x', 40 * gib, 'verify', 'rsync -a a b', pid=4242)
            c.ok(bool(first) and not first.get('refused') and first.get('pid') == 4242,
                 'disk ledger: 40 GiB is granted on 100 GiB free (free - claims - warn 50 >= size)')
            second = ledger.claim('/mnt/x', 30 * gib, 'verify', 'rsync -a c d', pid=4242)
            c.ok(bool(second) and second.get('refused') is True and second.get('claimed') == 40 * gib,
                 'disk ledger: 30 GiB more is refused (100 - 40 claimed - 50 warn = 10 GiB left)')
            c.ok(ledger.claimed('/mnt/x') == 40 * gib, 'disk ledger: a refused claim is not written')
            del live[4242]
            log = open(os.path.join(tmp, 'disk.log'), encoding='utf-8')
            with log:
                before = log.read()
            c.ok(ledger.claimed('/mnt/x') == 0 and 'process gone' not in before
                 and 'process gone' in open(os.path.join(tmp, 'disk.log'), encoding='utf-8').read(),
                 'disk ledger: the claim of a dead pid is reaped at the next event and logged')
            n = disk_cap.compute(blocks(110), blocks(1000), frsize, 100 * gib, 10 * gib, blocks(10), cfg)
            c.ok(n['target'] == blocks(72) and not n['partial'],
                 'disk cap: reserve target = free 110 - allowed (100 - 50 warn - 10 NTFS claims) + step 2 = 72 GiB')
            n = disk_cap.compute(blocks(110), blocks(100), frsize, 100 * gib, 10 * gib, blocks(10), cfg)
            c.ok(n['target'] == blocks(50) and n['partial'] is True,
                 'disk cap: a target over half the blocks is clamped and reported as partial')
            n = disk_cap.compute(blocks(110), blocks(1000), frsize, 20 * gib, 0, blocks(10), cfg)
            c.ok(n['usable'] == blocks(5), 'disk cap: disk_cap_min_avail_gib (5) always stays writable')
            mountinfo = '1 0 8:0 / / rw - ext4 /dev/hx-verify rw\n'
            off = disk_cap.apply(ledger, cfg, 100 * gib, statvfs=statvfs, run=run, clock=lambda: 1000.0,
                                 host_mount='/mnt/x', mountinfo=mountinfo)
            c.ok(off.get('status') == 'off' and not calls, 'disk cap: off by default, no command run')
            with open(os.path.join(tmp, 'config.json'), 'w', encoding='utf-8') as f:
                json.dump({'disk_cap': True}, f)
            done = disk_cap.apply(ledger, cfg, 100 * gib, statvfs=statvfs, run=run, clock=lambda: 1000.0,
                                  host_mount='/mnt/x', mountinfo=mountinfo)
            c.ok(done.get('status') == 'applied'
                 and calls == [['sudo', '-n', 'tune2fs', '-r', str(blocks(62)), '/dev/hx-verify']],
                 'disk cap: enabled, the fake runner gets sudo -n tune2fs -r <62 GiB of blocks> <root device>')
            answer.update(returncode=1, stderr='sudo: a password is required\n')
            failed = disk_cap.apply(ledger, cfg, 100 * gib, statvfs=statvfs, run=run, clock=lambda: 2000.0,
                                    host_mount='/mnt/x', mountinfo=mountinfo)
            again = disk_cap.apply(ledger, cfg, 100 * gib, statvfs=statvfs, run=run, clock=lambda: 2100.0,
                                   host_mount='/mnt/x', mountinfo=mountinfo)
            c.ok(failed.get('status') == 'failed: sudo: a password is required' and len(calls) == 2
                 and again.get('status') == failed.get('status'),
                 'disk cap: a sudo failure is stored with its first stderr line and not retried within disk_cap_retry_s')
    except Exception as ex:  # noqa: BLE001
        c.ok(False, 'disk ledger verify ran (%r)' % ex)


def verify_colab(c):
    """Check Colab dispatch and usage parsing with an isolated executable and state."""
    try:
        with tempfile.TemporaryDirectory(prefix='hx-verify-colab-') as tmp:
            installed = os.path.join(tmp, '.claude', 'harness')
            os.makedirs(installed)
            for name in ('harness.py', 'colab.py', 'session_api.py'):
                shutil.copyfile(os.path.join(HERE, name), os.path.join(installed, name))
            fake = os.path.join(tmp, 'colab')
            with open(fake, 'w', encoding='utf-8') as out:
                out.write('#!/bin/sh\n[ "$1" = usage ] || exit 1\n'
                          "printf '%s\\n' 'Current balance: 100 compute units' 'Usage rate: 2/hr'\n")
            os.chmod(fake, 0o755)
            result = subprocess.run([sys.executable, os.path.join(installed, 'harness.py'), 'colab', 'status'],
                                    env={'PATH': tmp}, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as ex:
        c.ok(False, 'colab: fake CLI status (%r)' % ex)
        return
    c.ok(result.returncode == 0 and result.stdout.splitlines() ==
         ['Colab balance: 100 compute units, usage rate: 2/hr, running: 0'], 'colab: fake CLI status')


def verify_gpu_lease(c):
    """Check that GPU status reaps a dead holder and queue entry in isolated state."""
    import crash_recovery

    try:
        with tempfile.TemporaryDirectory(prefix='hx-verify-gpu-') as tmp:
            path = os.path.join(tmp, 'state.json')
            entry = dict(id='dead', pid=0, start_time=0, boot_id=crash_recovery.boot_id(),
                         project=tmp, cmd=['true'], vram_mib=None, queued_at=time.time())
            _save(path, {'holders': [entry], 'queue': [entry]})
            status = _gpu_status(dict(os.environ, HARNESS_GPU_DIR=tmp, PATH=tmp))
            c.ok(status['holders'] == status['queue'] == [] and
                 _load(path) == {'holders': [], 'queue': []}, 'gpu: status reaps dead leases and tickets')
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError) as ex:
        c.ok(False, 'gpu: status reaps dead leases and tickets (%r)' % ex)


def cmd_verify():
    # Owner 2026-12-16: the harness self-test never joins the CPU queue. 1.0.412-1.0.417 ran a full verify under
    # `cpu_lease.py run`, and it waited an hour behind long jobs holding both slots while the machine sat idle.
    c = Check()
    # The self-test runs the guards under a scratch unset freeze lock: an owner freeze must not
    # fail the gate checks, since 1.0.197 frozen_block denies first outside the harness repo.
    scratch = tempfile.mkdtemp(prefix='hx-verify-')
    import atexit, shutil
    atexit.register(shutil.rmtree, scratch, True)
    os.environ['HARNESS_FREEZE_FILE'] = os.path.join(scratch, 'no-freeze.json')
    os.environ['HARNESS_PROVIDERS_FILE'] = os.path.join(scratch, 'no-providers-off.json')   # nor a provider turned off
    if 'providers' in sys.modules:
        sys.modules['providers'].FILE = os.environ['HARNESS_PROVIDERS_FILE']
    if 'freeze' in sys.modules:
        sys.modules['freeze'].LOCK = os.environ['HARNESS_FREEZE_FILE']
    if sys.argv[2:] in ([], ['imports']):  # targeted selectors (spend-watch, ...) skip it
        verify_imports(c)
    if sys.argv[2:] == ['imports']:
        return int(bool(c.fails))
    console_backend = os.path.join(HERE, 'console', 'backend.py')
    if not os.path.isfile(console_backend):
        console_backend = os.path.join(os.path.dirname(HERE), 'console', 'backend.py')
    if os.path.isfile(console_backend):
        rc = subprocess.run([sys.executable, console_backend, '--self-test']).returncode
        if rc:
            print('harness verify: FAIL (console backend self-test exited %d; its output is above)' % rc, flush=True)
            return 1
    if sys.argv[2:] == ['spend-watch']:
        return verify_spend_watch(c)
    if sys.argv[2:] == ['codex-thrift']:
        return verify_codex_thrift(c)
    if sys.argv[2:] == ['spend-codex']:
        return verify_spend_codex(c)
    if sys.argv[2:] == ['spend-gates']:
        return verify_spend_gates(c)
    verify_codex_thrift(c)
    verify_spend_gates(c)
    verify_spend_codex(c)
    verify_spend_watch(c)
    verify_perm_popup(c)
    sys.path.insert(0, HERE)
    import rename_project
    rename_project.self_test(c)
    cfg = config()
    if source_tree_without_config():
        print('SKIP config.json readable: source-tree run (templates/harness has no installed config.json); '
              'run ./hx verify in a project to check it')
    else:
        c.ok(bool(cfg.get('project')), 'config.json readable, project "%s"' % cfg.get('project', ''))
    c.ok(restart_command(['claude', '--model', 'opus', '--resume', 'old', '-c', 'a b'], 'S1')
         == "claude --model opus 'a b' --resume S1", 'restart keeps the command line, swaps the resume flag')
    c.ok(restart_command(['claude'], 'S1', '/h/.claude-x') == 'CLAUDE_CONFIG_DIR=/h/.claude-x claude --resume S1',
         'restart keeps the session account (CLAUDE_CONFIG_DIR) the pane shell may lack')
    with tempfile.TemporaryDirectory() as h:
        sid = '866697f8-bf92-4a50-bf96-939c4894bc24'
        os.makedirs(os.path.join(h, '.claude-x', 'projects', 'p'))
        open(os.path.join(h, '.claude-x', 'projects', 'p', sid + '.jsonl'), 'w').close()
        saved = os.path.join(HERE, 'state', 'session_config_dir')
        fresh = not os.path.exists(saved)
        c.ok(not fresh or config_dir_prefix(sid, env={}, home=h) == 'CLAUDE_CONFIG_DIR=%s/.claude-x ' % h,
             'hx start from a fresh shell resumes in the account that holds the session')
        c.ok(config_dir_prefix(sid, env={'CLAUDE_CONFIG_DIR': '/k'}, home=h) == '',
             'hx start adds no prefix when the shell has CLAUDE_CONFIG_DIR')
        c.ok(not fresh or config_dir_prefix('nope', env={}, home=h) == '', 'hx start: unknown session, no prefix')
        os.makedirs(os.path.join(h, '.claude', 'projects', 'q'))
        old = os.path.join(h, '.claude', 'projects', 'q', 'old.jsonl')
        open(old, 'w').close()
        os.utime(old, (1, 1))
        c.ok(not fresh or config_dir_prefix('', env={}, home=h) == 'CLAUDE_CONFIG_DIR=%s/.claude-x ' % h,
             'hx start in a new project (no session yet) uses the newest account, never ~/.claude by default')
    import ctx_guard as _cg
    _rp = _cg.restart_prompt('9.9.9')
    c.ok('(now 9.9.9)' in _rp and 'compact.log' in _rp and 'Next' in _rp and '\n' not in _rp,
         'restart prompt names the version, the log and the Next step, on one line')
    c.ok('after a self-compaction' in _cg.restart_prompt('9.9.9', auto=True) and '(now 9.9.9)' in _cg.restart_prompt('9.9.9', True),
         'restart prompt after an update-driven compaction says so')
    r = subprocess.run([sys.executable, os.path.join(HERE, 'tool_updates.py'), 'selftest'],
                       capture_output=True, text=True, timeout=60)
    c.ok(r.returncode == 0, 'tool updates: version parse, install prefix, process scan, no restart for a non-Claude pid ' +
         ('' if r.returncode == 0 else (r.stdout + r.stderr)[-800:]))
    verify_restart_after_compact(c)
    verify_model_pins(c)
    verify_disk_guard(c)
    verify_disk_ledger(c)
    verify_gpu_lease(c)
    verify_colab(c)
    for f in ('ctx_guard.py', 'agent_watch.py', 'codex_delegate.py', 'mempalace_lease.py', 'tool_updates.py', 'CODEX.md'):
        c.ok(os.path.exists(os.path.join(HERE, f)), 'file .claude/harness/' + f)
    with tempfile.TemporaryDirectory(prefix='harness-spend-verify-') as d:
        r = subprocess.run([sys.executable, os.path.join(HERE, 'spend_guard.py'),
                            'selftest', '--tmp', d], capture_output=True, text=True, timeout=60)
        # Name the failing groups, not a raw output tail: a tail cut mid-line made a PASS group look like the
        # failure (ForgeGame 1.0.408, 'S weekly waste line').
        fails = [l[:400] for l in r.stdout.splitlines() if l.startswith('FAIL ')]
        c.ok(r.returncode == 0, 'spend guard accounting and latch selftest' + ('' if r.returncode == 0 else
             ': %d failing group(s): %s' % (len(fails), ' | '.join(fails)) if fails else
             ': ' + (r.stdout + r.stderr)[-1200:]))
    r = subprocess.run([sys.executable, os.path.join(HERE, 'mempalace_lease.py'), 'selftest'],
                       capture_output=True, text=True, timeout=30)
    c.ok(r.returncode == 0, 'mempalace lease: flock holder, stopped-session hint, pending-drawer note ' +
         ('' if r.returncode == 0 else (r.stdout + r.stderr)[-800:]))
    # agents
    want = {'explorer': 'haiku', 'tester': 'haiku', 'worker': None, 'planner': None}
    for role, model in want.items():
        fm = frontmatter(os.path.join(ROOT, '.claude', 'agents', role + '.md'))
        good = bool(fm) and fm.get('name') == role and bool(fm.get('description')) and bool(fm.get('model'))
        c.ok(good, 'agent %s: frontmatter with name, description, model (%s)' % (role, (fm or {}).get('model', 'missing')))
        if good and model:
            c.warn(fm['model'] == model, 'agent %s runs on the cheap model (%s)' % (role, fm['model']))
        if good:
            body = open(os.path.join(ROOT, '.claude', 'agents', role + '.md')).read()
            c.ok('@@' not in body, 'agent %s: no unfilled placeholder' % role)
    for s in ('checkpoint', 'codex'):
        fm = frontmatter(os.path.join(ROOT, '.claude', 'skills', s, 'SKILL.md'))
        c.ok(bool(fm) and fm.get('name') == s, 'skill /%s present' % s)
    # settings: hooks wired
    try:
        hooks = json.load(open(os.path.join(ROOT, '.claude', 'settings.json'))).get('hooks', {})
    except Exception:
        hooks = None
    c.ok(hooks is not None, '.claude/settings.json is valid JSON')
    for event, mode in (('SessionStart', 'start'), ('UserPromptSubmit', 'prompt'), ('PostToolUse', 'tool'),
                        ('Stop', 'stop'), ('PreCompact', 'precompact')):
        cmds = [h.get('command', '') for g in (hooks or {}).get(event, []) for h in g.get('hooks', [])]
        c.ok(any('harness/ctx_guard.py' in x and x.rstrip().endswith(mode) for x in cmds), 'hook %s -> ctx_guard %s' % (event, mode))
        c.ok(not any(re.search(r'(?<!harness/)ctx_guard\.py', x) for x in cmds), 'hook %s: no second, older context guard' % event)
    for event, groups in (hooks or {}).items():
        for g in groups:
            for h in g.get('hooks', []):
                for path in re.findall(r'\$CLAUDE_PROJECT_DIR/([^"\s;]+)', h.get('command', '')):
                    c.warn(os.path.exists(os.path.join(ROOT, path)), 'hook %s: its target %s is present' % (event, path))
                prog = h.get('command', '').split()[0] if h.get('command', '').split() else ''
                if prog and re.match(r'^[\w.-]+$', prog) and prog not in ('[', 'test', 'exit', 'cd', 'echo', 'true'):
                    c.warn(bool(shutil.which(prog)), 'hook %s: its program %s is installed' % (event, prog))
    # instructions
    try:
        md = open(os.path.join(ROOT, 'CLAUDE.md')).read()
    except OSError:
        md = ''
    c.ok('<!-- harness:begin' in md and '<!-- harness:end -->' in md, 'CLAUDE.md has the harness section')
    resume = os.path.join(ROOT, cfg.get('resume', 'docs/RESUME.md'))
    c.ok(os.path.exists(resume) and '\n## CP' in '\n' + open(resume, errors='ignore').read(),
         '%s exists with a "## CP" block' % cfg.get('resume', 'docs/RESUME.md'))
    # the guard, exercised with made-up transcripts (the real one is not touched)
    if os.path.exists(resume) and os.path.exists(GUARD):
        window = int(cfg.get('window', 200000))
        saved = os.path.getmtime(resume)
        tmp = tempfile.mkdtemp(prefix='harness_verify_')
        # An empty Codex queue: a live long limit in the project's own queue must not change the hook results.
        env = {'HARNESS_CTX_WINDOW': str(window), 'HARNESS_STATE_DIR': os.path.join(tmp, 'state'),
               # never the project's real queued notes
               'HARNESS_PENDING_FILE': os.path.join(tmp, 'state', 'pending.md'),
               'HARNESS_CODEX_STATE': os.path.join(tmp, 'codex'),
               # and an empty inbox: an open harness-bug ticket in the harness repo must not either
               'HARNESS_INBOX_ROOT': os.path.join(tmp, 'inbox_root'),
               # DEMO 20261205-072718: and no notes from live machine state (source VERSION ahead, disk, Colab)
               'HARNESS_LIVE_NOTES': '0'}
        turn = os.path.join(tmp, 'state', 'turn_state')

        def turn_is():
            try:
                return open(turn).read().split()[0]
            except Exception:
                return ''
        try:
            big, small = os.path.join(tmp, 'big.jsonl'), os.path.join(tmp, 'small.jsonl')
            old = os.path.join(tmp, 'old.jsonl')
            fake_transcript(big, int(window * 0.95), True, saved + 120)
            fake_transcript(small, 1000, False, saved + 120)
            fake_transcript(old, int(window * 0.95), True, saved - 3600)
            rc, out, _ = hook('start', {'session_id': 'verify', 'transcript_path': small}, env)
            c.ok(rc == 0 and '## CP' in out and 'additionalContext' in out, 'session start: last checkpoint is put in context')
            rc, out, _ = hook('prompt', {'session_id': 'verify', 'transcript_path': small}, env)
            c.ok(rc == 0 and out.strip() == '', 'small context: no reminder %s' % out.strip()[:400])
            rc, out, _ = hook('prompt', {'session_id': 'verify', 'transcript_path': big}, env)
            c.ok(rc == 0 and 'HARD CAP' in out, 'context over the hard cap: reminder says checkpoint now')
            sid = 'verify%d' % os.getpid()
            rc, out, _ = hook('tool', {'session_id': sid, 'transcript_path': big}, env)
            rc2, out2, _ = hook('tool', {'session_id': sid, 'transcript_path': big}, env)
            c.ok('HARD CAP' in out and 'HARD CAP' not in out2, 'zone change is announced once, not on every tool call')
            try:
                os.remove(os.path.join(tempfile.gettempdir(), 'harness_ctx_zone_' + sid))
            except OSError:
                pass
            rc, out, _ = hook('stop', {'session_id': 'verify', 'transcript_path': big}, env)
            c.ok('"block"' in out and 'CP' in out, 'stop with unsaved work over the ceiling: blocked until a checkpoint')
            rc, out, _ = hook('stop', {'session_id': 'verify', 'transcript_path': old}, dict(env, TMUX_PANE=''))
            c.ok(out.strip() == '', 'stop with everything checkpointed: not blocked')
            # bug 1.0.69: over the ceiling with the checkpoint current, a tmux session is asked once to run ./hx compact
            tm = dict(env, TMUX_PANE='%verify-none')
            outs = [hook('stop', {'session_id': 'verify', 'transcript_path': old}, tm)[1] for _ in (1, 2)]
            c.ok('"block"' in outs[0] and './hx compact' in outs[0] and outs[1].strip() == '',
                 'stop over the ceiling, checkpoint current, in tmux: asked once for ./hx compact')
            rc, _, err = hook('precompact', {'session_id': 'verify', 'transcript_path': big}, env)
            c.ok(rc == 2 and 'CHECKPOINT GUARD' in err, '/compact with unsaved work: refused')
            rc, _, _ = hook('precompact', {'session_id': 'verify', 'transcript_path': old}, env)
            c.ok(rc == 0, '/compact after a checkpoint: allowed')
            # self-compaction helpers wait on the turn state the hooks write, not on the screen
            hook('prompt', {'session_id': 'verify', 'transcript_path': small}, env)
            c.ok(turn_is() == 'busy', 'prompt hook marks the turn busy')
            hook('stop', {'session_id': 'verify', 'transcript_path': big}, env)
            c.ok(turn_is() == 'busy', 'a blocked stop leaves the turn busy')
            hook('stop', {'session_id': 'verify', 'transcript_path': old}, env)
            c.ok(turn_is() == 'idle', 'an unblocked stop marks the turn idle')
            hook('tool', {'session_id': sid + 'a', 'agent_id': 'x', 'transcript_path': small}, env)
            c.ok(turn_is() == 'idle', "a subagent's tool call leaves the main turn idle")
            try:
                os.remove(os.path.join(tempfile.gettempdir(), 'harness_ctx_zone_' + sid + 'a'))
            except OSError:
                pass
            open(os.path.join(tmp, 'state', 'compact_gaveup'), 'w').write('t harness: /compact not typed\n')
            rc, out, _ = hook('prompt', {'session_id': 'verify', 'transcript_path': small}, env)
            c.ok('GAVE UP' in out and not os.path.exists(os.path.join(tmp, 'state', 'compact_gaveup')),
                 'a helper that gave up is reported on the next prompt, once')
            box = '\u256d' + '\u2500' * 20 + '\n\u2502 \u276f %s\n\u2570' + '\u2500' * 20 + '\n  esc to interrupt \u00b7 2 agents\n'
            got = [subprocess.run([sys.executable, GUARD, 'inputcheck'], input=scr, capture_output=True,
                                  text=True, timeout=10).stdout.strip()
                   for scr in (box % '', box % 'half-typed draft', 'no input line here\n')]
            c.ok(got == ['yes', 'no', 'unknown'], 'screen is read only for a draft: empty / draft / unreadable -> ' + ' '.join(got))
            # bug 1.0.18: Claude Code's prompt suggestion (inverse first char + dim rest) read as a draft, so
            # self-compaction gave up while nobody typed; colours now come from capture-pane -e
            E, pr = '\x1b', '\x1b[38;5;246m\u276f\u00a0\x1b[39m'
            scrs = (pr + E + '[7mf' + E + '[27m' + E + '[2mix the bug now' + E + '[22m\n', pr + E + '[7m ' + E + '[27m\n',
                    pr + 'half typed' + E + '[7m ' + E + '[27m\n', pr + E + '[7ma' + E + '[27m\n')
            got = [subprocess.run([sys.executable, GUARD, 'inputcheck'], input=scr, capture_output=True,
                                  text=True, timeout=10).stdout.strip() for scr in scrs]
            c.ok(got == ['yes', 'yes', 'no', 'no'], 'coloured screen: suggestion / empty / draft / one-char draft -> ' + ' '.join(got))
            # 1.0.26: a Claude Code update can draw the input line differently; the version-change screen
            # check warns, and the same "draft" for HARNESS_DRAFT_STALE s ends a helper's wait
            got = [subprocess.run([sys.executable, GUARD, 'screenverdict'], input=scr, capture_output=True,
                                  text=True, timeout=10).stdout.strip()[:12] for scr in (box % '', box % 'x', 'none\n')]
            c.ok(got[0] == 'ok' and got[1].startswith('a fresh') and got[2].startswith('the input'),
                 'screen check after a Claude Code update: empty ok, draft or no input line warns %s' % got)
            open(os.path.join(tmp, 'state', 'screen_warning'), 'w').write('Claude Code 9.9: no input line\n')
            rc, out, _ = hook('prompt', {'session_id': 'verify', 'transcript_path': small}, env)
            c.ok('SCREEN CHECK FAILED' in out and not os.path.exists(os.path.join(tmp, 'state', 'screen_warning')),
                 'a failed screen check is reported on the next prompt, once')
            got = subprocess.run([sys.executable, GUARD, 'draftstale', '30'], capture_output=True, text=True,
                                 timeout=10).stdout.strip()
            c.ok(got == 'fresh fresh fresh stale', 'an unchanged draft goes stale after the limit, a new one resets it: ' + got)
            # bug 1.0.14: `./hx compact 2>&1 | tail -1` counted as work, and the Stop hook dropped the request
            cmds = {'./hx compact 2>&1 | tail -1': 'no', 'cd /p && ./hx compact': 'no', './hx status 2>&1 | tail -12': 'no',
                    'ls x >/dev/null 2>&1': 'no', 'grep a b 2>/dev/null >&2': 'no', 'echo x > out.txt': 'yes',
                    'cmd >> log.txt 2>&1': 'yes', './hx compact; rm f': 'yes',
                    # bug 1.0.27: `python3 -c` (a read) matched `python3 -` and blocked /compact
                    'python3 -c "print(1)"': 'no', "python3 - <<'EOF'": 'yes'}
            got = {k: subprocess.run([sys.executable, GUARD, 'iswork'], input=k, capture_output=True, text=True,
                                     timeout=10).stdout.strip() for k in cmds}
            c.ok(got == cmds, 'Bash work detection: 2>&1, /dev/null and ./hx status|compact are not writes'
                 + ('' if got == cmds else ' (wrong: %s)' % [k for k in cmds if got[k] != cmds[k]]))
            st = os.path.join(tmp, 'state')
            clog = os.path.join(st, 'compact.log')
            hxc = os.path.join(tmp, 'hxc.jsonl')
            fake_transcript(hxc, int(window * 0.95), True, saved + 120,
                            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': './hx compact 2>&1 | tail -1'}})
            rc, out, _ = hook('stop', {'session_id': 'verify', 'transcript_path': hxc}, env)
            c.ok(out.strip() == '', 'a stop after only `./hx compact 2>&1 | tail -1` is not blocked as unsaved work')
            open(os.path.join(st, 'compact_request'), 'w').write('%verify\n')
            rc, out, _ = hook('stop', {'session_id': 'verify', 'transcript_path': big}, env)
            log = open(clog).read() if os.path.exists(clog) else ''
            c.ok('"block"' in out and 'SELF-COMPACTION NOT STARTED' in out and 'dropped' in log
                 and os.path.exists(os.path.join(st, 'compact_gaveup')),
                 'a /compact request dropped for unsaved work is reported (block, compact.log, next prompt)')
            hook('prompt', {'session_id': 'verify', 'transcript_path': small}, env)   # consumes compact_gaveup
            # bug 2: a waiting helper looked dead; now every helper step and exit is logged
            # A stub tmux first on PATH records any call: a made-up pane must never reach the owner's tmux.
            stub = os.path.join(tmp, 'bin')
            os.makedirs(stub)
            calls = os.path.join(tmp, 'tmux_calls')
            open(os.path.join(stub, 'tmux'), 'w').write('#!/bin/sh\necho "$@" >> "%s"\n' % calls)
            os.chmod(os.path.join(stub, 'tmux'), 0o755)
            e2 = dict(os.environ, **env, HARNESS_HELPER_WAIT='1', HARNESS_HELPER_MAX='1',
                      PATH=stub + os.pathsep + os.environ.get('PATH', ''))
            e2.pop('TMUX', None)
            e2.pop('TMUX_PANE', None)
            open(turn, 'w').write('busy 0\n')
            # bug 1.0.25: a newer /compact helper stops an older one still waiting, so /compact is typed once
            old = subprocess.Popen(['sleep', '60'])
            open(os.path.join(st, 'compact_pending.compact'), 'w').write('%d %%1 0 /compact\n' % old.pid)
            subprocess.run([sys.executable, GUARD, 'sendcompact', '%verify-none'], env=e2, capture_output=True, timeout=30)
            try:
                old.wait(timeout=5)
            except subprocess.TimeoutExpired:
                old.kill()
            c.ok(old.returncode == -15, 'a newer /compact helper stops the older one still waiting (rc %s)' % old.returncode)
            subprocess.run([sys.executable, GUARD, 'sendcompact'], env=e2, capture_output=True, timeout=30)
            log = open(clog).read()
            c.ok('waiting to type /compact' in log and 'gave up' in log and 'sendcompact exit 1' in log
                 and 'sendcompact crashed: IndexError' in log
                 and not glob.glob(os.path.join(st, 'compact_pending*')),
                 'the /compact helper logs its start, give-up, exit code and a crash to compact.log')
            c.ok(not os.path.exists(calls), 'a made-up pane never reaches tmux (no banner, no keys)')
            rc, out, _ = hook('prompt', {'transcript_path': os.path.join(tmp, 'missing.jsonl')}, env)
            c.ok(rc == 0, 'a broken hook payload never blocks the session')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    r = subprocess.run([sys.executable, GUARD, 'status'], capture_output=True, text=True)
    c.ok(r.returncode == 0 and ('verdict:' in r.stdout or 'no transcript' in r.stdout), 'ctx_guard status runs: ' + r.stdout.strip().split('\n')[-1])
    # feeds
    sys.path.insert(0, HERE)
    try:
        import agent_watch
        rec, ev = agent_watch.parse(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls'}}]}}))
        c.ok(ev == [('tool', ('Bash', 'ls'))], 'agent feed reads a subagent transcript line')
        c.ok(agent_watch.parse_codex(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1}}))[0][0] == 'done',
             'agent feed reads a Codex event line')
    except Exception as e:
        c.ok(False, 'agent feed imports (%s)' % e)
    # model mode, on scratch files (the project's settings are not touched)
    with tempfile.TemporaryDirectory(prefix='harness_mode_') as d:
        loc = os.path.join(d, 'settings.local.json')
        json.dump({'model': 'usual', 'keep': 1}, open(loc, 'w'))
        e = dict(os.environ, HARNESS_MODE_STATE=os.path.join(d, 'mode.json'), HARNESS_LOCAL_SETTINGS=loc)
        me = os.path.abspath(__file__)
        run = lambda *a: subprocess.run([sys.executable, me, 'mode'] + list(a), capture_output=True, text=True, env=e)
        r = run('opus', '--for', '2h')
        on = json.load(open(loc))
        c.ok(r.returncode == 0 and on == {'model': 'opus', 'keep': 1} and 'MODEL MODE: main session on opus' in run('notice').stdout,
             'model mode: switches the local model setting and tells the session')
        st = json.load(open(e['HARNESS_MODE_STATE']))
        st['until'] = 1
        json.dump(st, open(e['HARNESS_MODE_STATE'], 'w'))
        r = run('notice')
        c.ok('MODEL MODE ENDED' in r.stdout and json.load(open(loc)) == {'model': 'usual', 'keep': 1} and run('notice').stdout == '',
             'model mode: ends by itself at its time and restores the setting')
    # per-role models, on scratch files
    with tempfile.TemporaryDirectory(prefix='harness_models_') as d:
        loc, ad, cf = os.path.join(d, 'settings.local.json'), os.path.join(d, 'agents'), os.path.join(d, 'config.json')
        os.makedirs(ad)
        json.dump({'model': 'fable', 'keep': 1}, open(loc, 'w'))
        json.dump({'project': 'x'}, open(cf, 'w'))
        for r in MODEL_ROLES[1:]:
            open(os.path.join(ad, r + '.md'), 'w').write('---\nname: %s\nmodel: haiku\n---\nbody\n' % r)
        e = dict(os.environ, HARNESS_MODE_STATE=os.path.join(d, 'mode.json'), HARNESS_LOCAL_SETTINGS=loc,
                 HARNESS_AGENTS_DIR=ad, HARNESS_CONFIG=cf)
        me = os.path.abspath(__file__)
        run = lambda *a: subprocess.run([sys.executable, me, 'models'] + list(a), capture_output=True, text=True, env=e)
        r1 = run('set', 'worker', '--model', 'opus', '--effort', 'medium', '--fallback', 'sonnet,haiku')
        r2 = run('set', 'main', '--effort', 'high', '--fallback', 'opus')
        wk = open(os.path.join(ad, 'worker.md')).read()
        c.ok(r1.returncode == 0 and r2.returncode == 0 and wk == '---\nname: worker\nmodel: opus\neffort: medium\n---\nbody\n'
             and json.load(open(loc)) == {'model': 'fable', 'keep': 1, 'effortLevel': 'high', 'fallbackModel': ['opus']},
             'models: set writes agent frontmatter and main settings')
        r3 = run('fallback', 'on', 'all')
        c.ok(r3.returncode == 0 and 'model: sonnet' in open(os.path.join(ad, 'worker.md')).read()
             and json.load(open(loc)).get('model') == 'opus' and 'fallbackModel' not in json.load(open(loc))
             and 'model: haiku' in open(os.path.join(ad, 'tester.md')).read(), 'models: fallback on switches to the chain')
        run('fallback', 'off', 'all')
        c.ok(open(os.path.join(ad, 'worker.md')).read() == wk and json.load(open(loc)).get('model') == 'fable'
             and run('set', 'explorer', '--model', 'gpt-6.2-astra').returncode == 1,
             'models: fallback off restores; non-Claude models refused')
    # hx start on an existing session: shell, Claude running, busy then shell, stuck
    def sd(seq, fresh=False):
        it = iter(seq)
        return start_decision(lambda: next(it, seq[-1]), fresh, 'claude', sleep=lambda _s: None)
    c.ok(sd(['bash']) == (True, '') and sd(['claude'])[0] is False and 'already runs' in sd(['node'])[1]
         and sd(['python3', 'python3', 'zsh']) == (True, '')
         and sd(['vim'])[0] is False and 'busy (vim)' in sd(['vim'])[1] and sd(['tmux'], fresh=True) == (True, ''),
         'start: existing session sends keys only at a shell and says why otherwise')
    c.warn(bool(shutil.which('tmux')), 'tmux installed (needed only for hx tabs / panes / start)')
    # Codex
    if cfg.get('codex', {}).get('enabled', True):
        r = subprocess.run([sys.executable, CODEX, 'status'], capture_output=True, text=True, timeout=90)
        try:
            st = json.loads(r.stdout)
        except ValueError:
            st = None
        c.ok(st is not None, 'hx codex status runs and prints its state')
        if st is not None:
            c.warn(st.get('codex') != 'not installed', 'Codex CLI installed (%s)' % st.get('codex'))
            c.warn(st.get('login') == 'chatgpt', 'Codex login is a ChatGPT subscription (%s)' % st.get('login'))
        with tempfile.TemporaryDirectory(prefix='harness_codex_') as d:
            # A scratch queue under its own unset freeze lock: an owner freeze must not fail this check.
            e = dict(os.environ, HARNESS_CODEX_STATE=d, HARNESS_FREEZE_FILE=os.path.join(d, 'no-freeze.json'),
                     HARNESS_PROVIDERS_FILE=os.path.join(d, 'no-providers-off.json'))
            r = subprocess.run([sys.executable, CODEX, 'add', '--mode', 'review', '--title', 'harness verify', '--task-file',
                                os.path.join(HERE, 'CODEX.md')], capture_output=True, text=True, env=e)
            r2 = subprocess.run([sys.executable, CODEX, 'list'], capture_output=True, text=True, env=e)
            c.ok(r.returncode == 0 and 'harness verify' in r2.stdout, 'Codex queue: a task can be added and listed (scratch queue)')
            ref = 1795000000                       # fixed reference time, so the clock-time cases are stable
            lt = time.localtime(ref)
            later = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, (lt.tm_hour + 2) % 24, 0, 0, 0, 0, -1))) - ref
            later = later if later > 0 else later + 86400
            hh = (lt.tm_hour + 2) % 24
            cases = {'try again in 2 hours 5 minutes': '7500', 'You hit your usage limit.': 'none',
                     'try again at %d:00 %s' % (hh % 12 or 12, 'PM' if hh >= 12 else 'AM'): str(later),
                     'try again at %02d:00.' % hh: str(later)}
            got = {k: subprocess.run([sys.executable, CODEX, 'retry-after', '--ref', str(ref)], input=k, capture_output=True,
                                     text=True).stdout.strip() for k in cases}
            c.ok(got == cases, 'Codex limit reset time read from "try again in ..." and "try again at H:MM AM" %s'
                 % ('' if got == cases else got))
            # A limit an older parser stored as a 30-min guess (known False, text = stderr noise) is read again
            # from the note of the task whose run set it, on the next queue read.
            clock = 'try again at %d:00 %s.' % (hh % 12 or 12, 'PM' if hh >= 12 else 'AM')
            json.dump({'next': 2, 'tasks': {'cx-001': {'id': 'cx-001', 'state': 'LIMIT_REACHED',
                                                       'note': 'You hit your usage limit. ' + clock + ' ERROR thread x not found'}},
                       'limit': {'at': ref, 'until': ref + 1800, 'known': False, 'text': 'ERROR thread x not found'},
                       'runs': [{'id': 'cx-001', 'at': ref, 'state': 'LIMIT_REACHED'}]},
                      open(os.path.join(d, 'queue.json'), 'w'))
            subprocess.run([sys.executable, CODEX, 'longwait'], capture_output=True, text=True, env=e)
            lim = json.load(open(os.path.join(d, 'queue.json'))).get('limit') or {}
            c.ok(lim.get('known') is True and lim.get('until') == ref + later,
                 'a guessed Codex reset stored by an older parser is read again from the task note %s'
                 % ('' if lim.get('known') else lim))
            n = int(time.time())
            for until, want in ((n + 7300, True), (n + 1800, False)):
                json.dump({'next': 2, 'tasks': {'cx-001': {'id': 'cx-001', 'state': 'LIMIT_REACHED'}},
                           'limit': {'at': n, 'until': until, 'known': True, 'text': ''}, 'runs': []},
                          open(os.path.join(d, 'queue.json'), 'w'))
                g = subprocess.run([sys.executable, GUARD, 'longwait'], capture_output=True, text=True, env=e).stdout
                x = subprocess.run([sys.executable, CODEX, 'longwait'], capture_output=True, text=True, env=e).stdout
                c.ok(('LONG CODEX WAIT' in g) == want and ('LONG CODEX WAIT' in x) == want,
                     'Codex limit %s: %s' % ('2 h away says LONG CODEX WAIT (compact early)' if want else
                                             '30 min away says nothing', 'ok' if ('LONG CODEX WAIT' in g) == want else g[:80]))
            # After ./hx compact --codex-wait the continue prompt waits for the reset while a task waits on
            # Codex; after a plain ./hx compact it is sent at once (bug 1.0.21: it always waited, and a session
            # with other work sat idle until the reset).
            got = []
            for state, wait in (('LIMIT_REACHED', 'codex'), ('DONE', 'codex'), ('LIMIT_REACHED', '')):
                json.dump({'next': 2, 'tasks': {'cx-001': {'id': 'cx-001', 'state': state}},
                           'limit': {'at': n, 'until': n + 1800, 'known': True, 'text': ''}, 'runs': []},
                          open(os.path.join(d, 'queue.json'), 'w'))
                got.append(subprocess.run([sys.executable, GUARD, 'codexwait', wait], capture_output=True, text=True,
                                          env=e).stdout.strip())
            want = [str(n + 1800), 'none', 'none']
            c.ok(got == want, 'continue prompt after a self-compaction waits for the Codex reset only after '
                 './hx compact --codex-wait while a task waits on it %s' % ('' if got == want else got))
            # ./hx park (owner 2026-11-19): a parked session is told to do no work until the wake time.
            with tempfile.TemporaryDirectory() as pd:
                pe = dict(os.environ, HARNESS_STATE_DIR=pd)
                g = lambda *a: subprocess.run([sys.executable, GUARD] + list(a), capture_output=True, text=True,
                                              env=pe).stdout.strip()
                when = datetime.fromtimestamp(n + 7200).strftime('%Y-%m-%d %H:%M')
                got = [g('parkwhen', when) != 'bad', g('parkwhen', '2001-01-01 00:00'), g('parkwhen', 'monday'),
                       g('parknote')]
                open(os.path.join(pd, 'parked'), 'w').write('%d\n' % (n + 7200))
                got.append(g('parknote').startswith('PARKED until '))
                got.append(g('unpark').startswith('unpark: park ended') and not os.path.exists(os.path.join(pd, 'parked')))
                want = [True, 'bad', 'bad', 'none', True, True]
                c.ok(got == want, './hx park: --until parses a future time only, the PARKED note shows while parked, '
                     './hx unpark ends it %s' % ('' if got == want else got))
            # A deferred continue prompt is dropped only after a real turn (bug 1.0.23: the transcript's mtime
            # was the test, and the compaction's own entries 15 s late dropped it; the session sat idle 4 h).
            tr = os.path.join(d, 'transcript.jsonl')
            stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            open(tr, 'w').write(json.dumps({'type': 'user', 'timestamp': stamp}) + '\n')
            off, t0 = os.path.getsize(tr), time.time() - 1
            with open(tr, 'a') as f:
                for kind in ('system', 'user', 'attachment'):
                    f.write(json.dumps({'type': kind, 'timestamp': stamp}) + '\n')
            seen = [subprocess.run([sys.executable, GUARD, 'workedsince', tr, str(off), str(t0)],
                                   capture_output=True, text=True, env=e).stdout.strip()]
            open(tr, 'a').write(json.dumps({'type': 'assistant', 'timestamp': stamp}) + '\n')
            seen.append(subprocess.run([sys.executable, GUARD, 'workedsince', tr, str(off), str(t0)],
                                       capture_output=True, text=True, env=e).stdout.strip())
            c.ok(seen == ['idle', 'worked'], 'a deferred continue prompt survives the compaction\'s own transcript '
                 'entries and is dropped only after an assistant turn %s' % ('' if seen == ['idle', 'worked'] else seen))
            # bug 1.0.25: a run that timed out or hit the limit recorded no tokens; the rollout's totals count
            ch = os.path.join(d, 'codexhome')
            os.makedirs(os.path.join(ch, 'sessions', '2026', '01', '02'))
            with open(os.path.join(ch, 'sessions', '2026', '01', '02', 'rollout-x-th-verify.jsonl'), 'w') as f:
                for ts, n in (('2026-01-02T10:00:00Z', 100), ('2026-01-02T11:00:00Z', 250), ('2026-01-02T12:00:00Z', 700)):
                    f.write(json.dumps({'timestamp': ts, 'type': 'event_msg', 'payload': {'type': 'token_count',
                            'info': {'total_token_usage': {'input_tokens': n, 'output_tokens': n // 10}}}}) + '\n')
            r = subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, %r); import codex_delegate as c; '
                                'print(c.rollout_usage("th-verify", 1767351600), c.rollout_usage("none", 0))' % HERE],
                               capture_output=True, text=True, env=dict(os.environ, CODEX_HOME=ch))
            want = "{'input_tokens': 450, 'output_tokens': 45} {}"
            c.ok(r.stdout.strip() == want, 'Codex tokens of a run that never completed a turn are read from the '
                 'rollout file %s' % ('' if r.stdout.strip() == want else (r.stdout + r.stderr)[-200:]))
    else:
        print('SKIP Codex (disabled in config.json)')
    git = subprocess.run(['git', '-C', ROOT, 'check-ignore', '-q', '.claude/harness/state/x'], capture_output=True)
    c.warn(git.returncode == 0, '.claude/harness/state/ is ignored by git')
    print('%d passed, %d warnings' % (c.passes, c.warns))
    # the names go on the last line, so a tailed run still says which check failed (T-0216)
    names = ': ' + ' | '.join(w[:200] for w in c.failed) if c.failed else ''
    print('harness verify: %s (%d failures)%s' % ('PASS' if c.fails == 0 else 'FAIL', c.fails, names))
    return 0 if c.fails == 0 else 1


VERSION_RE = re.compile(r"^VERSION = '([^']+)'", re.M)


def _find_source(cfg=None):
    cfg = config() if cfg is None else cfg
    cands = [os.environ.get('HARNESS_SOURCE'), cfg.get('source'),
             os.path.expanduser('~/.claude/skills/setup-harness')]
    if os.environ.get('CLAUDE_CONFIG_DIR'):
        cands.append(os.path.join(os.environ['CLAUDE_CONFIG_DIR'], 'skills', 'setup-harness'))
    return next((c for c in cands if c and os.path.isfile(os.path.join(c, 'install.py'))), None)


def home():
    src = _find_source()
    return os.path.realpath(src) if src else None


def _read_version(install_py_path):
    try:
        with open(install_py_path, encoding='utf-8') as f:
            m = VERSION_RE.search(f.read())
        return m.group(1) if m else ''
    except Exception:
        return ''


def archive_current_session():
    """Add this pane's tmux session to the console's archived list (announce.write_archived). Returns the name, or
    None outside tmux or on a write error (the park itself stands either way)."""
    pane = os.environ.get('TMUX_PANE')
    name = tmux('display-message', '-p', '-t', pane, '#{session_name}') if os.environ.get('TMUX') and pane else ''
    if not name:
        print('archive: not inside tmux; parked, but no session was moved to the archived list')
        return None
    try:
        sys.path.insert(0, HERE)
        import announce
        names = announce.read_archived()
        if name not in names:
            announce.write_archived(names + [name])
    except Exception as exc:
        print('archive: parked, but the archived list write failed: %s' % exc)
        return None
    print('archive: session %s moved to the archived list (drag it back in the console to unarchive)' % name)
    return name


def _released_version(root):
    """VERSION at HEAD of the harness repo `root` (what projects install), else the install.py file. Bug found
    2026-12-16 at the ForgeGame close: an uncommitted VERSION raise for the next release was recorded as fixed_in."""
    if os.path.exists(os.path.join(root, '.git')):
        try:
            r = subprocess.run(['git', '-C', root, 'show', 'HEAD:install.py'], capture_output=True, text=True,
                               timeout=20)
            m = VERSION_RE.search(r.stdout) if r.returncode == 0 else None
            if m:
                return m.group(1)
        except Exception:
            pass
    return _read_version(os.path.join(root, 'install.py'))


def _source_version(src):
    """VERSION the install from `src` ships: a skill repo other than ROOT installs its last commit, so read
    install.py at HEAD; otherwise the install.py file in src."""
    if os.path.exists(os.path.join(src, '.git')) and os.path.realpath(src) != os.path.realpath(ROOT):
        try:
            r = subprocess.run(['git', '-C', src, 'show', 'HEAD:install.py'], capture_output=True, text=True,
                               timeout=20)
            m = VERSION_RE.search(r.stdout) if r.returncode == 0 else None
            return m.group(1) if m else ''
        except Exception:
            return ''
    return _read_version(os.path.join(src, 'install.py'))


def _public_merge(src: str, git) -> list[str]:
    """Update a public clone on branch `local` by merging its upstream into it. Returns notes.
    `git` runs git in src and returns (returncode, stripped stdout). A clash is aborted and filed as a harness
    ticket (once per upstream sha); the installer must not run after it."""
    import contextlib
    import io
    if git('status', '--porcelain', '--untracked-files=no')[1]:
        return ['not updated: uncommitted harness changes in %s' % src]
    notes = []
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    inst = os.path.join(src, 'install.py')
    try:
        r = subprocess.run([sys.executable, inst, '--setup-clone'], cwd=src, capture_output=True, text=True,
                           timeout=120, env=env)
        notes += [l for l in r.stdout.splitlines() if l.strip()]
    except Exception as exc:
        notes.append('clone setup failed: %s' % exc)
    sha = git('rev-parse', 'origin/main')[1]
    shown = git('show', 'origin/main:install.py')[1]
    m = VERSION_RE.search(shown) if shown else None
    ver = m.group(1) if m else sha[:12]
    try:
        r = subprocess.run(['git', '-C', src, 'merge', '--no-edit', 'origin/main'], capture_output=True,
                           text=True, timeout=60, env=env)
        rc, err = r.returncode, (r.stderr or r.stdout).strip()
    except Exception as exc:
        rc, err = 1, str(exc)
    if rc == 0:
        notes.append('merged upstream %s into local in %s' % (ver, src))
        return notes
    clashes = [l for l in git('diff', '--name-only', '--diff-filter=U')[1].splitlines() if l.strip()]
    if os.path.exists(os.path.join(src, '.git', 'MERGE_HEAD')):
        git('merge', '--abort')
    what = ('clashing files:\n' + '\n'.join(clashes)) if clashes else ('git merge said:\n' + err)
    marker = 'upstream sha %s' % sha
    inbox = os.path.join(src, 'docs', 'inbox')
    filed = False
    if os.path.isdir(inbox):
        for name in sorted(os.listdir(inbox)):
            if not name.endswith('.md'):
                continue
            try:
                with open(os.path.join(inbox, name), encoding='utf-8') as f:
                    raw = f.read()
                if marker in raw and _read_ticket(os.path.join(inbox, name)).get('status') == 'open':
                    filed = True
                    break
            except (OSError, ValueError):
                continue
    title = 'merge clash with upstream %s' % ver
    if filed:
        notes.append('merge with upstream %s clashed in %s; not updated; a ticket is already open' % (ver, src))
        return notes
    detail = ('Merging upstream %s into branch local in %s failed and was undone; local is unchanged. '
              'Resolve by hand (git merge @{u}) or fix in templates/.\n%s\n%s' % (ver, src, what, marker))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            brc = cmd_harness_bug([title, '--detail', detail, '--no-wait'])
    except (Exception, SystemExit) as exc:
        brc = 1
        buf.write(str(exc))
    if brc == 0:
        notes.append('merge with upstream %s clashed in %s; not updated; ticket filed' % (ver, src))
    else:
        notes.append('merge with upstream %s clashed in %s; not updated; could not file a ticket: %s' % (
            ver, src, buf.getvalue().strip()[-200:]))
    return notes


def cmd_update(hook=False):
    """Pull the harness repository (the skill folder) when it is behind, then run its installer here when its
    version differs from the installed one. With --hook (session start) it prints nothing when there is nothing new."""
    cfg = config()
    src = _find_source(cfg)
    if not src:
        if not hook:
            print('harness update: skill folder not found (set "source" in .claude/harness/config.json)')
        return 0 if hook else 1

    def git(*a, t=20):
        try:
            r = subprocess.run(['git', '-C', src] + list(a), capture_output=True, text=True, timeout=t,
                               env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
            return r.returncode, r.stdout.strip()
        except Exception:
            return 1, ''
    notes = []
    public = clash = False
    if os.path.isdir(os.path.join(src, '.git')):
        public = (os.path.exists(os.path.join(src, 'PUBLIC_RELEASE'))
                  and git('symbolic-ref', '-q', '--short', 'HEAD')[1] == 'local')
        rc, _ = git('fetch', '--quiet', t=12)
        behind = git('rev-list', '--count', 'HEAD..@{u}')[1] if rc == 0 else ''
        if rc != 0:
            notes.append('could not reach the harness repository; using the local copy')
        elif behind not in ('', '0') and public:
            merged = _public_merge(src, git)
            clash = any('clashed in' in n for n in merged)
            notes.extend(merged)
        elif behind not in ('', '0'):
            if git('status', '--porcelain', '--untracked-files=no')[1]:
                notes.append('%s new commit(s) upstream, not pulled: %s has local changes' % (behind, src))
            elif git('pull', '--ff-only', '--quiet')[0] == 0:
                notes.append('pulled %s new commit(s) into %s' % (behind, src))
            else:
                notes.append('%s new commit(s) upstream, not pulled: local branch has diverged in %s' % (behind, src))
    new = ''
    if public:
        try:
            pv = subprocess.run([sys.executable, os.path.join(src, 'install.py'), '--print-version'], cwd=src,
                                capture_output=True, text=True, timeout=30)
            new = pv.stdout.strip() if pv.returncode == 0 else ''
        except Exception:
            new = ''
    else:
        new = _source_version(src)
    old = cfg.get('harness_version', '')
    if new and new != old and not clash:
        # The harness's own repo installs into itself with --self-host (2026-11-20: the SessionStart update there
        # failed with "refusing to install into the skill folder or the home directory").
        own = ['--self-host'] if os.path.realpath(src) == os.path.realpath(ROOT) else []
        r = subprocess.run([sys.executable, os.path.join(src, 'install.py'), '--project-dir', ROOT] + own,
                           capture_output=True, text=True, timeout=120)
        todo = [l for l in r.stdout.splitlines() if l.startswith(('CONFLICT', 'LEGACY'))]
        if r.returncode != 0:
            notes.append('installer %s failed: %s' % (new, (r.stderr or r.stdout).strip()[-300:]))
        else:
            notes.append('HARNESS UPDATED %s -> %s in this project (uncommitted). Tell the user in one line.%s' % (
                old or '?', new, (' %d item(s) to resolve by hand, run /setup-harness:\n' % len(todo) + '\n'.join(todo[:12]))
                if todo else ' Run ./hx verify before relying on it.'))
    elif not hook and not clash:
        notes.append('harness %s is current' % (old or new))
    if notes:
        print('harness update: ' + '\n'.join(notes))
    return 0


def _state_dir():
    return os.environ.get('HARNESS_STATE_DIR') or os.path.join(ROOT, '.claude', 'harness', 'state')


def _current_boot_id():
    try:
        with open('/proc/sys/kernel/random/boot_id', encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return ''


def _record_pane_trusted(record):
    if not isinstance(record, dict):
        return True
    cur_boot = _current_boot_id()
    if not cur_boot:
        return True
    rec_boot = record.get('boot_id') or ''
    if not rec_boot:
        return False
    return rec_boot == cur_boot


def _origin_pane_record(origin_root, pane):
    """Newest session record for pane under origin_root's state/sessions, or None."""
    if not origin_root or not pane:
        return None
    sessions_dir = os.path.join(origin_root, '.claude', 'harness', 'state', 'sessions')
    if not os.path.isdir(sessions_dir):
        return None
    sess_files = []
    for name in os.listdir(sessions_dir):
        if not name.endswith('.json'):
            continue
        p = os.path.join(sessions_dir, name)
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            continue
        sess_files.append((mtime, p))
    sess_files.sort(key=lambda x: x[0], reverse=True)
    for _, p in sess_files:
        try:
            with open(p, encoding='utf-8') as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get('pane') == pane:
            return rec
    return None


def pane_alive(pane, socket=None, record=None):
    if not pane or (record is not None and not _record_pane_trusted(record)):
        return False
    args = ('-S', socket) if socket else ()
    rc, _, _ = session_api.raw(*args, 'display-message', '-p', '-t', pane, '#{pane_id}', timeout=None)
    return rc == 0


def _project_from_state(state, guard=''):
    for path in (state, guard):
        if not path:
            continue
        p = os.path.abspath(path)
        parts = p.split(os.sep)
        if len(parts) > 3 and parts[-3:-1] == ['.claude', 'harness']:
            return os.path.dirname(os.path.dirname(os.path.dirname(p)))
    return os.path.abspath(state) if state else ''


def _pane_tmux_session(pane, socket=None, root=None):
    if not pane:
        return ''
    try:
        args = (['-S', socket] if socket else []) + ['display-message', '-p', '-t', pane,
                                                      '#{session_name}\t#{pane_current_path}']
        out = tmux(*args)
        if not out:
            return ''
        if '\t' in out:
            name, path = out.split('\t', 1)
            if root and path:
                rp = os.path.realpath(path)
                rr = os.path.realpath(root)
                if rp != rr and not rp.startswith(rr + os.sep):
                    return ''
            return name.strip()
        return out.strip()
    except Exception:
        return ''


def spawn_nudge(guard, pane, text, state):
    project = _project_from_state(state, guard)
    if project:
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import announce
            tmux_name = _pane_tmux_session(pane, root=project)
            if announce.quiet_session(tmux_name, project):
                announce.append_pending(project, text)
                return
        except Exception:
            pass
    os.makedirs(state, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix='nudge_', suffix='.txt', dir=state)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    env = dict(os.environ, HARNESS_STATE_DIR=state)
    subprocess.Popen([sys.executable, guard, 'nudge', pane, path],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def wake_parked_home(guard, state, now=None):
    """Owner 2026-11-20: a parked harness session refused the bug nudge (only the owner unparks), so the filing
    project waited for nothing. A bug outranks the park: lift it via the home guard's unpark (which also stops
    the timed continue helper) and return the ./hx park command that restores it; None when not parked."""
    path = os.path.join(state, 'parked')
    try:
        with open(path, encoding='utf-8') as f:
            words = f.read().split()
        until = int((words or ['0'])[0])
    except (OSError, ValueError):
        return None
    if words[1:2] == ['owner']:
        return ''                       # 20261205-072605: an owner /park is never lifted; '' = kept
    now = time.time() if now is None else now
    if until and until <= now:
        return None                     # a timed park whose wake time has come no longer blocks
    env = dict(os.environ, HARNESS_STATE_DIR=state)
    try:
        subprocess.run([sys.executable, guard, 'unpark'], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
    if os.path.exists(path):            # the guard was missing or failed: lift the park itself
        try:
            os.remove(path)
        except OSError:
            pass
    if until:
        return './hx park --until "%s"' % time.strftime('%Y-%m-%d %H:%M', time.localtime(until))
    return './hx park'


FREEZE_LIFTED_TEXT = ('HARNESS FREEZE LIFTED: your park is lifted. Run ./hx update, ./hx verify, '
                      'then carry on from the checkpoint.')


def register_freeze_waiter():
    """After ./hx park: while the owner freeze is set, record this pane so ./hx unfreeze wakes it."""
    pane = os.environ.get('TMUX_PANE', '')
    if not pane:
        return False
    try:
        sys.path.insert(0, HERE)
        import freeze
        tmux_env = os.environ.get('TMUX', '')
        return freeze.add_waiter(ROOT, pane, tmux_env.rsplit(',', 2)[0] if tmux_env else '')
    except Exception:
        return False


def wake_freeze_waiters():
    """After ./hx unfreeze: lift the park of each session that parked during the freeze and type the lifted
    prompt into its pane. Returns the number woken; panes that are gone or no longer parked are skipped."""
    sys.path.insert(0, HERE)
    import freeze
    woken = 0
    for w in freeze.pop_waiters():
        try:                                            # one bad row must not lose the others
            root, pane, sock = str(w.get('root', '')), str(w.get('pane', '')), str(w.get('socket', '')) or None
            state = os.path.join(root, '.claude', 'harness', 'state')
            guard = os.path.join(root, '.claude', 'harness', 'ctx_guard.py')
            if not os.path.isfile(guard) or not os.path.exists(os.path.join(state, 'parked')):
                continue
            rec = _origin_pane_record(root, pane)
            if rec is None or not pane_alive(pane, sock, record=rec):
                continue                                # no session record: the pane id may be reused, skip
            archived = False
            try:
                if HERE not in sys.path:
                    sys.path.insert(0, HERE)
                import announce
                tmux_name = _pane_tmux_session(pane, sock, root=root)
                if tmux_name and tmux_name in announce.read_archived():
                    announce.append_pending(root, FREEZE_LIFTED_TEXT)
                    archived = True
            except Exception:
                pass
            if archived:
                continue
            wake_parked_home(guard, state)
            spawn_nudge(guard, pane, FREEZE_LIFTED_TEXT, state)
            woken += 1
        except Exception:
            continue
    return woken


_TICKET_KEYS = ('status', 'project', 'root', 'version', 'filed', 'pane', 'fixed_in', 'note')
HARNESS_BUG_USAGE = (
    'usage: hx harness-bug "<title>" (--detail TEXT | --detail=TEXT) [--tested TEXT | --tested=TEXT] [--incident KEY] [--no-wait]\n'
    '       hx harness-bug "<title>" --detail TEXT --reporter proposer --incident KEY --no-wait\n'
    '       hx harness-bug list\n'
    '       hx harness-bug close <id> [--note "<text>"]\n'
    '       hx harness-bug status [--clear | --incident KEY]\n'
    '       --detail is required when filing a ticket'
)


def _read_ticket(path):
    with open(path, encoding='utf-8') as f:
        text = f.read()
    head, sep, detail = text.partition('\n\n')
    lines = head.split('\n') if head else []
    title = lines[0][2:] if lines and lines[0].startswith('# ') else (lines[0] if lines else '')
    ticket = {'title': title}
    for ln in lines[1:]:
        if ': ' in ln:
            k, v = ln.split(': ', 1)
            ticket[k] = v
        elif ln.endswith(':'):
            ticket[ln[:-1]] = ''
    ticket['detail'] = detail if sep else ''
    return ticket


def _write_ticket(path, ticket):
    lines = ['# ' + ticket.get('title', '')]
    keys = _TICKET_KEYS + ('tested',) if 'tested' in ticket else _TICKET_KEYS
    for k in keys:
        v = ticket.get(k, '')
        lines.append('%s: %s' % (k, v) if v else '%s:' % k)
    if ticket.get('id'):
        for k in ('id', 'kind', 'links'):
            v = ticket.get(k, '')
            lines.append('%s: %s' % (k, v) if v else '%s:' % k)
    if 'incident' in ticket:
        lines.append('incident: ' + ticket['incident'])
    detail = ticket.get('detail', '')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n\n' + detail)


def validate_bug_fields(title, detail, version, tested):
    errors, warnings = [], []
    detail = (detail or '').strip()
    tested = (tested or '').strip()
    placeholders = {'todo', 'tbd', 'see title', '...', 'n/a', 'na', 'none', '-', '?', 'fixme', 'xxx'}
    if not (version or '').strip():
        errors.append('harness-bug: version is required')
    if detail.casefold() in placeholders or len(detail) < 20 or len(detail.split()) < 4:
        errors.append('harness-bug: --detail requires repro steps or substantive detail')
    not_run = 'not run:'
    if tested.casefold().startswith(not_run) and tested[len(not_run):].strip():
        warnings.append('harness-bug: tested: not run')
    elif len(tested) < 20 or len(tested.split()) < 4:
        warnings.append("harness-bug: no --tested given; say which checks ran or 'not run: <reason>'")
    return errors, warnings


def _harness_wait_paths(wait_file):
    """Ticket paths of the harness wait, one per line, in filing order; [] when there is no wait."""
    try:
        with open(wait_file, encoding='utf-8') as f:
            return [ln.strip() for ln in f.read().split('\n') if ln.strip()]
    except OSError:
        return []


def _notify_closed_root(root, pane, text):
    """Tell one project root that a ticket closed: a trusted live pane gets spawn_nudge through that root's
    ctx_guard (or pending.md when its session is quiet); a gone pane gets pending.md only when the session
    is quiet; else nothing. Returns 'nudged', 'queued' or 'skipped'."""
    rec = _origin_pane_record(root, pane) or {}
    if pane and _record_pane_trusted(rec) and pane_alive(pane, rec.get('tmux_socket'), record=rec):
        if root:
            try:
                if HERE not in sys.path:
                    sys.path.insert(0, HERE)
                import announce
                tmux_name = _pane_tmux_session(pane, rec.get('tmux_socket'), root=root)
                if announce.quiet_session(tmux_name, root):
                    announce.append_pending(root, text)
                    return 'queued'
            except Exception:
                pass
        spawn_nudge(
            os.path.join(root, '.claude', 'harness', 'ctx_guard.py'),
            pane,
            text,
            os.path.join(root, '.claude', 'harness', 'state'),
        )
        return 'nudged'
    if root:
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import announce
            if announce.quiet_session('', root):
                announce.append_pending(root, text)
                return 'queued'
        except Exception:
            pass
    return 'skipped'


def cmd_harness_bug(args):
    def find_incident(inbox, key):
        if os.path.isdir(inbox):
            for name in sorted(os.listdir(inbox)):
                if not name.endswith('.md'):
                    continue
                try:
                    ticket = _read_ticket(os.path.join(inbox, name))
                except (OSError, ValueError):
                    continue
                if ticket.get('incident') == key:
                    return name[:-3], ticket
        return None

    if not args or not args[0] or args[0].startswith('-'):
        print(HARNESS_BUG_USAGE)
        return 2
    sub = args[0]
    if sub == 'list':
        if len(args) > 1:
            print(HARNESS_BUG_USAGE)
            return 2
        inbox = os.path.join(ROOT, 'docs', 'inbox')
        if os.path.isdir(inbox):
            items = []
            for name in os.listdir(inbox):
                if not name.endswith('.md'):
                    continue
                p = os.path.join(inbox, name)
                if not os.path.isfile(p):
                    continue
                try:
                    t = _read_ticket(p)
                except (OSError, ValueError):
                    continue
                tid = name[:-3]
                status = t.get('status', '')
                items.append((0 if status == 'open' else 1, tid, status, t.get('project', ''), t.get('title', '')))
            items.sort(key=lambda x: (x[0], x[1]))
            for _, tid, status, proj, title in items:
                print('%s  %s  %s  %s' % (tid, status, proj, title))
        return 0
    if sub == 'status':
        if len(args) == 3 and args[1] == '--incident' and args[2].strip() and not any(
                c in args[2] for c in '\r\n'):
            h = home()
            found = find_incident(os.path.join(h, 'docs', 'inbox'), args[2]) if h else None
            if not found:
                print('unknown incident %s' % args[2])
                return 1
            tid, ticket = found
            status = 'open' if ticket.get('status') == 'open' else 'closed'
            print('%s  %s' % (tid, status))
            print('HARNESS_BUG_ID=' + tid)
            return 0
        if args[1:] not in ([], ['--clear']):
            print(HARNESS_BUG_USAGE)
            return 2
        wait_file = os.path.join(_state_dir(), 'harness_wait')
        # bug 20261202-070409: the wait holds every filed ticket (one path per line); --clear drops only the
        # fixed ones and keeps the wait while any filed bug is still open
        paths = _harness_wait_paths(wait_file)
        if args[1:] == ['--clear']:
            still = []
            for tpath in paths:
                try:
                    t = _read_ticket(tpath)
                except (OSError, ValueError):
                    continue
                if t.get('status') == 'open':
                    still.append((tpath, t))
            if not still:
                try:
                    os.remove(wait_file)
                except OSError:
                    pass
                print('harness wait cleared')
                return 0
            with open(wait_file, 'w', encoding='utf-8') as f:
                f.write(''.join(tp + '\n' for tp, _ in still))
            print('harness wait kept: %d bug(s) still open, no fix released yet: %s' % (len(still), '; '.join(
                '%s "%s"' % (os.path.basename(tp)[:-3], t.get('title', '')) for tp, t in still)))
            return 1
        if not paths:
            print('no harness wait')
            return 0
        for i, tpath in enumerate(paths):
            try:
                t = _read_ticket(tpath)
            except (OSError, ValueError):
                print('harness wait: %s (unreadable)' % tpath)
                continue
            print('%stitle: %s\nstatus: %s\nfixed_in: %s' % ('\n' if i else '', t.get('title', ''),
                                                            t.get('status', ''), t.get('fixed_in', '')))
        return 0
    if sub == 'close':
        if len(args) < 2 or not args[1] or args[1].startswith('-'):
            print(HARNESS_BUG_USAGE)
            return 2
        tid, rest = args[1], args[2:]
        if not rest:
            note = ''
        elif len(rest) == 2 and rest[0] == '--note':
            note = rest[1]
        elif len(rest) == 1 and rest[0].startswith('--note='):
            note = rest[0][len('--note='):]
        else:
            # Name the argument close does not take: the bare usage ends with the filing rule
            # ('--detail is required'), which reads as if close had been parsed as a filing.
            bad = [a for a in rest if a != '--note' and not a.startswith('--note=')]
            if bad and bad[0].startswith('-'):
                print('harness-bug close: unknown option %s; close takes only --note "<text>" '
                      '(put what was tested in the note)' % bad[0].split('=', 1)[0])
            else:
                print('harness-bug close: give the note as one --note "<text>" argument')
            print(HARNESS_BUG_USAGE)
            return 2
        ticket_path = os.path.join(ROOT, 'docs', 'inbox', tid + '.md')
        if not os.path.isfile(ticket_path):
            print('unknown ticket %s' % tid)
            return 1
        if os.path.exists(os.path.join(ROOT, 'PUBLIC_RELEASE')):
            # A public home ships what is committed: refuse to close with tracked changes still uncommitted.
            try:
                g = subprocess.run(['git', '-C', ROOT, 'status', '--porcelain', '--untracked-files=no'],
                                   capture_output=True, text=True, timeout=60)
            except FileNotFoundError:
                g = None   # no git executable: treat as clean
            except Exception as exc:  # noqa: BLE001
                print('close refused: could not check git status in %s: %s' % (ROOT, exc))
                return 1
            if g is not None and g.returncode != 0:
                print('close refused: git status failed in %s: %s' % (ROOT, (g.stderr or g.stdout or '').strip()))
                return 1
            if g is not None and g.stdout.strip():
                files = [ln[3:].strip() for ln in g.stdout.splitlines() if ln.strip()]
                print('close refused: uncommitted files in %s: %s. Commit them on `local` first, then close again.'
                      % (ROOT, ', '.join(files)))
                return 1
        ticket = _read_ticket(ticket_path)
        ver = _released_version(ROOT)
        ticket['status'] = 'fixed'
        ticket['fixed_in'] = ver
        ticket['note'] = note
        _write_ticket(ticket_path, ticket)
        if ticket.get('id'):
            try:   # the ticket store never blocks a close
                import tickets
                tickets.set_status(ticket['id'], 'fixed', note=note, project=ticket.get('project'))
            except Exception:  # noqa: BLE001
                pass
        pane = ticket.get('pane', '')
        origin_root = ticket.get('root', '')
        incident = ticket.get('incident', '')
        if incident.startswith('model:'):
            text = ('NEW MODEL %s handled by the harness session (%s): run ./hx harness-bug status --clear, '
                    'then carry on from the checkpoint.' % (incident[len('model:'):], note))
        else:
            text = (
                'HARNESS FIX RELEASED for "%s" in %s: run ./hx update, ./hx verify, '
                './hx harness-bug status --clear, then carry on from the checkpoint.'
                % (ticket.get('title', ''), ver)
            )
        how = _notify_closed_root(origin_root, pane, text)
        if how == 'queued':
            print('Closed %s (fixed in %s); origin quiet, queued in pending.md.' % (tid, ver))
        elif how == 'nudged':
            print('Closed %s (fixed in %s); origin nudged (%s).' % (tid, ver, pane))
        else:
            print('Closed %s (fixed in %s); origin not nudged (pane gone).' % (tid, ver))
        try:
            with open(os.path.join(ROOT, 'docs', 'inbox', tid + '.waiters'), encoding='utf-8') as f:
                waiters = [ln.rstrip('\r') for ln in f.read().split('\n') if ln.strip()]
        except OSError:
            waiters = []   # no sidecar: no waiters
        for line in waiters:
            w_root, _, w_pane = line.partition('\t')
            w_how = _notify_closed_root(w_root, w_pane, text)
            print('waiter %s: %s' % (w_root, {'queued': 'quiet, queued in pending.md',
                                               'nudged': 'nudged (%s)' % w_pane}.get(w_how, 'not nudged (pane gone)')))
        return 0
    title = args[0]
    flags = ('--detail', '--tested', '--incident', '--no-wait', '--reporter')
    fields = {}
    rest = iter(args[1:])
    for arg in rest:
        flag, equals, value = arg.partition('=')
        if flag not in flags or flag in fields:
            print(HARNESS_BUG_USAGE)
            return 2
        if flag == '--no-wait':
            if equals:
                print(HARNESS_BUG_USAGE)
                return 2
            fields[flag] = True
            continue
        if not equals:
            value = next(rest, None)
            # Quoted multiword values can start with -- without being options.
            if value is None or (value.startswith('--') and (
                    value.partition('=')[0] in flags or len(value.split()) == 1)):
                print(HARNESS_BUG_USAGE)
                return 2
        fields[flag] = value
    incident = fields.get('--incident')
    if incident is not None and (not incident.strip() or any(c in incident for c in '\r\n')):
        print(HARNESS_BUG_USAGE)
        return 2
    # --reporter: a non-project reporter (the proposer daemon) files under its own name. Only the
    # value 'proposer', and only together with --incident and --no-wait.
    reporter = fields.get('--reporter')
    if reporter is not None and (reporter != 'proposer' or incident is None or not fields.get('--no-wait')):
        print(HARNESS_BUG_USAGE)
        return 2
    detail = fields.get('--detail', '')
    tested = fields.get('--tested', '')
    version = config().get('harness_version', '')
    errors, warnings = validate_bug_fields(title, detail, version, tested)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 2
    for warning in warnings:
        print(warning, file=sys.stderr)
    h = home()
    if h is None:
        print('harness-bug: harness repo not found (checked HARNESS_SOURCE, config.json "source", and ~/.claude/skills/setup-harness)')
        return 1
    real_root = os.path.realpath(ROOT)
    if real_root == h and reporter is None:
        print('this is the harness repo: fix it here')
        return 1
    project = reporter if reporter is not None else os.path.basename(real_root)
    tid = time.strftime('%Y%m%d-%H%M%S') + '-' + project
    inbox = os.path.join(h, 'docs', 'inbox')
    os.makedirs(inbox, exist_ok=True)
    # Keep the lock file: unlinking it lets competing processes lock different inodes.
    import contextlib
    with (open(os.path.join(inbox, '.incident.lock'), 'a', encoding='utf-8')
          if incident is not None else contextlib.nullcontext()) as lock:
        if lock is not None:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            found = find_incident(inbox, incident)
            if found:
                found_tid, found_ticket = found
                if found_ticket.get('status') == 'open' and not fields.get('--no-wait'):
                    # Join the wait of the open ticket; waiter data lives only in the .waiters sidecar.
                    found_path = os.path.abspath(os.path.join(inbox, found_tid + '.md'))
                    state = _state_dir()
                    os.makedirs(state, exist_ok=True)
                    wait_file = os.path.join(state, 'harness_wait')
                    paths = [x for x in _harness_wait_paths(wait_file) if x != found_path]
                    with open(wait_file, 'w', encoding='utf-8') as f:     # add, never replace
                        f.write(''.join(x + '\n' for x in paths + [found_path]))
                    if real_root != found_ticket.get('root', ''):
                        sidecar = os.path.join(inbox, found_tid + '.waiters')
                        try:
                            with open(sidecar, encoding='utf-8') as f:
                                listed = [ln.split('\t', 1)[0] for ln in f.read().split('\n') if ln.strip()]
                        except OSError:
                            listed = []
                        if real_root not in listed:
                            with open(sidecar, 'a', encoding='utf-8') as f:
                                f.write('%s\t%s\n' % (real_root, os.environ.get('TMUX_PANE', '')))
                print('HARNESS_BUG_ID=' + found_tid)
                return 0
        # Two tickets from one project can arrive in the same second (bug 1.0.171: two
        # back-to-back calls got one id and the second overwrote the first). Reserve the name atomically.
        base_tid = tid
        suffix = 1
        while True:
            try:
                os.close(os.open(os.path.join(inbox, tid + '.md'), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                break
            except FileExistsError:
                tid = '%s-%d' % (base_tid, suffix)
                suffix += 1
        ticket_path = os.path.join(inbox, tid + '.md')
        ticket = {
            'title': title,
            'status': 'open',
            'project': project,
            'root': real_root,
            'version': version,
            'filed': time.strftime('%Y-%m-%d %H:%M'),
            'pane': os.environ.get('TMUX_PANE', ''),
            'fixed_in': '',
            'note': '',
            'tested': tested.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' '),
            'detail': detail,
        }
        if incident is not None:
            ticket['incident'] = incident
        try:   # the ticket store never blocks a filing; without an id the file keeps the old layout
            import tickets
            ticket['id'] = tickets.new_ticket('bug', title, detail, project)
            ticket['kind'] = 'bug'
        except Exception:  # noqa: BLE001
            pass
        _write_ticket(ticket_path, ticket)
    if not fields.get('--no-wait'):
        state = _state_dir()
        os.makedirs(state, exist_ok=True)
        wait_file = os.path.join(state, 'harness_wait')
        paths = [x for x in _harness_wait_paths(wait_file) if x != os.path.abspath(ticket_path)]
        with open(wait_file, 'w', encoding='utf-8') as f:     # bug 20261202-070409: add, never replace
            f.write(''.join(x + '\n' for x in paths + [os.path.abspath(ticket_path)]))
    sessions_dir = os.path.join(h, '.claude', 'harness', 'state', 'sessions')
    sess_files = []
    if os.path.isdir(sessions_dir):
        for name in os.listdir(sessions_dir):
            if not name.endswith('.json'):
                continue
            p = os.path.join(sessions_dir, name)
            try:
                mtime = os.path.getmtime(p)
            except OSError:
                continue
            sess_files.append((mtime, p))
    sess_files.sort(key=lambda x: x[0], reverse=True)
    target_pane = None
    target_socket = None
    for _, p in sess_files:
        try:
            with open(p, encoding='utf-8') as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not rec.get('pane') or not _record_pane_trusted(rec):
            continue
        if pane_alive(rec['pane'], rec.get('tmux_socket')):
            target_pane = rec['pane']
            target_socket = rec.get('tmux_socket')
            break
    if target_pane:
        if incident is not None and incident.startswith('model:'):
            text = (
                'NEW MODEL from %s: %s (ticket docs/inbox/%s.md). Check it yourself (model list entry, one small '
                'probe on gemini_free, ./hx route web for release notes), pitch a new family to the owner with '
                'facts, then ./hx models adopted %s or ./hx models skip %s once the owner decides.'
                % (project, incident[len('model:'):], tid, incident[len('model:'):], incident[len('model:'):])
            )
        else:
            text = (
                'HARNESS BUG from %s: "%s" (ticket docs/inbox/%s.md). '
                'Fix it in templates/, release it, then ./hx harness-bug close %s --note "...".'
                % (project, title, tid, tid)
            )
        queued = False
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import announce
            tmux_name = _pane_tmux_session(target_pane, target_socket, root=h)
            if announce.quiet_session(tmux_name, h):
                announce.append_pending(h, text)
                queued = True
        except Exception:
            pass
        if queued:
            print('Home session is quiet (parked or archived): queued in pending.md.')
        else:
            spawn_nudge(
                os.path.join(h, '.claude', 'harness', 'ctx_guard.py'),
                target_pane,
                text,
                os.path.join(h, '.claude', 'harness', 'state'),
            )
    else:
        print('No live home session found; ticket waits for the next home session.')
        if os.path.exists(os.path.join(h, 'PUBLIC_RELEASE')):
            res = ensure_harness_window(h)
            if res == 'started':
                print('Opened a harness window for the home session.')
            elif res != 'exists':
                print('start the harness session: ' + res)
    if fields.get('--no-wait'):
        print('Filed %s.' % ticket_path)
    else:
        print('Filed %s. Checkpoint now, then end the turn: do no task work until the fix arrives as a prompt.' % ticket_path)
    print('HARNESS_BUG_ID=' + tid)
    return 0


def restart_command(argv, session, config_dir=''):
    """The session's own command line without an earlier resume or continue flag, plus --resume <session>.
    config_dir: the running session's CLAUDE_CONFIG_DIR, put in front because the pane's shell may lack it
    (a `claude1` alias sets it only for the process)."""
    import shlex
    out, skip = (['CLAUDE_CONFIG_DIR=' + shlex.quote(config_dir)] if config_dir else []), False
    for a in argv:
        if skip:
            skip = False
        elif a in ('--resume', '-r'):
            skip = True
        elif not (a.startswith('--resume=') or a in ('--continue', '-c')):
            out.append(shlex.quote(a))
    return ' '.join(out + ['--resume', shlex.quote(session)])


def cmd_restart(args):
    """Update Claude Code (unless --no-update), then a detached helper types /exit into this session's tmux pane
    when the turn has ended and runs the same command line again with --resume <session id> (/update)."""
    dry = '--dry-run' in args
    pane, pid, sid = (os.environ.get(k, '') for k in ('TMUX_PANE', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'))
    if not sid:
        print('restart: CLAUDE_CODE_SESSION_ID not set; run this from inside a Claude Code session')
        return 1
    try:
        argv = [a for a in open('/proc/%s/cmdline' % pid, 'rb').read().decode().split('\0') if a]
        old = os.path.basename(os.path.realpath('/proc/%s/exe' % pid))
    except (OSError, ValueError):
        print('restart: Claude Code process (CLAUDE_PID=%r) not found' % pid)
        return 1
    command = restart_command(argv, sid, os.environ.get('CLAUDE_CONFIG_DIR', ''))
    if not pane:
        print('restart: not inside tmux; exit and run: ' + command)
        return 1
    if not dry and '--no-update' not in args:
        try:
            r = subprocess.run(['claude', 'update'], capture_output=True, text=True, timeout=300)
            print('\n'.join((r.stdout + r.stderr).strip().split('\n')[-3:]))
        except Exception as ex:
            print('restart: claude update failed (%s); restarting anyway' % ex)
    new = subprocess.run(['claude', '--version'], capture_output=True, text=True, timeout=30).stdout.split(' ')[0]
    if dry:
        print('restart (dry run): running %s, installed %s; would type: %s' % (old, new.strip(), command))
        return 0
    subprocess.Popen([sys.executable, GUARD, 'sendrestart', pane, pid, command, new.strip()], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    print('restart: running %s, installed %s; /exit when this turn ends, then: %s, then a restart prompt (log .claude/harness/state/'
          'compact.log)' % (old, new.strip(), command))
    return 0



def console_update_run(argv, timeout=30):
    """Single subprocess boundary for the updater (also used by its self-test)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def console_update(args, *, runner=console_update_run, cfg=None, harness=None, templates=None, live_dirs=None):
    import argparse
    import fcntl
    from pathlib import Path
    ap = argparse.ArgumentParser(prog='hx console update', description='Stage and safely update the Windows console from WSL.')
    ap.add_argument('--dry-run', action='store_true', help='print steps and paths without writing or stopping anything')
    ap.add_argument('--web-only', action='store_true', help='copy web assets only; running consoles reload their page')
    ap.add_argument('--no-restart', action='store_true', help='build in build-next without installing or restarting')
    ap.add_argument('--launch', action='store_true', help='launch when no installed console is running')
    ap.add_argument('--session', help='session used with --launch (default: project config)')
    ap.add_argument('--self-test', action='store_true', help='run isolated tests with stubbed process calls')
    a = ap.parse_args(args)
    if a.self_test:
        return console_update_self_test()
    if runner is console_update_run and not shutil.which('wslpath'):
        print('console update: the console is a Windows app and is built from WSL; this system is not WSL.')
        return 1
    cfg = config() if cfg is None else cfg
    harness = Path(harness or HERE)
    if templates is None:
        sources = [os.environ.get('HARNESS_SOURCE'), cfg.get('source')]
        candidates = [Path(HERE).parent / 'console']
        candidates += [Path(s) / 'templates' / 'console' for s in sources if s]
        candidates += [Path.home() / '.claude/skills/setup-harness/templates/console']
        templates = next((p for p in candidates if (p / 'Cargo.toml').is_file()), None)
    if templates is None:
        print('console update: templates not found; set HARNESS_SOURCE or config source')
        return 1
    templates = Path(templates)

    def run(argv, timeout=30):
        r = runner(argv, timeout=timeout)
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout or 'process failed').strip())
        return r.stdout.strip()

    def win(path):
        return run(['wslpath', '-w', str(path)])

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    def ps(script):
        return run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', "$ErrorActionPreference='Stop'; " + script])

    def copy(source, dest):
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns('target', 'gen', '__pycache__'))
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists() or source.read_bytes() != dest.read_bytes():
                shutil.copy2(source, dest)

    lock = updating = None
    try:
        local = run(['cmd.exe', '/c', 'echo', '%LOCALAPPDATA%'])
        if not local or '%LOCALAPPDATA%' in local:
            raise RuntimeError('LOCALAPPDATA unavailable')
        hc = Path(run(['wslpath', '-u', local + r'\HarnessConsole']))
        exe = Path(cfg.get('console_exe') or hc / 'src/target/release/HarnessConsole.exe')
        prev = exe.with_name('HarnessConsole.prev.exe')
        new = hc / 'build-next/release/HarnessConsole.exe'
        lockpath = harness / 'state/console_update.lock'
        toolchain = str(cfg.get('console', {}).get('toolchain', '1.99.1'))
        if not re.fullmatch(r'[A-Za-z0-9_.+-]+', toolchain):
            raise RuntimeError('invalid console.toolchain')
        print('console update: lock', lockpath)
        names = ['web'] if a.web_only else ['web', 'src', 'tauri.conf.json', 'Cargo.toml', 'Cargo.lock', 'build.rs', 'icons']
        for name in names:
            print('stage:', templates / name, '->', hc / 'src' / name)
        print('stage:', templates / 'web', '->', hc / 'web')
        print('write if changed (atomic; backend self-reloads):', templates / 'backend.py', '->', harness / 'console/backend.py')
        print('write if changed (voice worker, no __pycache__):', templates / 'voice', '->', harness / 'console/voice')
        if a.web_only:
            print('touch reload marker:', harness / 'state/console_reload')
        if not a.web_only:
            for name in ['build.cmd', 'launch.ps1', 'toast.ps1']:
                print('write if changed:', templates / 'windows' / name, '->', hc / name)
            if (templates / 'windows/send-session.ps1').is_file():
                print('write if changed:', templates / 'windows/send-session.ps1', '->', hc / 'send-session.ps1')
            print('build:', hc / 'build.cmd', toolchain, hc / 'build-next', 'log:', hc / 'build.log')
            if not a.no_restart:
                print('snapshot/stop only ExecutablePath:', exe)
                print('swap:', exe, '->', prev, ';', new, '->', exe)
                print('copy toast helper:', hc / 'toast.ps1', '->', exe.parent / 'toast.ps1')
                print('register shortcut:', exe.parent / 'toast.ps1', '-Register (warning on failure)')
                print('relaunch recorded command lines; monitor 10 s; restore on failure:', prev)
                if a.launch:
                    print('launch if absent:', hc / 'launch.ps1', 'session:', a.session or cfg.get('project'))
        if a.dry_run:
            return 0
        lockpath.parent.mkdir(parents=True, exist_ok=True)
        lock = lockpath.open('a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('console update: another update holds', lockpath)
            return 1
        for name in names:
            copy(templates / name, hc / 'src' / name)
        copy(templates / 'web', hc / 'web')
        # The running console may be another project's backend (from /proc): it gets the new files too,
        # or a release never reaches the backend the owner is using.
        live = sorted({harness} | set((live_dirs or live_console_harness_dirs)()), key=lambda t: t != harness)
        for target in live:
            # session_api.py sits beside the console dir and must land before the new backend.py loads it.
            api_src = templates.parent / 'harness' / 'session_api.py'
            if not api_src.is_file():
                api_src = Path(HERE) / 'session_api.py'
            api_dest = target / 'session_api.py'
            if api_src.is_file() and (not api_dest.is_file() or api_dest.read_bytes() != api_src.read_bytes()):
                shutil.copy2(api_src, api_dest)
                print('console update: session_api.py updated in', target)
            backend = templates / 'backend.py'
            installed_backend = target / 'console/backend.py'
            if backend.is_file() and (not installed_backend.exists() or backend.read_bytes() != installed_backend.read_bytes()):
                # Atomic: the running backend watches this file and re-executes itself when it changes.
                installed_backend.parent.mkdir(parents=True, exist_ok=True)
                staged = installed_backend.with_name('.backend.py.new')
                shutil.copy2(backend, staged)
                os.replace(staged, installed_backend)
                print('console update: backend.py updated in', target, '(running backend reloads itself)')
            # The code and doc scouts go beside backend.py, in both modes: the backend loads them from there.
            for name in ('code_scout.py', 'doc_scout.py', 'doc_checks.py', 'doc_dupes.py', 'design_scout.py', 'aug_input.py', 'review_store.py', 'session_send.py', 'quota_forecast.py', 'quota_autooff.py', 'token_ledger.py', 'session_view.py', 'session_wait.py'):
                scout_src, scout_dest = templates / name, target / 'console' / name
                if scout_src.is_file() and (not scout_dest.is_file() or scout_dest.read_bytes() != scout_src.read_bytes()):
                    shutil.copy2(scout_src, scout_dest)
                    print('console update: %s updated' % name)
            # The Jarvis voice worker goes beside backend.py, in both modes: the backend starts it from there.
            voice_dir = templates / 'voice'
            for source in sorted(voice_dir.rglob('*')) if voice_dir.is_dir() else []:
                relative = source.relative_to(voice_dir)
                if not source.is_file() or '__pycache__' in relative.parts:
                    continue
                dest = target / 'console/voice' / relative
                if not dest.is_file() or dest.read_bytes() != source.read_bytes():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, dest)
                    print('console update: voice/%s updated' % relative)
        if a.web_only:
            # The running console may belong to another project: touch the marker of every live backend too.
            for target in live:
                (target / 'state').mkdir(parents=True, exist_ok=True)
                (target / 'state/console_reload').touch()
                if target != harness:
                    print('console update: reload marker touched in', target)
            return 0
        updating = harness / 'state/console_updating'
        updating.parent.mkdir(parents=True, exist_ok=True)
        updating.touch()
        for name in ['build.cmd', 'launch.ps1', 'toast.ps1']:
            copy(templates / 'windows' / name, hc / name)
        if (templates / 'windows/send-session.ps1').is_file():
            copy(templates / 'windows/send-session.ps1', hc / 'send-session.ps1')
        # Through PowerShell: WSL interop escapes embedded quotes, so a quoted `cmd /c` line never runs (and paths may hold spaces).
        result = runner(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command',
                         '& %s %s %s; exit $LASTEXITCODE' % (quote(win(hc / 'build.cmd')), quote(toolchain), quote(win(hc / 'build-next')))], timeout=3600)
        if result.returncode or not re.search(r'^EXIT=0\s*$', result.stdout, re.M) or not new.is_file():
            print('console update: build failed')
            try:
                from collections import deque
                with (hc / 'build.log').open(errors='replace') as log:
                    print(''.join(deque(log, maxlen=20)), end='')
            except OSError:
                print(result.stderr or result.stdout)
            return 1
        if a.no_restart:
            return 0
        installed = win(exe)
        records = json.loads(ps("@(Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -eq %s } | Select-Object ProcessId,CommandLine) | ConvertTo-Json -Compress" % quote(installed)) or '[]')
        if isinstance(records, dict):
            records = [records]
        if any(not p.get('CommandLine') for p in records):
            raise RuntimeError('cannot record installed console command line; refusing to stop it')
        commands = [p['CommandLine'] for p in records]
        # Validate explicit launch arguments before stopping anything.
        if not records and a.launch:
            session = a.session or cfg.get('project')
            distro = os.environ.get('WSL_DISTRO_NAME')
            if not session or not distro:
                raise RuntimeError('--launch requires WSL_DISTRO_NAME and --session or project config')
        def stop_records(items):
            for p in items:
                ps("$p=Get-CimInstance Win32_Process -Filter 'ProcessId=%d'; if ($p -and $p.ExecutablePath -eq %s) { Stop-Process -Id $p.ProcessId -Force; Wait-Process -Id $p.ProcessId -Timeout 10 -ErrorAction SilentlyContinue }" % (int(p['ProcessId']), quote(installed)))
        def relaunch(lines):
            ids = []
            try:
                for line in lines:
                    output = ps("$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=%s;CurrentDirectory=%s}; if ($r.ReturnValue -ne 0) { throw ('launch failed: Win32_Process.Create returned ' + $r.ReturnValue) }; $r.ProcessId" % (quote(line), quote(win(hc))))
                    ids.append({'ProcessId': int(output)})
                if ids:
                    ps("$ids=@(%s); for ($i=0; $i -lt 10; $i++) { Start-Sleep -Seconds 1; foreach ($id in $ids) { if (-not (Get-Process -Id $id -ErrorAction SilentlyContinue)) { throw 'relaunched console exited' } } }" % ','.join(str(p['ProcessId']) for p in ids))
            except Exception:
                stop_records(ids)
                raise
        had_old = exe.exists()
        swapped = False
        moved_old = False
        try:
            stop_records(records)
            if had_old:
                os.replace(exe, prev)
                moved_old = True
            exe.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(new, exe)
            swapped = True
            if commands:
                relaunch(commands)
            elif a.launch:
                ps('& %s -Distro %s -Backend %s -Session %s -Exe %s' % tuple(quote(v) for v in (win(hc / 'launch.ps1'), distro, str(harness / 'console/backend.py'), session, installed)))
        except Exception as error:
            if moved_old:
                os.replace(prev, exe)
            elif swapped:
                exe.unlink()
            try:
                relaunch(commands)
            except Exception as rollback_error:
                print('console update: old console relaunch failed:', rollback_error)
            print('console update: rolled back:', error)
            return 2
        try:
            copy(templates / 'windows/toast.ps1', exe.parent / 'toast.ps1')
            run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                 '-File', win(exe.parent / 'toast.ps1'), '-Register'])
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print('console update: warning: toast registration failed:', error)
        print('console update: complete')
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('console update:', error)
        return 1
    finally:
        if updating is not None:
            try:
                updating.unlink()
            except OSError:
                pass
        if lock is not None:
            lock.close()


def console_update_self_test():
    import contextlib
    import fcntl
    import io
    from pathlib import Path
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        templates = root / 'templates'
        for name in ['web/index.html', 'src/main.rs', 'icons/icon.ico', 'tauri.conf.json', 'Cargo.toml', 'Cargo.lock', 'build.rs', 'windows/build.cmd', 'windows/launch.ps1', 'windows/toast.ps1', 'voice/jarvis_voice.py', 'voice/__pycache__/jarvis_voice.pyc']:
            p = templates / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(name)
        hc = root / 'HarnessConsole'
        harness = root / 'harness'
        other = root / 'other-project-harness'
        exe = hc / 'src/target/release/HarnessConsole.exe'
        exe.parent.mkdir(parents=True)
        exe.write_text('old')
        calls = []
        mode = ['ok']
        failed = [False]
        def runner(argv, timeout=30):
            calls.append(argv)
            out = ''
            rc = 0
            if argv[:2] == ['cmd.exe', '/c']:
                out = 'C:\\Local'
            elif argv[0] == 'wslpath':
                out = str(hc) if argv[1] == '-u' else argv[2]
            elif argv[0] == 'powershell.exe' and 'build.cmd' in argv[-1]:
                (hc / 'build.log').write_text('build diagnostic\n')
                rc = int(mode[0] == 'build-fail')
                out = 'EXIT=%d\n' % rc
                if not rc:
                    new = hc / 'build-next/release/HarnessConsole.exe'
                    new.parent.mkdir(parents=True, exist_ok=True)
                    new.write_text('new')
            elif argv[0] == 'powershell.exe':
                script = argv[-1]
                if script == '-Register' and mode[0] == 'register-fail':
                    rc = 1
                if 'ConvertTo-Json' in script:
                    out = json.dumps([{'ProcessId': 123, 'CommandLine': '"console.exe" --session test'}])
                elif 'Invoke-CimMethod' in script:
                    out = '456'
                elif 'Start-Sleep' in script and mode[0] == 'launch-fail' and not failed[0]:
                    failed[0] = True
                    rc = 1
            return subprocess.CompletedProcess(argv, rc, out, 'stub failure' if rc else '')
        def invoke(*args):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                rc = console_update(list(args), runner=runner, cfg={}, harness=harness, templates=templates,
                                    live_dirs=lambda: {other})
            return rc, output.getvalue()
        before = sorted((str(p.relative_to(root)), p.read_bytes()) for p in root.rglob('*') if p.is_file())
        rc, output = invoke('--dry-run')
        assert rc == 0 and str(exe) in output and 'build-next' in output and 'toast.ps1' in output
        assert before == sorted((str(p.relative_to(root)), p.read_bytes()) for p in root.rglob('*') if p.is_file())
        assert not any(c[0] == 'powershell.exe' for c in calls)
        print('dry-run: PASS')
        mode[0] = 'build-fail'
        calls.clear()
        rc, output = invoke()
        assert rc == 1 and 'build diagnostic' in output and exe.read_text() == 'old'
        assert not any(c[0] == 'powershell.exe' and 'build.cmd' not in c[-1] for c in calls)
        print('build failure: PASS')
        mode[0] = 'ok'
        assert invoke()[0] == 0 and exe.read_text() == 'new'
        assert exe.with_name('HarnessConsole.prev.exe').read_text() == 'old'
        assert (exe.parent / 'toast.ps1').read_text() == 'windows/toast.ps1'
        assert (hc / 'toast.ps1').read_text() == 'windows/toast.ps1'
        assert sum(c[-1] == '-Register' for c in calls) == 1
        print('swap, toast copy/registration and previous exe: PASS')
        assert (harness / 'console/voice/jarvis_voice.py').read_text() == 'voice/jarvis_voice.py'
        assert not (harness / 'console/voice/__pycache__').exists()
        print('voice worker copy: PASS')
        mode[0] = 'register-fail'
        calls.clear()
        rc, output = invoke()
        assert rc == 0 and 'warning: toast registration failed' in output and exe.read_text() == 'new'
        assert sum(c[-1] == '-Register' for c in calls) == 1
        print('registration failure warning: PASS')
        exe.write_text('old')
        mode[0] = 'launch-fail'
        assert invoke()[0] == 2 and exe.read_text() == 'old'
        print('relaunch rollback: PASS')
        with (harness / 'state/console_update.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.clear()
            rc, output = invoke()
            assert rc == 1 and 'another update' in output
            assert not any(c[0] == 'powershell.exe' or c[:2] == ['cmd.exe', '/d'] for c in calls)
        print('held lock: PASS')
        calls.clear()
        (templates / 'web/index.html').write_text('updated web')
        source_before = (hc / 'src/src/main.rs').read_bytes()
        assert invoke('--web-only')[0] == 0
        assert (hc / 'web/index.html').read_text() == 'updated web'
        assert (hc / 'src/web/index.html').read_text() == 'updated web'
        assert (harness / 'state/console_reload').is_file()
        assert exe.read_text() == 'old' and (hc / 'src/src/main.rs').read_bytes() == source_before
        assert not any(c[0] == 'powershell.exe' or c[:2] == ['cmd.exe', '/d'] for c in calls)
        print('web-only: PASS')
        (templates / 'backend.py').write_text('backend v2')
        (templates / 'voice/jarvis_voice.py').write_text('voice v2')
        assert invoke('--web-only')[0] == 0
        assert (harness / 'console/backend.py').read_text() == 'backend v2'
        assert not (harness / 'console/.backend.py.new').exists()
        assert (harness / 'console/voice/jarvis_voice.py').read_text() == 'voice v2'
        # The running console may be another project's backend: it gets the new backend too.
        assert (other / 'console/backend.py').read_text() == 'backend v2'
        assert (other / 'state/console_reload').is_file()
        voice_stamp = (harness / 'console/voice/jarvis_voice.py').stat().st_mtime_ns
        time.sleep(0.01)
        assert invoke('--web-only')[0] == 0
        assert (harness / 'console/voice/jarvis_voice.py').stat().st_mtime_ns == voice_stamp, 'unchanged voice file rewritten'
        print('backend copy: PASS')
        mode[0] = 'ok'
        calls.clear()
        assert invoke('--no-restart')[0] == 0 and exe.read_text() == 'old'
        assert not any(c[0] == 'powershell.exe' and 'build.cmd' not in c[-1] for c in calls)
        print('no-restart: PASS')
    print('console update self-test: PASS')
    return 0


def live_console_harness_dirs():
    """The .claude/harness folders of every running console backend (from /proc, Linux only)."""
    from pathlib import Path
    found = set()
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            argv = (proc / 'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        for arg in argv:
            text = arg.decode('utf-8', 'replace')
            if text.endswith('/console/backend.py') and os.path.isabs(text):
                found.add(Path(text).parent.parent)
    return found


CONSOLE_VIEWS = ('terminal', 'ops', 'voice', 'night', 'route', 'colab')
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


def console_view_write(state_dir, view):
    """Write the console_view stamp JSON {view, n} (n = time_ns) into state_dir by atomic replace.

    Raises ValueError for a view outside CONSOLE_VIEWS. Sends no input and touches no window.
    Returns the written payload."""
    if view not in CONSOLE_VIEWS:
        raise ValueError('unknown view %r (expected one of: %s)' % (view, ', '.join(CONSOLE_VIEWS)))
    os.makedirs(state_dir, exist_ok=True)
    payload = {'view': view, 'n': time.time_ns()}
    fd, tmp = tempfile.mkstemp(prefix='.console_view.', dir=state_dir)
    try:
        with os.fdopen(fd, 'w') as fh:
            json.dump(payload, fh)
        os.replace(tmp, os.path.join(state_dir, 'console_view'))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return payload


def _png_scan(data):
    """(width, height, one_colour) of PNG bytes; stops decoding at the first second colour."""
    import zlib
    pos, ihdr, idat = len(PNG_SIGNATURE), None, []
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], 'big')
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if len(body) != length:
            raise ValueError('truncated %s chunk' % kind.decode('latin-1'))
        pos += 12 + length
        if kind == b'IHDR':
            ihdr = body
        elif kind == b'IDAT':
            idat.append(body)
        elif kind == b'IEND':
            break
    if ihdr is None or len(ihdr) != 13:
        raise ValueError('missing IHDR chunk')
    width, height = int.from_bytes(ihdr[0:4], 'big'), int.from_bytes(ihdr[4:8], 'big')
    depth, ctype, interlace = ihdr[8], ihdr[9], ihdr[12]
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if channels is None or depth not in (1, 2, 4, 8, 16):
        raise ValueError('unsupported colour type %d / bit depth %d' % (ctype, depth))
    if width <= 16 or height <= 16:
        return width, height, None
    if interlace:
        raise ValueError('interlaced PNG is not supported')
    if not idat:
        raise ValueError('no IDAT chunk')
    try:
        raw = zlib.decompress(b''.join(idat))
    except zlib.error as exc:
        raise ValueError('corrupt image data: %s' % exc)
    bpp = max(1, channels * depth // 8)
    stride = (width * channels * depth + 7) // 8
    usable = stride if depth >= 8 else (width * channels * depth) // 8
    prev, first = bytearray(stride), None
    for y in range(height):
        start = y * (stride + 1)
        if start + 1 + stride > len(raw):
            raise ValueError('truncated image data')
        ftype, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 255
        elif ftype == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 255
        elif ftype != 0:
            raise ValueError('bad filter type %d' % ftype)
        row = bytes(line[:usable])
        if first is None:
            unit = row[:bpp]
            if row != unit * (len(row) // len(unit)) + row[len(row) - len(row) % len(unit):]:
                return width, height, False
            first = row
        elif row != first:
            return width, height, False
        prev = line
    return width, height, True


def console_shot_validate(png_path):
    """Check a console capture: (True, 'WxH PNG: path') or (False, clear error).

    Rejects a missing, empty or non-PNG file and a blank or tiny capture (width or height <= 16, or one colour)."""
    if not os.path.isfile(png_path):
        return False, 'capture missing: %s' % png_path
    with open(png_path, 'rb') as fh:
        data = fh.read()
    if not data:
        return False, 'capture is empty: %s' % png_path
    if not data.startswith(PNG_SIGNATURE):
        return False, 'capture is not a PNG (bad signature): %s' % png_path
    try:
        width, height, one_colour = _png_scan(data)
    except ValueError as exc:
        return False, 'capture is not a valid PNG (%s): %s' % (exc, png_path)
    if width <= 16 or height <= 16:
        return False, 'capture too small (%dx%d, width and height must be > 16): %s' % (width, height, png_path)
    if one_colour:
        return False, 'capture is blank (one colour, %dx%d): %s' % (width, height, png_path)
    return True, '%dx%d PNG: %s' % (width, height, png_path)


def console_view_cmd(args):
    """hx console view NAME: write the console_view stamp; no input, no window."""
    if len(args) != 1:
        print('usage: hx console view <%s>' % '|'.join(CONSOLE_VIEWS))
        return 2
    try:
        # The running console may belong to another project: write the stamp for every live backend too.
        payload = console_view_write(os.path.join(HERE, 'state'), args[0])
        for target in live_console_harness_dirs():
            if os.path.realpath(str(target)) != os.path.realpath(HERE):
                console_view_write(os.path.join(str(target), 'state'), args[0])
    except ValueError as exc:
        print('console view:', exc)
        return 2
    print('console view: %s (n=%d)' % (payload['view'], payload['n']))
    return 0


def _console_capture_script():
    from pathlib import Path
    candidates = [Path(HERE) / 'console', Path(HERE).parent / 'console']
    candidates += [Path(s) / 'templates' / 'console' for s in (os.environ.get('HARNESS_SOURCE'),) if s]
    candidates += [Path.home() / '.claude/skills/setup-harness/templates/console']
    return next((str(p / 'capture-window.ps1') for p in candidates if (p / 'capture-window.ps1').is_file()), None)


CONSOLE_ICONIC_PS = (
    'Add-Type \'using System; using System.Runtime.InteropServices; public class HxIconic '
    '{ [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h); }\'; '
    '$p = Get-Process HarnessConsole -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } '
    '| Select-Object -First 1; if (-not $p) { "none" } elseif ([HxIconic]::IsIconic($p.MainWindowHandle)) '
    '{ "minimized" } else { "normal" }')


def console_shot(args, runner=subprocess.run, sleep=time.sleep):
    """hx console shot OUT.png [--view NAME]: view, wait ~3.5 s (the backend polls every 2 s), PrintWindow capture, reject blank/tiny.

    Never restores, raises or focuses the window; a minimized window fails."""
    import argparse
    ap = argparse.ArgumentParser(prog='hx console shot')
    ap.add_argument('out')
    ap.add_argument('--view')
    a = ap.parse_args(args)
    if a.view is not None:
        try:
            console_view_write(os.path.join(HERE, 'state'), a.view)
        except ValueError as exc:
            print('console shot:', exc)
            return 2
        sleep(3.5)
    script = _console_capture_script()
    if not script:
        print('console shot: capture-window.ps1 not found')
        return 1
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    try:
        def winpath(path):
            r = runner(['wslpath', '-w', path], capture_output=True, text=True, timeout=10)
            if r.returncode or not r.stdout.strip():
                raise OSError('wslpath failed for %s' % path)
            return r.stdout.strip()
        state = runner(['powershell.exe', '-NoProfile', '-Command', CONSOLE_ICONIC_PS],
                       capture_output=True, text=True, timeout=30)
        if (state.stdout or '').strip() == 'minimized':
            print('console shot: the HarnessConsole window is minimized; PrintWindow cannot capture it '
                  '(not restored: restore it by hand)')
            return 1
        target = winpath(os.path.dirname(out)).rstrip('\\') + '\\' + os.path.basename(out)
        result = runner(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', winpath(script),
                         '-OutputPath', target], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        print('console shot: capture failed:', exc)
        return 1
    text = ((result.stdout or '') + (result.stderr or '')).strip()
    if text:
        print(text)
    if result.returncode:
        print('console shot: capture-window.ps1 exited %d' % result.returncode)
        return 1
    ok, message = console_shot_validate(out)
    print('console shot:', message)
    return 0 if ok else 1


def cmd_console(args):
    """Launch the shared Windows console; console_exe is a WSL /mnt/c path."""
    import argparse
    if args[:1] == ['update']:
        return console_update(args[1:])
    if args[:1] == ['view']:
        return console_view_cmd(args[1:])
    if args[:1] == ['shot']:
        return console_shot(args[1:])
    ap = argparse.ArgumentParser(prog='hx console')
    ap.add_argument('--session')
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args(args)
    cfg = config()
    distro = os.environ.get('WSL_DISTRO_NAME', '')
    exe = cfg.get('console_exe')
    if not exe:
        # Resolve LOCALAPPDATA on the Windows host without reading user config.
        try:
            result = subprocess.run(['cmd.exe', '/c', 'echo', '%LOCALAPPDATA%'],
                                    capture_output=True, text=True, timeout=10)
            if result.returncode or '%LOCALAPPDATA%' in result.stdout or not result.stdout.strip():
                raise OSError('LOCALAPPDATA unavailable')
            windows = result.stdout.strip() + r'\HarnessConsole\src\target\release\HarnessConsole.exe'
            exe = subprocess.check_output(['wslpath', '-u', windows], text=True).strip()
        except (OSError, subprocess.SubprocessError):
            exe = '<unresolved %LOCALAPPDATA%/HarnessConsole/src/target/release/HarnessConsole.exe; set console_exe>'
    backend = os.path.join(HERE, 'console', 'backend.py')
    if a.check:
        print('exe:', exe, '\nbackend:', backend, '\ndistro:', distro)
        return subprocess.run([sys.executable, backend, '--self-test']).returncode
    session = a.session or tmux('display-message', '-p', '#{session_name}') or cfg.get('project')
    if not distro or not session or not os.path.isfile(exe):
        print('console requires WSL_DISTRO_NAME, a session, and an existing console_exe')
        return 1
    # Start it through launch.ps1, a Windows process: started from WSL the exe got a /mnt/c command line that
    # `console update` could not relaunch (Win32_Process.Create 9), and launch.ps1 writes last-launch.txt, which
    # the exe reads when a shortcut starts it with no arguments (owner: no sessions showed).
    launcher = os.path.join(os.path.dirname(exe), '..', '..', '..', 'launch.ps1')
    if os.path.isfile(launcher):
        def winpath(path):
            return subprocess.check_output(['wslpath', '-w', os.path.normpath(path)], text=True).strip()
        result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', winpath(launcher),
                                 '-Distro', distro, '-Backend', backend, '-Session', session, '-Exe', winpath(exe)],
                                capture_output=True, text=True, timeout=60)
        out = (result.stdout + result.stderr).strip()
        if out:
            print(out)
        return result.returncode
    subprocess.Popen([exe, '--distro', distro, '--backend', backend, '--session', session],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return 0

GRAPH_IGNORE_DEFAULT = (
    '# written by ./hx graph; edit freely, it is never overwritten\n'
    '.claude/\n'
    'graphify-out/\n'
    'node_modules/\n'
    'build/\n'
    'dist/\n'
    'target/\n'
    'out/\n'
    '.venv/\n'
    'venv/\n'
    '__pycache__/\n'
    '*.min.js\n'
    '*.map\n'
)
GRAPH_USAGE = 'usage: hx graph [--check|--hook]'


def _graph_paths():
    state = os.path.join(HERE, 'state')
    os.makedirs(state, exist_ok=True)
    return os.path.join(state, 'graph.pid'), os.path.join(state, 'graph.log')


def graph_status(root, cfg, now=None):
    if now is None:
        now = time.time()
    gcfg = cfg.get('graph', {}) if isinstance(cfg, dict) else {}
    graph_json = os.path.join(root, 'graphify-out', 'graph.json')
    mtime = None
    try:
        mtime = os.path.getmtime(graph_json)
    except OSError:
        mtime = None
    age_s = None if mtime is None else now - mtime

    def res(state, reason, pid=None):
        return {'state': state, 'age_s': age_s, 'reason': reason, 'pid': pid}

    if gcfg.get('enabled') is False:
        return res('off', 'disabled in config (graph.enabled is false)')
    if shutil.which('graphify') is None:
        return res('no_tool', 'graphify is not installed')
    if not os.path.exists(os.path.join(root, '.git')):
        return res('not_repo', 'not a git repository')
    pidfile = _graph_paths()[0]
    if os.path.exists(pidfile):
        try:
            with open(pidfile, 'r', encoding='utf-8') as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            return res('building', 'build running (pid %d)' % pid, pid)
        except Exception:
            try:
                os.remove(pidfile)
            except OSError:
                pass
    if mtime is None:
        return res('missing', 'graphify-out/graph.json does not exist')
    max_age_days = gcfg.get('max_age_days', 3)
    if age_s > max_age_days * 86400:
        return res('stale', 'older than %s days' % max_age_days)
    try:
        r = subprocess.run(['git', '-C', root, 'log', '-1', '--format=%ct'],
                           capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and mtime < int(r.stdout.strip()):
            return res('stale', 'a newer commit exists')
    except Exception:
        pass
    return res('fresh', 'up to date')


def graph_start(root, cfg):
    ignore = os.path.join(root, '.graphifyignore')
    if not os.path.exists(ignore):
        with open(ignore, 'w', encoding='utf-8') as f:
            f.write(GRAPH_IGNORE_DEFAULT)
    pidfile, logfile = _graph_paths()
    argv = ['timeout', str(cfg.get('graph', {}).get('timeout_s', 1800)), 'nice', '-n', '19']
    if shutil.which('ionice'):
        argv += ['ionice', '-c3']
    argv += ['graphify', 'update', root]
    cmd = ' '.join(shlex.quote(a) for a in argv)
    script = '%s; rm -f %s' % (cmd, shlex.quote(pidfile))
    log = open(logfile, 'ab')
    try:
        proc = subprocess.Popen(['sh', '-c', script], cwd=root, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        log.close()
    with open(pidfile, 'w', encoding='utf-8') as f:
        f.write(str(proc.pid))
    return proc.pid


def _graph_age_text(age_s):
    if age_s is None:
        return 'n/a'
    if age_s < 48 * 3600:
        return '%.1f h' % (age_s / 3600.0)
    return '%d d' % int(age_s // 86400)


def cmd_graph(args):
    if args == ['--hook']:
        try:
            st = graph_status(ROOT, config())
            if st['state'] in ('missing', 'stale'):
                graph_start(ROOT, config())
        except Exception:
            pass
        return 0
    if args not in ([], ['--check']):
        print(GRAPH_USAGE)
        return 2
    cfg = config()
    st = graph_status(ROOT, cfg)
    if args == ['--check']:
        print('graph: %s (%s, %s)' % (st['state'], _graph_age_text(st['age_s']), st['reason']))
        return 0 if st['state'] == 'fresh' else 1
    if st['state'] == 'building':
        print('graph: build already running (pid %s)' % st['pid'])
        return 0
    if st['state'] in ('off', 'no_tool', 'not_repo'):
        print('graph: %s' % st['reason'])
        return 1
    pid = graph_start(ROOT, cfg)
    print('graph: building in the background (pid %s), log .claude/harness/state/graph.log' % pid)
    return 0


ANNOUNCE_USAGE = (
    'usage: hx announce "<text>" [--hold]\n'
    '       hx announce list\n'
    '       hx announce clear [ID]'
)


def cmd_announce(args):
    if not args:
        print(ANNOUNCE_USAGE)
        return 2
    if args[0] in ('-h', '--help', 'help'):
        print(ANNOUNCE_USAGE)
        return 0
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import announce
    except Exception as exc:
        print('announce: unavailable (%s)' % exc, file=sys.stderr)
        return 1
    sub = args[0]
    if sub == 'list':
        if len(args) != 1:
            print(ANNOUNCE_USAGE)
            return 2
        try:
            records = announce.list_all()
        except Exception as exc:
            print('announce: %s' % exc, file=sys.stderr)
            return 1
        if not records:
            print('no announcements')
            return 0
        for r in records:
            ts = r.get('time')
            tstr = (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
                    if isinstance(ts, (int, float)) else str(ts or ''))
            print('#%s  %s  hold=%s  cleared=%s  %s' % (
                r.get('id'), tstr, bool(r.get('hold')), bool(r.get('cleared')), r.get('text', '')))
        return 0
    if sub == 'clear':
        if len(args) > 2:
            print(ANNOUNCE_USAGE)
            return 2
        target_id = None
        if len(args) == 2:
            try:
                target_id = int(args[1])
            except ValueError:
                print('announce clear: ID must be an integer')
                print(ANNOUNCE_USAGE)
                return 2
        try:
            res = announce.clear_and_resume(target_id)
        except Exception as exc:
            print('announce: %s' % exc, file=sys.stderr)
            return 1
        cleared = res.get('cleared') or []
        if not cleared:
            print('announce: no active hold to clear')
            return 0
        for r in cleared:
            print('cleared %s: %s' % (r.get('id'), r.get('text', '')))
        for s in res.get('sent') or []:
            print('resume %s: typed=%d pending=%d busy=%d' % (
                s.get('id'), len(s.get('typed') or []), len(s.get('pending') or []), len(s.get('busy') or [])))
        return 0
    hold = False
    parts = []
    for a in args:
        if a == '--hold':
            hold = True
        elif a.startswith('-'):
            print(ANNOUNCE_USAGE)
            return 2
        else:
            parts.append(a)
    text = ' '.join(parts).strip()
    if not text:
        print(ANNOUNCE_USAGE)
        return 2
    try:
        res = announce.send(text, hold=hold)
    except Exception as exc:
        print('announce: %s' % exc, file=sys.stderr)
        return 1
    print('announce %s%s' % (res.get('id'), ' (hold)' if hold else ''))
    for kind in ('typed', 'pending', 'busy'):
        for name in res.get(kind) or []:
            print('%s: %s' % (kind, name))
    return 0


PROPOSER_USAGE = (
    'usage: hx proposer status [--json]\n'
    '       hx proposer done ID --why TEXT\n'
    '       hx proposer drop ID --why TEXT\n'
    '       hx proposer stats [--days N]\n'
    '       hx proposer mode [auto|manual]'
)


def _proposer_finding_line(f):
    title = str(f.get('title') or '').strip()
    title = title.splitlines()[0] if title else ''
    loc = ''
    if f.get('file'):
        loc = str(f.get('file'))
        if f.get('line') not in (None, ''):
            loc += ':%s' % f.get('line')
    tag = ('[score=%s category=%s] ' % (f.get('score'), f.get('category') or '-')) if f.get('score') is not None else ''
    return '  %s  %s%s%s' % (f.get('id'), tag, title, ('  (%s)' % loc) if loc else '')


def cmd_proposer(args):
    if not args or args[0] in ('-h', '--help', 'help'):
        print(PROPOSER_USAGE)
        return 0 if args else 2
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import proposer_daemon
        import proposer_inbox
        import providers
    except Exception as exc:
        print('proposer: unavailable (%s)' % exc, file=sys.stderr)
        return 1
    sub, rest = args[0], args[1:]
    if sub == 'status':
        as_json = '--json' in rest
        if any(a != '--json' for a in rest):
            print(PROPOSER_USAGE)
            return 2
        enabled = providers.proposer_enabled()
        try:
            st = proposer_daemon.get_status()
        except Exception as exc:
            st = {'error': str(exc)}
        try:
            found = proposer_inbox.open(ROOT)
        except Exception as exc:
            print('proposer: %s' % exc, file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({'daemon': st, 'open': found}, indent=2, default=str))
            return 0
        if not enabled:
            print('Proposer is off')
        if st.get('error'):
            print('daemon: status unavailable (%s)' % st['error'])
        else:
            d = st.get('daemon') or {}
            print('daemon: %s' % (('running (pid %s)' % d.get('pid')) if d.get('alive') else 'not running'))
            print('current: project=%s mode=%s last=%s' % (st.get('project') or '-', st.get('mode') or '-',
                                                          st.get('last') or '-'))
            print('registered projects: %s' % st.get('project_count', len(st.get('projects') or {})))
        drive = st.get('drive')
        if not drive:
            try:
                drive = proposer_daemon.get_drive()
            except Exception as exc:
                drive = 'unavailable (%s)' % exc
        print('drive: %s' % drive)
        print('open findings: %d' % len(found))
        for f in found:
            print(_proposer_finding_line(f))
        return 0
    if sub in ('done', 'drop'):
        fid, why, i, has_why = None, None, 0, False
        while i < len(rest):
            a = rest[i]
            if a == '--why':
                has_why = True
                why = rest[i + 1] if i + 1 < len(rest) else ''
                i += 2
                continue
            if a.startswith('--why='):
                has_why = True
                why = a[len('--why='):]
            elif fid is None and not a.startswith('-'):
                fid = a
            else:
                print(PROPOSER_USAGE)
                return 2
            i += 1
        if not fid:
            print('proposer %s: missing ID' % sub)
            return 2
        if not has_why or not str(why or '').strip():
            print('proposer %s: --why TEXT is required and must not be empty' % sub)
            return 2
        try:
            ids = {str(f.get('id')) for f in proposer_inbox.open(ROOT)}
        except Exception as exc:
            print('proposer: %s' % exc, file=sys.stderr)
            return 1
        if str(fid) not in ids:
            print('no open finding %s' % fid)
            return 1
        try:
            getattr(proposer_inbox, sub)(ROOT, fid, why)
        except Exception as exc:
            print('proposer: %s' % exc, file=sys.stderr)
            return 1
        print('proposer %s %s: %s' % (sub, fid, why))
        return 0
    if sub == 'stats':
        days = 7
        if rest:
            if len(rest) != 2 or rest[0] != '--days':
                print(PROPOSER_USAGE)
                return 2
            try:
                days = int(rest[1])
            except ValueError:
                print(PROPOSER_USAGE)
                return 2
            if days <= 0:
                print(PROPOSER_USAGE)
                return 2
        try:
            import proposer_profile
            home = proposer_daemon.home_dir()
            roots = list(proposer_daemon.load_projects(home))
            print(proposer_profile.format_stats(proposer_profile.stats(home, roots, days=days)))
        except Exception as exc:
            print('proposer: %s' % exc, file=sys.stderr)
            return 1
        return 0
    if sub == 'mode':
        if len(rest) > 1 or (rest and rest[0] not in ('auto', 'manual')):
            print(PROPOSER_USAGE)
            return 2
        try:
            if rest:
                proposer_daemon.set_drive(rest[0])
                print('drive: %s' % rest[0])
            else:
                print('drive: %s' % proposer_daemon.get_drive())
        except Exception as exc:
            print('proposer: %s' % exc, file=sys.stderr)
            return 1
        return 0
    print(PROPOSER_USAGE)
    return 2


def cmd_park_override(args):
    """hx park-override [MIN|off|status]: the owner's time window for ./hx unpark --remote."""
    sys.path.insert(0, HERE)
    import park_override
    now = int(time.time())
    if args == ['off']:
        park_override.revoke()
        return 0
    if args == ['status']:
        until = park_override.active(now)
        print('%d min remaining' % ((until - now + 59) // 60) if until else 'inactive')
        return 0
    try:
        minutes = int(args[0]) if args else park_override.DEFAULT_MIN
    except ValueError:
        minutes = None
    if minutes is None or len(args) > 1:
        print('usage: hx park-override [MIN|off|status]')
        return 2
    until = park_override.grant(minutes, now=now)
    print('park override active for %d min (until %s): external sessions may run ./hx unpark --remote'
          % ((until - now) // 60, time.strftime('%H:%M', time.localtime(until))))
    return 0


STATUSLINE_USAGE = 'usage: hx statusline [full|min|show]'


def statusline_mode():
    """'full' or 'min'; a missing (or unknown) `statusline` key in config.json means 'min'."""
    cfg = _load(_models_paths()[0])
    return 'full' if isinstance(cfg, dict) and cfg.get('statusline') == 'full' else 'min'


def _statusline_context(data):
    """'ctx 45k/120k' (context size / ceiling) from ctx_guard, or '' when nothing is measured yet."""
    import ctx_guard as ctx
    # A new session's transcript may not exist yet: never show another session's size in its place.
    transcript = data.get('transcript_path')
    if not isinstance(transcript, str) or not transcript:   # an int would open a file descriptor
        transcript = ctx.newest_transcript()
    tokens = ctx.inspect(transcript)[0] if transcript else 0
    return 'ctx %dk/%dk' % (tokens // 1000, round(ctx.WINDOW * ctx.CEILING) // 1000) if tokens else ''


def _statusline_quota(data):
    """'5h 13% wk 31%' from the spend guard's fresh usage-cache reading: a file read, never the meter script."""
    import ctx_guard as ctx
    import spend_guard as sg
    guard = sg._guard()
    reading = guard._usage_reading(0)
    if reading is None:
        return ''
    found = {}
    for name, _label, value, _level, reset in guard._allowance_levels(reading):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        at = ctx.reset_epoch(reset, reading.get('ts'))
        try:
            found[name] = 0 if at is not None and at <= time.time() else round(value)   # reset passed: a new window
        except (ValueError, OverflowError):
            continue
    return ' '.join('%s %d%%' % (label, found[name]) for name, label in (('session', '5h'), ('week', 'wk'))
                    if name in found)


def _statusline_park(data):
    import ctx_guard as ctx
    return 'parked' if ctx.park_until()[0] else ''


def statusline_render():
    """The line Claude Code shows; its status JSON is on stdin. Local files only, and never an error."""
    try:
        data = json.loads(sys.stdin.read())
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    parts = []
    try:
        mode = statusline_mode()
    except Exception:
        mode = 'min'
    if mode == 'full':
        for part in (_statusline_context, _statusline_quota, _statusline_park):
            try:
                parts.append(part(data))
            except Exception:
                pass   # an unavailable part is left out
    print(' | '.join(p for p in parts if p))
    return 0


def cmd_statusline(args):
    """hx statusline [full|min|show]; --render is the hidden call from .claude/settings.json."""
    if '--render' in args:
        return statusline_render()
    if args in ([], ['show']):
        print('statusline: ' + statusline_mode())
        return 0
    if args not in (['full'], ['min']):
        print(STATUSLINE_USAGE)
        return 2
    path = _models_paths()[0]
    try:
        cfg = _load(path, strict=True)
    except (OSError, ValueError):
        cfg = None
    if not isinstance(cfg, dict):
        print('statusline: %s is not readable as a JSON object; nothing written' % path)   # never wipe a broken config
        return 1
    cfg['statusline'] = args[0]
    _save(path, cfg)
    print('statusline: ' + args[0])
    return 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    global CALLER_CWD
    try:
        CALLER_CWD = os.getcwd()
    except OSError:
        CALLER_CWD = None
    os.chdir(ROOT)
    if cmd == 'announce':
        return cmd_announce(sys.argv[2:])
    if cmd == 'proposer':
        return cmd_proposer(sys.argv[2:])
    if cmd == 'console':
        return cmd_console(sys.argv[2:])
    if cmd == 'spend':
        return cmd_spend(sys.argv[2:])
    if cmd == 'gemini-cap':
        return cmd_gemini_cap(sys.argv[2:])
    if cmd == 'colab':
        return cmd_colab(sys.argv[2:])
    if cmd == 'gpu':
        return cmd_gpu(sys.argv[2:])
    if cmd == 'cpu':
        return cmd_cpu(sys.argv[2:])
    if cmd == 'disk':
        return cmd_disk(sys.argv[2:])
    if cmd == 'status':
        return cmd_status()
    if cmd == 'statusline':
        return cmd_statusline(sys.argv[2:])
    if cmd == 'compact':
        return subprocess.run([sys.executable, GUARD, 'compact'] + sys.argv[2:]).returncode
    archive = cmd == 'archive'
    if archive:     # owner /archive: an owner park that also moves this session to the archived list
        cmd, sys.argv = 'park', [sys.argv[0], 'park', '--owner'] + [a for a in sys.argv[2:] if a != '--owner']
    if cmd == 'park':
        rc = subprocess.run([sys.executable, GUARD, 'compact', '--park'] + sys.argv[2:]).returncode
        if archive and rc == 0:
            archive_current_session()
        # a timed park wakes at its reset, not at unfreeze; an owner /park (--owner) wakes at neither. The parked
        # file says whether --owner was taken (bug 20261211-055436-VoiceCloner: a model-run --owner is a model park)
        try:
            owner = open(os.path.join(os.environ.get('HARNESS_STATE_DIR') or os.path.join(HERE, 'state'),
                                      'parked')).read().split()[1:2] == ['owner']
        except OSError:
            owner = False
        if rc == 0 and not owner and not any(a.startswith('--until') for a in sys.argv[2:]):
            register_freeze_waiter()
        return rc
    if cmd == 'unpark':
        if '--remote' in sys.argv[2:]:
            rest = [a for a in sys.argv[2:] if a != '--remote']
            # a malformed --only must not fall back to None, which unparks every project
            if rest and not (len(rest) == 2 and rest[0] == '--only' and rest[1] and not rest[1].startswith('--')):
                print('usage: hx unpark --remote [--only NAME]')
                return 2
            sys.path.insert(0, HERE)
            import park_override
            result = park_override.unpark_remote(only=rest[1] if rest else None)
            if result['refused']:
                print(result['reason'])
                return 3
            for name in result['unparked']:
                print('unparked: %s' % name)
            for name in result['skipped']:      # names only; whether it was unparked tells the two cases apart
                print('skipped: %s (%s)' % (name, 'unparked, but not messaged: session busy or typing failed'
                                            if name in result['unparked']
                                            else 'invalid session record or unpark failed'))
            for name, command in result['restore'].items():
                print('restore %s: %s' % (name, command))
            return 0
        return subprocess.run([sys.executable, GUARD, 'unpark']).returncode
    if cmd == 'park-override':
        return cmd_park_override(sys.argv[2:])
    if cmd == 'verify':
        return cmd_verify()
    if cmd == 'tabs':
        return cmd_tabs(missing='--missing' in sys.argv[2:])
    if cmd == 'panes':
        return cmd_panes()
    if cmd == 'start':
        return cmd_start(sys.argv[2:])
    if cmd == 'update':
        return cmd_update('--hook' in sys.argv[2:])
    if cmd == 'harness-bug':
        return cmd_harness_bug(sys.argv[2:])
    if cmd == 'ticket':
        try:
            import ticket_cli
        except ImportError as exc:
            print('ticket: ticket_cli is not available: %s' % exc)
            return 1
        return ticket_cli.main(sys.argv[2:])
    if cmd == 'graph':
        return cmd_graph(sys.argv[2:])
    if cmd == 'mode':
        return cmd_mode(sys.argv[2:])
    if cmd == 'models':
        return cmd_models(sys.argv[2:])
    if cmd == 'explore':
        return cmd_explore(sys.argv[2:])
    if cmd == 'digest':
        return cmd_digest(sys.argv[2:])
    if cmd in ('freeze', 'unfreeze'):
        sys.path.insert(0, HERE)
        import freeze
        rc = freeze.main(sys.argv[1:] if cmd == 'unfreeze' else sys.argv[2:])
        if cmd == 'unfreeze' and freeze.state() is None:
            print('harness freeze: woke %d parked session(s)' % wake_freeze_waiters())
        return rc
    if cmd == 'provider':                               # 1.0.206: /codex off, /gemini off (machine-wide)
        sys.path.insert(0, HERE)
        import providers
        return providers.main(sys.argv[2:])
    if cmd == 'quota':                                  # forecast note, then the providers the system switched off
        try:
            sys.path.insert(0, HERE)
            import quota_note
            lines = [quota_note.note() or 'quota: no watch or hard meters']
            _, autooff, _ = quota_note.load()
            # autooff.json also holds 'last_on', a map of re-enable times, not a provider
            lines += ['%s switched off by the system' % name for name in autooff if name != 'last_on']
            print('\n'.join(lines))
        except Exception:
            print('quota: forecast unavailable')
        return 0
    if cmd == 'route':
        return subprocess.call([sys.executable, os.path.join(HERE, 'route_run.py')] + sys.argv[2:])
    if cmd == 'restart':
        return cmd_restart(sys.argv[2:])
    if cmd == 'updates':
        args = sys.argv[2:]
        if '--apply' in args:
            return subprocess.run([sys.executable, os.path.join(HERE, 'tool_updates.py'), 'apply']
                                  + [x for x in args if x != '--apply']).returncode
        return subprocess.run([sys.executable, os.path.join(HERE, 'tool_updates.py'), 'status'] + args).returncode
    if cmd == 'rename':
        sys.path.insert(0, HERE)
        import rename_project
        return rename_project.main(sys.argv[2:])
    if cmd == 'selftest':
        sys.path.insert(0, HERE)
        import selftest
        return selftest.main(sys.argv[2:], ROOT)
    if cmd == 'release':
        sys.path.insert(0, HERE)
        import release
        return release.main(sys.argv[2:], ROOT)
    if cmd == 'codex':
        os.execv(sys.executable, [sys.executable, CODEX] + sys.argv[2:])
    print(__doc__.strip())
    return 0 if cmd in ('', 'help', '-h', '--help') else 1


if __name__ == '__main__':
    sys.exit(main())
