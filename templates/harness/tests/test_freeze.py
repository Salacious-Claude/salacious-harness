#!/usr/bin/env python3
"""Tests for the harness freeze lock (freeze.py) and its guards in route_run.py and codex_delegate.py."""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def run(script, args, lock):
    env = dict(os.environ, HARNESS_FREEZE_FILE=lock)
    return subprocess.run([sys.executable, os.path.join(HERE, script)] + args, env=env,
                          capture_output=True, text=True, timeout=60)


def check(name, cond, detail=''):
    if not cond:
        FAILS.append('%s %s' % (name, detail))


with tempfile.TemporaryDirectory() as d:
    lock = os.path.join(d, 'sub', 'freeze.json')
    r = run('freeze.py', ['status'], lock)
    check('status unfrozen', r.returncode == 1 and 'not frozen' in r.stdout, r.stdout)
    r = run('freeze.py', ['--reason', 'backend work'], lock)
    check('set', r.returncode == 0 and os.path.exists(lock), r.stdout + r.stderr)
    r = run('freeze.py', ['status'], lock)
    check('status frozen', r.returncode == 0 and 'backend work' in r.stdout, r.stdout)
    r = run('route_run.py', ['run', 'x', '--test', 'true'], lock)
    check('route run refused', r.returncode == 4 and 'refused' in r.stderr, '%s %s' % (r.returncode, r.stderr))
    for sub in (['add', '--mode', 'review', '--title', 't'], ['run', 'cx-000'], ['resume', 'cx-000']):
        r = run('codex_delegate.py', sub, lock)
        check('codex %s refused' % sub[0], r.returncode == 4 and 'refused' in r.stderr, '%s %s' % (r.returncode, r.stderr))
    r = run('route_run.py', ['nope'], lock)
    check('route non-run not refused', r.returncode != 4, str(r.returncode))
    with open(lock, 'w') as f:
        f.write('{broken')
    r = run('route_run.py', ['run', 'x'], lock)
    check('broken lock still frozen', r.returncode == 4, str(r.returncode))
    r = run('freeze.py', ['unfreeze'], lock)
    check('unfreeze', r.returncode == 0 and not os.path.exists(lock), r.stdout)
    r = run('freeze.py', ['unfreeze'], lock)
    check('unfreeze twice', r.returncode == 0 and 'was not set' in r.stdout, r.stdout)
    for bad in (['--reason'], ['--reason', 'a', 'b']):
        r = run('freeze.py', bad, lock)
        check('bad reason %r' % bad, r.returncode == 2 and not os.path.exists(lock), str(r.returncode))
    r = run('freeze.py', ['bogus'], lock)
    check('bad arg', r.returncode == 2 and not os.path.exists(lock), str(r.returncode))

if FAILS:
    print('FAIL\n' + '\n'.join(FAILS))
    sys.exit(1)
print('all freeze tests passed')
