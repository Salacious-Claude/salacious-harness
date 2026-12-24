#!/usr/bin/env python3
"""Tests for route_opinion.py. No network: a stub post stands in for Ollama; scratch files live in tempfile.
Run: python3 templates/harness/tests/test_route_opinion.py"""
import copy
import json
import os
import shutil
import socket
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import traceback
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import route_opinion as ro  # noqa: E402

DECISION = {'lane': 'scoped', 'tag': 'edit', 'why': 'small change', 'slices': [{'id': 's1'}]}


def lines(state_dir):
    with open(os.path.join(state_dir, 'router_opinions.jsonl'), encoding='utf-8') as f:
        return [json.loads(x) for x in f.read().splitlines() if x.strip()]


def raiser(exc):
    def post(url, body, timeout):
        raise exc
    return post


def reply(inner):
    def post(url, body, timeout):
        return json.dumps({'response': inner})
    return post


def with_tmp(fn):
    d = tempfile.mkdtemp(prefix='ro_test_')
    try:
        fn(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_unavailable():
    def run(d):
        post = raiser(urllib.error.URLError(ConnectionRefusedError(111, 'refused')))
        row = ro.note_decision(d, 'r1', 'proj', 'fix a typo', DECISION, post=post)
        assert row['status'] == 'unavailable' and row['guess'] is None, row
        got = lines(d)
        assert len(got) == 1 and got[0]['kind'] == 'decision' and got[0]['run'] == 'r1', got
        assert got[0]['router']['lane'] == 'scoped' and got[0]['router']['tag'] == 'edit', got[0]
        assert got[0]['router_why'] == 'small change' and got[0]['local_model'] == ro.DEFAULTS['model']
    with_tmp(run)


def test_http_error_unavailable():
    err = urllib.error.HTTPError('http://x/api/generate', 404, 'Not Found', {}, None)
    out = ro.ask('hi', dict(ro.DEFAULTS), post=raiser(err))
    assert out['status'] == 'unavailable' and out['guess'] is None, out


def test_timeout():
    out = ro.ask('hi', dict(ro.DEFAULTS), post=raiser(socket.timeout('timed out')))
    assert out['status'] == 'timeout' and out['guess'] is None, out
    out = ro.ask('hi', dict(ro.DEFAULTS), post=raiser(urllib.error.URLError(socket.timeout('t'))))
    assert out['status'] == 'timeout', out


def test_parse_error():
    def post_bad(url, body, timeout):
        return 'not json'
    out = ro.ask('hi', dict(ro.DEFAULTS), post=post_bad)
    assert out['status'] == 'parse_error' and out['guess'] is None, out
    out = ro.ask('hi', dict(ro.DEFAULTS), post=reply('{"model": "gpt-9", "effort": "low", "lane": "scoped"}'))
    assert out['status'] == 'parse_error' and out['guess'] is None, out
    out = ro.ask('hi', dict(ro.DEFAULTS), post=reply('[1, 2]'))
    assert out['status'] == 'parse_error', out


def test_ok():
    seen = {}

    def post(url, body, timeout):
        seen.update(url=url, body=json.loads(body), timeout=timeout)
        return json.dumps({'response': '{"model":"sonnet","effort":"medium","lane":"scoped"}'})
    out = ro.ask('x' * 5000, dict(ro.DEFAULTS), post=post)
    assert out['status'] == 'ok', out
    assert out['guess'] == {'model': 'sonnet', 'effort': 'medium', 'lane': 'scoped'}, out
    assert set(out) == {'status', 'reason', 'guess', 'latency_ms'}
    assert seen['url'] == 'http://localhost:11434/api/generate' and seen['timeout'] == 3
    b = seen['body']
    assert b['keep_alive'] == '30m' and b['format'] == 'json' and b['stream'] is False
    assert b['options'] == {'num_predict': 80, 'temperature': 0}
    assert len(b['prompt']) < 2500, len(b['prompt'])


def test_off():
    def run(d):
        calls = []

        def post(url, body, timeout):
            calls.append(url)
            return '{}'
        cfg = dict(ro.DEFAULTS, on=False)
        assert ro.note_decision(d, 'r1', 'proj', 'req', DECISION, cfg=cfg, post=post) is None
        assert ro.note_outcome(d, 'r1', {'status': 'done', 'report': {}}, cfg=cfg) is None
        assert not calls and not os.path.exists(os.path.join(d, 'router_opinions.jsonl'))
    with_tmp(run)


def test_outcome():
    def run(d):
        out = {'status': 'done', 'report': {'verdicts': ['pass'], 'tokens_by_provider': {'a': 10, 'b': 5}},
               'slices': [{'id': 's1', 'status': 'done'}]}
        ro.note_outcome(d, 'r7', out)
        got = lines(d)
        assert len(got) == 1 and got[0]['kind'] == 'outcome' and got[0]['run'] == 'r7', got
        assert got[0]['tokens_total'] == 15 and got[0]['status'] == 'done', got[0]
        assert got[0]['verdicts'] == ['pass'] and got[0]['slices'] == [['s1', 'done']], got[0]
    with_tmp(run)


def test_config():
    def run(d):
        assert ro.config(os.path.join(d, 'missing.json')) == ro.DEFAULTS
        p = os.path.join(d, 'config.json')
        with open(p, 'w', encoding='utf-8') as f:
            json.dump({'route_opinion': {'on': False}}, f)
        cfg = ro.config(p)
        assert cfg['on'] is False and cfg['model'] == ro.DEFAULTS['model'], cfg
        assert cfg['fallback_model'] == 'llama3.2:1b-instruct-q4_K_M' and cfg['keep_alive'] == '30m', cfg
        with open(p, 'w', encoding='utf-8') as f:
            f.write('{bad')
        assert ro.config(p) == ro.DEFAULTS
        with open(p, 'w', encoding='utf-8') as f:
            json.dump({'route_opinion': 5}, f)
        assert ro.config(p) == ro.DEFAULTS
    with_tmp(run)


def test_decision_not_mutated():
    def run(d):
        dec = copy.deepcopy(DECISION)
        before = copy.deepcopy(dec)
        ro.note_decision(d, 'r1', 'proj', 'req', dec, post=reply('{"model":"sol","effort":"high","lane":"hard"}'))
        assert dec == before, dec
        assert lines(d)[0]['guess'] == {'model': 'sol', 'effort': 'high', 'lane': 'hard'}
    with_tmp(run)


def test_never_raises():
    def run(d):
        parent_file = os.path.join(d, 'not_a_dir')
        with open(parent_file, 'w', encoding='utf-8') as f:
            f.write('x')
        uncreatable = os.path.join(parent_file, 'sub')   # dir path under tempfile whose parent is a regular file
        ro.record(uncreatable, {'kind': 'decision'})
        assert not os.path.exists(uncreatable)
        row = ro.note_decision(uncreatable, 'r1', 'proj', 'req', DECISION,
                               post=raiser(RuntimeError('x' * 500)))
        assert row is not None and len(row['reason']) <= 160 and row['produced_by'] is None, row
        assert row['tried'] == [ro.DEFAULTS['model'], ro.DEFAULTS['fallback_model']], row
        assert not os.path.exists(uncreatable)
        res = ro.ask_with_fallback('req', None, post=raiser(RuntimeError('boom')))
        assert res['produced_by'] is None and res['guess'] is None, res
        assert ro.note_decision(d, 'r1', 'proj', 'req', None, post=raiser(RuntimeError('boom'))) is None
        assert ro.note_outcome(d, 'r1', None) is None
    with_tmp(run)


def test_fallback_primary_unavailable_fallback_ok():
    def run(d):
        seen = []

        def post(url, body, timeout):
            payload = json.loads(body)
            seen.append(payload)
            if payload['model'] == ro.DEFAULTS['model']:
                raise urllib.error.URLError(ConnectionRefusedError(111, 'refused'))
            return json.dumps({'response': '{"model":"sonnet","effort":"medium","lane":"scoped"}'})

        row = ro.note_decision(d, 'r2', 'proj', 'fix typo', DECISION, post=post)
        expected = [ro.DEFAULTS['model'], 'llama3.2:1b-instruct-q4_K_M']
        assert [p['model'] for p in seen] == expected, seen
        for p in seen:
            assert p['keep_alive'] == '30m' and p['format'] == 'json' and p['options']['temperature'] == 0, p
        assert row['status'] == 'ok', row
        assert row['local_model'] == ro.DEFAULTS['model'], row
        assert row['produced_by'] == 'llama3.2:1b-instruct-q4_K_M', row
        assert row['tried'] == expected, row
        assert row['guess'] == {'model': 'sonnet', 'effort': 'medium', 'lane': 'scoped'}, row
        got = lines(d)
        assert len(got) == 1 and got[0]['produced_by'] == 'llama3.2:1b-instruct-q4_K_M' and got[0]['tried'] == expected
    with_tmp(run)


def test_fallback_both_unavailable():
    def run(d):
        models = []

        def post(url, body, timeout):
            payload = json.loads(body)
            models.append(payload['model'])
            assert payload['keep_alive'] == '30m' and payload['format'] == 'json'
            assert payload['options']['temperature'] == 0
            raise urllib.error.URLError(ConnectionRefusedError(111, 'refused'))

        row = ro.note_decision(d, 'r3', 'proj', 'fix typo', DECISION, post=post)
        expected = [ro.DEFAULTS['model'], 'llama3.2:1b-instruct-q4_K_M']
        assert models == expected, models
        assert row['status'] == 'unavailable' and row['produced_by'] is None and row['guess'] is None, row
        assert row['tried'] == expected and row['local_model'] == ro.DEFAULTS['model'], row
        assert row['reason'].startswith('%s unavailable; ' % ro.DEFAULTS['model']) and len(row['reason']) <= 160, row
        got = lines(d)
        assert len(got) == 1 and got[0]['produced_by'] is None and got[0]['tried'] == expected, got

        # Second call's failure status wins and reason keeps the first model's status prefix.
        def post_timeout_second(url, body, timeout):
            if json.loads(body)['model'] == ro.DEFAULTS['model']:
                raise urllib.error.URLError(ConnectionRefusedError(111, 'refused'))
            raise socket.timeout('slow')

        res = ro.ask_with_fallback('req', dict(ro.DEFAULTS), post=post_timeout_second)
        assert res['status'] == 'timeout' and res['produced_by'] is None and res['tried'] == expected, res
        assert res['reason'].startswith('%s unavailable; ' % ro.DEFAULTS['model']) and len(res['reason']) <= 160, res
    with_tmp(run)


def test_fallback_primary_ok_skips_fallback():
    def run(d):
        seen = []

        def post(url, body, timeout):
            payload = json.loads(body)
            seen.append(payload)
            return json.dumps({'response': '{"model":"sonnet","effort":"low","lane":"scoped"}'})

        row = ro.note_decision(d, 'r4', 'proj', 'fix typo', DECISION, post=post)
        assert [p['model'] for p in seen] == [ro.DEFAULTS['model']], seen
        assert seen[0]['keep_alive'] == '30m' and seen[0]['format'] == 'json' and seen[0]['options']['temperature'] == 0
        assert row['status'] == 'ok' and row['produced_by'] == ro.DEFAULTS['model'], row
        assert row['tried'] == [ro.DEFAULTS['model']], row
    with_tmp(run)


def test_fallback_disabled_or_same():
    for fb in ('', ro.DEFAULTS['model']):
        models = []

        def post(url, body, timeout):
            models.append(json.loads(body)['model'])
            raise urllib.error.URLError(ConnectionRefusedError(111, 'refused'))

        cfg = dict(ro.DEFAULTS, fallback_model=fb)
        res = ro.ask_with_fallback('req', cfg, post=post)
        assert models == [ro.DEFAULTS['model']], (fb, models)
        assert res['status'] == 'unavailable' and res['produced_by'] is None, (fb, res)
        assert res['tried'] == [ro.DEFAULTS['model']], (fb, res)


def main():
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('ok   ' + name)
            except Exception:
                failed += 1
                print('FAIL ' + name)
                traceback.print_exc()
    print('%d failed' % failed if failed else 'all passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
