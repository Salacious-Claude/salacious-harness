#!/usr/bin/env python3
"""Harness freeze: one machine-wide lock that stops new slice work in every project.

While ~/.claude/harness-freeze.json exists, `./hx route run` and `./hx codex add|run|resume` refuse
(exit 4) in every project, so the harness backend can be changed without sessions slicing
against it. Reads (`route scout`, `route status`, `codex status|list|show`) keep working.

  ./hx freeze [--reason TEXT]   set the lock
  ./hx freeze status            show it (exit 0 frozen, 1 not frozen)
  ./hx unfreeze                 lift it
"""
import json, os, sys, time

LOCK = os.path.expanduser(os.environ.get('HARNESS_FREEZE_FILE') or '~/.claude/harness-freeze.json')
EXIT_FROZEN = 4


def state():
    """The lock as a dict, or None when not frozen. A broken lock file still counts as frozen."""
    try:
        with open(LOCK) as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    except OSError as ex:
        return {'reason': 'lock file unreadable: %s' % ex, 'since': '', 'by': ''}
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {'reason': 'lock file not an object', 'since': '', 'by': ''}
    except ValueError:
        return {'reason': 'lock file not valid JSON', 'since': '', 'by': ''}


def line(d):
    return 'FROZEN since %s by %s: %s' % (d.get('since') or '?', d.get('by') or '?', d.get('reason') or '(no reason)')


def guard(what):
    """Exit EXIT_FROZEN with a message when frozen; return otherwise."""
    d = state()
    if d is None:
        return
    sys.stderr.write('harness freeze: %s refused. %s\n'
                     'Finish or park the current step; the owner lifts it with ./hx unfreeze.\n' % (what, line(d)))
    raise SystemExit(EXIT_FROZEN)


def freeze(reason='', by=''):
    d = {'reason': reason or 'harness backend update', 'since': time.strftime('%Y-%m-%d %H:%M'),
         'by': by or os.path.basename(os.getcwd())}
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    tmp = LOCK + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, LOCK)
    return d


def waiters_path():
    return LOCK + '.parked'


def add_waiter(root, pane, socket=''):
    """Record a session that parked while frozen, so ./hx unfreeze can wake it (bug 1.0.201: a project and
    a project parked untimed for the freeze and waited forever, because unfreeze told no one)."""
    if state() is None or not root or not pane:
        return False
    rows = [w for w in pop_waiters(keep=True) if (w.get('root'), w.get('pane')) != (root, pane)]
    rows.append({'root': root, 'pane': pane, 'socket': socket or ''})
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix='.parked.', dir=os.path.dirname(LOCK) or '.')
    with os.fdopen(fd, 'w') as f:
        json.dump(rows, f)
    os.replace(tmp, waiters_path())
    return True


def pop_waiters(keep=False):
    """The recorded parked sessions (list of dicts); removes the file unless keep."""
    try:
        with open(waiters_path()) as f:
            rows = json.load(f)
    except (OSError, ValueError):
        rows = []
    if not keep:
        try:
            os.remove(waiters_path())
        except OSError:
            pass
    return [w for w in rows if isinstance(w, dict)] if isinstance(rows, list) else []


def unfreeze():
    try:
        os.remove(LOCK)
        return True
    except FileNotFoundError:
        return False


def main(argv):
    if argv[:1] == ['unfreeze']:
        print('harness freeze: lifted' if unfreeze() else 'harness freeze: was not set')
        return 0
    if argv[:1] == ['status']:
        d = state()
        print('harness freeze: ' + (line(d) if d else 'not frozen'))
        return 0 if d else 1
    if argv and (argv[0] != '--reason' or len(argv) != 2 or not argv[1].strip()):
        print(__doc__.strip())
        return 2
    reason = argv[1] if argv else ''
    print('harness freeze: set. ' + line(freeze(reason)))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
