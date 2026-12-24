#!/usr/bin/env python3
"""Tests for `./hx start` resume pick and `./hx status` disk/crash lines in harness.py. Every project, home,
config dir and state dir is a tempfile directory; tmux, statvfs and the status subprocesses are faked.
Run: python3 templates/harness/tests/test_start_resume.py"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import harness  # noqa: E402
import session_pick  # noqa: E402
import disk_guard  # noqa: E402
import crash_recovery  # noqa: E402
import ctx_guard  # noqa: E402

SID_OLD = '11111111-1111-1111-1111-111111111111'
SID_NEW = '22222222-2222-2222-2222-222222222222'


@contextlib.contextmanager
def project(extra_env=None):
    """Temp home, project root and state dir; yields (home, root, state)."""
    with tempfile.TemporaryDirectory(prefix='test_start_resume_') as tmp:
        home = os.path.join(tmp, 'home')
        root = os.path.join(tmp, 'proj')
        state = os.path.join(tmp, 'state')
        for d in (home, root, state):
            os.makedirs(d)
        env = {'PATH': os.environ.get('PATH', ''), 'HOME': home, 'HARNESS_STATE_DIR': state,
               'TMUX': '/tmp/fake-tmux,1,0', 'TMUX_PANE': '%1'}
        env.update(extra_env or {})
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(harness, 'ROOT', root):
            yield home, root, state


def transcript(home, account, root, sid, mtime, entries=None, tail=''):
    """A main transcript; by default a user message answered by the assistant. tail: raw text appended."""
    d = os.path.join(home, account, 'projects', session_pick.mangle(root))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, sid + '.jsonl')
    if entries is None:
        entries = [{'type': 'user'}, {'type': 'assistant'}]
    with open(path, 'w', encoding='utf-8') as f:
        for e in entries:
            f.write(json.dumps(dict({'sessionId': sid, 'isSidechain': False}, **e)) + '\n')
        f.write(tail)
    os.utime(path, (mtime, mtime))
    return path


def test_start_repairs_nul_tail_before_resume():
    with project() as (home, root, state):
        path = transcript(home, '.claude', root, SID_NEW, time.time() - 60, tail='\0\0\0\0\n')
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        assert 'dropped 1 line(s)' in err, err
        with open(path, 'rb') as f:
            data = f.read()
        assert b'\0' not in data, data
        assert [json.loads(l)['type'] for l in data.splitlines()] == ['user', 'assistant'], data
        backups = os.listdir(os.path.join(state, 'transcript_backups'))
        assert len(backups) == 1 and backups[0].startswith(SID_NEW + '.jsonl.'), backups
        with open(os.path.join(state, 'transcript_backups', backups[0]), 'rb') as f:
            assert f.read().endswith(b'\0\0\0\0\n')
        # A healthy transcript is not rewritten and no count is printed.
        cmd, err = start()
        assert 'dropped' not in err, err
        assert len(os.listdir(os.path.join(state, 'transcript_backups'))) == 1


def test_start_adds_continue_prompt_after_compaction_summary():
    with project() as (home, root, state):
        transcript(home, '.claude', root, SID_NEW, time.time() - 60,
                   entries=[{'type': 'user'}, {'type': 'assistant'},
                            {'type': 'user', 'isCompactSummary': True}])
        cmd, err = start()
        assert cmd == "claude --resume %s '%s'" % (SID_NEW, harness.RESUME_PROMPT), cmd
        assert harness.RESUME_PROMPT == ('Session restored after a crash or restart. '
                                         'Continue from the injected checkpoint: carry out its Next step.')


def test_start_no_prompt_when_last_entry_is_assistant():
    with project() as (home, root, state):
        transcript(home, '.claude', root, SID_NEW, time.time() - 60,
                   entries=[{'type': 'user', 'isCompactSummary': True}, {'type': 'user'}, {'type': 'assistant'}])
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        assert 'Session restored' not in cmd, cmd


def start(args=()):
    """Run cmd_start inside a faked tmux pane; returns (typed command, stderr)."""
    sent = []
    err = io.StringIO()
    with mock.patch.object(harness, 'config', return_value={}), \
            mock.patch.object(harness, 'cmd_tabs'), \
            mock.patch.object(harness, '_start_harness_window'), \
            mock.patch.object(harness, 'tmux', side_effect=lambda *a: sent.append(a) or ''), \
            contextlib.redirect_stderr(err):
        assert harness.cmd_start(list(args)) == 0
    keys = [a for a in sent if a[0] == 'send-keys']
    assert len(keys) == 1, sent
    return keys[0][3], err.getvalue()


@contextlib.contextmanager
def crash_project(previous_boot='boot-a'):
    boot_time = time.time() - 120
    with project() as (home, root, state), \
            mock.patch.object(crash_recovery, 'boot_id', return_value='boot-b'), \
            mock.patch.object(crash_recovery, 'boot_time', return_value=boot_time):
        state = Path(state)
        (state / 'boot.json').write_text(json.dumps({'boot_id': previous_boot}))
        (state / 'turn_state').write_text('idle %d\n' % (boot_time - 60))
        yield home, root, state, boot_time


def test_start_adds_continue_prompt_when_idle_turn_lost_background_shell():
    with crash_project() as (home, root, state, boot_time):
        path = transcript(home, '.claude', root, SID_NEW, boot_time - 60,
                          entries=[{'type': 'user', 'toolUseResult': {'backgroundTaskId': 'shell1'}},
                                   {'type': 'assistant'}])
        cmd, _ = start()
        assert cmd == "claude --resume %s '%s'" % (SID_NEW, harness.RESUME_PROMPT), cmd
        report = crash_recovery.stored(state)
        assert report['turn_busy'] is False and report['background_tasks'] == ['shell1'], report
        with mock.patch.object(ctx_guard, 'STATE', state), \
                mock.patch.object(ctx_guard, 'TURN_STATE', state / 'turn_state'):
            assert ctx_guard.recover_crash(path) == report
            assert ctx_guard.recover_crash(path) is None


def test_start_adds_continue_prompt_when_report_not_yet_written_after_boot_change():
    with crash_project() as (home, root, state, boot_time):
        transcript(home, '.claude', root, SID_NEW, boot_time - 60)
        (state / 'turn_state').write_text('busy %d\n' % (boot_time - 60))
        assert crash_recovery.stored(state) is None
        cmd, _ = start()
        assert cmd == "claude --resume %s '%s'" % (SID_NEW, harness.RESUME_PROMPT), cmd
        report = crash_recovery.stored(state)
        assert report['boot_id'] == 'boot-b' and report['turn_busy'] is True, report


def test_start_no_prompt_for_report_of_older_boot():
    with crash_project(previous_boot='boot-b') as (home, root, state, boot_time):
        transcript(home, '.claude', root, SID_NEW, boot_time - 60)
        (state / 'crash_report.json').write_text(json.dumps({'boot_id': 'boot-a', 'turn_busy': True}))
        cmd, _ = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd


def test_start_no_prompt_when_only_stale_route_runs():
    with crash_project() as (home, root, state, boot_time):
        transcript(home, '.claude', root, SID_NEW, boot_time - 60)
        route = state / 'route' / 'runs' / 'r1' / 'report.json'
        route.parent.mkdir(parents=True)
        route.write_text(json.dumps({'status': 'running', 'partial': True}))
        stale = boot_time - 13 * 3600
        os.utime(route, (stale, stale))
        cmd, _ = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        report = crash_recovery.stored(state)
        assert report['stale_runs'] == ['r1'] and report['route_runs'] == [], report
        assert json.loads(route.read_text())['status'] == 'interrupted'


def test_start_command_resumes_newest_transcript_without_recorded_sid():
    with project() as (home, root, state):
        now = time.time()
        transcript(home, '.claude', root, SID_OLD, now - 600)
        transcript(home, '.claude', root, SID_NEW, now - 60)
        assert not os.path.exists(os.path.join(state, 'session'))
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        assert 'resuming %s (newest main transcript)' % SID_NEW in err, err


def test_start_prints_picked_session_id():
    with project() as (home, root, state):
        now = time.time()
        transcript(home, '.claude', root, SID_OLD, now - 60)
        with open(os.path.join(state, 'session'), 'w') as f:
            f.write(SID_OLD + '\n')
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_OLD, cmd
        assert 'resuming %s (recorded session)' % SID_OLD in err, err
        # A newer main transcript of this project wins over the recorded sid.
        transcript(home, '.claude', root, SID_NEW, now)
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        assert 'resuming %s (newest main transcript)' % SID_NEW in err, err


def test_start_is_blank_only_when_no_transcript_and_says_so():
    with project() as (home, root, state):
        with open(os.path.join(state, 'session'), 'w') as f:
            f.write(SID_OLD + '\n')   # recorded, but its transcript is gone
        cmd, err = start()
        assert cmd == 'claude', cmd
        assert 'no earlier conversation found: starting new' in err, err
        # A transcript of another project does not count; one of this project does.
        transcript(home, '.claude', root + '-other', SID_NEW, time.time())
        cmd, err = start()
        assert cmd == 'claude', cmd
        transcript(home, '.claude', root, SID_NEW, time.time())
        cmd, err = start()
        assert cmd == 'claude --resume ' + SID_NEW, cmd
        assert 'no earlier conversation found' not in err, err


def test_start_uses_config_dir_of_picked_transcript():
    with project() as (home, root, state):
        now = time.time()
        a = os.path.join(home, '.claude-a')
        b = os.path.join(home, '.claude-b')
        transcript(home, '.claude-a', root, SID_OLD, now - 600)
        transcript(home, '.claude-b', root, SID_NEW, now - 60)
        with open(os.path.join(state, 'session_config_dir'), 'w') as f:
            f.write(a + '\n')
        cmd, err = start()
        assert cmd == 'CLAUDE_CONFIG_DIR=%s claude --resume %s' % (b, SID_NEW), cmd
    # The shell's own CLAUDE_CONFIG_DIR does not win over the account of the picked transcript.
    with tempfile.TemporaryDirectory(prefix='test_start_resume_cfg_') as other:
        with project({'CLAUDE_CONFIG_DIR': other}) as (home, root, state):
            transcript(home, '.claude-b', root, SID_NEW, time.time())
            cmd, err = start()
            b = os.path.join(home, '.claude-b')
            assert cmd == 'CLAUDE_CONFIG_DIR=%s claude --resume %s' % (b, SID_NEW), cmd


def test_status_prints_disk_line():
    with project() as (home, root, state):
        real_check = disk_guard.check
        fake = lambda path: types.SimpleNamespace(f_bavail=30 * 1024, f_frsize=1024 * 1024)
        report = {'boot_id': 'b2', 'turn_busy': True, 'route_runs': [{'id': 'r1', 'request': 'fix it'}],
                  'codex_tasks': [], 'background_tasks': []}
        out = io.StringIO()
        with mock.patch.object(harness, 'config', return_value={'codex': {'enabled': False}}), \
                mock.patch.object(harness, 'cmd_mode'), \
                mock.patch.object(harness, 'cmd_spend'), \
                mock.patch.object(harness, '_gpu_status', return_value={
                    'holders': [], 'queue': [], 'external_pids': [], 'memory_used_mib': None}), \
                mock.patch.object(harness.subprocess, 'run',
                                  return_value=types.SimpleNamespace(returncode=0, stdout='', stderr='')), \
                mock.patch.object(disk_guard, 'check',
                                  side_effect=lambda *a, **k: real_check(*a, **dict(k, statvfs=fake, env={}))), \
                contextlib.redirect_stdout(out):
            harness.cmd_status()
        lines = out.getvalue().splitlines()
        disk = [l for l in lines if l.startswith('disk: ')]
        # 1.0.421 appends the kernel cap and the machine-wide claims to the same line.
        assert len(disk) == 1 and disk[0].startswith('disk: DISK WARN: / free 30.0 GiB, free space below 50 GiB'), lines
        assert 'disk cap: ' in disk[0] and 'claims: ' in disk[0], lines
        assert [l for l in lines if l.startswith('gpu: ')] == [
            'gpu: holders 0, queued 0, external pids 0, memory used unknown'], lines
        assert not any(l.startswith('crash: ') for l in lines), lines
        with open(os.path.join(state, 'crash_report.json'), 'w') as f:
            json.dump(report, f)
        out = io.StringIO()
        with mock.patch.object(harness, 'config', return_value={'codex': {'enabled': False}}), \
                mock.patch.object(harness, 'cmd_mode'), \
                mock.patch.object(harness, 'cmd_spend'), \
                mock.patch.object(harness.subprocess, 'run',
                                  return_value=types.SimpleNamespace(returncode=0, stdout='', stderr='')), \
                mock.patch.object(disk_guard, 'check',
                                  side_effect=lambda *a, **k: real_check(*a, **dict(k, statvfs=fake, env={}))), \
                contextlib.redirect_stdout(out):
            harness.cmd_status()
        lines = out.getvalue().splitlines()
        assert len([l for l in lines if l.startswith('disk: ')]) == 1, lines
        crash = [l for l in lines if l.startswith('crash: ')]
        assert crash == ['crash: CRASH RECOVERED; Turn was busy: yes; Interrupted route run r1: fix it; '
                         'A lost local GPU job is relaunched only with ./hx gpu run -- <cmd>; '
                         'nothing reruns by itself.'], lines


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print('ok   ' + t.__name__)
        except Exception as ex:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %r' % (t.__name__, ex))
    print('%d/%d passed' % (len(tests) - failed, len(tests)))
    sys.exit(1 if failed else 0)
