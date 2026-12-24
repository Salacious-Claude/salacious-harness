#!/usr/bin/env python3
"""Tests for release_watch.py. No network: a stub fetch stands in for every source; scratch files live in tempfile.
Run: python3 templates/harness/tests/test_release_watch.py"""
import glob
import json
import os
import shutil
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
# the machine-wide model pin file is never ~/.claude in a test: a temp file (main() gives each test a fresh one)
os.environ['HARNESS_MODEL_PINS_FILE'] = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
import release_watch as rw  # noqa: E402
from unittest import mock  # noqa: E402

REPO = os.path.abspath(os.path.join(HERE, '..', '..', '..'))
PINS = ['gpt-6.2-sol', 'claude-opus-5-5']
DAY = 24 * 3600


class Stub:
    def __init__(self, fail=()):
        self.urls = []
        self.fail = fail

    def __call__(self, url, headers):
        self.urls.append(url)
        for name in self.fail:
            if name in url:
                raise RuntimeError('boom for %s' % name)
        if 'anthropic' in url:
            return '<p>claude-opus-5-5 and claude-opus-5-5-20261101 and claude-opus-5-6.</p>'
        if 'openai' in url:
            return '<li>gpt-6.3-sol</li><li>gpt-6.2-sol-20261001</li>'
        if 'googleapis' in url:
            return json.dumps({'models': [{'name': 'models/gemini-4-neon'}, {'name': 'models/gemini-5-neon'}]})
        raise AssertionError(url)


def tmp_cache():
    d = tempfile.mkdtemp()
    return d, os.path.join(d, 'state', 'release_watch.json')


def test_newer_flagged():
    lines = rw.newer_than_pins(['gpt-6.3-sol', 'gpt-6.3-sol'], ['gpt-6.2-sol'])
    assert len(lines) == 1 and 'gpt-6.3-sol' in lines[0] and 'gpt-6.2-sol' in lines[0], lines
    assert rw.newer_than_pins(['gpt-6.2-sol', 'gpt-6.1-sol'], ['gpt-6.2-sol']) == []
    assert 'new family' in rw.newer_than_pins(['gpt-7-zeta'], ['gpt-6.2-sol'])[0]
    # variants, older new families, doc slugs and image file names are not flagged
    assert rw.newer_than_pins(['gpt-6.2-sol-preview', 'gpt-6.1-terra', 'gpt-6.3-sol-block.webp',
                               'claude-opus-5-5-system-card'], ['gpt-6.2-sol', 'claude-opus-5-5']) == []
    assert 'gemini-4-xenon (new family)' in rw.newer_than_pins(['gemini-4-xenon', 'gemini-3.8-flash'],
                                                               ['gemini-4-neon', 'gemini-3.5-flash-lite'])


def test_deprecated_models_are_never_flagged_or_pitched():
    # owner 2026-12-14: gemini-4-argon is vendor-deprecated and never flagged
    assert rw.newer_than_pins(['gemini-4-argon', 'gemini-4-argon-20261201'], ['gemini-4-neon']) == []
    assert rw.notes(pins={'new': {'gemini-4-argon': '2026-12-16 10:17'}}) == []
    # a Gemini list entry whose description says deprecated is dropped at parse time
    text = json.dumps({'models': [{'name': 'models/gemini-4-krypton', 'description': 'Deprecated: use neon'},
                                  {'name': 'models/gemini-4-xenon', 'description': 'Gemini 4 Xenon'}]})
    assert rw._ids_from({'json': True}, text) == ['gemini-4-xenon']


def test_parse_id():
    assert rw.parse_id('claude-opus-5-5') == ('anthropic', 'opus', (5, 5))
    assert rw.parse_id('gpt-6.2-sol') == ('openai', 'sol', (6, 2))
    assert rw.parse_id('gemini-4-neon') == ('google', 'neon', (4,))
    assert rw.parse_id('claude-opus-5-5-20261101') == ('anthropic', 'opus', (5, 5))
    assert rw.parse_id('claude-opus-5-5-preview') == ('anthropic', 'opus-preview', (5, 5))
    assert rw.parse_id('nonsense') is None and rw.parse_id('claude-harness') is None


def test_date_suffix_ignored():
    assert rw.newer_than_pins(['claude-opus-5-5-20261101'], ['claude-opus-5-5']) == []
    assert rw.newer_than_pins(['claude-opus-5-6-20261101'], ['claude-opus-5-5']) == \
        ['claude-opus-5-6 (pinned claude-opus-5-5)']


def test_poll_flags_and_caches_once():
    d, cache = tmp_cache()
    stub = Stub()
    res = rw.poll(stub, 1000.0, cache, None, key='K', pinned=PINS)
    assert 'gpt-6.3-sol (pinned gpt-6.2-sol)' in res['newer'], res
    assert 'claude-opus-5-6 (pinned claude-opus-5-5)' in res['newer'], res
    n = len(stub.urls)
    again = rw.poll(stub, 1000.0 + DAY - 60, cache, None, key='K', pinned=PINS)
    assert len(stub.urls) == n and again['newer'] == res['newer']
    rw.poll(stub, 1000.0 + DAY + 1, cache, None, key='K', pinned=PINS)
    assert len(stub.urls) == 2 * n
    shutil.rmtree(d)


def test_failing_source_reported():
    d = tempfile.mkdtemp()
    stub = Stub(fail=('openai',))
    lines = rw.status_lines(d, refresh=True, fetch=stub, now=5000.0)
    assert any(l.startswith('release watch: openai could not be asked (') for l in lines), lines
    cache = os.path.join(d, '.claude', 'harness', 'state', 'release_watch.json')
    assert json.load(open(cache))['errors']['openai'] == 'boom for openai'
    assert rw.status_lines(d) == lines
    shutil.rmtree(d)


def test_status_line_forms():
    d = tempfile.mkdtemp()
    lines = rw.status_lines(d, refresh=True, fetch=Stub(), now=5000.0, key='K')
    assert 'release watch: adopted gpt-6.3-sol for sol (was gpt-6.2-sol)' in lines, lines
    assert not any('flag only, not upgraded' in l for l in lines), lines
    os.environ['HARNESS_MODEL_PINS_FILE'] = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    rw.route.PINS_FILE = os.environ['HARNESS_MODEL_PINS_FILE']    # a fresh pin file: nothing adopted yet
    quiet = lambda url, headers: '<p>claude-opus-5-5</p>' if 'anthropic' in url else ''  # noqa: E731
    lines = rw.status_lines(d, refresh=True, fetch=quiet, now=5000.0)
    assert lines == ['release watch: no newer models (checked 1970-01-01)'], lines
    shutil.rmtree(d)


def test_google_skipped_without_key():
    for key in (None, ''):
        d, cache = tmp_cache()
        stub = Stub()
        res = rw.poll(stub, 1.0, cache, None, key=key, pinned=PINS)
        assert stub.urls and not any('generativelanguage.googleapis.com' in u for u in stub.urls), stub.urls
        assert res['skipped'] == ['google'] and 'google' not in res['errors']
        shutil.rmtree(d)


def test_google_key_in_header():
    d, cache = tmp_cache()
    seen = []

    def stub(url, headers):
        seen.append((url, headers))
        return Stub()(url, headers)
    rw.poll(stub, 1.0, cache, None, key='SECRETKEY123', pinned=PINS)
    google = [(u, h) for u, h in seen if 'googleapis' in u]
    assert google and all('SECRETKEY123' not in u for u, _ in seen), seen
    assert google[0][1] == {'x-goog-api-key': 'SECRETKEY123'}, google
    shutil.rmtree(d)


def test_key_not_cached():
    d, cache = tmp_cache()
    stub = Stub(fail=('googleapis',))
    stub2 = lambda url, headers: (_ for _ in ()).throw(RuntimeError('bad ' + url)) if 'google' in url else stub(url, headers)  # noqa: E731
    res = rw.poll(stub2, 1.0, cache, None, key='SECRETKEY123', pinned=PINS)
    assert 'google' in res['errors'] and 'SECRETKEY123' not in json.dumps(res)
    assert 'SECRETKEY123' not in open(cache).read()
    d2, cache2 = tmp_cache()
    rw.poll(Stub(), 1.0, cache2, None, key='SECRETKEY123', pinned=PINS)
    assert 'SECRETKEY123' not in open(cache2).read()
    d3, cache3 = tmp_cache()
    rw.poll(Stub(), 1.0, cache3, None, key='"', pinned=PINS)
    assert json.load(open(cache3))['checked'] == 1.0
    for x in (d, d2, d3):
        shutil.rmtree(x)


def test_repo_pins_clean():
    assert rw.pin_mismatches(REPO) == [], rw.pin_mismatches(REPO)
    cwd = os.getcwd()
    try:
        os.chdir(REPO)
        assert rw.pin_mismatches('.') == []
    finally:
        os.chdir(cwd)


def copy_scanned(dst):
    files = list(rw.SCANNED) + ['templates/harness/route.py']
    files += [os.path.relpath(p, REPO) for p in glob.glob(os.path.join(REPO, 'templates', 'agents', '*.md'))]
    for rel in files:
        target = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy(os.path.join(REPO, rel), target)


def append(root, rel, text):
    with open(os.path.join(root, rel), 'a', encoding='utf-8') as f:
        f.write(text)


def test_pin_mismatch_planted():
    d = tempfile.mkdtemp()
    copy_scanned(d)
    assert rw.pin_mismatches(d) == []
    append(d, 'templates/harness/ROUTING.md', '\nuse gpt-9.9-sol here\n')
    append(d, 'templates/harness/CODEX.md', '\nuse claude-opus-5-5-preview here\n')
    got = rw.pin_mismatches(d)
    assert any(l.endswith('is not a pinned model id') and 'gpt-9.9-sol' in l for l in got), got
    assert any('claude-opus-5-5-preview' in l for l in got), got
    shutil.rmtree(d)


def test_pin_mismatch_route_and_agents():
    d = tempfile.mkdtemp()
    copy_scanned(d)
    route_py = os.path.join(d, 'templates', 'harness', 'route.py')
    text = open(route_py, encoding='utf-8').read().replace('gpt-6.2-sol', 'gpt-6.8-sol')
    open(route_py, 'w', encoding='utf-8').write(text)
    got = rw.pin_mismatches(d)
    assert any('gpt-6.2-sol is not a pinned model id' in l for l in got), got
    d2 = tempfile.mkdtemp()
    copy_scanned(d2)
    agent = sorted(glob.glob(os.path.join(d2, 'templates', 'agents', '*.md')))[0]
    lines = open(agent, encoding='utf-8').read().splitlines()
    lines = ['model: claude-zzz-9-9' if l.startswith('model:') else l for l in lines]
    open(agent, 'w', encoding='utf-8').write('\n'.join(lines) + '\n')
    got = rw.pin_mismatches(d2)
    assert any('claude-zzz-9-9 is not a pinned model id' in l for l in got), got
    shutil.rmtree(d)
    shutil.rmtree(d2)


def test_tool_updates_survives_failing_fetch():
    import tool_updates as tu
    d = tempfile.mkdtemp()
    saved = (rw.fetch, tu.claude_state, tu.npm_tool, tu.cg.ROOT)

    def boom(url, headers=None):
        raise RuntimeError('no network in tests')
    try:
        rw.fetch = boom
        tu.claude_state = lambda: (None, None, '1.0.0')
        tu.npm_tool = lambda n, refresh=False: {'bin': None, 'installed': None, 'latest': None, 'busy': []}
        tu.cg.ROOT = d
        lines = tu.status_lines(refresh=True)
    finally:
        rw.fetch, tu.claude_state, tu.npm_tool, tu.cg.ROOT = saved
        shutil.rmtree(d, ignore_errors=True)
    assert isinstance(lines, list), lines
    assert any(l.startswith('models: ') for l in lines), lines


def test_verify_model_pins_fails_on_mismatch():
    import io
    import contextlib
    import harness
    saved = rw.pin_mismatches
    c = harness.Check()
    buf = io.StringIO()
    try:
        rw.pin_mismatches = lambda root=None: ['x']
        with contextlib.redirect_stdout(buf):
            harness.verify_model_pins(c)
    finally:
        rw.pin_mismatches = saved
    assert c.fails == 1 and c.passes == 0, (c.fails, c.passes)
    assert 'FAIL model pins agree' in buf.getvalue(), buf.getvalue()


def test_adopt_picks_highest_and_skips_reverted():
    os.environ['HARNESS_MODEL_PINS_FILE'] = path = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    found = ['claude-opus-5-6', 'claude-opus-5-8-20261201', 'claude-opus-5-7', 'claude-opus-5-9.png',
             'gpt-6.3-sol', 'gpt-6.4-sol', 'gpt-6.9-sol-preview']
    with mock.patch.object(rw.route, 'PINS_FILE', path), \
            mock.patch.dict(rw.route.BUILTIN_MODELS, {'opus_alt': ('anthropic', 'claude-opus-5-5')}):
        got = rw.adopt({'found': found}, now=1000.0)
        assert sorted(got['adopted']) == [('opus', 'claude-opus-5-5', 'claude-opus-5-8'),
                                          ('opus_alt', 'claude-opus-5-5', 'claude-opus-5-8'),
                                          ('sol', 'gpt-6.2-sol', 'gpt-6.4-sol')], got
        assert got['new'] == [], got
        adopted = rw.route.read_pins()['adopted']
        assert {k: (v['id'], v['from']) for k, v in adopted.items()} == {
            'opus': ('claude-opus-5-8', 'claude-opus-5-5'), 'opus_alt': ('claude-opus-5-8', 'claude-opus-5-5'),
            'sol': ('gpt-6.4-sol', 'gpt-6.2-sol')}, adopted
        # a reverted id is never adopted again for that route name; the other names still adopt it
        rw.route.write_pins({'reverted': {'opus': {'id': 'claude-opus-5-8', 'reason': 'model not found', 'at': 'x'}}})
        got = rw.adopt({'found': found}, now=2000.0)
        assert ('opus', 'claude-opus-5-5', 'claude-opus-5-8') not in got['adopted'], got
        assert ('opus_alt', 'claude-opus-5-5', 'claude-opus-5-8') in got['adopted'], got
        pins = rw.route.read_pins()
        assert 'opus' not in pins['adopted'] and pins['adopted']['sol']['id'] == 'gpt-6.4-sol', pins
        assert rw.adopt({'found': found}, now=3000.0, pins=pins)['adopted'] == [], pins


def test_adopt_new_family_first_seen_kept_never_adopted():
    from datetime import datetime
    os.environ['HARNESS_MODEL_PINS_FILE'] = path = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    with mock.patch.object(rw.route, 'PINS_FILE', path):
        got = rw.adopt({'found': ['gpt-7-zeta', 'gpt-6.2-sol']}, now=datetime(2026, 12, 1, 9, 30))
        assert got == {'adopted': [], 'new': ['gpt-7-zeta']}, got
        assert rw.route.read_pins()['new'] == {'gpt-7-zeta': '2026-12-01 09:30'}, rw.route.read_pins()
        got = rw.adopt({'found': ['gpt-7-zeta']}, now=datetime(2026, 12, 9, 18, 0))
        assert got == {'adopted': [], 'new': ['gpt-7-zeta']}, got
        pins = rw.route.read_pins()
        assert pins['new'] == {'gpt-7-zeta': '2026-12-01 09:30'}, pins
        assert 'gpt-7-zeta' not in [e.get('id') for e in (pins.get('adopted') or {}).values()], pins
        # never raises
        assert rw.adopt({'found': 5}) == {'adopted': [], 'new': []}
        assert rw.adopt({'found': ['gpt-7-zeta']}, pins='not a dict') == {'adopted': [], 'new': []}


def test_poll_adopts_on_fresh_fetch_not_cache_hit():
    os.environ['HARNESS_MODEL_PINS_FILE'] = path = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    d, cache = tmp_cache()
    with mock.patch.object(rw.route, 'PINS_FILE', path), mock.patch.object(rw, 'adopt', wraps=rw.adopt) as spy:
        res = rw.poll(Stub(), 1000.0, cache, None, key='K', pinned=PINS)
        assert spy.call_count == 1 and spy.call_args[0][0] is res, spy.call_args_list
        assert rw.route.read_pins()['adopted']['opus']['id'] == 'claude-opus-5-6', rw.route.read_pins()
        rw.poll(Stub(), 1000.0 + 60, cache, None, key='K', pinned=PINS)    # a cache hit
        assert spy.call_count == 1, spy.call_args_list
    shutil.rmtree(d)


def test_pin_mismatches_accepts_builtin_and_adopted():
    os.environ['HARNESS_MODEL_PINS_FILE'] = path = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    d = tempfile.mkdtemp()
    copy_scanned(d)
    append(d, 'templates/harness/ROUTING.md', '\nuse claude-opus-5-5 or claude-opus-5-6 here\n')
    with mock.patch.object(rw.route, 'PINS_FILE', path):
        got = rw.pin_mismatches(d)
        assert any('claude-opus-5-6 is not a pinned model id' in l for l in got), got
        rw.route.write_pins({'adopted': {'opus': {'id': 'claude-opus-5-6', 'from': 'claude-opus-5-5', 'at': 'x'}}})
        assert rw.pin_mismatches(d) == [], rw.pin_mismatches(d)
    shutil.rmtree(d)


def test_notes_and_status_lines_wording():
    os.environ['HARNESS_MODEL_PINS_FILE'] = path = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
    d = tempfile.mkdtemp()
    quiet = lambda url, headers: '<p>claude-opus-5-5</p>' if 'anthropic' in url else ''  # noqa: E731
    with mock.patch.object(rw.route, 'PINS_FILE', path):
        rw.route.write_pins({
            'adopted': {'opus': {'id': 'claude-opus-5-6', 'from': 'claude-opus-5-5', 'at': '2026-12-16 09:00'}},
            'new': {'gpt-7-zeta': '2026-12-15 08:00'},
            'reverted': {'sol': {'id': 'gpt-6.3-sol', 'reason': 'model not found', 'at': '2026-12-16 10:00'}}})
        lines = rw.status_lines(d, refresh=True, fetch=quiet, now=5000.0)
        assert lines == ['release watch: adopted claude-opus-5-6 for opus (was claude-opus-5-5)',
                         'release watch: new model family gpt-7-zeta: the harness session checks it and pitches it '
                         'to the owner; projects wait until it is adopted or skipped',
                         'release watch: sol reverted to gpt-6.2-sol (model not found)'], lines
        assert not any('flag only, not upgraded' in l for l in lines), lines
        pitch = rw.NOTE_PITCH % ('gpt-7-zeta', '2026-12-15', 'gpt-7-zeta', 'gpt-7-zeta')
        assert './hx models skip gpt-7-zeta' in pitch and 'never ./hx models pitched' in pitch, pitch
        first = rw.notes()
        assert first == ['MODEL UPDATED: opus claude-opus-5-5 -> claude-opus-5-6 (release watch)',
                         pitch, 'MODEL REVERTED: sol gpt-6.3-sol -> gpt-6.2-sol (model not found)'], first
        assert rw.notes() == [pitch], rw.notes()       # adoption and revert once; the new family until pitched
        assert rw.notes() == [pitch]
        pins = rw.route.read_pins()
        pins['pitched'] = {'gpt-7-zeta': '2026-12-16 11:00'}
        rw.route.write_pins(pins)
        assert rw.notes() == [], rw.notes()
        assert 'release watch: new model family gpt-7-zeta: pitch it to the owner' not in rw.status_lines(d)
    shutil.rmtree(d)


def test_auto_polls_release_watch_when_apply_false():
    import tool_updates as tu
    import route_run
    with mock.patch.object(rw, 'status_lines', return_value=[]) as poll, \
            mock.patch.object(tu, 'cmd_apply', return_value=0) as apply, \
            mock.patch.object(route_run, 'default_free_key', return_value=None), \
            mock.patch.dict(tu.CFG, {'apply': False}), \
            mock.patch.object(sys, 'argv', ['tool_updates.py', 'auto']):
        rc = tu.main()
    assert rc == 0, rc
    assert poll.call_count == 1, poll.call_args_list
    assert apply.call_count == 0, apply.call_args_list


def test_ctx_guard_model_notes_from_release_watch():
    import ctx_guard
    lines = ['release watch: adopted claude-opus-5-6 for opus (was claude-opus-5-5)']
    with mock.patch.dict(os.environ):
        os.environ.pop('HARNESS_STATE_DIR', None)
        with mock.patch.object(rw, 'notes', return_value=lines):
            assert ctx_guard.model_notes() == lines, ctx_guard.model_notes()
            os.environ['HARNESS_STATE_DIR'] = tempfile.mkdtemp()
            assert ctx_guard.model_notes() == [], ctx_guard.model_notes()
        os.environ.pop('HARNESS_STATE_DIR', None)
        with mock.patch.object(rw, 'notes', side_effect=RuntimeError('boom')):
            assert ctx_guard.model_notes() == [], ctx_guard.model_notes()


def test_waiting_ids_excludes_decided_and_deprecated():
    pins = {'new': {'gpt-7-zeta': '2026-12-15 08:00', 'gemini-4-helium': '2026-12-18 09:00',
                    'gemini-4-argon': '2026-12-16 10:17', 'claude-opus-6-0': '2026-12-17 07:00'},
            'decided': {'claude-opus-6-0': {'how': 'skipped', 'at': '2026-12-18 10:00', 'note': 'n'}},
            'pitched': {'gpt-7-zeta': '2026-12-16 11:00'}}
    assert 'gemini-4-argon' in rw.DEPRECATED
    assert rw.waiting_ids(pins) == ['gemini-4-helium', 'gpt-7-zeta'], rw.waiting_ids(pins)
    rw.route.write_pins(pins)
    assert rw.waiting_ids() == ['gemini-4-helium', 'gpt-7-zeta'], rw.waiting_ids()
    assert rw.waiting_ids({}) == []


def test_models_adopted_and_skip_write_decided():
    import harness
    root = tempfile.mkdtemp()    # not the harness repo: no ticket is closed
    rw.route.write_pins({'new': {'gpt-7-zeta': '2026-12-15 08:00', 'gemini-4-helium': '2026-12-18 09:00'}})
    with mock.patch.object(harness, 'ROOT', root):
        assert harness.cmd_models(['adopted', 'gpt-7-zeta', '--note', 'routed to sol']) == 0
        assert harness.cmd_models(['skip', 'gemini-4-helium', '--note', 'no fit']) == 0
    pins = rw.route.read_pins()
    a, s = pins['decided']['gpt-7-zeta'], pins['decided']['gemini-4-helium']
    assert a['how'] == 'adopted' and a['note'] == 'routed to sol' and a['at'], a
    assert s['how'] == 'skipped' and s['note'] == 'no fit' and s['at'], s
    assert 'gpt-7-zeta' in pins['pitched'] and 'gemini-4-helium' in pins['pitched'], pins
    assert rw.waiting_ids() == [], rw.waiting_ids()
    shutil.rmtree(root)


def test_project_model_notes_files_incident_once_and_emits_wait():
    import ctx_guard
    rw.route.write_pins({'new': {'gemini-4-helium': '2026-12-18 09:00'}})
    proj = tempfile.mkdtemp()
    wait = ('NEW MODEL WAIT: gemini-4-helium was reported to the harness session (shared ticket). Do no task work '
            'until it is adopted or skipped; a prompt arrives then. Do not pitch it to the owner.')
    with mock.patch.dict(os.environ):
        os.environ.pop('HARNESS_STATE_DIR', None)
        with mock.patch.object(ctx_guard.subprocess, 'run') as run:
            got = ctx_guard.model_notes(proj)
        assert not any(l.startswith('NEW MODEL:') for l in got), got
        assert wait in got, got
        assert run.call_count == 1, run.call_args_list
        argv = run.call_args[0][0]
        assert argv[1] == os.path.join(proj, '.claude', 'harness', 'harness.py'), argv
        assert argv[2] == 'harness-bug' and argv[-2:] == ['--incident', 'model:gemini-4-helium'], argv
        assert run.call_args[1].get('cwd') == proj and run.call_args[1].get('timeout') == 60, run.call_args
        # the project's wait already lists the shared ticket: no second filing, the wait line still shows
        inbox = tempfile.mkdtemp()
        ticket = os.path.join(inbox, '20261218-090000-ABCD.md')
        with open(ticket, 'w', encoding='utf-8') as f:
            f.write('# New model gemini-4-helium\nstatus: open\nincident: model:gemini-4-helium\n\ndetail\n')
        state = os.path.join(proj, '.claude', 'harness', 'state')
        os.makedirs(state)
        with open(os.path.join(state, 'harness_wait'), 'w', encoding='utf-8') as f:
            f.write(ticket + '\n')
        with mock.patch.object(ctx_guard.subprocess, 'run') as run:
            again = ctx_guard.model_notes(proj)
        assert run.call_count == 0, run.call_args_list
        assert wait in again and not any(l.startswith('NEW MODEL:') for l in again), again
        # the harness session closed the shared ticket: the wait line stops, no new filing
        with open(ticket, 'w', encoding='utf-8') as f:
            f.write('# New model gemini-4-helium\nstatus: closed\nincident: model:gemini-4-helium\n\ndetail\n')
        with mock.patch.object(ctx_guard.subprocess, 'run') as run:
            done = ctx_guard.model_notes(proj)
        assert run.call_count == 0 and not any('NEW MODEL' in l for l in done), (run.call_args_list, done)
        shutil.rmtree(inbox)
    shutil.rmtree(proj)


def test_harness_repo_model_notes_keeps_new_model_line():
    import ctx_guard
    rw.route.write_pins({'new': {'gemini-4-helium': '2026-12-18 09:00'}})
    harn = tempfile.mkdtemp()
    os.makedirs(os.path.join(harn, 'templates', 'harness'))
    open(os.path.join(harn, 'install.py'), 'w').close()
    open(os.path.join(harn, 'templates', 'harness', 'harness.py'), 'w').close()
    with mock.patch.dict(os.environ):
        os.environ.pop('HARNESS_STATE_DIR', None)
        with mock.patch.object(ctx_guard.subprocess, 'run') as run:
            got = ctx_guard.model_notes(harn)
    assert any(l.startswith('NEW MODEL: gemini-4-helium ') for l in got), got
    assert not any(l.startswith('NEW MODEL WAIT:') for l in got), got
    assert run.call_count == 0, run.call_args_list
    shutil.rmtree(harn)


def test_codex_model_missing_config_uses_effective_sol():
    import codex_delegate as cd
    import route
    assert cd.resolve_model(None) == route.MODELS['sol'][1], cd.resolve_model(None)
    assert cd.resolve_model('') == route.MODELS['sol'][1], cd.resolve_model('')


def test_codex_model_builtin_sol_uses_adopted_override():
    import codex_delegate as cd
    import route
    with mock.patch.dict(route.MODELS, {'sol': ('openai', 'gpt-6.3-sol')}):
        got = cd.resolve_model(route.BUILTIN_MODELS['sol'][1])
    assert got == 'gpt-6.3-sol', got


def test_codex_model_owner_set_wins():
    import codex_delegate as cd
    import route
    with mock.patch.dict(route.MODELS, {'sol': ('openai', 'gpt-6.3-sol')}):
        got = cd.resolve_model('some-other-model')
    assert got == 'some-other-model', got


def main():
    passed = failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                os.environ['HARNESS_MODEL_PINS_FILE'] = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
                with mock.patch.object(rw.route, 'PINS_FILE', os.environ['HARNESS_MODEL_PINS_FILE']):
                    fn()
                passed += 1
            except Exception:
                failed += 1
                print('FAIL', name)
                traceback.print_exc()
    print('%d passed, %d failed' % (passed, failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
