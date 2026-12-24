#!/usr/bin/env python3
"""Tests for `./hx statusline` (modes and --render) and the statusLine entry install.py writes.

Run: python3 templates/harness/tests/test_statusline.py
Every project, home and settings file is a tempfile scratch directory.
"""
import contextlib
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(HARNESS))
STATUS_LINE = {
    'type': 'command',
    'command': 'python3 "$CLAUDE_PROJECT_DIR/.claude/harness/harness.py" statusline --render',
}


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def _read_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def _env(home, **extra):
    """The caller's environment without its harness, Claude and tmux settings, and with a scratch HOME."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(('HARNESS_', 'CLAUDE', 'TMUX'))}
    env.update(HOME=home, PYTHONWARNINGS='ignore', **extra)
    return env


class Project:
    """A scratch project holding a copy of the harness modules, inside a scratch home."""

    def __init__(self, home):
        self.home = home
        self.root = os.path.join(home, 'proj')
        self.hdir = os.path.join(self.root, '.claude', 'harness')
        self.config = os.path.join(self.hdir, 'config.json')
        self.parked = os.path.join(self.hdir, 'state', 'parked')
        self.transcript = os.path.join(home, 'session.jsonl')
        self.usage = os.path.join(home, '.claude', 'skills', 'usage2')
        self.quota = os.path.join(self.usage, 'quota_cache.json')
        os.makedirs(self.hdir)
        for path in glob.glob(os.path.join(HARNESS, '*.py')):
            shutil.copy(path, self.hdir)

    def hx(self, *args, stdin=''):
        r = subprocess.run([sys.executable, os.path.join(self.hdir, 'harness.py'), 'statusline'] + list(args),
                           input=stdin, capture_output=True, text=True, timeout=60, cwd=self.root,
                           env=_env(self.home))
        return r.returncode, r.stdout, r.stderr

    def render(self, stdin=None):
        """The rendered text; any exit code but 0 or any stderr output fails the test."""
        if stdin is None:
            stdin = json.dumps({'transcript_path': self.transcript})
        rc, out, err = self.hx('--render', stdin=stdin)
        assert (rc, err) == (0, ''), (rc, out, err)
        return out

    def set_config(self, **values):
        _write(self.config, json.dumps(dict({'window': 200000, 'ceiling': 0.6}, **values)))

    def fill(self):
        """45k context, 13% / 31% quotas and a park."""
        _write(self.transcript, json.dumps({'type': 'assistant', 'message': {'usage': {
            'input_tokens': 1000, 'cache_creation_input_tokens': 4000, 'cache_read_input_tokens': 40500}}},
            separators=(',', ':')) + '\n')
        self.set_quota(session_pct=13, week_all_pct=31, ts=time.time() - 5)
        _write(self.parked, '0\n')

    def set_quota(self, **values):
        _write(self.quota, json.dumps(values))


@contextlib.contextmanager
def _project():
    with tempfile.TemporaryDirectory(prefix='statusline-') as d:
        yield Project(os.path.realpath(d))


def test_min_renders_empty():
    with _project() as p:
        p.fill()
        assert p.render() == '\n'            # no config.json
        p.set_config()
        assert p.render() == '\n'            # no statusline key
        p.set_config(statusline='min')
        assert p.render() == '\n'
        assert p.render('not json') == '\n'
        assert p.render('') == '\n'


def test_full_renders_parts():
    with _project() as p:
        p.set_config(statusline='full')
        p.fill()
        marker = os.path.join(p.home, 'meter-ran')
        _write(os.path.join(p.usage, 'meter.py'), 'open(%r, "w").close()\n' % marker)
        assert p.render() == 'ctx 45k/120k | 5h 13% wk 31% | parked\n', p.render()
        assert not os.path.exists(marker), 'render ran the usage meter script'
        os.remove(p.parked)
        assert p.render() == 'ctx 45k/120k | 5h 13% wk 31%\n'
        # The 5-hour window has reset since the reading was taken.
        now = time.time()
        reset = time.strftime('%I:%M%p (UTC)', time.gmtime(now - 600)).lower().replace('utc', 'UTC')
        p.set_quota(session_pct=13, session_reset=reset, week_all_pct=31, ts=now - 1800)
        assert p.render() == 'ctx 45k/120k | 5h 0% wk 31%\n', p.render()


def test_missing_data_does_not_raise():
    with _project() as p:
        p.set_config(statusline='full')
        for stdin in ('', 'not json', '[]', 'null', '{}', '{"transcript_path": 5}', None):
            assert p.render(stdin) == '\n', stdin
        p.fill()
        os.remove(p.quota)
        assert p.render() == 'ctx 45k/120k | parked\n'
        assert p.render('{') == 'parked\n'
        os.remove(p.transcript)
        p.set_quota(week_all_pct=31, ts=time.time() - 5)
        assert p.render() == 'wk 31% | parked\n'
        for broken in ('not json', '[]', '{"session_pct": "x", "week_all_pct": null}'):
            _write(p.quota, broken)
            assert p.render() == 'parked\n', broken
        for broken in ('not json', '[]', ''):
            _write(p.config, broken)
            assert p.render() == '\n', broken


def test_mode_switch_persists():
    with _project() as p:
        p.set_config(project='demo', spend={'week_percent': 80})
        before = _read_json(p.config)
        assert p.hx() == (0, 'statusline: min\n', '')
        assert p.hx('show') == (0, 'statusline: min\n', '')
        for mode in ('full', 'min'):
            assert p.hx(mode) == (0, 'statusline: %s\n' % mode, '')
            assert _read_json(p.config) == dict(before, statusline=mode)
            assert p.hx() == p.hx('show') == (0, 'statusline: %s\n' % mode, '')
        rc, out, _ = p.hx('bogus')
        assert (rc, out) == (2, 'usage: hx statusline [full|min|show]\n')
        assert _read_json(p.config) == dict(before, statusline='min')
        # A valid empty JSON object with whitespace must accept the mode, save it and print its name.
        for mode in ('full', 'min'):
            _write(p.config, '{     }')
            assert p.hx(mode) == (0, 'statusline: %s\n' % mode, '')
            assert _read_json(p.config) == {'statusline': mode}
            assert p.hx() == p.hx('show') == (0, 'statusline: %s\n' % mode, '')
        # Truly unparsable or non-object configs exit 1 without overwriting the file.
        for bad in ('{broken config', '', '[]'):
            _write(p.config, bad)
            assert p.hx('full')[0] == 1, bad
            assert p.hx('min')[0] == 1, bad
            with open(p.config, encoding='utf-8') as f:
                assert f.read() == bad


def test_installer_statusline_merge():
    with tempfile.TemporaryDirectory(prefix='statusline-install-') as home:
        home = os.path.realpath(home)
        root = os.path.join(home, 'proj')
        settings_path = os.path.join(root, '.claude', 'settings.json')
        # HARNESS_HEAD_EXPORT: install this tree, not an export of the last commit.
        env = _env(home, HARNESS_HEAD_EXPORT='1', HARNESS_NO_CONSOLE_SYNC='1')
        os.makedirs(root)
        subprocess.run(['git', 'init', '-q', root], check=True, env=env)

        def run_install():
            r = subprocess.run([sys.executable, os.path.join(REPO, 'install.py'), '--project-dir', root],
                               capture_output=True, text=True, timeout=120, env=env)
            assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
            return _read_json(settings_path), r.stdout

        # With no statusLine, the key is written with the exact command and other keys stay.
        _write(settings_path, json.dumps({'model': 'opus'}))
        written, out = run_install()
        assert written['statusLine'] == STATUS_LINE, written.get('statusLine')
        assert written['model'] == 'opus' and written['hooks']
        assert 'has its own statusLine' not in out, out

        # An existing harness.py statusline entry is rewritten.
        older = {'type': 'command', 'command': 'python3 /old/place/harness.py statusline --render'}
        base = dict(written)
        _write(settings_path, json.dumps(dict(base, statusLine=older)))
        updated, out = run_install()
        assert updated == dict(base, statusLine=STATUS_LINE), updated.get('statusLine')
        assert 'has its own statusLine' not in out, out

        # Foreign statusLines are left byte-identical with the preservation note printed.
        foreign_cases = (
            {'type': 'command', 'command': '~/bin/my-status-line.sh', 'padding': 1},
            {'type': 'command', 'command': 'python3 /opt/other-harness.py statusline --render'},
            {'type': 'command', 'command': 'python3 "/unclosed/harness.py statusline --render'},
        )
        for foreign in foreign_cases:
            raw = json.dumps(dict(base, statusLine=foreign), indent=2) + '\n'
            _write(settings_path, raw)
            settings, out = run_install()
            with open(settings_path, encoding='utf-8') as f:
                assert f.read() == raw, (foreign, settings.get('statusLine'))
            assert settings['statusLine'] == foreign, settings.get('statusLine')
            assert 'has its own statusLine; left untouched' in out, (foreign, out)


if __name__ == '__main__':
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('PASS', name)
            except Exception:
                failed += 1
                print('FAIL', name)
                traceback.print_exc()
    sys.exit(1 if failed else 0)
