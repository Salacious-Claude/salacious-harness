import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone

# Machine-wide search counter: one Firecrawl login per machine, so one log per machine.
LOG = os.path.expanduser(os.environ.get('HARNESS_FIRECRAWL_LOG') or '~/.claude/harness-firecrawl-search.jsonl')


class WebBlocked(Exception):
    pass


def find_bin(cfg):
    configured = cfg.get('web', {}).get('bin')
    if configured:
        return configured

    found = shutil.which('firecrawl-local')
    if found:
        return found

    cargo_bin = os.path.join(os.path.expanduser('~'), '.cargo', 'bin', 'firecrawl-local')
    if os.path.isfile(cargo_bin):
        return cargo_bin
    raise WebBlocked('firecrawl-local is required. Run cargo install firecrawl-local.')


def fetch(url, cfg, run=subprocess.run):
    if not url.startswith(('http://', 'https://')):
        raise WebBlocked('only http:// and https:// URLs are supported')

    bin_path = find_bin(cfg)
    ms = cfg.get('web', {}).get('timeout_ms', 30000)
    try:
        result = run(
            [bin_path, 'scrape', '--public-only', '--timeout', str(ms), url],
            timeout=ms / 1000 + 5,
            capture_output=True,
            text=True,
            env={**os.environ, 'FIRECRAWL_CLOUD': 'search'},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebBlocked(str(exc)) from exc

    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        if result.returncode != 0:
            raise WebBlocked(f'firecrawl-local scrape exited with status {result.returncode}') from exc
        raise WebBlocked('firecrawl-local scrape returned invalid JSON') from exc
    if not isinstance(envelope, dict):
        raise WebBlocked('firecrawl-local scrape returned an invalid envelope')
    if not envelope.get('success'):
        details = (envelope.get('code'), envelope.get('error'))
        reason = ': '.join(str(part) for part in details if part)
        raise WebBlocked(reason or 'firecrawl-local scrape failed')
    if result.returncode != 0:
        raise WebBlocked(f'firecrawl-local scrape exited with status {result.returncode}')

    data = envelope.get('data')
    if not isinstance(data, dict):
        raise WebBlocked('firecrawl-local scrape returned invalid data')
    metadata = data.get('metadata')
    status_code = metadata.get('statusCode') if isinstance(metadata, dict) else None
    if isinstance(status_code, (int, float)) and status_code >= 400:
        raise WebBlocked(f'HTTP status {status_code}')
    markdown = data.get('markdown')
    if not isinstance(markdown, str) or not markdown:
        raise WebBlocked('firecrawl-local scrape returned empty markdown')
    return markdown


def search(query, cfg, run=subprocess.run):
    bin_path = find_bin(cfg)
    limit = cfg.get('web', {}).get('search_limit', 5)
    try:
        result = run(
            [bin_path, 'search', query, '-l', str(limit)],
            capture_output=True,
            text=True,
            env={**os.environ, 'FIRECRAWL_CLOUD': 'search'},
        )
    except OSError as exc:
        raise WebBlocked(str(exc)) from exc

    tool_text = result.stderr or result.stdout
    if result.returncode != 0:
        raise WebBlocked(tool_text or f'firecrawl-local search exited with status {result.returncode}')
    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WebBlocked(tool_text or 'firecrawl-local search returned invalid JSON') from exc
    if not isinstance(envelope, dict) or not envelope.get('success'):
        raise WebBlocked(tool_text)

    data = envelope.get('data')
    results = data.get('web') if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        raise WebBlocked(tool_text)
    items = [item for item in results if isinstance(item, dict)]
    text = '\n\n'.join(
        '\n'.join(str(item.get(k) or '') for k in ('url', 'title', 'description'))
        for item in items
    )
    return text, len(items)


def record_search(query, results, ok, path=None, now=None):
    # The query is accepted but never written: a line holds only ts, results and ok.
    if path is None:
        path = LOG
    if now is None:
        now = datetime.now(timezone.utc)
    line = json.dumps({'ts': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'results': int(results), 'ok': bool(ok)})
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except OSError:
        pass
    return None


def month_count(path=None, now=None):
    if path is None:
        path = LOG
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is not None:
        now = now.astimezone(timezone.utc)
    month = now.strftime('%Y-%m')
    calls = total = 0
    try:
        with open(path, encoding='utf-8') as handle:
            lines = handle.readlines()
    except (OSError, UnicodeDecodeError):
        return (0, 0)
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        ts = entry.get('ts')
        if not isinstance(ts, str) or not ts.startswith(month):
            continue
        calls += 1
        results = entry.get('results')
        total += results if isinstance(results, int) and not isinstance(results, bool) else 0
    return (calls, total)


def run_web(argv, engine, cfg, fetch=fetch, search=search, out=sys.stdout, err=sys.stderr):
    if len(argv) == 3 and argv[1] == '--search':
        question, _, query = argv
        source = f'search: {query}'
        try:
            text, count = search(query, cfg)
        except WebBlocked as exc:
            record_search(query, 0, False)
            print(f'route web: search failed: {exc}', file=err)
            return 4
        record_search(query, count, True)
    elif len(argv) == 2 and argv[1] != '--search':
        question, source = argv
        try:
            text = fetch(source, cfg)
        except WebBlocked as exc:
            print(
                f'route web: local fetch blocked ({source}): {exc}; '
                'Firecrawl Cloud is search-only here, no cloud fetch',
                file=err,
            )
            return 4
    else:
        print('usage: route web QUESTION URL | route web QUESTION --search QUERY', file=err)
        return 2

    web = cfg.get('web', {})
    max_chars = web.get('max_chars', 200000)
    truncated = len(text) > max_chars
    text = text[:max_chars]
    result = engine.web_read(question, source, text, truncated)
    print(result['text'][:web.get('answer_max_chars', 4000)], file=out)
    suffix = ', truncated' if truncated else ''
    print(f"(model: {result['model']}; source: {source}; {len(text)} chars{suffix})", file=err)
    return 0
