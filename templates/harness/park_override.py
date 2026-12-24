"""Owner override window for lifting parked sessions remotely.

Stores one machine-wide file, park_override.json in announce.state_dir():
{"until": <epoch int>, "set_at": <epoch int>}.
Standard library only, plus sibling modules announce and spend_guard.
"""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import announce  # noqa: E402
from spend_guard import _invocation_text, tool_name  # noqa: E402

DEFAULT_MIN = 30
MAX_MIN = 120
PARK_REQUEST_MAX_S = 3600

_REFUSED_REASON = 'no owner override active: the owner types ! ./hx park-override 30'
_LIFTED_MESSAGE = (
    'hx: park lifted by the owner for 30 minutes. '
    'Run ./hx unpark if parked, then carry on from the checkpoint.'
)
_ALL_LIFTED_MESSAGE = (
    'hx: park lifted by the owner (/unpark all). Run ./hx unpark if parked, then carry on from the checkpoint.'
)
# The same shape as the spend-resume guard: any word boundary before the harness command, so a wrapper
# (env, sudo, VAR=1, python3 harness.py) does not hide it.
_COMMAND_RE = re.compile(r'(?:^|[\s/;&|(`])(?:hx|hg|harness\.py)\s+park-override\b(?!-)')


def path():
    return os.path.join(announce.state_dir(), 'park_override.json')


def grant(minutes=DEFAULT_MIN, now=None):
    if isinstance(minutes, bool):
        raise ValueError('minutes must be numeric: %r' % (minutes,))
    try:
        value = minutes if isinstance(minutes, int) else float(minutes)
    except (TypeError, ValueError):
        raise ValueError('minutes must be numeric: %r' % (minutes,)) from None
    if not math.isfinite(value):
        raise ValueError('minutes must be numeric: %r' % (minutes,))
    clamped = int(max(1, min(value, MAX_MIN)))
    set_at = int(time.time() if now is None else now)
    until = set_at + clamped * 60
    target = path()
    directory = os.path.dirname(target) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.park_override.json.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps({'until': until, 'set_at': set_at}))
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return until


def _is_epoch(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def active(now=None):
    try:
        with open(path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return 0
        until = data.get('until')
        set_at = data.get('set_at')
        if not (_is_epoch(until) and _is_epoch(set_at)):
            return 0
        current = time.time() if now is None else now
        if until > current:
            return int(until)
        return 0
    except Exception:
        return 0


def revoke():
    try:
        os.unlink(path())
    except FileNotFoundError:
        pass


def owner_command(payload):
    if not isinstance(payload, dict):
        return False
    raw_tool = payload.get('tool_name')
    if not isinstance(raw_tool, str) or not raw_tool:
        return False
    tool = tool_name(raw_tool)
    tool_input = payload.get('tool_input')
    if not isinstance(tool_input, dict):
        return False
    if tool == 'bash':
        text = tool_input.get('command')
        if not isinstance(text, str) or not text:
            return False
    elif tool == 'ctx_execute':
        if tool_input.get('language') != 'shell':
            return False
        text = tool_input.get('code')
        if not isinstance(text, str) or not text:
            return False
    else:
        return False
    normalized = _invocation_text('bash', text)
    return bool(_COMMAND_RE.search(normalized))


def _valid_session(rec):
    return (isinstance(rec, dict)
            and isinstance(rec.get('tmux'), str) and bool(rec['tmux'])
            and isinstance(rec.get('pane'), str) and bool(rec['pane'])
            and isinstance(rec.get('project'), str) and bool(rec['project'])
            and isinstance(rec.get('busy'), bool))


def parked_projects(sessions=None):
    try:
        items = announce.live_sessions() if sessions is None else sessions
        out = []
        for rec in items:
            if not _valid_session(rec):
                continue
            parked_file = os.path.join(rec['project'], '.claude', 'harness', 'state', 'parked')
            try:
                if not os.path.isfile(parked_file):
                    continue
                with open(parked_file, 'r', encoding='utf-8') as f:
                    f.read()
            except Exception:
                continue
            out.append(rec)
        return out
    except Exception:
        return []


def _unpark_one(rec, message, result, now_ts, typer, runner):
    """Lift the park of one session record, type message into its pane when idle, and record the outcome in result.

    A record that is not parked changes nothing. A busy session is lifted, not typed into: it is in both
    result['unparked'] and result['skipped']."""
    if not _valid_session(rec):
        if isinstance(rec, dict) and isinstance(rec.get('tmux'), str) and rec['tmux']:
            label = rec['tmux']
        elif isinstance(rec, dict) and isinstance(rec.get('project'), str) and rec['project']:
            label = rec['project']
        else:
            label = repr(rec)
        result['skipped'].append(label)
        return

    tmux = rec['tmux']
    pane = rec['pane']
    project = rec['project']
    busy = rec['busy']

    state_dir = os.path.join(project, '.claude', 'harness', 'state')
    parked_file = os.path.join(state_dir, 'parked')
    if not os.path.exists(parked_file):
        return

    try:
        with open(parked_file, 'r', encoding='utf-8') as f:
            words = f.read().split()

        if len(words) > 1 and words[1] == 'owner':
            restore_cmd = './hx park --owner'
        else:
            try:
                epoch = int(words[0]) if words else 0
            except ValueError:
                epoch = 0
            if epoch > now_ts:
                stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))
                restore_cmd = './hx park --until "%s"' % stamp
            else:
                restore_cmd = './hx park'

        ctx_guard = os.path.join(project, '.claude', 'harness', 'ctx_guard.py')
        env = dict(os.environ)
        env['HARNESS_STATE_DIR'] = state_dir
        runner([sys.executable, ctx_guard, 'unpark'], env=env, timeout=10)

        try:
            os.unlink(parked_file)
        except FileNotFoundError:
            pass

        result['unparked'].append(tmux)
        result['restore'][tmux] = restore_cmd

        if busy:
            result['skipped'].append(tmux)
        else:
            typer(pane, message)
    except Exception:
        if tmux not in result['skipped']:
            result['skipped'].append(tmux)


def unpark_remote(only=None, sessions=None, now=None, type_fn=None, run=None):
    if not active(now):
        return {
            'refused': True,
            'reason': _REFUSED_REASON,
            'unparked': [],
            'restore': {},
            'skipped': [],
        }

    result = {
        'refused': False,
        'reason': '',
        'unparked': [],
        'restore': {},
        'skipped': [],
    }

    try:
        now_ts = time.time() if now is None else now
        runner = subprocess.run if run is None else run
        typer = announce._tmux_type if type_fn is None else type_fn

        only_set = None
        if only is not None:
            only_set = {only} if isinstance(only, str) else set(only)

        items = list(announce.live_sessions() if sessions is None else sessions)
    except Exception:
        return result

    for rec in items:
        if only_set is not None:
            if not isinstance(rec, dict):
                continue
            rec_tmux = rec.get('tmux')
            rec_proj = rec.get('project')
            if not ((isinstance(rec_tmux, str) and rec_tmux in only_set)
                    or (isinstance(rec_proj, str) and rec_proj in only_set)):
                continue

        _unpark_one(rec, _LIFTED_MESSAGE, result, now_ts, typer, runner)

    return result


def _run_quiet(argv, **kwargs):
    """subprocess.run with the child's output dropped: unpark_all runs inside the prompt hook, whose stdout is JSON."""
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, **kwargs)


def unpark_all(sessions=None, now=None, type_fn=None, run=None, skip_pane=None):
    """Lift every parked session (owner and timed parks) on the owner's typed /unpark all; needs no override window.

    Archived sessions stay parked and are listed in result['archived']; the record on skip_pane is left alone."""
    result = {
        'refused': False,
        'reason': '',
        'unparked': [],
        'restore': {},
        'skipped': [],
        'archived': [],
    }
    now_ts = time.time() if now is None else now
    runner = _run_quiet if run is None else run
    typer = announce._tmux_type if type_fn is None else type_fn
    archived = announce.read_archived()

    for rec in list(announce.live_sessions() if sessions is None else sessions):
        if isinstance(rec, dict):
            if skip_pane is not None and rec.get('pane') == skip_pane:
                continue
            tmux = rec.get('tmux')
            if tmux in archived:
                project = rec.get('project')
                if (tmux not in result['archived'] and isinstance(project, str)
                        and os.path.exists(os.path.join(project, '.claude', 'harness', 'state', 'parked'))):
                    result['archived'].append(tmux)
                continue
        _unpark_one(rec, _ALL_LIFTED_MESSAGE, result, now_ts, typer, runner)

    return result


def is_park_all(prompt):
    """True only for the owner's typed '/park all' (surrounding whitespace ignored)."""
    return re.fullmatch(r'/park\s+all', (prompt or '').strip()) is not None


def _state_file(project, name):
    return os.path.join(project, '.claude', 'harness', 'state', name)


def request_park(project):
    """Mark a busy project's session to be parked when its turn ends."""
    announce._atomic_write(_state_file(project, 'park_requested'), '%d\n' % time.time())


def clear_park_request(project):
    """Remove the park request marker. Never raises."""
    try:
        os.remove(_state_file(project, 'park_requested'))
    except Exception:
        pass


def park_requested(project, now=None):
    """True for a marker at most PARK_REQUEST_MAX_S old in a project that is not parked; else removes the marker."""
    try:
        with open(_state_file(project, 'park_requested'), encoding='utf-8') as f:
            age = (time.time() if now is None else now) - int(f.read())
        if 0 <= age <= PARK_REQUEST_MAX_S and not os.path.exists(_state_file(project, 'parked')):
            return True
    except Exception:
        pass
    clear_park_request(project)
    return False


def _claude_panes():
    """IDs of the panes running Claude Code (the command test of announce.live_sessions); empty when tmux fails."""
    try:
        return {row['pane'] for row in announce.session_api.panes() if row['command'] in ('claude', 'node')}
    except Exception:
        return set()


def park_all(sessions=None, type_fn=None, skip_pane=None):
    """Park every live session on the owner's typed /park all: type /park when idle, mark it for turn end when busy.

    Each entry of the result lists tmux names; 'skipped' holds only the session on skip_pane."""
    result = {
        'parked': [],
        'queued': [],
        'already_parked': [],
        'archived': [],
        'failed': [],
        'skipped': [],
    }
    typer = announce._tmux_type if type_fn is None else type_fn
    archived = announce.read_archived()
    claude_panes = _claude_panes()

    for rec in list(announce.live_sessions() if sessions is None else sessions):
        fields = rec if isinstance(rec, dict) else {}
        label = str(fields.get('tmux') or fields.get('project') or repr(rec))
        if skip_pane is not None and fields.get('pane') == skip_pane:
            entry = 'skipped'
        elif fields.get('tmux') in archived:
            entry = 'archived'
        elif not _valid_session(rec):
            entry = 'failed'
        elif os.path.exists(_state_file(rec['project'], 'parked')):
            entry = 'already_parked'
        elif rec['pane'] not in claude_panes:
            entry = 'failed'
        else:
            try:
                if rec['busy']:
                    request_park(rec['project'])
                    entry = 'queued'
                else:
                    typer(rec['pane'], '/park')
                    entry = 'parked'
            except Exception:
                entry = 'failed'
        result[entry].append(label)

    return result
