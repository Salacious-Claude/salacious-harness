#!/usr/bin/env python3
"""Send one message to any tmux session the harness manages (Grok Bot).

Builds only on mechanisms the harness already has:
  * sessions are tmux sessions (same list-sessions query as backend.inventory());
  * a session's Claude pane is `=NAME:0.0` (as NewProjects.deliver / ProjectActions use);
  * readiness is the backend's claude_ready() check (claude/node in the pane, idle prompt,
    no trust/login/approval screen);
  * delivery is aug_input.send_text() (bracketed paste + Enter) under the cooperative
    InputLease writer lock shared with the console composer (state/aug_input).

CLI:
  python3 session_send.py list [--json]
  python3 session_send.py send NAME "message" [--dry-run] [--wait SECONDS] [--force] [--json]
  echo "message" | python3 session_send.py send NAME - [--json]
"""
import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(HERE)
_SESSION_API = None
MAX_MESSAGE = 64 * 1024
CLAUDE_IDLE_PROMPT = r'(?m)^\s*[\u276f>]\s*$'
# Same words as backend.claude_ready(); not 'permission'/'allow' (the ready status line says 'bypass permissions on').
BLOCKING_WORDS = ('trust', 'quick safety check', 'do you want to', 'sign in', 'log in', 'login', 'yes, proceed')
SESSION_NAME = re.compile(r'^[^\x00-\x1f\x7f:.=$%][^\x00-\x1f\x7f:.]{0,127}$')


class SendError(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def load_aug_input(harness_dir=None):
    candidates = [os.path.join(HERE, 'aug_input.py')]
    if harness_dir:
        candidates.append(os.path.join(harness_dir, 'console', 'aug_input.py'))
    env_path = os.environ.get('HARNESS_AUG_INPUT')
    if env_path:
        candidates.append(env_path)
    for path in candidates:
        if path and os.path.isfile(path):
            spec = importlib.util.spec_from_file_location('_session_send_aug_input', path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise SendError('harness', 'aug_input.py not found; pass --harness-dir')


def default_harness_dir(name=None, run=None):
    """Find the harness dir holding config.json / state/aug_input."""
    parent = os.path.dirname(HERE)
    if os.path.isfile(os.path.join(parent, 'config.json')):
        return parent
    env_dir = os.environ.get('HARNESS_DIR')
    if env_dir and os.path.isfile(os.path.join(env_dir, 'config.json')):
        return env_dir
    if name:
        try:
            spath = tmux('display-message', '-p', '-t', '=' + name + ':0.0', '#{session_path}', run=run).strip()
            candidate = os.path.join(spath, '.claude', 'harness')
            if spath and os.path.isfile(os.path.join(candidate, 'config.json')):
                return candidate
        except SendError:
            pass
    return None


def _session_api():
    global _SESSION_API
    if _SESSION_API is None:
        for directory in (os.path.join(HARNESS_DIR, 'harness'), HARNESS_DIR):
            path = os.path.join(directory, 'session_api.py')
            if os.path.isfile(path):
                spec = importlib.util.spec_from_file_location('_session_send_session_api', path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                _SESSION_API = module
                break
        else:
            raise FileNotFoundError('session_api.py not found')
    return _SESSION_API


def tmux(*args, run=None):
    result = _session_api().raw_bytes(*args, run=run or None)
    if result.returncode:
        raise SendError('tmux', 'tmux %s failed: %s' % (args[0], os.fsdecode(result.stderr or b'').strip()[:200]))
    return os.fsdecode(result.stdout)


def valid_session_name(name):
    return isinstance(name, str) and bool(SESSION_NAME.match(name)) and not name.startswith('-')


def list_sessions(run=None):
    try:
        lines = tmux('list-sessions', '-F', '#{session_id} #{q:session_name} #{q:session_path}', run=run).splitlines()
    except SendError:
        return []
    rows = []
    for line in lines:
        try:
            sid, name, path = shlex.split(line)
        except ValueError:
            continue
        row = dict(session=sid, name=name, path=path,
                   harness=os.path.isdir(os.path.join(path, '.claude', 'harness')))
        try:
            row.update(pane_state(name, run=run))
        except SendError as exc:
            row.update(state='unknown', error=str(exc))
        rows.append(row)
    return rows


def classify(command, screen):
    """'ready', 'busy', 'blocked' or 'not_claude' for one pane, mirroring backend.claude_ready()."""
    command = (command or '').strip().lower()
    if command not in ('claude', 'node'):
        return 'not_claude'
    if any(word in screen.lower() for word in BLOCKING_WORDS):
        return 'blocked'
    return 'ready' if re.search(CLAUDE_IDLE_PROMPT, screen) else 'busy'


def pane_state(name, pane=None, run=None):
    target = pane or '=' + name + ':0.0'
    try:
        info = tmux('display-message', '-p', '-t', target, '#{pane_id} #{pane_current_command}', run=run).strip().split(' ', 1)
    except SendError:
        if pane is not None:
            raise
        panes = tmux('list-panes', '-t', '=' + name, '-F', '#{pane_id} #{pane_current_command}', run=run).splitlines()
        if not panes:
            raise
        info = panes[0].strip().split(' ', 1)
        target = info[0]
    screen = tmux('capture-pane', '-p', '-t', target, '-S', '-35', run=run)
    command = info[1] if len(info) > 1 else ''
    return dict(pane=info[0], command=command, state=classify(command, screen))


def clean_text(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    return ''.join(c for c in text if c in '\n\t' or (ord(c) >= 32 and ord(c) != 127)).strip('\n')


def _read_lease_readonly(harness_dir):
    empty = dict(owner=None, session='', generation='', since=0.0)
    path = os.path.join(harness_dir, 'state', 'aug_input', 'input_lease.json')
    try:
        with open(path) as f:
            state = json.load(f)
        if isinstance(state, dict) and all(k in state for k in empty):
            return {k: state[k] for k in empty}
    except (FileNotFoundError, ValueError, OSError):
        pass
    return empty


def send(name, text, *, harness_dir=None, pane=None, dry_run=False, wait=0.0, force=False,
         run=None, aug=None, clock=time.monotonic, sleep=time.sleep):
    """Deliver text to one session's Claude pane. Returns a result dict; raises SendError on refusal."""
    if not valid_session_name(name):
        raise SendError('session', 'invalid session name')
    if pane is not None and not re.match(r'^%[0-9]+$', pane):
        raise SendError('pane', 'pane must be a tmux pane id like %12')
    text = clean_text(text if isinstance(text, str) else '')
    if not text.strip():
        raise SendError('empty', 'message is empty')
    if len(text.encode('utf-8')) > MAX_MESSAGE:
        raise SendError('size', 'message exceeds %d bytes' % MAX_MESSAGE)
    try:
        tmux('has-session', '-t', '=' + name, run=run)
    except SendError:
        raise SendError('session', 'no such tmux session: ' + name) from None
    if pane is not None:
        owner = tmux('display-message', '-p', '-t', pane, '#{session_name}', run=run).strip()
        if owner != name:
            raise SendError('pane', 'pane %s is not in session %s' % (pane, name))
    deadline = clock() + max(0.0, float(wait))
    while True:
        state = pane_state(name, pane, run=run)
        if force or state['state'] == 'ready' or clock() >= deadline:
            break
        sleep(0.25)
    if not force and state['state'] != 'ready':
        raise SendError(state['state'], 'session %s is not ready for a message (%s)' % (name, state['state']))
    result = dict(ok=True, session=name, pane=state['pane'], state=state['state'], bytes=len(text.encode('utf-8')),
                  dry_run=bool(dry_run))
    harness_dir = harness_dir or default_harness_dir(name, run=run)
    if not harness_dir:
        raise SendError('harness', 'harness dir unknown; pass --harness-dir')
    if dry_run:
        result['lease'] = _read_lease_readonly(harness_dir)
        return result
    aug = aug or load_aug_input(harness_dir)
    lease = aug.InputLease(os.path.join(harness_dir, 'state', 'aug_input'))
    current = lease.get()
    result['lease'] = current
    try:
        with lease.writing('helper'):
            current = lease.get()
            # backend.py stores tmux session_id (e.g. "$3") in the lease; CLI callers pass session name.
            session_ids = {name}
            if current['session'].startswith('$'):
                try:
                    sid = tmux('display-message', '-p', '-t', state['pane'], '#{session_id}', run=run).strip()
                    if sid.startswith('$'):
                        session_ids.add(sid)
                except SendError:
                    pass
            # Someone is typing in this session's terminal right now: do not interleave keystrokes.
            if (not force and current['session'] in session_ids and current['owner'] == 'terminal'
                    and time.time() - current['since'] < 10):
                raise SendError('owner', 'terminal input in progress for ' + name)
            aug.send_text(state['pane'], text, run=run or subprocess.run)
            # The lease names one session; relabel it only when it already points at this one,
            # so a composer working on another session is left alone.
            if current['session'] in session_ids:
                lease._write('helper', current['session'], current['generation'])
            result['lease'] = lease.get()
    except TimeoutError:
        raise SendError('busy', 'console input writer busy') from None
    except aug.TmuxSendError as exc:
        raise SendError(exc.reason, 'tmux delivery failed (pasted=%s): %s' % (exc.pasted, exc)) from None
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(prog='session_send.py', description='Send a message to a harness tmux session.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    ls = sub.add_parser('list', help='list tmux sessions and whether their Claude pane is ready')
    ls.add_argument('--json', action='store_true')
    sp = sub.add_parser('send', help='send one message to a session')
    sp.add_argument('session')
    sp.add_argument('message', nargs='?', default='-', help="message text, or - to read stdin (default)")
    sp.add_argument('--pane', help='explicit tmux pane id (default: =SESSION:0.0)')
    sp.add_argument('--harness-dir', help='harness dir holding state/aug_input (default: installed parent dir)')
    sp.add_argument('--dry-run', action='store_true', help='check everything, send nothing')
    sp.add_argument('--wait', type=float, default=0.0, help='seconds to wait for an idle prompt')
    sp.add_argument('--force', action='store_true', help='skip the readiness and terminal checks')
    sp.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    if a.cmd == 'list':
        rows = list_sessions()
        if a.json:
            print(json.dumps(dict(ok=True, sessions=rows)))
        else:
            for r in rows:
                print('%-28s %-10s %-6s %s' % (r['name'], r.get('state', ''), 'H' if r['harness'] else '-', r['path']))
        return 0
    text = sys.stdin.read(MAX_MESSAGE + 1) if a.message == '-' else a.message
    try:
        result = send(a.session, text, harness_dir=a.harness_dir, pane=a.pane, dry_run=a.dry_run,
                      wait=a.wait, force=a.force)
    except SendError as exc:
        result = dict(ok=False, reason=exc.reason, error=str(exc), session=a.session)
    if a.json:
        print(json.dumps(result))
    elif result['ok']:
        print('%s %s -> %s (%d bytes)' % ('would send' if result['dry_run'] else 'sent', result['session'],
                                         result['pane'], result['bytes']))
    else:
        print('not sent: %s (%s)' % (result['error'], result['reason']), file=sys.stderr)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
