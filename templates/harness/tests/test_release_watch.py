#!/usr/bin/env python3
"""Tests for release_watch.py. No network: a stub fetch stands in for every source; scratch files live in tempfile.
Run: python3 templates/harness/tests/test_release_watch.py"""
import glob
import json
import os
import shutil
import sys
import tempfile
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import release_watch as rw  # noqa: E402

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
    assert 'gemini-4-argon (new family)' in rw.newer_than_pins(['gemini-4-argon', 'gemini-3.8-flash'],
                                                               ['gemini-4-neon', 'gemini-3.5-flash-lite'])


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
    assert 'release watch: newer model gpt-6.3-sol (pinned gpt-6.2-sol): flag only, not upgraded' in lines, lines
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


def main():
    passed = failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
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
