"""/typo: send_typo against a scripted fake pane, and the prompt branch of ctx_guard.py.
Run from the repo root: python3 templates/harness/tests/test_typo.py"""
import json
import os
import subprocess
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit

STATE_DIR = tempfile.mkdtemp()
os.environ['HARNESS_STATE_DIR'] = STATE_DIR
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import ctx_guard  # noqa: E402

GUARD = os.path.join(os.path.dirname(HERE), 'ctx_guard.py')

IDLE = 'some earlier output\n\n❯ \n'
PICKER_HEAD = ('Rewind\n\nRestore the code and/or conversation to the point before\n\n')
PICKER_MSGS = '  fix the typo in README\n  No code changes\n\n  say hello\n  Code changes: +3 -1\n\n'
PICKER_NONE = '  No code changes\n'
PICKER_TAIL = '❯ (current)\n'
MENU = ('Rewind\n\nRestore to the point before you sent this message:\n\n'
        '❯ 1. Restore conversation\n  2. Summarize from here\n  3. Summarize up to here\n  4. Never mind\n')

passed = 0


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


def run_case(scenario, turn='idle'):
    """scenario: 'happy' | 'nopicker' | 'nomsg' | 'nomenu'. Returns (rc, keys, gave_up)."""
    keys, gave = [], []
    clock = FakeTime()

    def screen(pane):
        enters, ups = keys_count('Enter'), keys_count('Up')
        if enters == 0 or scenario == 'nopicker':
            return IDLE
        if enters == 1 or scenario == 'nomenu':
            return PICKER_HEAD + (PICKER_NONE if scenario == 'nomsg' else PICKER_MSGS) + PICKER_TAIL
        if enters == 2 and ups >= 1:
            return MENU
        return IDLE

    def keys_count(k):
        return sum(1 for kk, _ in keys if kk == k)

    saved = {n: getattr(ctx_guard, n) for n in ('pane_real', 'pane_screen', '_typo_keys', '_typo_sleep',
                                                'give_up', 'time')}
    ctx_guard.pane_real = lambda pane: True
    ctx_guard.pane_screen = screen
    ctx_guard._typo_keys = lambda pane, *k, literal=False: keys.extend((x, literal) for x in k)
    ctx_guard._typo_sleep = clock.sleep
    ctx_guard.give_up = lambda *a: gave.append(a)
    ctx_guard.time = clock
    os.makedirs(os.path.dirname(ctx_guard.TURN_STATE), exist_ok=True)
    with open(ctx_guard.TURN_STATE, 'w') as f:
        f.write(turn)
    try:
        rc = ctx_guard.send_typo('%1')
    finally:
        for n, v in saved.items():
            setattr(ctx_guard, n, v)
    return rc, keys, gave


def names(keys):
    return [k for k, _ in keys]


# Case 1: happy path
rc, keys, gave = run_case('happy')
assert rc == 0, rc
assert keys == [('/rewind', True), ('Enter', False), ('Up', False), ('Enter', False), ('Enter', False)], keys
assert not gave, gave
passed += 1

# Case 2: picker never opens
rc, keys, gave = run_case('nopicker')
assert rc == 1
assert 'Escape' in names(keys), keys
assert len(gave) == 1 and 'rewind picker did not open' in gave[0], gave
passed += 1

# Case 3: picker without any message
rc, keys, gave = run_case('nomsg')
assert rc == 1
assert 'Escape' in names(keys), keys
assert 'Up' not in names(keys), keys
assert len(gave) == 1 and 'no message to rewind' in gave[0], gave
passed += 1

# Case 4: restore menu never opens
rc, keys, gave = run_case('nomenu')
assert rc == 1
assert 'Escape' in names(keys), keys
assert len(gave) == 1 and 'restore menu did not open' in gave[0], gave
passed += 1

# Case 5: the turn stays busy
rc, keys, gave = run_case('happy', turn='busy')
assert rc == 1
assert keys == [], keys
assert len(gave) == 1 and 'the turn did not end' in gave[0], gave
passed += 1


def prompt(text):
    env = {k: v for k, v in os.environ.items() if k != 'TMUX_PANE'}
    env['HARNESS_STATE_DIR'] = tempfile.mkdtemp()
    return subprocess.run([sys.executable, GUARD, 'prompt'], input=json.dumps({'prompt': text}),
                          capture_output=True, text=True, env=env, timeout=60)


# Case 6: /typo without a real pane falls back to the built-in rewind picker
r = prompt('/typo')
assert r.returncode == 0, (r.returncode, r.stderr)
out = json.loads(r.stdout)
assert out.get('decision') == 'block', out
assert 'press Esc twice' in out.get('reason', ''), out
passed += 1

# Case 7: a normal prompt is untouched
r = prompt('hello')
assert r.returncode == 0, (r.returncode, r.stderr)
assert 'press Esc twice' not in r.stdout and 'Rewinding to before your last message' not in r.stdout, r.stdout
passed += 1

print('typo: %d passed' % passed)
