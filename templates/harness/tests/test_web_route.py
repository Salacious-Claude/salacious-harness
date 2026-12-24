import io
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web_route import WebBlocked, fetch, run_web, search
import web_route
import os
import tempfile
from datetime import datetime, timedelta, timezone


URL = 'https://example.com/page'
CFG = {'web': {'bin': 'fake-firecrawl'}}


class FakeEngine:
    def __init__(self):
        self.calls = []

    def web_read(self, question, source, text, truncated):
        self.calls.append((question, source, text, truncated))
        return {'model': 'fake-model', 'text': 'The answer'}


def test_fetch_returns_markdown_with_public_only_and_search_env():
    def fake_run(argv, **kwargs):
        assert argv == ['fake-firecrawl', 'scrape', '--public-only', '--timeout', '30000', URL]
        assert kwargs['env']['FIRECRAWL_CLOUD'] == 'search'
        envelope = {
            'success': True,
            'data': {
                'markdown': '# Summary',
                'metadata': {'statusCode': 200, 'engine': 'local-fetch'},
                'source': 'local',
            },
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(envelope), '')

    assert fetch(URL, CFG, run=fake_run) == '# Summary'


def test_fetch_raises_webblocked_on_bad_results():
    for envelope, reason in (
        (
            {'success': False, 'url': URL, 'code': 'SCRAPE_TIMEOUT', 'error': 'The scrape timed out.'},
            'SCRAPE_TIMEOUT: The scrape timed out.',
        ),
        (
            {'success': True, 'data': {'markdown': 'Page', 'metadata': {'statusCode': 404}}},
            'HTTP status 404',
        ),
        (
            {'success': True, 'data': {'markdown': '', 'metadata': {'statusCode': 200}}},
            'firecrawl-local scrape returned empty markdown',
        ),
    ):
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, json.dumps(envelope), '')

        try:
            fetch(URL, CFG, run=fake_run)
        except WebBlocked as exc:
            assert str(exc) == reason
        else:
            assert False, f'fetch accepted {envelope!r}'

    def unexpected_run(*args, **kwargs):
        assert False, 'file:// URL reached subprocess'

    try:
        fetch('file:///tmp/page', CFG, run=unexpected_run)
    except WebBlocked as exc:
        assert str(exc) == 'only http:// and https:// URLs are supported'
    else:
        assert False, 'fetch accepted a file:// URL'


def test_search_formats_results_and_blocks_on_sign_in():
    def fake_run(argv, **kwargs):
        assert argv == ['fake-firecrawl', 'search', 'example query', '-l', '5']
        assert kwargs['env']['FIRECRAWL_CLOUD'] == 'search'
        item = {'url': URL, 'title': 'Example', 'description': 'An example page', 'position': 1}
        envelope = {'success': True, 'data': {'web': [item]}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(envelope), '')

    assert search('example query', CFG, run=fake_run) == (f'{URL}\nExample\nAn example page', 1)

    sign_in = 'Firecrawl cloud needs a sign-in. Run firecrawl-local login, or set FIRECRAWL_API_KEY.'

    def signed_out_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, '', sign_in)

    try:
        search('example query', CFG, run=signed_out_run)
    except WebBlocked as exc:
        assert str(exc) == sign_in
    else:
        assert False, 'search accepted the sign-in failure'


def test_run_web_blocked_returns_4_without_model_call():
    def blocked_fetch(url, cfg):
        raise WebBlocked('blocked for testing')

    engine = FakeEngine()
    out, err = io.StringIO(), io.StringIO()
    status = run_web(['What is here?', URL], engine, CFG, fetch=blocked_fetch, out=out, err=err)
    assert status == 4
    assert err.getvalue() == (
        f'route web: local fetch blocked ({URL}): blocked for testing; '
        'Firecrawl Cloud is search-only here, no cloud fetch\n'
    )
    assert len(engine.calls) == 0
    assert out.getvalue() == ''


def test_run_web_prints_only_capped_answer_and_bad_argv_returns_2():
    markdown = '# Private test page'

    def fake_fetch(url, cfg):
        return markdown

    question = 'What is here?'
    cfg = {'web': {**CFG['web'], 'max_chars': 8, 'answer_max_chars': 6}}
    engine = FakeEngine()
    out, err = io.StringIO(), io.StringIO()
    status = run_web([question, URL], engine, cfg, fetch=fake_fetch, out=out, err=err)
    assert status == 0
    assert out.getvalue() == 'The an\n'
    assert markdown not in out.getvalue()
    assert markdown not in err.getvalue()
    assert err.getvalue() == f'(model: fake-model; source: {URL}; 8 chars, truncated)\n'
    assert engine.calls == [(question, URL, markdown[:8], True)]

    usage = io.StringIO()
    assert run_web([question], engine, cfg, out=out, err=usage) == 2
    assert usage.getvalue().startswith('usage:')
    assert len(engine.calls) == 1


def test_record_search_month_count_this_month_only():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'sub', 'search.jsonl')
        now = datetime.now(timezone.utc)
        first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        web_route.record_search('one', 3, True, path=path, now=first)
        web_route.record_search('two', 0, False, path=path, now=first.replace(hour=1))
        last_month = first - timedelta(days=1)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'ts': last_month.strftime('%Y-%m-%dT%H:%M:%SZ'), 'results': 7, 'ok': True}) + '\n')
            handle.write('not json {\n')
        assert web_route.month_count(path, now) == (2, 3)
        assert web_route.month_count(os.path.join(tmp, 'missing.jsonl'), now) == (0, 0)


def test_record_search_omits_query_text():
    query = 'zebra-secret-query-8472'
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'search.jsonl')
        web_route.record_search(query, 2, True, path=path)
        with open(path, encoding='utf-8') as handle:
            content = handle.read()
    assert query not in content
    lines = content.splitlines()
    assert len(lines) == 1
    assert set(json.loads(lines[0])) == {'ts', 'results', 'ok'}


def test_run_web_search_logs_success_and_blocked():
    def ok_search(query, cfg):
        return 'result text', 3

    def blocked_search(query, cfg):
        raise WebBlocked('blocked for testing')

    saved = web_route.LOG
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'search.jsonl')
        web_route.LOG = path
        try:
            out, err = io.StringIO(), io.StringIO()
            argv = ['What is here?', '--search', 'example query']
            assert run_web(argv, FakeEngine(), CFG, search=ok_search, out=out, err=err) == 0
            with open(path, encoding='utf-8') as handle:
                lines = handle.read().splitlines()
            assert len(lines) == 1
            entry = json.loads(lines[0])
            assert entry['ok'] is True
            assert entry['results'] == 3

            assert run_web(argv, FakeEngine(), CFG, search=blocked_search, out=out, err=err) == 4
            with open(path, encoding='utf-8') as handle:
                lines = handle.read().splitlines()
            assert len(lines) == 2
            entry = json.loads(lines[1])
            assert entry['ok'] is False
            assert entry['results'] == 0
        finally:
            web_route.LOG = saved


def test_record_search_unwritable_path_does_not_raise():
    with tempfile.TemporaryDirectory() as tmp:
        fd, blocker = tempfile.mkstemp(dir=tmp)
        os.close(fd)
        path = os.path.join(blocker, 'search.jsonl')
        assert web_route.record_search('query', 1, True, path=path) is None
        assert not os.path.isdir(blocker)


if __name__ == '__main__':
    tests = (
        test_fetch_returns_markdown_with_public_only_and_search_env,
        test_fetch_raises_webblocked_on_bad_results,
        test_search_formats_results_and_blocks_on_sign_in,
        test_run_web_blocked_returns_4_without_model_call,
        test_run_web_prints_only_capped_answer_and_bad_argv_returns_2,
        test_record_search_month_count_this_month_only,
        test_record_search_omits_query_text,
        test_run_web_search_logs_success_and_blocked,
        test_record_search_unwritable_path_does_not_raise,
    )
    for test in tests:
        test()
    print(f'web_route: {len(tests)} passed')
