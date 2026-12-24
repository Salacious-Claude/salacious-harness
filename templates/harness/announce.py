"""Global announcements and the quiet gate for archived/parked sessions.

Spec: docs/specs/2026-12-16-announce-design.md. Standard library only; never imports harness.py, ctx_guard.py or
backend.py. Every write is atomic (temp file in the same directory, then os.replace). Every reader fails open: a
missing or garbage file yields empty / not quiet and never raises.
"""
import glob
import json
import os
import tempfile
import time

import session_api


def state_dir():
    """HARNESS_ANNOUNCE_DIR if set, else ~/.claude/harness-announce. Created on write, not on read."""
    env = os.environ.get('HARNESS_ANNOUNCE_DIR')
    if env:
        return env
    return os.path.join(os.path.expanduser('~'), '.claude', 'harness-announce')


def _atomic_write(path, text):
    d = os.path.dirname(path) or '.'
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.' + os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_text(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except Exception:
        return ''


# ---- archived list ----

def _archived_path():
    return os.path.join(state_dir(), 'archived.json')


def read_archived():
    try:
        data = json.loads(_read_text(_archived_path()))
    except Exception:
        return []
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        return []
    return list(data)


def write_archived(names):
    if not isinstance(names, list):
        raise ValueError('archived names must be a list')
    out = []
    for n in names:
        if not isinstance(n, str) or not n or '/' in n or '\n' in n:
            raise ValueError('bad archived session name: %r' % (n,))
        if n not in out:
            out.append(n)
    _atomic_write(_archived_path(), json.dumps(out))
    return out


# ---- quiet gate ----

def is_parked(project, now=None):
    """Mirror of backend._read_parked for a readable record. A park file that cannot be read or parsed counts
    as parked, as ctx_guard reads it (the file exists), so nothing is typed into that session. Never raises."""
    path = os.path.join(project, '.claude', 'harness', 'state', 'parked')
    try:
        with open(path) as f:
            words = f.read().split()
        until = int(words[0])
        owner = len(words) > 1 and words[1] == 'owner'
        if until > 0 and not owner and until <= (time.time() if now is None else now):
            return False
        return True
    except FileNotFoundError:
        return False
    except Exception:
        return os.path.lexists(path)


def quiet_session(tmux_name, project, now=None):
    try:
        if tmux_name in read_archived():
            return True
    except Exception:
        pass
    return is_parked(project, now)


# ---- pending relay ----

def pending_path(project):
    # ./hx verify only (T-0218, T-0219): its hooks run against this project's files, and a live queued note showed in
    # the self-test's output (and was consumed by it).
    if os.environ.get('HARNESS_PENDING_FILE'):
        return os.environ['HARNESS_PENDING_FILE']
    return os.path.join(project, '.claude', 'harness', 'state', 'pending.md')


def append_pending(project, text):
    path = pending_path(project)
    old = _read_text(path)
    if old and not old.endswith('\n'):
        old += '\n'
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    _atomic_write(path, old + '[%s] %s\n' % (stamp, text))


def take_pending(project):
    return _read_text(pending_path(project))


def clear_pending(project):
    _atomic_write(pending_path(project), '')


# ---- announcements ----

def _ann_path():
    return os.path.join(state_dir(), 'announcements.jsonl')


def list_all():
    out = []
    for line in _read_text(_ann_path()).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get('id'), int) and not isinstance(rec.get('id'), bool):
            out.append(rec)
    return out


def _write_all(records):
    _atomic_write(_ann_path(), ''.join(json.dumps(r) + '\n' for r in records))


def add(text, hold=False, now=None):
    records = list_all()
    rid = 1 + max([r['id'] for r in records] or [0])
    rec = dict(id=rid, time=time.time() if now is None else now, text=text, hold=bool(hold), cleared=False)
    records.append(rec)
    _write_all(records)
    return rec


def _active_hold(r):
    return bool(r.get('hold')) and not r.get('cleared')


def clear(id=None):
    records = list_all()
    cleared = []
    for r in records:
        if _active_hold(r) and (id is None or r['id'] == id):
            r['cleared'] = True
            cleared.append(r)
    if cleared:
        _write_all(records)
    return cleared


# ---- seen state ----

def _seen_path(session):
    safe = str(session).replace('/', '_').replace('\n', '_') or '_'
    return os.path.join(state_dir(), 'seen', safe)


def _read_seen(session):
    try:
        return int(_read_text(_seen_path(session)).strip())
    except Exception:
        return 0


def mark_seen(session, id):
    if int(id) > _read_seen(session):
        _atomic_write(_seen_path(session), '%d\n' % int(id))


def _note(r):
    if _active_hold(r):
        return 'ANNOUNCE %s (hold, until cleared): %s' % (r['id'], r.get('text', ''))
    return 'ANNOUNCE %s: %s' % (r['id'], r.get('text', ''))


def unseen_notes(session, mark=True):
    records = list_all()
    seen = _read_seen(session)
    notes = [_note(r) for r in records if r['id'] > seen or _active_hold(r)]
    if mark and records:
        top = max(r['id'] for r in records)
        if top > seen:
            mark_seen(session, top)
    return notes


# ---- live sessions ----

def _tmux_list_panes():
    if not session_api.has_tmux():
        return []
    try:
        out = session_api.list_panes(
            '#{pane_current_command}\t#{session_name}\t#{pane_id}\t#{pane_current_path}',
            timeout=10, encoding=None)
    except Exception:
        return []
    # Only Claude Code panes: typing into a feed tab or a shell reaches nobody and,
    # through mark_seen, hides the note from the session that owns the tab.
    return [rest for cmd, _, rest in (line.partition('\t') for line in out.splitlines())
            if cmd in ('claude', 'node')]


def _harness_root(path):
    p = os.path.abspath(path)
    while True:
        if os.path.isdir(os.path.join(p, '.claude', 'harness')):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


def _pane_record(root, pane):
    """Newest session record for pane under root's state/sessions (mirror of harness._origin_pane_record)."""
    sessions_dir = os.path.join(root, '.claude', 'harness', 'state', 'sessions')
    files = []
    for p in glob.glob(os.path.join(glob.escape(sessions_dir), '*.json')):
        try:
            files.append((os.path.getmtime(p), p))
        except OSError:
            continue
    files.sort(key=lambda x: x[0], reverse=True)
    for _, p in files:
        try:
            with open(p, encoding='utf-8') as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get('pane') == pane:
            return rec
    return None


def live_sessions(list_panes=None):
    try:
        lines = (list_panes or _tmux_list_panes)() or []
    except Exception:
        return []
    out = []
    for line in lines:
        parts = line.rstrip('\n').split('\t')
        if len(parts) < 3:
            continue
        name, pane, path = parts[0], parts[1], '\t'.join(parts[2:])
        try:
            root = _harness_root(path)
            if not root:
                continue
            rec = _pane_record(root, pane)
        except Exception:
            continue
        # The record's 'busy' is a state name ('idle', 'busy', 'compacting'), not a bool.
        busy = rec.get('busy') not in (None, False, '', 'idle') if rec else False
        out.append(dict(tmux=name, pane=pane, project=root, busy=busy))
    return out


# ---- send ----

def _tmux_type(pane, text):
    session_api.send(pane, text, how='type', unchecked_timeout=10)


def send(text, hold=False, sessions=None, type_fn=None, now=None):
    rec = add(text, hold=hold, now=now)
    msg = 'ANNOUNCE %d: %s' % (rec['id'], text)
    typer = type_fn or _tmux_type
    result = {'id': rec['id'], 'pending': [], 'typed': [], 'busy': []}
    for s in (sessions if sessions is not None else live_sessions()):
        if quiet_session(s['tmux'], s['project'], now):
            append_pending(s['project'], msg)
            result['pending'].append(s['tmux'])
        elif s.get('busy'):
            result['busy'].append(s['tmux'])
        else:
            typer(s['pane'], msg)
            mark_seen(s['tmux'], rec['id'])
            result['typed'].append(s['tmux'])
    return result


def clear_and_resume(id=None, sessions=None, type_fn=None, now=None):
    cleared = clear(id)
    sent = []
    for r in cleared:
        sent.append(send('RESUME: hold %s cleared: %s' % (r['id'], r.get('text', '')),
                         sessions=sessions, type_fn=type_fn, now=now))
    return {'cleared': cleared, 'sent': sent}
