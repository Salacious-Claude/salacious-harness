"""Log-only second opinion on the router: a small local Ollama model guesses who should do a coding request, and
the guess is written next to the router's real decision (router_opinions.jsonl). It never influences routing and
never raises. Stdlib only, no remote API: the one network target is the configured local Ollama url."""
import json
import os
import socket
import time
import urllib.error
import urllib.request

import route

DEFAULTS = {'on': True, 'model': 'llama3.2:3b', 'fallback_model': 'llama3.2:1b-instruct-q4_K_M',
            'keep_alive': '30m', 'url': 'http://localhost:11434', 'timeout_s': 3, 'max_tokens': 80}
FILE = 'router_opinions.jsonl'
EFFORTS = ('low', 'medium', 'high')
MAX_REQUEST = 1500


def config(path):
    cfg = dict(DEFAULTS)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        extra = data.get('route_opinion') if isinstance(data, dict) else None
        if isinstance(extra, dict):
            cfg.update(extra)
    except Exception:
        return dict(DEFAULTS)
    return cfg


def prompt(request):
    text = str(request or '')[:MAX_REQUEST]
    return ('You route coding requests. Reply with ONLY a JSON object '
            '{"model": one of %s, "effort": one of low|medium|high, "lane": one of %s} '
            'naming who should do this coding request.\n\nRequest:\n%s'
            % ('|'.join(sorted(route.MODELS)), '|'.join(route.LANES), text))


def _post(url, body, timeout):
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode('utf-8', 'replace')


def _result(status, reason, guess, t0):
    return {'status': status, 'reason': str(reason)[:160], 'guess': guess,
            'latency_ms': int((time.time() - t0) * 1000)}


def _is_timeout(exc):
    return isinstance(exc, (socket.timeout, TimeoutError))


def ask(request, cfg, post=None):
    t0 = time.time()
    try:
        cfg = cfg if isinstance(cfg, dict) else dict(DEFAULTS)
        body = json.dumps({'model': cfg['model'], 'prompt': prompt(request), 'format': 'json', 'stream': False,
                           'keep_alive': cfg.get('keep_alive', DEFAULTS['keep_alive']),
                           'options': {'num_predict': cfg['max_tokens'], 'temperature': 0}}).encode('utf-8')
        url = str(cfg['url']).rstrip('/') + '/api/generate'
        try:
            text = (post or _post)(url, body, cfg['timeout_s'])
        except urllib.error.HTTPError as exc:
            return _result('unavailable', 'http %s' % exc.code, None, t0)
        except urllib.error.URLError as exc:
            if _is_timeout(exc.reason):
                return _result('timeout', 'timeout: %s' % exc.reason, None, t0)
            return _result('unavailable', 'unavailable: %s' % exc.reason, None, t0)
        except Exception as exc:
            if _is_timeout(exc):
                return _result('timeout', 'timeout: %s' % exc, None, t0)
            return _result('unavailable', '%s: %s' % (type(exc).__name__, exc), None, t0)
        try:
            outer = json.loads(text)
            inner = json.loads(outer['response'])
        except Exception:
            return _result('parse_error', 'not a JSON object', None, t0)
        if not isinstance(inner, dict):
            return _result('parse_error', 'response is not a JSON object', None, t0)
        model, effort, lane = inner.get('model'), inner.get('effort'), inner.get('lane')
        if not (isinstance(model, str) and model in route.MODELS and effort in EFFORTS and lane in route.LANES):
            return _result('parse_error', 'value outside the allowed sets', None, t0)
        return _result('ok', 'ok', {'model': model, 'effort': effort, 'lane': lane}, t0)
    except Exception as exc:
        return _result('parse_error', '%s: %s' % (type(exc).__name__, exc), None, t0)


def ask_with_fallback(request, cfg, post=None):
    try:
        cfg = cfg if isinstance(cfg, dict) else dict(DEFAULTS)
        primary = cfg.get('model')
        first = ask(request, cfg, post=post)
        tried = [primary]
        if first['status'] == 'ok':
            return dict(first, produced_by=primary, tried=tried)
        fallback = cfg.get('fallback_model')
        if not (isinstance(fallback, str) and fallback and fallback != primary):
            return dict(first, produced_by=None, tried=tried)
        second = ask(request, dict(cfg, model=fallback), post=post)
        tried.append(fallback)
        latency_ms = first['latency_ms'] + second['latency_ms']
        if second['status'] == 'ok':
            return dict(second, produced_by=fallback, tried=tried, latency_ms=latency_ms)
        reason = ('%s %s; %s' % (primary, first['status'], second['reason']))[:160]
        return {'status': second['status'], 'reason': reason, 'guess': second['guess'],
                'latency_ms': latency_ms, 'produced_by': None, 'tried': tried}
    except Exception as exc:
        return {'status': 'parse_error', 'reason': ('%s: %s' % (type(exc).__name__, exc))[:160],
                'guess': None, 'latency_ms': 0, 'produced_by': None, 'tried': []}


def record(state_dir, row):
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, FILE), 'a', encoding='utf-8') as f:
            f.write(json.dumps(row, default=str) + '\n')
    except Exception:
        pass


def _now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def note_decision(state_dir, run_id, project, request, decision, cfg=None, post=None):
    try:
        cfg = cfg if cfg is not None else dict(DEFAULTS)
        if not cfg.get('on'):
            return None
        lane, tag = decision.get('lane'), decision.get('tag')
        try:
            cell = route.table_cell(route.row_for(tag, lane), 1)
            model, effort = cell.get('model'), cell.get('effort')
        except Exception:
            model, effort = None, None
        pick = {'lane': lane, 'tag': tag, 'model': model, 'effort': effort}
        res = ask_with_fallback(request, cfg, post=post)
        row = {'kind': 'decision', 'run': run_id, 'ts': _now(), 'project': project, 'router': pick,
               'router_why': decision.get('why'), 'local_model': cfg.get('model'),
               'produced_by': res['produced_by'], 'tried': res['tried'], 'guess': res['guess'],
               'status': res['status'], 'reason': res['reason'], 'latency_ms': res['latency_ms']}
        record(state_dir, row)
        return row
    except Exception:
        return None


def note_outcome(state_dir, run_id, out, cfg=None):
    try:
        cfg = cfg if cfg is not None else dict(DEFAULTS)
        if not cfg.get('on'):
            return None
        report = out.get('report') or {}
        tokens = report.get('tokens_by_provider') or {}
        total = sum(v for v in tokens.values() if isinstance(v, int))
        row = {'kind': 'outcome', 'run': run_id, 'ts': _now(), 'status': out.get('status'),
               'verdicts': report.get('verdicts'), 'tokens_total': total,
               'slices': [(s.get('id'), s.get('status')) for s in out.get('slices') or []]}
        record(state_dir, row)
        return row
    except Exception:
        return None
