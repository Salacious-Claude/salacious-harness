#!/usr/bin/env python3
"""Tests for harness-bug subcommand in harness.py. No real tmux or live state; subprocesses use temporary fixtures.
Run: python3 templates/harness/tests/test_harness_bug.py"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
from unittest import mock

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import ctx_guard  # noqa: E402
import harness  # noqa: E402


DETAIL = 'Run the hook twice to reproduce the crash'
DETAIL_ERROR = 'harness-bug: --detail requires repro steps or substantive detail'
TESTED_WARNING = "harness-bug: no --tested given; say which checks ran or 'not run: <reason>'"


@contextlib.contextmanager
def _fake_env():
    base = tempfile.mkdtemp(prefix='test_harness_bug_')
    try:
        fake_home = os.path.join(base, 'home')
        os.makedirs(os.path.join(fake_home, 'templates', 'harness'))
        os.makedirs(os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions'))
        with open(os.path.join(fake_home, 'install.py'), 'w', encoding='utf-8') as f:
            f.write("VERSION = '9.9.9'\n")
        fake_proj = os.path.join(base, 'myproj')
        os.makedirs(fake_proj)
        fake_state = os.path.join(base, 'state')
        # 1.0.73 distrusts a session record without this boot's boot_id; the fixtures here carry none
        # HX_TICKETS_DIR: filing and closing write ticket events; keep them out of the real user store
        with mock.patch.object(harness, '_current_boot_id', return_value=''), \
                mock.patch.dict(os.environ, {'HX_TICKETS_DIR': os.path.join(base, 'tickets')}):
            yield os.path.realpath(fake_home), os.path.realpath(fake_proj), fake_state
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _run(args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            rc = harness.cmd_harness_bug(args)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue()


def test_file_writes_ticket_and_wait():
    detail = 'Line one reproduces\nLine two confirms the crash'
    with _fake_env() as (fake_home, fake_proj, fake_state):
        sessions = os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions')
        s1 = os.path.join(sessions, 'old.json')
        s2 = os.path.join(sessions, 'new.json')
        with open(s1, 'w', encoding='utf-8') as f:
            json.dump({'pane': '%1'}, f)
        with open(s2, 'w', encoding='utf-8') as f:
            json.dump({'pane': '%2', 'tmux_socket': '/tmp/fake-sock'}, f)
        os.utime(s1, (1000, 1000))
        os.utime(s2, (2000, 2000))

        env = {'TMUX_PANE': '%7', 'HARNESS_STATE_DIR': fake_state}
        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.2.3'}), \
                mock.patch.object(harness, 'pane_alive', return_value=True) as alive, \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, env), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            rc, out = _run(['Hook crashes', '--detail', detail])

        assert rc == 0, (rc, out)
        assert err.getvalue().splitlines() == [TESTED_WARNING], err.getvalue()
        assert 'Filed ' in out, out
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        files = [f for f in os.listdir(inbox) if f.endswith('.md')]
        assert len(files) == 1, files
        tid = files[0][:-3]
        project = os.path.basename(fake_proj)
        assert re.fullmatch(r'\d{8}-\d{6}-' + re.escape(project), tid), tid

        ticket_path = os.path.join(inbox, files[0])
        raw = open(ticket_path, encoding='utf-8').read()
        lines = raw.split('\n')
        assert lines[0] == '# Hook crashes', lines[0]
        keys = [ln.split(':', 1)[0] for ln in lines[1:10]]
        assert keys == ['status', 'project', 'root', 'version', 'filed', 'pane', 'fixed_in', 'note', 'tested'], keys
        parsed = harness._read_ticket(ticket_path)
        assert parsed['title'] == 'Hook crashes', parsed
        assert parsed['status'] == 'open', parsed
        assert parsed['project'] == project, parsed
        assert parsed['root'] == fake_proj, parsed
        assert parsed['version'] == '1.2.3', parsed
        assert re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', parsed['filed']), parsed
        assert parsed['pane'] == '%7', parsed
        assert parsed['fixed_in'] == '', parsed
        assert parsed['note'] == '', parsed
        assert lines[9] == 'tested:', lines[9:]
        assert re.fullmatch(r'id: T-\d{4,}', lines[10]), lines[9:]
        assert lines[11:14] == ['kind: bug', 'links:', ''], lines[9:]
        assert '\n'.join(lines[14:]) == detail, lines[14:]

        wait_path = os.path.join(fake_state, 'harness_wait')
        assert os.path.isfile(wait_path)
        assert open(wait_path, encoding='utf-8').read() == os.path.abspath(ticket_path) + '\n'

        assert alive.call_args_list == [mock.call('%2', '/tmp/fake-sock')], alive.call_args_list
        assert nudge.call_count == 1, nudge.call_args_list
        guard_arg, pane_arg, text_arg, state_arg = nudge.call_args[0]
        assert guard_arg == os.path.join(fake_home, '.claude', 'harness', 'ctx_guard.py'), guard_arg
        assert pane_arg == '%2', pane_arg
        assert text_arg.startswith('HARNESS BUG from %s: "Hook crashes"' % project), text_arg
        assert ('docs/inbox/%s.md' % tid) in text_arg, text_arg
        assert state_arg == os.path.join(fake_home, '.claude', 'harness', 'state'), state_arg


def test_file_picks_newest_live():
    with _fake_env() as (fake_home, fake_proj, fake_state):
        sessions = os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions')
        s1 = os.path.join(sessions, 'old.json')
        s2 = os.path.join(sessions, 'new.json')
        with open(s1, 'w', encoding='utf-8') as f:
            json.dump({'pane': '%1'}, f)
        with open(s2, 'w', encoding='utf-8') as f:
            json.dump({'pane': '%2'}, f)
        os.utime(s1, (1000, 1000))
        os.utime(s2, (2000, 2000))

        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, 'pane_alive', side_effect=lambda p, s: p == '%1'), \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}):
            rc, out = _run(['Newest dead', '--detail', DETAIL])

        assert rc == 0, (rc, out)
        assert nudge.call_count == 1
        assert nudge.call_args[0][1] == '%1', nudge.call_args


def test_file_no_live_pane():
    with _fake_env() as (fake_home, fake_proj, fake_state):
        sessions = os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions')
        with open(os.path.join(sessions, 'dead.json'), 'w', encoding='utf-8') as f:
            json.dump({'pane': '%1'}, f)

        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, 'pane_alive', return_value=False), \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}):
            rc, out = _run(['Nobody home', '--detail', DETAIL])

        assert rc == 0, (rc, out)
        assert not nudge.called
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        assert len([f for f in os.listdir(inbox) if f.endswith('.md')]) == 1
        assert os.path.isfile(os.path.join(fake_state, 'harness_wait'))
        assert 'waits for the next home session' in out, out


def test_file_from_home_exits_1():
    with _fake_env() as (fake_home, _fake_proj, fake_state):
        with mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}):
            rc, out = _run(['Bug in home', '--detail', DETAIL])

        assert rc == 1, (rc, out)
        assert 'this is the harness repo: fix it here' in out, out
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        assert not os.path.exists(inbox) or not os.listdir(inbox)
        assert not nudge.called


def test_file_no_home_exits_1():
    with _fake_env() as (_fake_home, fake_proj, fake_state):
        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=None), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}):
            rc, out = _run(['Orphan bug', '--detail', DETAIL])

        assert rc == 1, (rc, out)
        assert 'HARNESS_SOURCE' in out and 'source' in out and 'setup-harness' in out, out
        assert not nudge.called


def test_list_open_before_fixed():
    with _fake_env() as (fake_home, _fake_proj, fake_state):
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox, exist_ok=True)
        harness._write_ticket(os.path.join(inbox, '20260101-100000-alpha.md'), {
            'title': 'Earlier fixed bug', 'status': 'fixed', 'project': 'alpha',
            'root': '/tmp/alpha', 'version': '1.0.0', 'filed': '2026-01-01 10:00',
            'pane': '%1', 'fixed_in': '1.0.1', 'note': 'ok', 'detail': '',
        })
        harness._write_ticket(os.path.join(inbox, '20260102-100000-beta.md'), {
            'title': 'Later open bug', 'status': 'open', 'project': 'beta',
            'root': '/tmp/beta', 'version': '1.0.1', 'filed': '2026-01-02 10:00',
            'pane': '%2', 'fixed_in': '', 'note': '', 'detail': '',
        })
        with mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state):
            rc, out = _run(['list'])

        assert rc == 0, (rc, out)
        lines = out.strip().splitlines()
        assert lines == [
            '20260102-100000-beta  open  beta  Later open bug',
            '20260101-100000-alpha  fixed  alpha  Earlier fixed bug',
        ], lines


def test_close_sets_fixed_and_nudges_origin():
    with _fake_env() as (fake_home, fake_proj, fake_state):
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox, exist_ok=True)
        tid = '20261120-120000-myproj'
        tpath = os.path.join(inbox, tid + '.md')
        harness._write_ticket(tpath, {
            'title': 'Guard drops prompt', 'status': 'open', 'project': 'myproj',
            'root': fake_proj, 'version': '1.0.44', 'filed': '2026-11-20 12:00',
            'pane': '%5', 'fixed_in': '', 'note': '', 'detail': 'Detail line 1\nDetail line 2',
        })
        with mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'pane_alive', return_value=True) as alive, \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            rc, out = _run(['close', tid, '--note', 'done'])

        assert rc == 0, (rc, out)
        updated = harness._read_ticket(tpath)
        assert updated['status'] == 'fixed', updated
        assert updated['fixed_in'] == '9.9.9', updated
        assert updated['note'] == 'done', updated
        assert updated['title'] == 'Guard drops prompt', updated
        assert updated['detail'] == 'Detail line 1\nDetail line 2', updated
        assert updated['project'] == 'myproj' and updated['root'] == fake_proj and updated['pane'] == '%5', updated
        assert [c[0] for c in alive.call_args_list] == [('%5', None)], alive.call_args_list   # 1.0.73 adds record=
        assert nudge.call_count == 1, nudge.call_args_list
        guard_arg, pane_arg, text_arg, state_arg = nudge.call_args[0]
        assert guard_arg == os.path.join(fake_proj, '.claude', 'harness', 'ctx_guard.py'), guard_arg
        assert pane_arg == '%5', pane_arg
        assert 'HARNESS FIX RELEASED' in text_arg and '9.9.9' in text_arg, text_arg
        assert state_arg == os.path.join(fake_proj, '.claude', 'harness', 'state'), state_arg


def test_close_lifts_origin_park():
    """2026-12-16 announce design: bug close keeps a model park and writes the close note to pending.md."""
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            tempfile.TemporaryDirectory(prefix='test_announce_') as ann_dir:
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox, exist_ok=True)
        proj_state = os.path.join(fake_proj, '.claude', 'harness', 'state')
        os.makedirs(proj_state, exist_ok=True)
        parked = os.path.join(proj_state, 'parked')
        with open(parked, 'w', encoding='utf-8') as f:
            f.write('0\n')
        tid = '20261203-065050-myproj'
        harness._write_ticket(os.path.join(inbox, tid + '.md'), {
            'title': 'Park blocks update', 'status': 'open', 'project': 'myproj', 'root': fake_proj,
            'version': '1.0.311', 'filed': '2026-12-03 06:50', 'pane': '%5', 'fixed_in': '', 'note': '',
        })
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'tmux', return_value=''), \
                mock.patch.object(harness, 'wake_parked_home') as wake, \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            rc, out = _run(['close', tid, '--note', 'done'])
        assert rc == 0, (rc, out)
        assert not wake.called, wake.call_args_list
        assert not nudge.called, nudge.call_args_list
        assert os.path.isfile(parked) and open(parked, encoding='utf-8').read() == '0\n'
        pending = os.path.join(proj_state, 'pending.md')
        assert os.path.isfile(pending), 'pending.md not written'
        text = open(pending, encoding='utf-8').read()
        assert 'HARNESS FIX RELEASED' in text and '9.9.9' in text and 'Park blocks update' in text, text


def test_bug_close_keeps_model_park_and_writes_pending():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            tempfile.TemporaryDirectory(prefix='test_announce_') as ann_dir:
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox, exist_ok=True)
        proj_state = os.path.join(fake_proj, '.claude', 'harness', 'state')
        os.makedirs(proj_state, exist_ok=True)
        parked = os.path.join(proj_state, 'parked')
        with open(parked, 'w', encoding='utf-8') as f:
            f.write('0\n')
        tid = '20261216-120000-myproj'
        harness._write_ticket(os.path.join(inbox, tid + '.md'), {
            'title': 'Quiet park close', 'status': 'open', 'project': 'myproj', 'root': fake_proj,
            'version': '1.0.400', 'filed': '2026-12-16 12:00', 'pane': '%5', 'fixed_in': '', 'note': '',
        })
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'tmux', return_value=''), \
                mock.patch.object(harness, 'wake_parked_home') as wake, \
                mock.patch.object(harness.subprocess, 'Popen') as popen:
            rc, out = _run(['close', tid, '--note', 'fixed'])
        assert rc == 0, (rc, out)
        assert not wake.called, wake.call_args_list
        assert not popen.called, popen.call_args_list
        assert os.path.isfile(parked) and open(parked, encoding='utf-8').read() == '0\n'
        pending = os.path.join(proj_state, 'pending.md')
        assert os.path.isfile(pending), 'pending.md not written'
        text = open(pending, encoding='utf-8').read()
        assert 'HARNESS FIX RELEASED' in text and '9.9.9' in text and 'Quiet park close' in text, text


def test_close_unknown_id_exits_1():
    with _fake_env() as (fake_home, _fake_proj, fake_state):
        with mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            rc, out = _run(['close', 'missing-id', '--note', 'nope'])

        assert rc == 1, (rc, out)
        assert 'unknown ticket missing-id' in out, out
        assert not nudge.called


def test_status_and_clear():
    # bug 20261202-070409: two filed bugs, a fix released for one; --clear keeps the wait for the other
    with _fake_env() as (fake_home, fake_proj, fake_state):
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox, exist_ok=True)
        paths = []
        for tid, title in (('20261120-120000-myproj', 'Broken compact'), ('20261120-120500-myproj', 'Lost hold')):
            tpath = os.path.join(inbox, tid + '.md')
            harness._write_ticket(tpath, {
                'title': title, 'status': 'open', 'project': 'myproj',
                'root': fake_proj, 'version': '1.0.44', 'filed': '2026-11-20 12:00',
                'pane': '%5', 'fixed_in': '', 'note': '', 'detail': '',
            })
            paths.append(tpath)
        os.makedirs(fake_state, exist_ok=True)
        wait_file = os.path.join(fake_state, 'harness_wait')
        with open(wait_file, 'w', encoding='utf-8') as f:
            f.write(''.join(p + '\n' for p in paths))

        def mark_fixed(tpath):
            t = harness._read_ticket(tpath)
            t.update(status='fixed', fixed_in='1.0.45')
            harness._write_ticket(tpath, t)

        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}):
            rc1, out1 = _run(['status'])
            mark_fixed(paths[0])
            note_mixed = ctx_guard.wait_note(fake_state)
            rc2, out2 = _run(['status', '--clear'])
            kept = open(wait_file).read()
            mark_fixed(paths[1])
            note_fixed = ctx_guard.wait_note(fake_state)
            rc3, out3 = _run(['status', '--clear'])
            rc4, out4 = _run(['status'])

        assert rc1 == 0 and 'Broken compact' in out1 and 'Lost hold' in out1 and 'open' in out1, (rc1, out1)
        assert note_mixed.startswith('WAITING FOR HARNESS FIX: Lost hold') and 'Broken compact in 1.0.45' in note_mixed, \
            note_mixed
        assert rc2 == 1 and 'still open' in out2 and '20261120-120500-myproj' in out2, (rc2, out2)
        assert kept == paths[1] + '\n', kept
        assert note_fixed.startswith('HARNESS FIX RELEASED: Lost hold in 1.0.45'), note_fixed
        assert rc3 == 0 and 'cleared' in out3 and not os.path.exists(wait_file), (rc3, out3)
        assert rc4 == 0 and 'no harness wait' in out4, (rc4, out4)


def test_usage_exit_2():
    for bad_args in ([], ['--unknown'], ['close'], ['close', 'tk1', '--note'],
                     ['list', '--bogus'], ['status', '--bogus'], ['Some bug', '--detail']):
        rc, out = _run(bad_args)
        assert rc == 2 and 'usage:' in out, (bad_args, rc, out)


def test_close_names_an_option_it_does_not_take():
    # 2026-12-10: close <id> --tested --note ... printed only the usage, whose last line
    # ('--detail is required when filing a ticket') read as if close had been parsed as a filing.
    rc, out = _run(['close', 'tk1', '--tested', '--note', 'done'])
    assert rc == 2 and 'unknown option --tested' in out and 'only --note' in out, (rc, out)
    rc, out = _run(['close', 'tk1', '--note', 'a', 'b'])
    assert rc == 2 and 'one --note' in out, (rc, out)


def test_home_uses_source_lookup():
    with _fake_env() as (fake_home, _fake_proj, _fake_state):
        empty1 = tempfile.mkdtemp()
        empty2 = tempfile.mkdtemp()
        empty3 = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {'HARNESS_SOURCE': fake_home}), \
                    mock.patch.object(harness, 'config', return_value={}):
                assert harness.home() == os.path.realpath(fake_home)
            with mock.patch.dict(os.environ, {'HARNESS_SOURCE': empty1}), \
                    mock.patch.object(harness, 'config', return_value={'source': empty2}), \
                    mock.patch.object(os.path, 'expanduser', return_value=empty3):
                os.environ.pop('CLAUDE_CONFIG_DIR', None)  # patch.dict restores it
                assert harness.home() is None
            with mock.patch.dict(os.environ, {'HARNESS_SOURCE': empty1, 'CLAUDE_CONFIG_DIR': fake_home}), \
                    mock.patch.object(harness, 'config', return_value={'source': empty2}), \
                    mock.patch.object(os.path, 'expanduser', return_value=empty3), \
                    mock.patch.object(harness.os.path, 'isfile',
                                      side_effect=lambda f: f == os.path.join(fake_home, 'skills', 'setup-harness', 'install.py')):
                assert harness.home() == os.path.realpath(os.path.join(fake_home, 'skills', 'setup-harness'))
        finally:
            for d in (empty1, empty2, empty3):
                shutil.rmtree(d, ignore_errors=True)


def test_dotenv_falls_back_to_user_env():
    base = tempfile.mkdtemp(prefix='test_dotenv_')
    try:
        proj, user = os.path.join(base, 'proj.env'), os.path.join(base, 'user.env')
        with open(proj, 'w', encoding='utf-8') as f:
            f.write('OTHER=1\n')
        with open(user, 'w', encoding='utf-8') as f:
            f.write('export FAKE_KEY_X="from-user"\n')
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('FAKE_KEY_X', None)
            assert harness._dotenv('FAKE_KEY_X', files=(proj, user)) == 'from-user'
            with open(proj, 'a', encoding='utf-8') as f:
                f.write('FAKE_KEY_X=from-proj\n')
            assert harness._dotenv('FAKE_KEY_X', files=(proj, user)) == 'from-proj'
            assert harness._dotenv('FAKE_KEY_X', files=(os.path.join(base, 'none'),)) == ''
        assert harness.USER_ENV.endswith(os.path.join('.claude', 'harness.env'))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_wake_parked_home_lifts_park_with_real_guard():
    # 2026-12-16 announce design: quiet parked sessions keep their park and receive notes in pending.md;
    # wake_parked_home itself stays defined for unfreeze and still respects owner parks.
    guard = os.path.join(HARNESS, 'ctx_guard.py')
    base = tempfile.mkdtemp(prefix='test_wake_')
    try:
        with tempfile.TemporaryDirectory(prefix='test_announce_') as ann_dir:
            proj = os.path.join(base, 'proj')
            proj_state = os.path.join(proj, '.claude', 'harness', 'state')
            os.makedirs(proj_state, exist_ok=True)
            proj_parked = os.path.join(proj_state, 'parked')
            with open(proj_parked, 'w', encoding='utf-8') as f:
                f.write('0\n')
            with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                    mock.patch.object(harness, 'tmux', return_value=''), \
                    mock.patch.object(harness.subprocess, 'Popen') as popen:
                harness.spawn_nudge(guard, '%9', 'HARNESS BUG queued note', proj_state)
            assert not popen.called, popen.call_args_list
            assert os.path.isfile(proj_parked) and open(proj_parked, encoding='utf-8').read() == '0\n'
            pending = os.path.join(proj_state, 'pending.md')
            assert os.path.isfile(pending)
            assert 'HARNESS BUG queued note' in open(pending, encoding='utf-8').read()
        parked = os.path.join(base, 'parked')
        assert harness.wake_parked_home(guard, base) is None            # not parked
        open(parked, 'w').write('0\n')
        assert harness.wake_parked_home(guard, base) == './hx park'
        assert not os.path.exists(parked)
        until = 2000000000
        open(parked, 'w').write('%d\n' % until)
        want = './hx park --until "%s"' % harness.time.strftime('%Y-%m-%d %H:%M', harness.time.localtime(until))
        assert harness.wake_parked_home(guard, base, now=1000) == want
        assert not os.path.exists(parked)
        open(parked, 'w').write('1000\n')                                # wake time passed: not a block any more
        assert harness.wake_parked_home(guard, base, now=2000) is None
        os.remove(parked)
        open(parked, 'w').write('0\n')                                   # guard missing: park lifted anyway
        assert harness.wake_parked_home(os.path.join(base, 'nope.py'), base) == './hx park'
        assert not os.path.exists(parked)
        # 20261205-072605: the owner's /park is never lifted
        for text in ('0 owner\n', '%d owner\n' % until):
            open(parked, 'w').write(text)
            assert harness.wake_parked_home(guard, base, now=1000) == ''
            assert open(parked).read() == text
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_file_wakes_parked_home_and_says_repark():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            tempfile.TemporaryDirectory(prefix='test_announce_') as ann_dir:
        home_state = os.path.join(fake_home, '.claude', 'harness', 'state')
        sessions = os.path.join(home_state, 'sessions')
        with open(os.path.join(sessions, 's.json'), 'w', encoding='utf-8') as f:
            json.dump({'pane': '%1'}, f)
        parked = os.path.join(home_state, 'parked')
        with open(parked, 'w', encoding='utf-8') as f:
            f.write('0\n')
        with mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state, 'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'tmux', return_value=''), \
                mock.patch.object(harness, 'wake_parked_home') as wake, \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            rc, out = _run(['Parked home', '--detail', DETAIL])
        assert rc == 0, (rc, out)
        assert not wake.called, wake.call_args_list
        assert not nudge.called, nudge.call_args_list
        assert os.path.isfile(parked) and open(parked, encoding='utf-8').read() == '0\n'
        pending = os.path.join(home_state, 'pending.md')
        assert os.path.isfile(pending), 'pending.md not written'
        text = open(pending, encoding='utf-8').read()
        assert 'HARNESS BUG' in text and 'Parked home' in text, text


def test_unfreeze_wakes_sessions_parked_during_freeze():
    # bug 1.0.201: a project parked for the freeze and waited forever, because unfreeze told no one
    import freeze
    base = tempfile.mkdtemp(prefix='test_unfreeze_')
    old_lock = freeze.LOCK
    try:
        freeze.LOCK = os.path.join(base, 'freeze.json')
        projs = {}
        for name in ('a', 'b', 'gone', 'unparked'):
            st = os.path.join(base, name, '.claude', 'harness', 'state')
            os.makedirs(st)
            if name != 'unparked':
                open(os.path.join(st, 'parked'), 'w').write('0\n')
            open(os.path.join(st, '..', 'ctx_guard.py'), 'w').close()
            os.makedirs(os.path.join(st, 'sessions'))
            pane = {'a': '%1', 'b': '%2', 'gone': '%3', 'unparked': '%4'}[name]
            json.dump({'pane': pane}, open(os.path.join(st, 'sessions', 's.json'), 'w'))
            projs[name] = os.path.join(base, name)
        assert not freeze.add_waiter(projs['a'], '%1')                  # not frozen: nothing recorded
        freeze.freeze('backend work')
        assert freeze.add_waiter(projs['a'], '%1', '/tmp/sock')
        assert freeze.add_waiter(projs['a'], '%1', '/tmp/sock')          # same pane twice: one row
        for name, pane in (('b', '%2'), ('gone', '%3'), ('unparked', '%4')):
            assert freeze.add_waiter(projs[name], pane)
        assert freeze.add_waiter(os.path.join(base, 'norec'), '%9')      # no session record: skipped
        assert len(freeze.pop_waiters(keep=True)) == 5
        assert freeze.unfreeze()
        with mock.patch.object(harness, 'pane_alive', side_effect=lambda p, s, record=None: p != '%3'), \
                mock.patch.object(harness, 'wake_parked_home', return_value='./hx park') as wake, \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            assert harness.wake_freeze_waiters() == 2
        assert sorted(c[0][1] for c in nudge.call_args_list) == ['%1', '%2']
        assert all(c[0][2] == harness.FREEZE_LIFTED_TEXT for c in nudge.call_args_list)
        assert sorted(c[0][1] for c in wake.call_args_list) == sorted(
            os.path.join(projs[n], '.claude', 'harness', 'state') for n in ('a', 'b'))
        assert not os.path.exists(freeze.waiters_path())                 # list consumed
        with mock.patch.object(harness, 'spawn_nudge') as nudge:
            assert harness.wake_freeze_waiters() == 0
    finally:
        freeze.LOCK = old_lock
        shutil.rmtree(base, ignore_errors=True)


def test_validate_bug_detail_and_version():
    for detail in (None, '', 'one two three fours', 'firstword secondword thirdword',
                   'ToDo', 'TbD', 'SeE TiTlE', '...', 'N/a', 'nA', 'NoNe', '-', '?', 'FiXmE', 'XxX'):
        errors, _ = harness.validate_bug_fields('Bug', detail, '1.0', None)
        assert errors == [DETAIL_ERROR], (detail, errors)
    errors, _ = harness.validate_bug_fields('Bug', '  one two three fourth  ', '1.0', None)
    assert errors == [], errors
    for version in (None, '', ' \t '):
        errors, _ = harness.validate_bug_fields('Bug', DETAIL, version, None)
        assert errors == ['harness-bug: version is required'], errors


def test_validate_bug_tested_warnings():
    for tested, expected in (
        (None, [TESTED_WARNING]),
        ('  ', [TESTED_WARNING]),
        ('checks passed', [TESTED_WARNING]),
        ('firstword secondword thirdword', [TESTED_WARNING]),
        ('  NoT RuN: no device  ', ['harness-bug: tested: not run']),
        ('not run:  ', [TESTED_WARNING]),
        ('one two three fourth', []),
    ):
        errors, warnings = harness.validate_bug_fields('Bug', DETAIL, '1.0', tested)
        assert errors == [] and warnings == expected, (tested, errors, warnings)


@contextlib.contextmanager
def _filing_env():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            mock.patch.object(harness, 'ROOT', fake_proj), \
            mock.patch.object(harness, '_state_dir', return_value=fake_state), \
            mock.patch.object(harness, 'home', return_value=fake_home), \
            mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
            mock.patch.dict(os.environ, {'TMUX_PANE': ''}):
        yield fake_home, os.path.join(fake_home, 'docs', 'inbox'), fake_state


def test_filing_flag_forms_in_both_orders():
    detail = '--help printed four error lines'
    tested = '--verbose logged four successful checks'
    for detail_args in (['--detail', detail], ['--detail=' + detail]):
        for tested_args in (['--tested', tested], ['--tested=' + tested]):
            for args in (detail_args + tested_args, tested_args + detail_args):
                with _filing_env() as (_, inbox, _), contextlib.redirect_stderr(io.StringIO()) as err:
                    rc, out = _run(['Bug'] + args)
                    assert rc == 0 and err.getvalue() == '', (args, rc, out, err.getvalue())
                    name, = os.listdir(inbox)
                    ticket = harness._read_ticket(os.path.join(inbox, name))
                    assert ticket['detail'] == detail and ticket['tested'] == tested, ticket


def test_bad_filing_arguments_show_usage_without_side_effects():
    for args in (
        ['--detail', DETAIL, '--detail=' + DETAIL],
        ['--detail', DETAIL, '--tested=done', '--tested', 'done'],
        ['--detail', DETAIL, '--unknown'],
        ['--detail'],
        ['--detail', DETAIL, '--tested'],
        ['--detail', '--tested=done'],
    ):
        with _filing_env() as (_, inbox, state):
            rc, out = _run(['Bug'] + args)
            assert rc == 2 and out.strip() == harness.HARNESS_BUG_USAGE, (args, rc, out)
            assert not os.path.exists(inbox) and not os.path.exists(state)


def test_invalid_detail_precedes_home_checks():
    for args in ([], ['--detail='], ['--detail', 'ToDo']):
        with _filing_env() as (fake_home, inbox, state):
            for root, home in ((harness.ROOT, fake_home), (harness.ROOT, None), (fake_home, fake_home)):
                with mock.patch.object(harness, 'ROOT', root), \
                        mock.patch.object(harness, 'home', return_value=home), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    rc, out = _run(['Bug'] + args)
                assert rc == 2 and err.getvalue().splitlines() == [DETAIL_ERROR], (args, rc, out, err.getvalue())
                assert not os.path.exists(inbox) and not os.path.exists(state)


def test_tested_warning_does_not_block_and_value_survives_close():
    tested = 'not run:  no device\tavailable'
    with _filing_env() as (fake_home, inbox, _):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc, out = _run(['Bug', '--detail', DETAIL, '--tested', tested])
        assert rc == 0 and 'Filed ' in out, (rc, out)
        assert err.getvalue().splitlines() == ['harness-bug: tested: not run'], err.getvalue()
        name, = os.listdir(inbox)
        path = os.path.join(inbox, name)
        with open(path, encoding='utf-8') as f:
            assert 'tested: ' + tested in f.read().splitlines()
        with mock.patch.object(harness, 'ROOT', fake_home):
            rc, out = _run(['close', name[:-3]])
        assert rc == 0, (rc, out)
        with open(path, encoding='utf-8') as f:
            assert 'tested: ' + tested in f.read().splitlines()
        ticket = harness._read_ticket(path)
        assert ticket['status'] == 'fixed' and ticket['tested'] == tested, ticket


def test_close_legacy_ticket_without_tested():
    with _filing_env() as (fake_home, inbox, _):
        os.makedirs(inbox)
        path = os.path.join(inbox, 'legacy.md')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('# Legacy bug\nstatus: open\nproject: myproj\nroot:\nversion: 1.0.0\n'
                    'filed: 2026-11-20 12:00\npane:\nfixed_in:\nnote:\n\nRepro steps\n')
        with mock.patch.object(harness, 'ROOT', fake_home):
            rc, out = _run(['close', 'legacy'])
        assert rc == 0, (rc, out)
        assert harness._read_ticket(path)['status'] == 'fixed'



def test_incident_dedupe_close_and_restart_lookup():
    import subprocess
    with _filing_env() as (fake_home, inbox, state):
        args = ['Bug', '--detail', DETAIL, '--incident', 'step:42', '--no-wait']
        rc, out = _run(args)
        assert rc == 0, out
        id_line = out.splitlines()[-1]
        tid = id_line.removeprefix('HARNESS_BUG_ID=')
        assert id_line == 'HARNESS_BUG_ID=' + tid and tid != id_line, out
        assert not os.path.exists(state)
        path = os.path.join(inbox, tid + '.md')
        original = open(path, encoding='utf-8').read()
        rc, out = _run(args)
        assert rc == 0 and out.splitlines()[-1] == id_line, out
        assert open(path, encoding='utf-8').read() == original
        script = ('import sys; sys.path.insert(0, sys.argv[1]); import harness; '
                  'harness.home=lambda:sys.argv[2]; '
                  'sys.exit(harness.cmd_harness_bug(["status", "--incident", "step:42"]))')
        for expected in ('open', 'closed'):
            result = subprocess.run([sys.executable, '-c', script, HARNESS, fake_home],
                                    capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            assert result.stdout.splitlines() == [tid + '  ' + expected, id_line], result.stdout
            if expected == 'open':
                with mock.patch.object(harness, 'ROOT', fake_home):
                    rc, out = _run(['close', tid, '--note', 'released'])
                assert rc == 0, out
        rc, out = _run(args)
        assert rc == 0 and out.splitlines()[-1] == id_line, out
        assert harness._read_ticket(path)['incident'] == 'step:42'
        assert len([n for n in os.listdir(inbox) if n.endswith('.md')]) == 1
        assert not os.path.exists(state)


def test_incident_concurrent_processes():
    import multiprocessing
    ctx = multiprocessing.get_context('fork')
    with _filing_env() as (_, inbox, state):
        ready = ctx.Barrier(2)
        results = ctx.Queue()

        def file_bug():
            ready.wait(timeout=10)
            results.put(_run(['Bug', '--detail', DETAIL, '--incident=race', '--no-wait']))

        processes = [ctx.Process(target=file_bug) for _ in range(2)]
        for process in processes:
            process.start()
        try:
            outputs = [results.get(timeout=15) for _ in processes]
            for process in processes:
                process.join(timeout=10)
                assert process.exitcode == 0, process.exitcode
            assert all(rc == 0 for rc, _ in outputs), outputs
            assert len({out.splitlines()[-1] for _, out in outputs}) == 1, outputs
            assert len([n for n in os.listdir(inbox) if n.endswith('.md')]) == 1
            assert not os.path.exists(state)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                process.join()
            results.close()


def test_incident_defaults_and_distinct_keys():
    with _filing_env() as (_, inbox, state):
        for key in ('first', 'second'):
            rc, out = _run(['Bug', '--detail', DETAIL, '--incident', key])
            assert rc == 0 and out.splitlines()[-1].startswith('HARNESS_BUG_ID='), out
        assert os.path.isfile(os.path.join(state, 'harness_wait'))
        assert len([n for n in os.listdir(inbox) if n.endswith('.md')]) == 2
        rc, out = _run(['status', '--incident', 'missing'])
        assert rc == 1 and 'unknown incident' in out, out


def test_two_tickets_in_one_second_get_distinct_ids():
    # bug 1.0.171: two back-to-back filings got one id; the second overwrote the first
    with _filing_env() as (_, inbox, state):
        ids = set()
        for title in ('First bug', 'Second bug'):
            rc, out = _run([title, '--detail', DETAIL, '--no-wait'])
            assert rc == 0, out
            ids.add([l for l in out.splitlines() if l.startswith('HARNESS_BUG_ID=')][-1])
        assert len(ids) == 2, ids
        titles = sorted(open(os.path.join(inbox, n)).readline().strip() for n in os.listdir(inbox)
                        if n.endswith('.md'))
        assert titles == ['# First bug', '# Second bug'], titles


def test_incident_invalid_flags_have_no_side_effects():
    for flags in (['--incident', ''], ['--incident=x\ny'], ['--incident'],
                  ['--incident=a', '--incident=b'], ['--no-wait=true'],
                  ['--no-wait', '--no-wait']):
        with _filing_env() as (_, inbox, state):
            rc, out = _run(['Bug', '--detail', DETAIL] + flags)
            assert rc == 2, (flags, rc, out)
            assert not os.path.exists(inbox) and not os.path.exists(state)


def test_no_wait_without_key_preserves_existing_note():
    with _filing_env() as (_, inbox, state):
        os.makedirs(state)
        note = os.path.join(state, 'harness_wait')
        with open(note, 'w', encoding='utf-8') as f:
            f.write('existing wait\n')
        rc, out = _run(['Bug', '--detail', DETAIL, '--no-wait'])
        assert rc == 0, out
        assert open(note, encoding='utf-8').read() == 'existing wait\n'
        name, = os.listdir(inbox)
        assert 'incident' not in harness._read_ticket(os.path.join(inbox, name))
        assert out.splitlines()[-1] == 'HARNESS_BUG_ID=' + name[:-3]


def _file_as(proj, state, args, pane):
    with mock.patch.object(harness, 'ROOT', proj), \
            mock.patch.object(harness, '_state_dir', return_value=state), \
            mock.patch.dict(os.environ, {'TMUX_PANE': pane}), \
            contextlib.redirect_stderr(io.StringIO()):
        return _run(args)


def test_incident_second_project_joins_wait_and_waiters_sidecar():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            mock.patch.object(harness, 'home', return_value=fake_home), \
            mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}):
        base = os.path.dirname(fake_proj)
        other = os.path.join(base, 'otherproj')
        os.makedirs(other)
        other_state = os.path.join(base, 'other_state')
        args = ['Model gone', '--detail', DETAIL, '--incident', 'model:gpt-9']
        rc1, out1 = _file_as(fake_proj, fake_state, args, '%1')
        rc2, out2 = _file_as(other, other_state, args, '%2')
        assert rc1 == 0 and rc2 == 0, (out1, out2)
        id1, id2 = out1.splitlines()[-1], out2.splitlines()[-1]
        assert id1 == id2 and id1.startswith('HARNESS_BUG_ID='), (out1, out2)
        tid = id1[len('HARNESS_BUG_ID='):]
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        assert [n for n in os.listdir(inbox) if n.endswith('.md')] == [tid + '.md'], os.listdir(inbox)
        tpath = os.path.abspath(os.path.join(inbox, tid + '.md'))
        assert harness._harness_wait_paths(os.path.join(fake_state, 'harness_wait')) == [tpath]
        assert harness._harness_wait_paths(os.path.join(other_state, 'harness_wait')) == [tpath]
        sidecar = os.path.join(inbox, tid + '.waiters')
        assert open(sidecar, encoding='utf-8').read() == other + '\t%2\n'
        # filing again from either project adds no sidecar line: the origin is never listed, a root only once
        for proj, state, pane in ((other, other_state, '%2'), (fake_proj, fake_state, '%1')):
            rc, out = _file_as(proj, state, args, pane)
            assert rc == 0 and out.splitlines()[-1] == id1, out
        lines = open(sidecar, encoding='utf-8').read().splitlines()
        assert lines == [other + '\t%2'], lines
        assert fake_proj not in [ln.split('\t')[0] for ln in lines], lines
        assert harness._harness_wait_paths(os.path.join(other_state, 'harness_wait')) == [tpath]


def test_incident_joiner_of_closed_ticket_does_not_wait():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            mock.patch.object(harness, 'home', return_value=fake_home), \
            mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}):
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox)
        tid = '20261218-100000-myproj'
        harness._write_ticket(os.path.join(inbox, tid + '.md'), {
            'title': 'Model gone', 'status': 'fixed', 'project': 'myproj', 'root': fake_proj,
            'version': '1.0.0', 'filed': '2026-12-18 10:00', 'pane': '%1', 'fixed_in': '1.0.1',
            'note': 'done', 'incident': 'model:gpt-9',
        })
        base = os.path.dirname(fake_proj)
        other = os.path.join(base, 'otherproj')
        os.makedirs(other)
        other_state = os.path.join(base, 'other_state')
        rc, out = _file_as(other, other_state, ['Model gone', '--detail', DETAIL, '--incident', 'model:gpt-9'], '%2')
        assert rc == 0, out
        assert out.splitlines()[-1] == 'HARNESS_BUG_ID=' + tid, out
        assert harness._harness_wait_paths(os.path.join(other_state, 'harness_wait')) == []
        assert not os.path.exists(os.path.join(inbox, tid + '.waiters'))
        assert [n for n in os.listdir(inbox) if n.endswith('.md')] == [tid + '.md']


def test_close_model_incident_notifies_origin_and_waiter_with_model_text():
    with _fake_env() as (fake_home, fake_proj, fake_state), \
            tempfile.TemporaryDirectory(prefix='test_announce_') as ann_dir:
        inbox = os.path.join(fake_home, 'docs', 'inbox')
        os.makedirs(inbox)
        other = os.path.join(os.path.dirname(fake_proj), 'otherproj')
        other_state = os.path.join(other, '.claude', 'harness', 'state')
        os.makedirs(other_state)
        with open(os.path.join(other_state, 'parked'), 'w', encoding='utf-8') as f:
            f.write('0\n')   # the waiter's session is quiet: its note goes to pending.md
        tid = '20261218-110000-myproj'
        harness._write_ticket(os.path.join(inbox, tid + '.md'), {
            'title': 'Model gone', 'status': 'open', 'project': 'myproj', 'root': fake_proj,
            'version': '1.0.0', 'filed': '2026-12-18 11:00', 'pane': '%5', 'fixed_in': '', 'note': '',
            'incident': 'model:gpt-9',
        })
        with open(os.path.join(inbox, tid + '.waiters'), 'w', encoding='utf-8') as f:
            f.write(other + '\t%6\n')
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                mock.patch.object(harness, 'ROOT', fake_home), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'pane_alive', return_value=True), \
                mock.patch.object(harness, 'tmux', return_value=''), \
                mock.patch.object(harness, 'spawn_nudge') as nudge:
            rc, out = _run(['close', tid, '--note', 'adopted: fast'])
        assert rc == 0, (rc, out)
        expected = ('NEW MODEL gpt-9 handled by the harness session (adopted: fast): run ./hx harness-bug '
                    'status --clear, then carry on from the checkpoint.')
        assert nudge.call_count == 1, nudge.call_args_list
        guard_arg, pane_arg, text_arg, _ = nudge.call_args[0]
        assert guard_arg == os.path.join(fake_proj, '.claude', 'harness', 'ctx_guard.py'), guard_arg
        assert pane_arg == '%5' and text_arg == expected, (pane_arg, text_arg)
        pending = open(os.path.join(other_state, 'pending.md'), encoding='utf-8').read()
        assert pending.rstrip('\n').endswith('] ' + expected), pending
        assert './hx update' not in pending, pending
        assert not os.path.exists(os.path.join(fake_proj, '.claude', 'harness', 'state', 'pending.md'))


if __name__ == '__main__':
    tests =[(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('harness-bug tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
