#!/usr/bin/env python3
"""Release watch: poll the vendor model lists once a day. A newer version of a pinned model line (same family as a
route.BUILTIN_MODELS id) is adopted automatically into the machine-wide pin file (route.read_pins / route.write_pins),
unless that id was reverted for the route; a new model family is never adopted, only pitched to the owner. Besides
the pin file it writes only its own JSON cache. All network goes through one injectable fetch(url, headers) -> str.
The Google key is passed in by the caller, never printed or cached."""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import route  # noqa: E402

DAY = 24 * 3600
ALLOW = {'gpt-6.1-sol'}
# Vendor-deprecated models are never flagged, adopted or pitched (owner 2026-12-14). The Gemini model list carries no
# deprecation field, so known ones are listed here; a description that says deprecated is dropped as well.
DEPRECATED = {'gemini-4-argon'}
SOURCES = {
    'anthropic': {'url': 'https://docs.anthropic.com/en/docs/about-claude/models/overview',
                  'regex': r'claude-[a-z0-9.-]+'},
    'openai': {'url': 'https://platform.openai.com/docs/models', 'regex': r'gpt-[0-9][a-z0-9.-]*'},
    'google': {'url': 'https://generativelanguage.googleapis.com/v1beta/models', 'json': True,
               'needs_key': True},
}
KEY_MARK = 'key=KEY'
AGENT_MODELS = ('opus', 'sonnet', 'haiku', 'fable', 'inherit')
SCANNED = ('templates/harness/ROUTING.md', 'install.py', 'templates/harness/codex_delegate.py',
           'templates/harness/CODEX.md')
_DATE = re.compile(r'^\d{8}$')
_FILE = re.compile(r'\.(png|webp|jpe?g|svg|gif|avif|mp4|webm|pdf|html?)$', re.I)
_VER = re.compile(r'^\d+(\.\d+)*$')
_FULL = re.compile(r'(?<![A-Za-z0-9_.-])(?:claude-[a-z]+(?:-[a-z]+)*-\d|gpt-\d|gemini-\d)[A-Za-z0-9._-]*')


def fetch(url, headers=None):
    h = {'User-Agent': 'harness-release-watch'}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=10) as r:
        return r.read().decode('utf-8', 'replace')


def _strip_date(model_id):
    toks = model_id.split('-')
    if len(toks) > 1 and _DATE.match(toks[-1]):
        toks.pop()
    return '-'.join(toks)


def parse_id(model_id):
    """-> (provider, family, version tuple) or None. A trailing 8-digit date is ignored; any other tokens after
    the version stay part of the family, so gpt-6.2-sol-preview is family 'sol-preview'."""
    if not isinstance(model_id, str):
        return None
    s = _strip_date(model_id.strip().lower())
    if not re.fullmatch(r'[a-z0-9.\-]+', s):
        return None
    toks = s.split('-')
    if '' in toks or len(toks) < 3 and toks[0] != 'claude':
        return None
    head, rest = toks[0], toks[1:]
    if head == 'claude':
        i = next((n for n, t in enumerate(rest) if t.isdigit()), None)
        if not i:
            return None
        j = i
        while j < len(rest) and rest[j].isdigit():
            j += 1
        family = '-'.join(rest[:i] + rest[j:])
        return 'anthropic', family, tuple(int(t) for t in rest[i:j])
    if head in ('gpt', 'gemini') and len(rest) >= 2 and _VER.match(rest[0]):
        provider = 'openai' if head == 'gpt' else 'google'
        return provider, '-'.join(rest[1:]), tuple(int(t) for t in rest[0].split('.'))
    return None


def newer_than_pins(found_ids, pinned_ids):
    """A newer version of a pinned family is flagged. An unpinned family is flagged only when its name is one word
    (variants such as -preview, -tts or doc slugs are not) and its version is at least the provider's highest pin."""
    pins, top = {}, {}
    for pid in pinned_ids:
        r = parse_id(pid)
        if r:
            top[r[0]] = max(top.get(r[0], r[2]), r[2])
            cur = pins.get(r[:2])
            if cur is None or r[2] > cur[0]:
                pins[r[:2]] = (r[2], pid)
    out, seen = [], set()
    for fid in found_ids:
        if not isinstance(fid, str) or _FILE.search(fid):
            continue
        r = parse_id(fid)
        if not r or r[0] not in top:
            continue
        pin = pins.get(r[:2])
        base = _strip_date(fid.strip())
        if base in DEPRECATED:
            continue
        if pin is None:
            if '-' in r[1] or r[2] < top[r[0]]:
                continue
            line = '%s (new family)' % base
        elif r[2] > pin[0]:
            line = '%s (pinned %s)' % (base, pin[1])
        else:
            continue
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _scrub(text, key):
    text = ' '.join(str(text).split())
    if key:
        for k in (key, urllib.parse.quote(key, safe='')):
            text = text.replace(k, '***')
    return text[:200]


def _ts(now):
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _read_cache(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get('checked'), (int, float)) else None


def _pinned_default():
    return [v[1] for v in route.MODELS.values()]


def _at(now=None):
    return datetime.fromtimestamp(_ts(now)).strftime('%Y-%m-%d %H:%M')


def _part(pins, key):
    """pins[key] when it is a dict, else {} (pins is not changed)."""
    v = pins.get(key) if isinstance(pins, dict) else None
    return v if isinstance(v, dict) else {}


def adopt(result, now=None, pins=None):
    """Adopt the highest newer version of each pinned model line found in result['found'] (the newer_than_pins
    filtering) into pins['adopted'][route_name] for every route.BUILTIN_MODELS name whose built-in id is that pin,
    unless pins['reverted'][route_name]['id'] is that id. New families go to pins['new'] ({id: first seen}, kept
    once set) and are never adopted. pins=None reads route.read_pins(); a change is saved with route.write_pins.
    -> {'adopted': [(name, old, new)], 'new': [ids]}; never raises ({'adopted': [], 'new': []} on any error)."""
    try:
        if pins is None:
            pins = route.read_pins()
        found = (result or {}).get('found') or []
        best, new_ids = {}, []
        for line in newer_than_pins(found, [v[1] for v in route.BUILTIN_MODELS.values()]):
            if line.endswith(' (new family)'):
                new_ids.append(line[:-len(' (new family)')])
                continue
            m = re.match(r'^(\S+) \(pinned (\S+)\)$', line)
            if not m:
                continue
            nid, pin = m.groups()
            if pin not in best or parse_id(nid)[2] > parse_id(best[pin])[2]:
                best[pin] = nid
        at = _at(now)
        adopted, reverted, changed, out = _part(pins, 'adopted'), _part(pins, 'reverted'), False, []
        for name, spec in route.BUILTIN_MODELS.items():
            old, nid = spec[1], best.get(spec[1])
            if nid is None:
                continue
            rev = reverted.get(name)
            if isinstance(rev, dict) and rev.get('id') == nid:
                continue
            cur = adopted.get(name)
            if isinstance(cur, dict) and cur.get('from') == old and parse_id(cur.get('id')) \
                    and parse_id(cur.get('id'))[:2] == parse_id(nid)[:2] \
                    and parse_id(cur.get('id'))[2] >= parse_id(nid)[2]:
                continue    # already on this id (or a higher one): never downgraded
            adopted[name] = {'id': nid, 'from': old, 'at': at}
            out.append((name, old, nid))
            changed = True
        seen = _part(pins, 'new')
        for nid in new_ids:
            if nid not in seen:
                seen[nid] = at
                changed = True
        if changed:
            pins['adopted'], pins['new'] = adopted, seen
            route.write_pins(pins)
        return {'adopted': out, 'new': new_ids}
    except Exception:
        return {'adopted': [], 'new': []}


def _ids_from(spec, text):
    if spec.get('json'):
        names = [m.get('name') for m in (json.loads(text).get('models') or []) if isinstance(m, dict)
                 and 'deprecat' not in ('%s %s' % (m.get('description') or '', m.get('displayName') or '')).lower()]
        return [n[7:] if n.startswith('models/') else n for n in names if isinstance(n, str)]
    return [m.group(0).rstrip('.-') for m in re.finditer(spec['regex'], text)]


def poll(fetch, now, cache_path, sources=None, key=None, pinned=None, force=False):
    ts = _ts(now)
    cached = None if force else _read_cache(cache_path)
    if cached is not None and 0 <= ts - cached['checked'] < DAY:
        return cached
    found, errors, skipped = set(), {}, []
    for name, spec in (SOURCES if sources is None else sources).items():
        url, headers = spec['url'], {}
        if spec.get('needs_key') or KEY_MARK in url:
            if not key:     # a keyed source with no key is skipped, never fetched bare
                skipped.append(name)
                continue
            if KEY_MARK in url:
                url = url.replace(KEY_MARK, 'key=' + urllib.parse.quote(key, safe=''))
            else:
                headers = {'x-goog-api-key': key}
        try:
            got = _ids_from(spec, fetch(url, headers))
            # the key is never cached: an id that carries it is dropped
            found.update(i for i in got if not key or (key not in i and urllib.parse.quote(key, safe='') not in i))
        except Exception as e:  # a failing source is data, never an exception
            errors[name] = _scrub(str(e) or type(e).__name__, key)
    found = sorted(found)
    result = {'checked': ts, 'found': found, 'newer': newer_than_pins(found, _pinned_default() if pinned is None else pinned),
              'errors': errors, 'skipped': skipped}
    os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
    tmp = cache_path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(result, f, indent=1)
    os.replace(tmp, cache_path)
    adopt(result, now)     # a fresh fetch only: a cache hit returned above
    return result


def waiting_ids(pins=None):
    """Sorted ids in pins['new'] that are not in DEPRECATED and not in pins['decided'] (adopted or skipped).
    pins=None reads route.read_pins()."""
    if pins is None:
        pins = route.read_pins()
    decided = _part(pins, 'decided')
    return sorted(nid for nid in _part(pins, 'new') if nid not in DEPRECATED and nid not in decided)


def status_lines(root, refresh=False, fetch=None, now=None, key=None):
    path = os.path.join(root, '.claude', 'harness', 'state', 'release_watch.json')
    if refresh or fetch is not None:
        res = poll(fetch or globals()['fetch'], now, path, None, key, force=refresh)
    else:
        res = _read_cache(path)
    if not res:
        return []
    # read from the pin file now, so an adoption, a pitch or a revert shows without a new poll
    pins = route.read_pins()
    lines = ['release watch: adopted %s for %s (was %s)' % (e.get('id'), name, e.get('from'))
             for name, e in _part(pins, 'adopted').items() if isinstance(e, dict)]
    wait = 'the harness session checks it and pitches it to the owner; projects wait until it is adopted or skipped'
    lines += ['release watch: new model family %s: %s' % (nid, wait) for nid in waiting_ids(pins)]
    lines += ['release watch: %s reverted to %s (%s)' % (name, _builtin_id(name, e), e.get('reason'))
              for name, e in _part(pins, 'reverted').items() if isinstance(e, dict)]
    errors = res.get('errors') or {}
    lines += ['release watch: %s could not be asked (%s)' % (k, v) for k, v in errors.items()]
    if not lines:
        date = time.strftime('%Y-%m-%d', time.gmtime(res['checked']))
        lines.append('release watch: no newer models (checked %s)' % date)
    return lines


def _builtin_id(name, entry):
    spec = route.BUILTIN_MODELS.get(name)
    return spec[1] if spec else entry.get('from', '?')


NOTE_PITCH = ('NEW MODEL: %s (new family, seen %s): pitch it to the owner once (what it is, where it would fit); '
              'ask once with AskUserQuestion (Adopt / Skip), then at once record the answer: ./hx models adopted %s '
              '[--note T] or ./hx models skip %s [--note T] (it closes the project tickets; never ./hx models '
              'pitched, which leaves every project waiting)')


def notes(pins=None):
    """One-line notes for the session: each adoption and each revert once (recorded in pins['noted'] through
    route.write_pins), each new family not in pins['pitched'] every time until it is pitched."""
    lines = []
    try:
        if pins is None:
            pins = route.read_pins()
        noted = pins.get('noted')
        noted = dict(noted) if isinstance(noted, dict) else {k: '' for k in noted if isinstance(k, str)} \
            if isinstance(noted, list) else {}
        add = []
        for name, e in _part(pins, 'adopted').items():
            key = 'adopted %s %s' % (name, e.get('id') if isinstance(e, dict) else e)
            if isinstance(e, dict) and key not in noted:
                lines.append('MODEL UPDATED: %s %s -> %s (release watch)'
                             % (name, e.get('from'), e.get('id')))
                add.append(key)
        pitched, decided = _part(pins, 'pitched'), _part(pins, 'decided')
        for nid, at in _part(pins, 'new').items():
            if nid not in pitched and nid not in decided and nid not in DEPRECATED:
                lines.append(NOTE_PITCH % (nid, str(at)[:10], nid, nid))
        for name, e in _part(pins, 'reverted').items():
            key = 'reverted %s %s' % (name, e.get('id') if isinstance(e, dict) else e)
            if isinstance(e, dict) and key not in noted:
                lines.append('MODEL REVERTED: %s %s -> %s (%s)' % (name, e.get('id'), _builtin_id(name, e),
                                                                  e.get('reason')))
                add.append(key)
        if add:
            at = _at()
            noted.update((k, at) for k in add)
            pins['noted'] = noted
            route.write_pins(pins)
    except Exception:
        pass
    return lines


def _load_models(root):
    path = os.path.join(root, 'templates', 'harness', 'route.py')
    if not os.path.isfile(path):
        return route.BUILTIN_MODELS
    with open(path, encoding='utf-8') as f:
        src = f.read()
    ns = {'__name__': 'route_pins', '__file__': path}
    exec(compile(src, path, 'exec'), ns)
    return ns.get('BUILTIN_MODELS') or ns['MODELS']


def _read_lines(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read().splitlines()
    except OSError:
        return []


def pin_mismatches(root=None):
    root = root or os.path.dirname(os.path.dirname(HERE))
    models = _load_models(root)
    # allowed: a built-in id, or an id adopted in the pin file
    adopted = {e.get('id') for e in _part(route.read_pins(), 'adopted').values() if isinstance(e, dict)}
    ids = {v[1] for v in models.values()} | ALLOW | {i for i in adopted if isinstance(i, str)}
    out = []

    def rel(p):
        return os.path.relpath(p, root).replace(os.sep, '/')

    for name in SCANNED:
        path = os.path.join(root, *name.split('/'))
        for n, line in enumerate(_read_lines(path), 1):
            for m in _FULL.finditer(line):
                mid = m.group(0).rstrip('._-')
                if mid not in ids:
                    out.append('%s:%d: %s is not a pinned model id' % (rel(path), n, mid))
    agents = os.path.join(root, 'templates', 'agents')
    for fn in sorted(os.listdir(agents)) if os.path.isdir(agents) else []:
        if not fn.endswith('.md'):
            continue
        path = os.path.join(agents, fn)
        lines = _read_lines(path)
        if not lines or lines[0].strip() != '---':
            continue
        for n, line in enumerate(lines[1:], 2):
            if line.strip() == '---':
                break
            m = re.match(r'model:\s*(\S+)', line)
            if m:
                val = m.group(1).strip('\'"')
                if val not in models and val not in ids and val not in AGENT_MODELS:
                    out.append('%s:%d: %s is not a pinned model id' % (rel(path), n, val))
    return out
