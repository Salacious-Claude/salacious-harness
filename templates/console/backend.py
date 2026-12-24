#!/usr/bin/env python3
"""M1 binary pipe protocol. Every envelope has v/id/generation/session/pane.
Requests: hello, inventory, open, input(data=base64), resize(cols,rows), ack, limits, status, system, tail, untail.
Events: inventory, snapshot, output, panes, opened, ack, error, limits, system, tail. EOF detaches only.
Queue overflow fails the connection; consumers must reconnect and resnapshot.
"""
import importlib.util
import inspect
import heapq
import py_compile
import tempfile
import hashlib
import socket
import urllib.parse
import csv
import secrets
import select
import urllib.request
import base64
import functools
import glob
import json
import math
import shutil
import os
import queue
import re
import shlex
import stat
import struct
import subprocess
import sys
import threading
import time

_aug_spec = importlib.util.spec_from_file_location(
    '_console_aug_input', os.path.join(os.path.dirname(__file__), 'aug_input.py'))
aug_input = importlib.util.module_from_spec(_aug_spec)
_aug_spec.loader.exec_module(aug_input)

VERSION = 1
MAX_FRAME = 12 * 1024 * 1024
MAX_REVIEW_FRAME = 44 * 1024 * 1024  # 32 MiB images plus base64 and framing metadata
MAX_AGE_S = {'gemini': 600, 'claude': 900, 'codex': 60, 'status': 60, 'system': 60, 'comfy': 60}
MAX_LIMITS_BYTES = 64*1024
MAX_LIMITS_ROWS_PER_PROVIDER = 32
MAX_STATUS_BYTES = 16*1024
MAX_STATUS_COUNT = 1
MAX_SYSTEM_BYTES = 64*1024
MAX_SYSTEM_ROWS_PER_COLLECTION = 64
MAX_COMFY_META_BYTES = 32*1024
MAX_COMFY_IMAGE_B64_BYTES = 8*1024*1024
MAX_ACTIVITY_BYTES = 64*1024
MAX_ACTIVITY_EVENTS = 128
CORE_ACTIVITY_COALESCE_EVENTS = 64
MAX_GRAPH_BYTES = 256*1024
MAX_GRAPH_NODES = 256
MAX_GRAPH_EDGES = 512
MAX_STATUS_FILE_BYTES = 1024*1024
MAX_LOG_TAIL_BYTES = 1024*1024
MAX_GRAPH_FILE_BYTES = 128*1024*1024  # real graphs reach 13 MB in a large project


def json_size(obj):
    return len(json.dumps(obj, ensure_ascii=False).encode('utf-8'))


def truncate_utf8(text, max_bytes):
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    suffix = '…'
    if max_bytes < len(suffix.encode('utf-8')):
        return ''
    return raw[:max_bytes - len(suffix.encode('utf-8'))].decode('utf-8', 'ignore') + suffix


def read_bounded(path, max_bytes):
    try:
        with open(path, 'rb') as stream:
            if os.fstat(stream.fileno()).st_size > max_bytes:
                return None
            data = stream.read(max_bytes + 1)
        return data if len(data) <= max_bytes else None
    except (OSError, TypeError, ValueError):
        return None


def read_tail_bounded(path, max_bytes):
    try:
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            start = max(0, size - max_bytes)
            boundary = True
            if start:
                stream.seek(start - 1)
                boundary = stream.read(1) == b'\n'
            stream.seek(start)
            data = stream.read(max_bytes)
        if start and not boundary:
            data = data.partition(b'\n')[2]
        return data, not start
    except (OSError, TypeError, ValueError):
        return None, False


def _cut_marker(reply, name, kept, total):
    if kept < total:
        reply['truncated'] = True
        reply[name] = dict(kept=kept, total=total)


def cap_reply(reply, max_bytes, lists):
    """Cap designated list paths (oldest first), then string values; preserve fields.

    A list entry is a key or a tuple of nested keys. Graph clusters are ranked
    in the builder's order, so their low-priority end is the last item.
    """
    def resolve(path):
        obj = reply
        for key in ((path,) if isinstance(path, str) else path):
            obj = obj[key]
        return obj

    targets = [(path, resolve(path)) for path in lists]
    graph = 'clusters' in lists and 'links' in lists
    def marker(path):
        key = path if isinstance(path, str) else path[-1]
        return ('truncated_nodes' if key == 'clusters' and graph else
                'truncated_edges' if key == 'links' and graph else
                'truncated_events' if key == 'events' else 'truncated_rows')
    totals = {}
    for path, rows in targets:
        name = marker(path)
        totals[name] = totals.get(name, 0) + len(rows)
    totals = {name: reply.get(name, {}).get('total', total) for name, total in totals.items()}
    def recount():
        if graph:
            ids = {row['id'] for row in reply['clusters']}
            reply['links'][:] = [edge for edge in reply['links'] if edge[0] in ids and edge[1] in ids]
        for name, total in totals.items():
            _cut_marker(reply, name, sum(len(rows) for path, rows in targets if marker(path) == name), total)
    while json_size(reply) > max_bytes:
        target = next(((path, rows) for path, rows in targets if rows), None)
        if target is None:
            break
        path, rows = target
        rows.pop(-1 if graph and path == 'clusters' else 0)
        recount()

    def strings(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key.startswith('truncated'):
                    continue
                if isinstance(value, str):
                    yield obj, key, value
                else:
                    yield from strings(value)
        elif isinstance(obj, list):
            for key, value in enumerate(obj):
                if isinstance(value, str):
                    yield obj, key, value
                else:
                    yield from strings(value)
    original, kept = {}, {}
    while json_size(reply) > max_bytes:
        candidates = [(obj, key, value) for obj, key, value in strings(reply) if len(value.encode('utf-8')) > len('…'.encode('utf-8'))]
        if not candidates:
            break  # Fixed schema alone cannot be reduced by deleting fields.
        obj, key, value = max(candidates, key=lambda item: json_size(item[2]))
        identity = (id(obj), key)
        original.setdefault(identity, len(value.encode('utf-8')))
        reply['truncated'] = True
        reply['truncated_strings'] = dict(kept=sum(kept.values()), total=sum(original.values()))
        excess = json_size(reply) - max_bytes
        obj[key] = truncate_utf8(value, max(len('…'.encode('utf-8')), len(value.encode('utf-8')) - max(1, excess)))
        kept[identity] = len(obj[key].encode('utf-8'))
        reply['truncated_strings'] = dict(kept=sum(kept.values()), total=sum(original.values()))
    return reply


def telemetry_reply(kind, reply):
    """Apply row caps before byte caps without mutating cached/source data."""
    import copy
    if not isinstance(reply, dict):
        return reply
    out = copy.deepcopy(reply)
    if kind == 'comfy':
        image = out.pop('image', None)
        had_image = 'image' in reply
        cap_reply(out, MAX_COMFY_META_BYTES, [])
        if had_image:
            out['image'] = image
        return out
    caps = {
        'limits': (MAX_LIMITS_BYTES, MAX_LIMITS_ROWS_PER_PROVIDER),
        'status': (MAX_STATUS_BYTES, MAX_STATUS_COUNT),
        'system': (MAX_SYSTEM_BYTES, MAX_SYSTEM_ROWS_PER_COLLECTION),
        'core_activity': (MAX_ACTIVITY_BYTES, MAX_ACTIVITY_EVENTS),
        'core_graph': (MAX_GRAPH_BYTES, MAX_GRAPH_NODES),
    }
    if kind not in caps:
        return reply
    byte_cap, row_cap = caps[kind]
    paths = []
    def collect(obj, prefix=()):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, list):
                    paths.append(prefix + (key,))
                elif isinstance(value, dict) and not key.startswith('truncated'):
                    collect(value, prefix + (key,))
    if kind == 'core_graph':
        paths = ['clusters', 'links']
        total_nodes, total_edges = len(out['clusters']), len(out['links'])
        out['clusters'] = out['clusters'][:row_cap]
        ids = {node['id'] for node in out['clusters']}
        out['links'] = [edge for edge in out['links'] if edge[0] in ids and edge[1] in ids][:MAX_GRAPH_EDGES]
        _cut_marker(out, 'truncated_nodes', len(out['clusters']), total_nodes)
        _cut_marker(out, 'truncated_edges', len(out['links']), total_edges)
    else:
        if kind == 'core_activity':
            paths = [('events',)]
        elif kind == 'status':
            # Styled segments comprise one status, not independent status records.
            paths = [(key,) for key in ('statuses', 'status') if isinstance(out.get(key), list)]
        else:
            collect(out)
        total, kept = 0, 0
        for path in paths:
            parent = out
            for key in path[:-1]:
                parent = parent[key]
            rows = parent[path[-1]]
            total += len(rows)
            parent[path[-1]] = rows[-row_cap:]
            kept += len(parent[path[-1]])
        _cut_marker(out, 'truncated_events' if kind == 'core_activity' else 'truncated_rows', kept, total)
    return cap_reply(out, byte_cap, paths)



def finite_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def fresh_or_none(value, source_ts, max_age_s, now=None):
    ts = finite_or_none(source_ts)
    limit = finite_or_none(max_age_s)
    current = finite_or_none(time.time() if now is None else now)
    if ts is None or limit is None or current is None or current - ts > limit:
        return None
    return finite_or_none(value)


def _parse_source_ts(value):
    ts = finite_or_none(value)
    if ts is not None:
        return ts
    if not isinstance(value, str) or not value.strip():
        return None
    import datetime
    try:
        dt = datetime.datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return finite_or_none(dt.timestamp())
    except (ValueError, OSError, OverflowError):
        return None
HARNESS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT = os.path.dirname(os.path.dirname(HARNESS_DIR))
CODEX_JOBS = os.path.join(HARNESS_DIR, "state", "codex", "jobs")
OPEN_SESSIONS_FILE = os.path.join(HARNESS_DIR, "state", "console_open_sessions.json")


def read_exact(stream, n):
    result = bytearray()
    while len(result) < n:
        part = stream.read(n - len(result))
        if not part:
            if not result:
                return None
            raise EOFError('truncated frame')
        result.extend(part)
    return bytes(result)


def encode(message):
    data = json.dumps(message, ensure_ascii=False).encode('utf-8')
    # Bound list replies against the complete wire envelope, preserving newest-first prefixes.
    key = {'review_images': 'images', 'review_comments': 'comments',
           'review_queue': 'assets', 'review_completed': 'assets'}.get(message.get('type'))
    if key and len(data) > MAX_FRAME:
        rows = message.get(key, [])
        bounded = dict(message, truncated=True)
        low, high = 0, len(rows)
        while low < high:
            mid = (low + high + 1) // 2
            bounded[key] = rows[:mid]
            if len(json.dumps(bounded, ensure_ascii=False).encode('utf-8')) <= MAX_FRAME:
                low = mid
            else:
                high = mid - 1
        bounded[key] = rows[:low]
        data = json.dumps(bounded, ensure_ascii=False).encode('utf-8')
        if len(data) > MAX_FRAME:
            # Defensive fallback for an oversized envelope rather than oversized rows.
            data = json.dumps(dict(type='error', id=message.get('id'),
                                   generation=message.get('generation'),
                                   message='review reply too large')).encode('utf-8')
        return struct.pack('>I', len(data)) + data
    if message.get('type') in ('review_image', 'review_asset'):
        if len(data) <= MAX_REVIEW_FRAME:
            return struct.pack('>I', len(data)) + data
        # Never raise on a review reply: oversized media becomes an error reply.
        data = json.dumps(dict(type='error', id=message.get('id'),
                               generation=message.get('generation'),
                               message=('review asset too large' if message['type'] == 'review_asset'
                                        else 'review image too large'))).encode('utf-8')
        return struct.pack('>I', len(data)) + data
    if len(data) > MAX_FRAME:
        raise ValueError('frame too large')
    return struct.pack('>I', len(data)) + data


def read_frame(stream):
    header = read_exact(stream, 4)
    if header is None:
        return None
    size = struct.unpack('>I', header)[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError('invalid frame length')
    data = read_exact(stream, size)
    if data is None:
        raise EOFError('missing frame body')
    return json.loads(data.decode('utf-8'))


def unescape(data):
    return re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), data)


REDRAW_LOG_MAX = 256 * 1024


def redraw_log(text):
    """Append one line to state/console_redraw.log: every snapshot (with the page's reason), layout or window change,
    %pause and full-screen clear the pane app sends, so a flicker can be traced to its cause afterwards."""
    path = os.path.join(HARNESS_DIR, 'state', 'console_redraw.log')
    try:
        if os.path.exists(path) and os.path.getsize(path) > REDRAW_LOG_MAX:
            with open(path, 'rb') as f:
                f.seek(-REDRAW_LOG_MAX // 2, 2)
                tail = f.read().split(b'\n', 1)[-1]
            with open(path, 'wb') as f:
                f.write(tail)
        with open(path, 'a', encoding='utf-8') as f:
            f.write('%s %s\n' % (time.strftime('%H:%M:%S') + '.%03d' % (time.time() % 1 * 1000), text))
    except OSError:
        pass


def output_line(line):
    if line.startswith(b'%output '):
        pane, data = line[8:].split(b' ', 1)
    elif line.startswith(b'%extended-output '):
        fields, data = line[17:].split(b' : ', 1)
        pane = fields.split(b' ', 1)[0]
    else:
        return None
    return pane.decode('ascii'), unescape(data)


def hex_commands(pane, data):
    if not re.fullmatch(r'%\d+', pane):
        raise ValueError('invalid pane')
    return ['send-keys -H -t ' + pane + ' ' + ' '.join('%02x' % b for b in data[i:i+128])
            for i in range(0, len(data), 128)]


class Blocks:
    """Control reply blocks are opaque, including lines resembling notifications."""
    def __init__(self):
        self.key = None
        self.lines = []
        self.size = 0

    def feed(self, line):
        if self.key is None and line.startswith(b'%begin '):
            self.key = line.split()[1:3]
            self.lines = []
            self.size = 0
            return True, None
        if self.key is not None:
            if line.startswith((b'%end ', b'%error ')) and line.split()[1:3] == self.key:
                result = (line.startswith(b'%error '), self.lines)
                self.key = None
                return True, result
            self.size += len(line)
            if self.size > MAX_FRAME:
                raise ValueError('tmux reply too large')
            self.lines.append(line)
            return True, None
        return False, None


class TmuxGone(ValueError):
    """Raised by tmux() when the tmux server or target session no longer exists."""


_TMUX_GONE_MARKERS = (
    'no server running',
    "can't find session",
    'error connecting to',
    'session not found',
    'no sessions',
)


def tmux_gone(stderr_text) -> bool:
    if not stderr_text:
        return False
    if isinstance(stderr_text, bytes):
        stderr_text = stderr_text.decode('utf-8', 'replace')
    text = stderr_text.lower()
    return any(marker in text for marker in _TMUX_GONE_MARKERS)


_SESSION_API = None


def _session_api():
    """session_api.py, the one module that runs tmux: HARNESS_DIR/harness in the repo, HARNESS_DIR when installed."""
    global _SESSION_API
    if _SESSION_API is None:
        import importlib.util
        for d in (os.path.join(HARNESS_DIR, 'harness'), HARNESS_DIR):
            path = os.path.join(d, 'session_api.py')
            if os.path.isfile(path):
                spec = importlib.util.spec_from_file_location('_backend_session_api', path)
                _SESSION_API = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(_SESSION_API)
                break
        else:
            raise FileNotFoundError('session_api.py not found')
    return _SESSION_API


def tmux(*args):
    result = _session_api().raw_bytes(*args, timeout=5)
    if result.returncode:
        message = 'tmux command failed: ' + args[0]
        if tmux_gone(getattr(result, 'stderr', None)):
            raise TmuxGone(message)
        raise ValueError(message)
    return result.stdout


# Clock for the pane, reply and Codex limits caches; the self-test replaces it.
cache_clock = time.monotonic


def list_panes(session):
    """Pane ids of a session: one tmux fork, made only when a Control pane cache refreshes."""
    return tmux('list-panes', '-s', '-t', session, '-F', '#{pane_id}').decode().splitlines()


PANE_CACHE_S = 2.0
REPLY_FRESH_S = 5.0  # a 'limits'/'status' request this soon after a result reuses it
# Notifications that can add or remove a pane (%layout-change is handled where its repeats are filtered).
PANE_EVENTS = (b'%window-add ', b'%window-close ', b'%unlinked-window-close ',
               b'%session-window-changed ', b'%window-pane-changed ')


STYLE_TOKEN = re.compile(r'#\[([^\]]*)\]')


def apply_style(style, spec):
    for token in spec.replace(',', ' ').split():
        key, _, value = token.partition('=')
        if key in ('fg', 'bg'):
            style[key] = value
        elif key == 'default':
            style.update(fg=style['base_fg'], bg=style['base_bg'], bold=False, reverse=False)
        elif key in ('bold', 'bright'):
            style['bold'] = True
        elif key in ('nobold', 'nobright'):
            style['bold'] = False
        elif key in ('reverse', 'noreverse'):
            style['reverse'] = key == 'reverse'
        elif key == 'align':
            style['align'] = 'right' if value == 'right' else 'left'
        elif key == 'list':
            style['hidden'] = value in ('left-marker', 'right-marker')
        elif key == 'nolist':
            style['hidden'] = False
    return style


def tmux_status(session):
    """The session's expanded tmux status line as styled segments (control clients get no status line)."""
    try:
        base = apply_style({'fg': 'default', 'bg': 'default', 'base_fg': 'default', 'base_bg': 'default'},
                           tmux('display-message', '-p', '-t', session, '#{status-style}').decode().strip())
        style = dict(base, base_fg=base['fg'], base_bg=base['bg'], bold=False, reverse=False, align='left', hidden=False)
        line = tmux('display-message', '-p', '-t', session, '#{T:status-format[0]}').decode('utf-8', 'replace').rstrip('\n')
    except TmuxGone:
        return {'session': session, 'gone': True, 'fg': '', 'bg': '', 'segments': []}
    segments, pos = [], 0
    for match in list(STYLE_TOKEN.finditer(line)) + [None]:
        text = line[pos:match.start() if match else len(line)]
        if text and not style['hidden']:
            fg, bg = (style['bg'], style['fg']) if style['reverse'] else (style['fg'], style['bg'])
            segments.append({'text': text, 'fg': fg, 'bg': bg, 'bold': style['bold'], 'align': style['align']})
        if match:
            apply_style(style, match.group(1))
            pos = match.end()
    return {'fg': base['fg'], 'bg': base['bg'], 'segments': segments}


def harness_version():
    """Installed harness version from <project>/.claude/harness/config.json (the backend lives in harness/console/)."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config.json')
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        cached = _HARNESS_VERSION_CACHE.get('entry')
        if cached is not None and cached[0] == key:
            return cached[1]
        with open(path) as f:
            value = str(json.load(f).get('harness_version', ''))
        _HARNESS_VERSION_CACHE['entry'] = (key, value)
        return value
    except (OSError, ValueError, AttributeError):
        return ''


_HARNESS_VERSION_CACHE = {}


NOT_CLAUDE = re.compile(r'^(python[0-9.]*|bash|sh|dash|zsh|fish|tmux|less|watch|tail)$')


def attention_parse(lines):
    """Aggregate pane attention by session, preferring permissions and the oldest equal priority."""
    result = {}
    for line in lines.splitlines():
        parts = line.split()
        # bug 1.0.75: a flag on a pane that runs a shell or a feed script (an agent tab) is stale or
        # misplaced, never Claude waiting for the owner
        if len(parts) == 5:
            if NOT_CLAUDE.match(parts.pop()):
                continue
        if len(parts) != 4 or parts[2] not in ('permission', 'waiting'):
            continue
        sid, pane, mode, stamp = parts
        try:
            stamp = float(stamp)
        except ValueError:
            continue
        old = result.get(sid)
        if old is None or (mode == 'permission' and old[0] != mode) or (old[0] == mode and stamp < old[1]):
            result[sid] = (mode, stamp)
    return result


def console_config():
    """Read the installed console configuration, tolerating an absent config."""
    try:
        with open(os.path.join(HARNESS_DIR, 'config.json')) as f:
            return json.load(f).get('console', {}) or {}
    except (OSError, ValueError):
        return {}


def ai_entries():
    """Configured services plus the built-in Codex log source."""
    return [e for e in console_config().get('local_ai', []) if e.get('name') != 'Codex'] + [dict(name='Codex', log='codex')]


AGENT_ROLES = ('explorer', 'worker', 'tester', 'planner')
_AGENT_WATCH = {}


def agent_sources():
    return [dict(name='agent:' + role, log='agent', role=role) for role in AGENT_ROLES
            if os.path.isfile(os.path.join(PROJECT, '.claude', 'agents', role + '.md'))]


def log_sources():
    return ai_entries() + agent_sources()


def log_source(name):
    entry = next((e for e in log_sources() if e['name'] == name and e.get('log')), None)
    if entry is None or (str(name).startswith('agent:') and entry.get('role') not in AGENT_ROLES):
        raise ValueError('unknown log source')
    return entry


def agent_watch():
    path = os.path.join(HARNESS_DIR, 'agent_watch.py')
    if path not in _AGENT_WATCH:
        spec = importlib.util.spec_from_file_location('console_agent_watch', path)
        module = importlib.util.module_from_spec(spec)
        # Execute source directly: no cache files beside the installed harness.
        with open(path, 'rb') as source:
            exec(compile(source.read(), path, 'exec'), module.__dict__)
        _AGENT_WATCH[path] = module
    return _AGENT_WATCH[path]


AGENT_CLOCK = time.monotonic  # self-tests inject a clock
AGENT_INDEX_SECONDS = 1.0
AGENT_SESSIONS = 20
# Shared by every AgentReader (Tail threads, CoreFeed.discover): one listing per second for all of them.
_AGENT_INDEX = dict(lock=threading.Lock(), key=None, at=None, rows=[], mains=[], sessions={})


def agent_metas(session, old):
    """Read one session's subagents/ metas; unchanged metas (same mtime) reuse their parsed JSON."""
    metas, complete = {}, True
    try:
        with os.scandir(os.path.join(session, 'subagents')) as entries:
            for meta in entries:
                if not meta.name.endswith('.meta.json') or not meta.is_file(follow_symlinks=False):
                    continue
                try:
                    stamp = meta.stat().st_mtime_ns
                    prior = old.get(meta.path)
                    if prior and prior[0] == stamp:
                        data = prior[1]
                    else:
                        with open(meta.path) as f:
                            data = json.load(f)
                    metas[meta.path] = (stamp, data)
                except (OSError, ValueError):
                    continue
    except OSError:
        complete = False
    return metas, complete


def agent_index():
    """(rows, mains) over every ~/.claude* config dir, rebuilt at most once per AGENT_INDEX_SECONDS.
    rows: (meta stamp, transcript, description, agentType) from the top 20 sessions by subagents/ mtime.
    mains: (stamp, path, '') main-session transcripts. A subagents/ dir is re-scanned only when its
    st_mtime_ns changed since the last scan."""
    index = _AGENT_INDEX
    key = (os.path.expanduser('~'), re.sub(r'[^A-Za-z0-9]', '-', PROJECT))
    with index['lock']:
        now = AGENT_CLOCK()
        if index['key'] == key and index['at'] is not None and 0 <= now - index['at'] < AGENT_INDEX_SECONDS:
            return index['rows'], index['mains']
        sessions, mains = [], []
        with os.scandir(key[0]) as homes:
            for home in homes:
                if not home.name.startswith('.claude') or not home.is_dir(follow_symlinks=False):
                    continue
                try:
                    with os.scandir(os.path.join(home.path, 'projects', key[1])) as dirs:
                        for directory in dirs:
                            if directory.name.endswith('.jsonl') and directory.is_file(follow_symlinks=False):
                                try:
                                    mains.append((directory.stat().st_mtime_ns, directory.path, ''))
                                except OSError:
                                    pass
                                continue
                            # Order by subagents/ mtime: it changes when a run starts; a long session's own dir may not.
                            try:
                                stamp = os.stat(os.path.join(directory.path, 'subagents')).st_mtime_ns
                            except OSError:
                                continue
                            sessions.append((stamp, directory.path))
                except OSError:
                    continue
        cache = index['sessions'] if index['key'] == key else {}
        fresh, rows, wall = {}, [], time.time_ns()
        for stamp, session in heapq.nlargest(AGENT_SESSIONS, sessions):
            old = cache.get(session)
            if old and old[0] is not None and old[0] == stamp:
                metas = old[1]
            else:
                metas, complete = agent_metas(session, old[1] if old else {})
                # A dir changed within the last second may change again inside the same coarse
                # timestamp tick; leave it unstamped so the next rebuild re-scans it.
                if not complete or wall - stamp < 10**9:
                    stamp = None
            fresh[session] = (stamp, metas)
            for path, (meta_stamp, data) in metas.items():
                if isinstance(data, dict):
                    rows.append((meta_stamp, path[:-10] + '.jsonl', data.get('description', ''), data.get('agentType')))
        index.update(key=key, at=now, rows=rows, mains=mains, sessions=fresh)
        return rows, mains


class AgentReader:
    """Bounded, incremental transcript reader; all filesystem work occurs on poll."""
    def __init__(self, role, watch):
        self.role, self.watch = role, watch
        self.path, self.stream = None, None
        self.pending, self.waiting = b'', False
        self.latest = None

    def newest(self):
        rows, mains = agent_index()
        if self.role == 'main':
            return max(mains, default=None)
        return max(((stamp, transcript, desc) for stamp, transcript, desc, role in rows
                    if role == self.role and os.path.isfile(transcript)), default=None)

    def close(self):
        if self.stream:
            self.stream.close()
        self.stream = None

    def poll(self, scan=True):
        w, output = self.watch, []
        if self.stream and not os.path.exists(self.path):
            self.close()
            self.pending = b''
            output.append(w.DIM + 'transcript deleted; waiting for the next run' + w.RESET)
        newest = self.newest() if scan else None
        if newest and newest[1] != self.path and (self.latest is None or newest > self.latest):
            self.latest = newest
            self.close()
            _, self.path, desc = newest
            self.stream = open(self.path, 'rb')
            self.pending = b''
            size = os.fstat(self.stream.fileno()).st_size
            self.stream.seek(max(0, size - 128*1024))
            if size > 128*1024:
                self.stream.readline()
            output.append('\n%s%s== %s: %s%s  %s%s%s' % (w.BOLD, w.GREEN, self.role, desc, w.RESET, w.DIM,
                          time.strftime('%H:%M:%S', time.localtime(os.path.getmtime(self.path))), w.RESET))
        if not self.path and not self.waiting:
            output.append(w.DIM + 'waiting for a ' + self.role + ' run' + w.RESET)
            self.waiting = True
        if self.stream:
            if os.fstat(self.stream.fileno()).st_size < self.stream.tell():
                self.stream.seek(0)
                self.pending = b''
            self.pending += self.stream.read(32768)
            while b'\n' in self.pending:
                line, self.pending = self.pending.split(b'\n', 1)
                output.extend(w.format_lines(w.parse(line)[1], 160))
            if len(self.pending) > 1024*1024:
                self.pending = b''
                output.append(w.DIM + 'partial transcript line exceeded 1 MiB; dropped' + w.RESET)
        return ''.join(line + '\n' for line in output).replace('\n', '\r\n').encode()


def command_text(args):
    """Run a bounded local probe; unavailable tools produce no data."""
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=2).decode().strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def http_json(url, timeout=2):
    """Fetch a local service response with a short timeout."""
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def process_table():
    """One /proc snapshot: (pid, cmdline text), newest pid first, this backend excluded."""
    own, table = os.getpid(), []
    for path in glob.glob('/proc/[0-9]*/cmdline'):
        pid = int(path.split('/')[2])
        if pid == own:
            continue
        try:
            with open(path, 'rb') as f:
                table.append((pid, f.read().replace(b'\0', b' ').decode(errors='replace')))
        except OSError:
            pass
    table.sort(key=lambda row: row[0], reverse=True)
    return table


def process_pid(pattern, table=None):
    """Find the newest matching process without matching this backend; table=None scans /proc afresh."""
    if table is not None:
        own = os.getpid()
        return max((pid for pid, text in table if pid != own and pattern in text), default=None)
    for path in sorted(glob.glob('/proc/[0-9]*/cmdline'), key=lambda p: int(p.split('/')[2]), reverse=True):
        try:
            if int(path.split('/')[2]) != os.getpid() and pattern in open(path, 'rb').read().replace(b'\0', b' ').decode(errors='replace'):
                return int(path.split('/')[2])
        except OSError:
            pass
    return None


def ai_state(entry, table=None):
    """Probe container, process, and endpoint state for one Local AI row; table is a process_table() snapshot."""
    row = dict(entry, state='stopped', detail='')
    if entry.get('log') == 'codex':
        try:
            with open(os.path.join(HARNESS_DIR, 'state', 'codex', 'queue.json')) as f:
                tasks = json.load(f).get('tasks', {})
            active = [t for t in tasks.values() if t.get('state') == 'RUNNING' and t.get('pid') and os.path.exists('/proc/%s' % t['pid'])]
            row.update(state='running' if active else 'idle', detail=', '.join(str(t.get('id', '?')) for t in active))
        except (OSError, ValueError):
            row['state'] = 'idle'
        return row
    alive = bool(entry.get('process') and process_pid(entry['process'], table))
    container = None
    if entry.get('container'):
        try:
            container = json.loads(command_text(['docker', 'inspect', entry['container']]))[0]
        except (ValueError, IndexError):
            return row
        if not container['State']['Running']:
            return row
        alive = True
    probe = entry.get('probe')
    try:
        url = entry.get('url', '').rstrip('/')
        if probe == 'ollama':
            models = http_json(url + '/api/ps').get('models', [])
            row.update(state='running' if models else 'idle', detail=', '.join('%s %.1f GB' % (m.get('name', ''), m.get('size', 0)/1e9) for m in models))
        elif probe == 'llama':
            ip = container_ip(entry['container'], container) if container else '127.0.0.1'
            props = http_json('http://%s:%s/props' % (ip, entry.get('port', 8080)))
            row.update(state='idle' if props.get('is_sleeping') else 'running', detail=os.path.basename(props.get('model_path', '')))
        elif probe == 'http':
            if entry.get('process') and not alive:
                return row  # another service may answer on the same port (DemoGame: an nginx on 8080)
            with urllib.request.urlopen(url, timeout=2) as response:
                response.read(1)
            row['state'] = 'running'
        elif alive:
            row['state'] = 'running'
    except (OSError, ValueError, KeyError):
        if alive:
            row.update(state='running', detail='not answering yet')
    return row


PROC_LOCKS = '/proc/locks'


def banner_text(value, limit):
    return re.sub(r'[\x00-\x1f\x7f-\x9f]', '', str(value))[:limit]


def process_banner_info(pid):
    """Bounded proc reads; disappearing processes leave unknown metadata."""
    with open('/proc/%d/stat' % pid) as f:
        fields = f.read(8192).rsplit(')', 1)[1].split()
    with open('/proc/%d/cmdline' % pid, 'rb') as f:
        argv = [a.decode('utf-8', 'replace') for a in f.read(4096).split(b'\0') if a]
    return int(fields[19]), argv


def banner_holder(argv, path):
    """flock's own argv carries the job: show what follows the lock path (after `--` when present)."""
    if not argv:
        return 'unknown'
    if os.path.basename(argv[0]) == 'flock':
        name = os.path.basename(path)
        rest = next((argv[i + 1:] for i, a in enumerate(argv[1:], 1) if os.path.basename(a) == name), [])
        if '--' in rest:
            rest = rest[rest.index('--') + 1:]
        if rest:
            return banner_text('flock -> ' + ' '.join([os.path.basename(rest[0])] + rest[1:]), 160)
    return banner_text(' '.join(argv), 160)


def gpu_banner(path):
    import fcntl
    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None  # a FIFO or device would block the probe thread
    pid = None
    held = False
    try:
        with open(PROC_LOCKS, 'rb') as f:
            locks = f.read(1024 * 1024).decode('ascii', 'replace')
    except OSError:
        try:
            with open(path, 'rb') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                else:
                    fcntl.flock(f, fcntl.LOCK_UN)
        except OSError:
            return None
    else:
        for line in locks.splitlines():
            parts = line.split()
            if len(parts) < 6 or parts[1] != 'FLOCK':
                continue
            try:
                major, minor, inode = parts[5].split(':')
                if (int(major, 16), int(minor, 16), int(inode)) == (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino):
                    pid = int(parts[4])
                    held = True
                    break
            except ValueError:
                continue
    if not held:
        return dict(kind='gpu', level='info', state='free')
    holder, since = 'unknown', None
    if pid is not None:
        try:
            ticks, argv = process_banner_info(pid)
            holder = banner_holder(argv, path)
            with open('/proc/stat') as f:
                boot = next(int(line.split()[1]) for line in f.read(1024 * 1024).splitlines() if line.startswith('btime '))
            since = int(boot + ticks / os.sysconf('SC_CLK_TCK'))
        except (OSError, ValueError, IndexError, StopIteration):
            pass
    return dict(kind='gpu', level='warn', state='held', title='GPU lock held', holder=holder, pid=pid, since=since)


def banners():
    """Read-only banner state, called only by the system probe worker."""
    result = []
    latch = os.path.join(HARNESS_DIR, 'state', 'spend', 'tripped.json')
    if os.path.lexists(latch):
        reason, since = 'unreadable latch', None
        try:
            if not stat.S_ISREG(os.stat(latch).st_mode):
                raise ValueError('not a regular file')  # never open a FIFO: it would block the probe
            with open(latch, 'rb') as f:
                trip = json.loads(f.read(65536))
            if not isinstance(trip, dict):
                raise ValueError('invalid latch')
            reason = banner_text(trip.get('reason', 'Spend limit reached'), 200)
            since = trip.get('time')
            if type(since) is not int:
                since = None
        except (OSError, ValueError, TypeError):
            pass
        result.append(dict(kind='spend', level='critical', title='Spend guard tripped', detail=reason,
                           since=since, hint='Owner releases it with: ! ./hx spend resume'))
    path = console_config().get('gpu_lock')
    if isinstance(path, str) and path:
        gpu = gpu_banner(os.path.join(PROJECT, path))
        if gpu:
            result.append(gpu)
    return result


def system_probe(service, now=None, source_ts=None):
    """Measure GPU, RAM and CPU delta; Service keeps the previous CPU counters."""
    current_now = time.time() if now is None else now
    sample_ts = current_now if source_ts is None else source_ts
    gpu = None
    raw = command_text(['nvidia-smi', '--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu', '--format=csv,noheader,nounits'])
    try:
        name, used, total, util, temp = next(csv.reader(raw.splitlines(), skipinitialspace=True))
        def _num(s):
            try:
                return finite_or_none(float(s))
            except (ValueError, TypeError):
                return None
        used_v, total_v, util_v, temp_v = _num(used), _num(total), _num(util), _num(temp)
        if any(v is not None for v in (used_v, total_v, util_v, temp_v)):
            gpu = dict(
                name=name,
                used=fresh_or_none(used_v * 1024**2 if used_v is not None else None, sample_ts, MAX_AGE_S['system'], current_now),
                total=fresh_or_none(total_v * 1024**2 if total_v is not None else None, sample_ts, MAX_AGE_S['system'], current_now),
                percent=fresh_or_none(util_v, sample_ts, MAX_AGE_S['system'], current_now),
                temperature=fresh_or_none(temp_v, sample_ts, MAX_AGE_S['system'], current_now),
            )
    except (ValueError, StopIteration):
        pass
    cpu, ram = None, None
    try:
        with open('/proc/stat') as f:
            nums = list(map(int, f.readline().split()[1:9]))
        current = (sum(nums), nums[3] + nums[4])
        previous = getattr(service, 'cpu_prev', None)
        prev_ts = getattr(service, 'cpu_prev_ts', None)
        service.cpu_prev = current
        service.cpu_prev_ts = sample_ts
        if previous and current[0] > previous[0]:
            raw_cpu = 100 * (1 - (current[1]-previous[1])/(current[0]-previous[0]))
            cpu_ts = sample_ts if prev_ts is None else (min(prev_ts, sample_ts) if finite_or_none(prev_ts) is not None and finite_or_none(sample_ts) is not None else None)
            cpu = fresh_or_none(raw_cpu, cpu_ts, MAX_AGE_S['system'], current_now)
    except (OSError, ValueError, IndexError):
        service.cpu_prev = None
        service.cpu_prev_ts = None
        cpu = None
    try:
        with open('/proc/meminfo') as f:
            mem = {k: int(v.split()[0])*1024 for k, v in (line.split(':', 1) for line in f)}
        ram = dict(
            total=fresh_or_none(mem['MemTotal'], sample_ts, MAX_AGE_S['system'], current_now),
            used=fresh_or_none(mem['MemTotal']-mem['MemAvailable'], sample_ts, MAX_AGE_S['system'], current_now),
        )
    except (OSError, ValueError, KeyError):
        ram = None
    entries = ai_entries()
    # One /proc snapshot shared by every Local AI row of this probe.
    table = process_table() if any(e.get('process') for e in entries) else None
    return telemetry_reply('system', dict(banners=banners(), gpu=gpu, cpu=cpu, ram=ram, ai=[ai_state(e, table) for e in entries], agents=agent_sources()))


def codex_text(record):
    """Render Codex JSONL events as concise colored terminal text."""
    kind, item = record.get('type'), record.get('item', {})
    itype = item.get('type')
    if itype == 'command_execution':
        if kind == 'item.started':
            command = item.get('command', '')
            try:
                words = shlex.split(command)
                if len(words) == 3 and words[0] in ('/bin/bash', 'bash') and words[1] == '-lc':
                    command = words[2]
            except ValueError:
                pass
            return '\x1b[33m$ ' + command + '\x1b[0m\n'
        if kind == 'item.completed':
            code = str(item.get('exit_code', ''))
            return ('\x1b[31m' if code != '0' else '') + 'exit ' + code + '\x1b[0m\n\x1b[2m' + '\n'.join(item.get('aggregated_output', '').splitlines()[-6:]) + '\x1b[0m\n'
    if kind == 'item.completed' and itype in ('agent_message', 'reasoning'):
        return ('\x1b[36m● ' if itype == 'agent_message' else '\x1b[2m') + item.get('text', '') + '\x1b[0m\n'
    if kind in ('turn.completed', 'turn.failed', 'error'):
        return '\x1b[31m' + kind + ' ' + str(record.get('message', record.get('error', ''))) + '\x1b[0m\n'
    return ''


class Tail(threading.Thread):
    """One cancellable log follower, batching at 0.3 seconds or 32 KB."""
    def __init__(self, service, entry):
        super().__init__(daemon=True)
        self.service, self.entry = service, entry
        self.stop = threading.Event()

    def run_agent(self):
        reader = None
        emit = lambda reset, data: self.service.emit('tail', ai=self.entry['name'], reset=reset, data=base64.b64encode(data).decode())
        emit(True, b'')
        batch, last, scanned = bytearray(), time.monotonic(), 0
        try:
            reader = AgentReader(self.entry['role'], agent_watch())
            while not self.stop.is_set():
                now = time.monotonic()
                scan = now - scanned >= 1
                if scan:
                    scanned = now
                batch.extend(reader.poll(scan))
                if batch and (now - last >= .3 or len(batch) >= 32768):
                    while batch:
                        emit(False, bytes(batch[:32768]))
                        del batch[:32768]
                    last = now
                self.stop.wait(.05)
        except Exception as exc:
            batch.extend(('agent tail error: ' + str(exc).replace('\n', ' ') + '\r\n').encode())
        finally:
            if reader:
                reader.close()
            while batch:
                emit(False, bytes(batch[:32768]))
                del batch[:32768]

    def run(self):
        if self.entry['log'] == 'agent':
            self.run_agent()
            return
        """Follow docker output or the newest file, preserving partial JSONL records."""
        proc, stream, path, pending, batch = None, None, None, b'', bytearray()
        last, scanned = time.monotonic(), 0
        emit = lambda reset, data: self.service.emit('tail', ai=self.entry['name'], reset=reset, data=base64.b64encode(data).decode())
        emit(True, b'')
        try:
            if self.entry['log'] == 'docker':
                proc = subprocess.Popen(['docker', 'logs', '-f', '--tail', '300', self.entry['container']], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                stream = proc.stdout
            while not self.stop.is_set():
                now = time.monotonic()
                if not proc and now-scanned >= .5:
                    scanned = now
                    pattern = os.path.join(CODEX_JOBS, '*', 'events.jsonl') if self.entry['log'] == 'codex' else os.path.join(PROJECT, self.entry['log'])
                    if self.entry['log'] == 'codex' and self.entry.get('job'):
                        pattern = codex_log_path(self.entry['job'])
                    matches = glob.glob(pattern)
                    newest = max(matches, key=os.path.getmtime) if matches else None
                    if newest and newest != path:
                        if stream:
                            stream.close()
                        path, pending = newest, b''
                        stream = open(path, 'rb')
                        size = os.fstat(stream.fileno()).st_size
                        stream.seek(max(0, size-128*1024))
                        if size > 128*1024:
                            stream.readline()
                        batch.extend(('\r\n--- %s ---\r\n' % path).encode())
                    elif stream and os.fstat(stream.fileno()).st_size < stream.tell():
                        stream.seek(0)
                        pending = b''
                chunk = b''
                if proc:
                    if select.select([stream], [], [], .05)[0]:
                        chunk = os.read(stream.fileno(), 32768)
                        if not chunk and proc.poll() is not None:
                            break
                elif stream:
                    chunk = stream.read(32768)
                if self.entry['log'] == 'codex':
                    pending += chunk
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        try:
                            batch.extend(codex_text(json.loads(line)).encode())
                        except (ValueError, TypeError):
                            pass
                else:
                    batch.extend(chunk)
                if batch and (now-last >= .3 or len(batch) >= 32768):
                    while batch:
                        emit(False, bytes(batch[:32768]))
                        del batch[:32768]
                    last = now
                if not chunk:
                    self.stop.wait(.05)
        except (OSError, ValueError) as exc:
            batch.extend(('\r\n' + str(exc) + '\r\n').encode())
        finally:
            if proc:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if stream:
                stream.close()
            while batch:
                emit(False, bytes(batch[:32768]))
                del batch[:32768]


_status_socket = None
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'


def current_boot_id():
    """Current kernel boot id from /proc/sys/kernel/random/boot_id, stripped, or None if unreadable."""
    try:
        with open(BOOT_ID_PATH, encoding='utf-8') as f:
            value = f.read().strip()
        return value or None
    except OSError:
        return None


def session_status(path, panes, socket, now=None):
    newest = None
    boot_id = current_boot_id()
    directory = os.path.join(path, '.claude', 'harness', 'state', 'sessions')
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return
        with os.scandir(directory) as entries:
            found = []
            for entry in entries:
                try:
                    if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False):
                        found.append((entry.stat(follow_symlinks=False).st_mtime, entry))
                except OSError:
                    continue
                if len(found) > 1000:
                    break
            # The 50 most recently written records; a long-lived directory may hold many more.
            for _, entry in sorted(found, key=lambda item: item[0], reverse=True)[:50]:
                try:
                    if not entry.name.endswith('.json') or not entry.is_file(follow_symlinks=False):
                        continue
                    raw = read_bounded(entry.path, MAX_STATUS_FILE_BYTES)
                    if raw is None:
                        continue
                    r = json.loads(raw)
                    if boot_id is not None and r.get('boot_id') != boot_id:
                        continue
                    if (r.get('v') != 1 or 'tokens' not in r or not isinstance(r.get('session_id'), str)
                            or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', r['session_id'])
                            or r.get('pane') not in panes or r.get('tmux_socket') not in ('', socket)
                            or type(r.get('time')) is not int or r['time'] < 0
                            or r.get('busy') not in ('busy', 'idle', 'compacting')
                            or (r.get('tokens') is not None and (type(r['tokens']) is not int or r['tokens'] < 0))
                            or not isinstance(r.get('zone'), str) or not isinstance(r.get('model'), str)):
                        continue
                    if newest is None or r['time'] > newest['time']:
                        newest = r
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
    except OSError:
        pass
    if newest is None:
        return None
    status = {k: newest[k] for k in ('tokens', 'zone', 'model', 'busy', 'time')}
    status['tool'] = newest.get('tool') if isinstance(newest.get('tool'), str) else None
    status['transcript'] = newest.get('transcript')
    status['session_id'] = newest['session_id']
    if isinstance(newest.get('effort'), str) and re.fullmatch(r'[a-z]{1,12}', newest['effort']):
        status['effort'] = newest['effort']     # the live effort the session runs at (record from 1.0.80)
    said = transcript_effort_since(newest.get('transcript'), newest.get('effort_pin'))
    if said:
        status['effort'] = said     # owner 2026-11-21: a /effort typed between prompts shows at once
    current = time.time() if now is None else now
    # Owner 2026-11-23: context tokens are event-based; the last value holds until the next event.
    status['tokens'] = finite_or_none(status['tokens'])
    age = current - status['time']
    status['stale'] = age > 86400 or (status['busy'] in ('busy', 'compacting') and age > 900)
    return telemetry_reply('status', status)


EFFORT_REPLY = re.compile(rb'local-command-stdout>Set effort level to ([a-z]{1,12})\b')


def transcript_effort_since(transcript, pin, tail=512 * 1024):
    """Level of the last '/effort' reply in a session transcript past byte offset pin, or None.
    No hook fires for /effort; Claude Code writes its reply line to the transcript at once (harness 1.0.91)."""
    if not isinstance(transcript, str) or not transcript.endswith('.jsonl') or not os.path.isabs(transcript):
        return None
    if type(pin) is not int or pin < 0:
        return None
    try:
        size = os.path.getsize(transcript)
        if size <= pin:
            return None
        with open(transcript, 'rb') as f:
            f.seek(max(pin, size - tail))
            data = f.read(tail)
    except OSError:
        return None
    level = None
    for line in data.splitlines():
        if not EFFORT_REPLY.search(line):
            continue
        try:    # only the reply's own user line; quoted text in a tool call or result does not count
            entry = json.loads(line)
            content = entry['message']['content']
        except (ValueError, KeyError, TypeError):
            continue
        m = (EFFORT_REPLY.match(content.encode(), 1) if entry.get('type') == 'user' and isinstance(content, str)
             and content.startswith('<') else None)
        if m:
            level = m.group(1).decode()
    return level


MODEL_ROLES = ('main',) +('planner', 'explorer', 'worker', 'tester')
MODELS_SECONDS = 5.0
MODELS_CACHE = {}


def _front_model(path, key='model'):
    """`model:` (or KEY:) from an agent file's front matter, or None."""
    try:
        with open(path) as f:
            head = f.read(4096)
    except OSError:
        return None
    m = re.match(r'---\n(.*?)\n---', head, re.S)
    found = m and re.search(r'^' + key + r':\s*(\S+)\s*$', m.group(1), re.M)
    return found.group(1) if found else None


def _tail_model(path, limit=262144):
    """(model, unix time) of the newest assistant message in a transcript's last LIMIT bytes, or (None, None)."""
    import datetime
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - limit))
            lines = f.read().split(b'\n')
    except OSError:
        return None, None
    for line in reversed(lines):
        if b'"assistant"' not in line or b'"model"' not in line:
            continue
        try:
            r = json.loads(line)
            model = r['message'].get('model') if r.get('type') == 'assistant' else None
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if isinstance(model, str) and model and not model.startswith('<'):
            try:
                at = datetime.datetime.fromisoformat(r.get('timestamp', '').replace('Z', '+00:00')).timestamp()
            except (ValueError, TypeError, AttributeError):
                at = None
            return model, at
    return None, None


def model_matches(configured, live):
    """True when LIVE is the CONFIGURED model: an alias (opus) is a family name, a full id a prefix."""
    c, l = (configured or '').lower(), (live or '').lower()
    if not c or not l or c in ('inherit', 'default'):
        return True
    return l.startswith(c) or ('-' not in c and c in l.split('-'))


def configured_models(root):
    """{role: primary model} from config.json models.roles, else the agent files and settings.local.json."""
    try:
        with open(os.path.join(root, '.claude', 'harness', 'config.json')) as f:
            roles = (json.load(f).get('models') or {}).get('roles') or {}
    except (OSError, ValueError, AttributeError):
        roles = {}
    out = {}
    for role in MODEL_ROLES:
        r = roles.get(role)
        if isinstance(r, dict) and r.get('model'):
            out[role] = r['model']
        elif role == 'main':
            try:
                with open(os.path.join(root, '.claude', 'settings.local.json')) as f:
                    out[role] = json.load(f).get('model')
            except (OSError, ValueError, AttributeError):
                out[role] = None
        else:
            out[role] = _front_model(os.path.join(root, '.claude', 'agents', role + '.md'))
    return out


def configured_efforts(root):
    """{role: effort or None} from config.json models.roles, else the agent files and settings.local.json effortLevel.
    Owner 2026-11-21: the header chips show the effort next to the model."""
    try:
        with open(os.path.join(root, '.claude', 'harness', 'config.json')) as f:
            roles = (json.load(f).get('models') or {}).get('roles') or {}
    except (OSError, ValueError, AttributeError):
        roles = {}
    out = {}
    for role in MODEL_ROLES:
        r = roles.get(role)
        if isinstance(r, dict) and 'effort' in r:
            out[role] = r.get('effort') or None
        elif role == 'main':
            try:
                with open(os.path.join(root, '.claude', 'settings.local.json')) as f:
                    out[role] = json.load(f).get('effortLevel')
            except (OSError, ValueError, AttributeError):
                out[role] = None
        else:
            out[role] = _front_model(os.path.join(root, '.claude', 'agents', role + '.md'), 'effort')
    return out


def project_models(root, main_live=None, now=None, main_effort=None):
    """[{role, live, configured, at, fallback, via, effort}] for a project's main session and agent roles.
    live: the newest assistant message.model in the role's newest subagent transcript (main: MAIN_LIVE,
    from the session record). Cached per root for MODELS_SECONDS; the main entry is always current."""
    now = time.time() if now is None else now
    cached = MODELS_CACHE.get(root)
    if cached and 0 <= now - cached[0] < MODELS_SECONDS:
        agents = cached[1]
    else:
        newest = {}
        key = re.sub(r'[^A-Za-z0-9]', '-', root)
        home = os.path.expanduser('~')
        sessions = []
        try:
            with os.scandir(home) as homes:
                for h in homes:
                    if not h.name.startswith('.claude') or not h.is_dir(follow_symlinks=False):
                        continue
                    try:
                        with os.scandir(os.path.join(h.path, 'projects', key)) as dirs:
                            for d in dirs:
                                try:
                                    sessions.append((os.stat(os.path.join(d.path, 'subagents')).st_mtime, d.path))
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            pass
        for _, session in heapq.nlargest(5, sessions):
            try:
                with os.scandir(os.path.join(session, 'subagents')) as entries:
                    for meta in entries:
                        if not meta.name.endswith('.meta.json') or not meta.is_file(follow_symlinks=False):
                            continue
                        try:
                            transcript = meta.path[:-10] + '.jsonl'
                            stamp = os.stat(transcript).st_mtime
                            with open(meta.path) as f:
                                data = json.load(f)
                        except (OSError, ValueError):
                            continue
                        role = data.get('agentType') if isinstance(data, dict) else None
                        if role in MODEL_ROLES[1:] and stamp > newest.get(role, (0,))[0]:
                            newest[role] = (stamp, transcript, data.get('model'))
            except OSError:
                continue
        agents = {}
        for role in MODEL_ROLES[1:]:
            if role in newest:
                stamp, transcript, meta_model = newest[role]
                live, at = _tail_model(transcript)
                agents[role] = (live or meta_model, at or stamp)
        agents['route'] = route_model(root)
        MODELS_CACHE[root] = (now, agents)
    configured = configured_models(root)
    efforts = configured_efforts(root)
    out = []
    for role in MODEL_ROLES:
        live, at = (main_live, None) if role == 'main' else agents.get(role, (None, None))
        want = configured.get(role)
        if role != 'main' and (not want or want == 'inherit'):
            want = configured.get('main')
        row = dict(role=role, live=live, configured=want, at=at,
                   fallback=bool(live) and not model_matches(want, live), via=None,
                   effort=(main_effort or efforts.get(role)) if role == 'main' else efforts.get(role))
        if role == 'worker':
            # The worker chip shows whoever ran last: a ./hx route run author or the Claude worker subagent.
            r_live, r_at, r_effort = agents.get('route', (None, None, None))
            if r_live and (not live or (r_at or 0) >= (at or 0)):
                row = dict(role='worker', live=r_live, configured='route', at=r_at, fallback=False, via='route',
                           effort=r_effort)
            elif live:
                row['fallback'] = True
                row['via'] = 'claude'
        out.append(row)
    live, at, effort = agents.get('route', (None, None, None))
    out.append(dict(role='route', live=live, configured='router', at=at, fallback=False, via=None, effort=effort))
    return out


# ---------------------------------------------------------------- model chip and provider switch controls
# The owner changes a role's model/effort/fallback or a provider switch from the header. Every value is checked
# against an allow-list here, then hx runs from an argument list (shell=False). The lists mirror
# templates/harness/harness.py (MODEL_ROLES, EFFORTS, _claude_model) and templates/harness/providers.py (NAMES).
SETTABLE_MODELS = ('inherit', 'haiku', 'sonnet', 'opus', 'fable', 'opusplan')
SETTABLE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'none')
PROVIDER_SWITCHES = ('codex', 'gemini', 'gemini_free')   # claude is the main model: no switch
HX_SECONDS = 30.0


def _allowed(value, allowed, what):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError('unknown %s' % what)
    return value


def _on_off(on):
    if on is not True and on is not False:
        raise ValueError('on must be true or false')
    return 'on' if on else 'off'


def build_models_set_argv(role, model, effort):
    """["./hx","models","set",role,"--model",model,"--effort",effort]; ValueError outside the allow-lists."""
    _allowed(role, MODEL_ROLES, 'role')
    _allowed(model, SETTABLE_MODELS, 'model')
    _allowed(effort, SETTABLE_EFFORTS, 'effort')
    if role == 'main' and model == 'inherit':
        raise ValueError('main cannot inherit')
    return ['./hx', 'models', 'set', role, '--model', model, '--effort', effort]


def build_models_fallback_argv(role, on):
    """["./hx","models","fallback","on"|"off",role]; ValueError for an unknown role or a non-bool ON."""
    _allowed(role, MODEL_ROLES, 'role')
    return ['./hx', 'models', 'fallback', _on_off(on), role]


def build_provider_switch_argv(name, on):
    """["./hx","provider","on"|"off",name]; ValueError for a name outside codex, gemini, gemini_free."""
    _allowed(name, PROVIDER_SWITCHES, 'provider')
    return ['./hx', 'provider', _on_off(on), name]


def models_project_dir(project):
    """The project directory PROJECT names (an absolute path, or a tmux session); ValueError when it is not one."""
    if not isinstance(project, str) or not project or '\0' in project:
        raise ValueError('unknown project')
    root = os.path.abspath(project) if os.path.isabs(project) else session_project(project, fallback=False)
    if not root or not os.path.isfile(os.path.join(root, '.claude', 'harness', 'config.json')):
        raise ValueError('unknown project')
    return root


def run_hx(argv, cwd, run=None):
    """Run a built hx ARGV in CWD: {"ok": True}, or {"ok": False, "error": text} on a failed start or exit."""
    try:
        done = (run or subprocess.run)(argv, cwd=cwd, shell=False, timeout=HX_SECONDS, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        return dict(ok=False, error='hx timed out')
    except OSError as exc:
        return dict(ok=False, error=str(exc)[:300])
    if done.returncode:
        text = b''
        for stream in (done.stderr, done.stdout):
            text = text or (stream.strip() if isinstance(stream, bytes) else str(stream or '').strip().encode())
        return dict(ok=False, error=text.decode('utf-8', 'replace')[-300:] or 'hx exited %d' % done.returncode)
    return dict(ok=True)


def _api_body(body):
    if not isinstance(body, dict):
        raise ValueError('body must be a JSON object')
    return body


def api_models_set(body, run=None):
    """POST /api/models/set {project, role, model, effort}."""
    try:
        body = _api_body(body)
        argv = build_models_set_argv(body.get('role'), body.get('model'), body.get('effort'))
        cwd = models_project_dir(body.get('project'))
    except ValueError as exc:
        return dict(ok=False, error=str(exc))
    MODELS_CACHE.pop(cwd, None)
    return run_hx(argv, cwd, run)


def api_models_fallback(body, run=None):
    """POST /api/models/fallback {project, role, on}."""
    try:
        body = _api_body(body)
        argv = build_models_fallback_argv(body.get('role'), body.get('on'))
        cwd = models_project_dir(body.get('project'))
    except ValueError as exc:
        return dict(ok=False, error=str(exc))
    return run_hx(argv, cwd, run)


def api_provider_switch(body, run=None):
    """POST /api/provider/switch {name, on}. The switch is machine-wide; hx runs from the console's project."""
    try:
        body = _api_body(body)
        argv = build_provider_switch_argv(body.get('name'), body.get('on'))
    except ValueError as exc:
        return dict(ok=False, error=str(exc))
    return run_hx(argv, PROJECT, run)


def api_models_state(query, run=None):
    """GET /api/models/state?project=P: the allow-lists and {role: fallback on} from config.json models.on_fallback."""
    root = models_project_dir(_api_body(query).get('project'))
    try:
        with open(os.path.join(root, '.claude', 'harness', 'config.json')) as f:
            on = (json.load(f).get('models') or {}).get('on_fallback') or []
    except (OSError, ValueError, AttributeError):
        on = []
    on = on if isinstance(on, list) else []
    return dict(roles=list(MODEL_ROLES), models=list(SETTABLE_MODELS), efforts=list(SETTABLE_EFFORTS),
                fallback={role: role in on for role in MODEL_ROLES})


def api_provider_switches(query=None, run=None):
    """GET /api/providers/switches: {name: {"on": bool}}. Reads the machine-wide switch file only (a name in it is
    off; a missing or broken file turns nothing off); writes nothing and starts no process."""
    path = os.path.expanduser(os.environ.get('HARNESS_PROVIDERS_FILE') or '~/.claude/harness-providers-off.json')
    try:
        with open(path) as f:
            off = json.load(f)
    except (OSError, ValueError):
        off = {}
    off = off if isinstance(off, dict) else {}
    return {name: dict(on=name not in off) for name in PROVIDER_SWITCHES}


API_ROUTES = {
    ('POST', '/api/models/set'): api_models_set,
    ('POST', '/api/models/fallback'): api_models_fallback,
    ('POST', '/api/provider/switch'): api_provider_switch,
    ('GET', '/api/models/state'): api_models_state,
    ('GET', '/api/providers/switches'): api_provider_switches,
}


def api_request(method, path, body=None, run=None):
    """Answer one METHOD PATH request. A GET takes its arguments from the query string (or BODY), a POST from BODY.
    ValueError for an unknown route or a bad GET argument."""
    if not isinstance(method, str) or not isinstance(path, str):
        raise ValueError('unknown api route')
    parts = urllib.parse.urlsplit(path)
    route = API_ROUTES.get((method, parts.path))
    if route is None:
        raise ValueError('unknown api route')
    if method == 'GET':
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query).items()}
        body = dict(body if isinstance(body, dict) else {}, **query)
    return route(body, run)


def route_model(root):
    """(author, mtime, effort) of the last slice of the newest ./hx route run report, else (None, None, None). Owner
    2026-11-21: the chips showed only Claude subagents, so route run workers (neon, sol, ...) never appeared. EFFORT:
    the newest report.calls entry of the author's model (calls carry model and effort, not the seat)."""
    runs = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs')
    try:
        names = sorted((e.name for e in os.scandir(runs) if e.is_dir(follow_symlinks=False)), reverse=True)
    except OSError:
        return None, None, None
    for name in names[:20]:
        path = os.path.join(runs, name, 'report.json')
        try:
            stamp = os.stat(path).st_mtime
            with open(path) as f:
                report = json.load(f)
            slices = report.get('slices') or []
            calls = (report.get('report') or {}).get('calls') or []
        except (OSError, ValueError, AttributeError):
            continue
        for s in reversed(slices):
            author = s.get('author') if isinstance(s, dict) else None
            if author:
                effort = next((c.get('effort') for c in reversed(calls) if isinstance(c, dict)
                               and c.get('model') == author and c.get('effort')), None)
                return str(author), stamp, effort
    return None, None, None


def _read_parked(project_path, now=None):
    """Park state of a project from <project>/.claude/harness/state/parked, else None. Never raises.
    words[0] = wake epoch seconds (0 = no wake time), words[1] == 'owner' marks an owner park. A missing,
    unreadable, empty or garbage file is not parked; a timed (non-owner) park whose time has passed is not parked."""
    try:
        with open(os.path.join(project_path, '.claude', 'harness', 'state', 'parked')) as f:
            words = f.read().split()
        if not words:
            return None
        until = int(words[0])
        owner = len(words) > 1 and words[1] == 'owner'
        if until > 0 and not owner and until <= (time.time() if now is None else now):
            return None
        return dict(owner=owner, until=until)
    except Exception:
        return None


def _announce_path():
    """Put announce.py's directory on sys.path: HARNESS_DIR when installed, HARNESS_DIR/harness in the repo."""
    for d in (os.path.join(HARNESS_DIR, 'harness'), HARNESS_DIR):
        if os.path.isfile(os.path.join(d, 'announce.py')) and d not in sys.path:
            sys.path.insert(0, d)


def archived_reply():
    try:
        _announce_path()
        import announce
        names = announce.read_archived()
        exists = os.path.isfile(os.path.join(announce.state_dir(), 'archived.json'))
        return dict(names=names, exists=bool(exists))
    except Exception:
        return dict(names=[], exists=False)


def archivedset_reply(m):
    names = m.get('names') if isinstance(m, dict) else None
    if not isinstance(names, list):
        return dict(type='error', reason='names must be a list')
    for n in names:
        if not isinstance(n, str) or not n or '/' in n or '\n' in n:
            return dict(type='error', reason='bad archived session name')
    try:
        _announce_path()
        import announce
        announce.write_archived(names)
    except Exception as exc:
        return dict(type='error', reason=('archive write failed: %s' % exc)[:300])
    return dict(ok=True, names=names)


def proposer_block():
    """Scoutqueue 'proposer' key: drive plus 7-day stats; None when any part of the read fails."""
    try:
        _announce_path()
        import proposer_daemon
        import proposer_profile
        drive = proposer_daemon.get_drive()
        home = proposer_daemon.home_dir()
        roots = list(proposer_daemon.load_projects(home))
        raw = proposer_profile.stats(home, roots, days=7)
        useful = sum(b['useful'] for b in raw['by_category'].values())
        not_useful = sum(b['not_useful'] for b in raw['by_category'].values())
        precision = (useful / (useful + not_useful)) if (useful + not_useful) else None
        return dict(drive=drive, stats=dict(days=7, passes=raw['passes'], kept=raw['kept'], precision=precision))
    except Exception:
        return None


def console_proposer_ensure():
    """Start the proposer daemon for this project when enabled and the drive is 'auto'; never raises."""
    try:
        _announce_path()
        import providers
        import proposer_daemon
        if not providers.proposer_enabled():
            return
        if proposer_daemon.get_drive() != 'auto':
            return
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        proposer_daemon.ensure(root, harness_version())
    except Exception as exc:
        try:
            print('console proposer ensure failed: %s' % ' '.join(str(exc).split())[:300], file=sys.stderr)
        except Exception:
            pass


def proposerdrive_reply(m):
    value = m.get('value') if isinstance(m, dict) else None
    if not isinstance(value, str) or value not in ('auto', 'manual'):
        return dict(type='error', reason="value must be 'auto' or 'manual'")
    try:
        _announce_path()
        import proposer_daemon
        proposer_daemon.set_drive(value)
        drive = proposer_daemon.get_drive()
    except Exception as exc:
        return dict(type='error', reason=('proposer drive write failed: %s' % exc)[:300])
    return dict(ok=True, drive=drive)


def _live_route_run(path):
    """Newest live route run id under <path>/.claude/harness/state/route/runs, else '' (read-only, never raises)."""
    try:
        names = [n for n in os.listdir(os.path.join(path, '.claude', 'harness', 'state', 'route', 'runs'))
                 if re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]+', n)]
        names.sort(key=lambda n: (n[:15], int(n[16:])), reverse=True)  # same order as routeruns_reply
        return next((n for n in names if _route_run_alive(n)), '')
    except (OSError, ValueError):
        return ''


try:
    _token_ledger_spec = importlib.util.spec_from_file_location(
        '_console_token_ledger', os.path.join(os.path.dirname(__file__), 'token_ledger.py'))
    _token_ledger_mod = importlib.util.module_from_spec(_token_ledger_spec)
    _token_ledger_spec.loader.exec_module(_token_ledger_mod)
    token_ledger = _token_ledger_mod
except Exception:
    token_ledger = None


def _token_week_start(now=None):
    """Epoch seconds for the start of the current Claude weekly window (resets_at - 7 days, else now - 7 days)."""
    current = time.time() if now is None else now
    fallback = current - 7 * 86400
    try:
        usage = claude_usage()
        windows = usage.get('windows') if isinstance(usage, dict) else None
        for w in windows or ():
            if isinstance(w, dict) and w.get('name') == 'This week':
                raw = w.get('resets_at')
                resets_at = _parse_source_ts(raw)
                if resets_at is None and isinstance(raw, str):
                    try:
                        resets_at = finite_or_none(float(raw.strip()))
                    except ValueError:
                        resets_at = None
                if resets_at is not None and resets_at > current:
                    return resets_at - 7 * 86400
                break
    except Exception:
        pass
    return fallback


def inventory():
    global _status_socket
    try:
        _announce_path()
        import announce
        archived = set(announce.read_archived())
    except Exception:
        archived = set()
    try:
        lines = tmux('list-sessions', '-F', '#{session_id} #{q:session_name} #{q:session_path}').decode().splitlines()
    except ValueError:
        return []
    try:
        attention = attention_parse(tmux('list-panes', '-a', '-F', '#{session_id} #{pane_id} #{@needs_input} #{pane_current_command}').decode())
    except ValueError:
        attention = {}
    panes = {}
    try:
        for line in tmux('list-panes', '-a', '-F', '#{session_id} #{pane_id}').decode().splitlines():
            session, pane = line.split()
            panes.setdefault(session, set()).add(pane)
        if _status_socket is None:
            _status_socket = tmux('display', '-p', '#{socket_path}').decode().strip()
    except (ValueError, OSError):
        panes = {}
    result = []
    for line in lines:
        sid, name, path = shlex.split(line)
        result.append(dict(session=sid, name=name, path=path,
                           attention=attention.get(sid, ('', None))[0], attention_since=attention.get(sid, ('', None))[1],
                           harness=os.path.isdir(os.path.join(path, '.claude', 'harness')),
                           parked=_read_parked(path), archived=name in archived,
                           route_run=_live_route_run(path)))
    if result:
        record_open_sessions([row['name'] for row in result])  # never raises
    for row in result:
        if row['harness']:
            row['status'] = session_status(row['path'], panes.get(row['session'], set()), _status_socket)
            info = project_info(row['path'])
            row['ceiling'], row['cp_time'] = info['ceiling'], info['cp_time']
            row['models'] = project_models(row['path'], (row['status'] or {}).get('model'),
                                           main_effort=(row['status'] or {}).get('effort'))
    try:
        harness_rows = [row for row in result if row['harness']]
        if harness_rows:
            for row in harness_rows:
                row['tokens'] = None
            if token_ledger is not None:
                ledger_res = token_ledger.query(
                    list(dict.fromkeys(row['path'] for row in harness_rows)),
                    _token_week_start())
                if isinstance(ledger_res, dict) and isinstance(ledger_res.get('projects'), dict):
                    complete = bool(ledger_res.get('complete'))
                    projects = ledger_res['projects']
                    for row in harness_rows:
                        entry = projects.get(row['path'])
                        if isinstance(entry, dict):
                            row['tokens'] = {
                                'lifetime': entry.get('lifetime'),
                                'week': entry.get('week'),
                                'week_new': entry.get('week_new'),
                                'week_cached': entry.get('week_cached'),
                                'share_pct': entry.get('share_pct'),
                                'complete': complete,
                            }
    except Exception:
        pass
    return result


class Control:
    def __init__(self, service, session):
        self.service, self.session = service, session
        self.lock = threading.Lock()
        self.pending = queue.Queue(128)
        self.blocks = Blocks()
        self.startup = True
        self.ready = False
        self.buffer = []
        self.buffer_size = 0
        # While a snapshot runs: the capture-pane answer queue, and whether its reply has been read. Output read
        # before that reply is in the capture; output after it is held and sent after the snapshot.
        self.capture_answer = None
        self.capture_after = False
        self.snap_lock = threading.Lock()  # one snapshot at a time: a second would reset the first one's hold
        self.layouts = {}
        self.state_lock = threading.RLock()
        self.pane = None
        self.size = None
        self.clear_logged = 0.0  # last 'app cleared the screen' line in the redraw log
        self.claimed = 0.0
        # Allowed pane ids for input/paste; the reader marks it dirty on pane/window notifications.
        self.pane_lock = threading.Lock()
        self.pane_ids, self.pane_stamp, self.pane_dirty = frozenset(), 0.0, True
        self.proc = _session_api().control_attach(session)
        threading.Thread(target=self.reader, daemon=True).start()

    def invalidate_panes(self):
        with self.pane_lock:
            self.pane_dirty = True

    def refresh_panes(self):
        # Clear the flag before the fork: a notification arriving during it dirties the new set again.
        with self.pane_lock:
            self.pane_dirty = False
        try:
            panes = frozenset(list_panes(self.session))
        except Exception:
            self.invalidate_panes()
            raise
        with self.pane_lock:
            self.pane_ids, self.pane_stamp = panes, cache_clock()
        return panes

    def pane_allowed(self, pane):
        """Whether pane belongs to this session, from the cache; a stale cache or a miss refreshes once."""
        if not isinstance(pane, str):
            return False
        with self.pane_lock:
            if not self.pane_dirty and cache_clock() - self.pane_stamp < PANE_CACHE_S and pane in self.pane_ids:
                return True
        return pane in self.refresh_panes()

    def claim(self, pane):
        """Make this client the window's size owner when another client (an ordinary terminal on the same
        session) holds it. With window-size latest, tmux sizes a window to the client that last typed, but
        send-keys from a control client does not count; select-window does. Without this the window keeps
        the other terminal's size and the console shows black rows below it."""
        self.claimed = time.time()
        if self.size is None:
            return
        got = tmux('display-message', '-p', '-t', pane, '#{window_width},#{window_height}').decode().strip()
        if got != '%d,%d' % self.size:
            self.command('select-window -t ' + pane)

    def command(self, command, timeout=5):
        return self.commands([command], timeout)[0]

    def commands(self, commands, timeout=5, first=None):
        """Send commands as one tmux command line (' ; '): tmux runs them in one go, with no pane output parsed
        between them, and answers each in its own block. first: the answer queue for the first command."""
        answers = [first or queue.Queue(1)] + [queue.Queue(1) for _ in commands[1:]]
        with self.lock:
            for answer in answers:
                self.pending.put_nowait(answer)
            self.proc.stdin.write(' ; '.join(commands).encode() + b'\n')
            self.proc.stdin.flush()
        out = []
        for answer, command in zip(answers, commands):
            try:
                failed, lines = answer.get(timeout=timeout)
            except queue.Empty:
                # The answer stays queued in self.pending: the reader still pops it for the late reply and
                # discards it there (nobody reads this queue any more), so later commands keep their own replies.
                raise ValueError('tmux control command timed out after %ss: %s' % (timeout, command.split(' ', 1)[0]))
            if failed:
                raise ValueError('tmux control command failed')
            out.append(b'\n'.join(lines))
        return out

    def reader(self):
        try:
            while True:
                line = self.proc.stdout.readline(MAX_FRAME + 1)
                if not line:
                    break
                if len(line) > MAX_FRAME:
                    raise ValueError('oversized tmux line')
                line = line.rstrip(b'\r\n')
                used, reply = self.blocks.feed(line)
                if used:
                    if reply is not None:
                        if self.startup:
                            self.startup = False
                        else:
                            try:
                                answer = self.pending.get_nowait()
                            except queue.Empty:
                                continue  # a block nobody asked for (no command pending): ignore it
                            if answer is self.capture_answer:
                                with self.state_lock:
                                    self.capture_after = True  # output from here on is newer than the capture
                            answer.put_nowait(reply)
                    continue
                if line.startswith(PANE_EVENTS):
                    self.invalidate_panes()
                output = output_line(line)
                if output:
                    pane, data = output
                    if b'\x1b[2J' in data or b'\x1b[3J' in data:
                        now = time.time()
                        if now - self.clear_logged > 1.0:
                            self.clear_logged = now
                            redraw_log('%s %s app cleared the screen (%d bytes)' % (self.session, pane, len(data)))
                    with self.state_lock:
                        if self.capture_answer is not None and not self.capture_after:
                            pass  # parsed before the capture ran, so the snapshot holds it
                        elif self.ready and self.capture_answer is None:
                            self.service.emit('output', self.session, pane, data=base64.b64encode(data).decode())
                        else:
                            self.buffer_size += len(data)
                            if self.buffer_size > MAX_FRAME:
                                raise ValueError('snapshot output overflow')
                            self.buffer.append((pane, data))
                elif line.startswith(b'%window-renamed'):
                    pass  # automatic-rename fires on every command change; resnapshotting on it made the pane flicker
                elif line.startswith(b'%layout-change'):
                    # tmux repeats an identical %layout-change several times a second after refresh-client -C;
                    # each one used to trigger a resnapshot and term.reset(), which made the pane flicker.
                    parts = line.split(b' ')
                    window, layout = parts[1] if len(parts) > 1 else b'', b' '.join(parts[2:4])
                    if self.layouts.get(window) != layout:
                        self.layouts[window] = layout
                        self.invalidate_panes()  # a pane split or kill changes the layout string
                        redraw_log('%s changed: %s' % (self.session, line[:90].decode('utf-8', 'replace')))
                        self.service.emit('changed', self.session)
                elif line.startswith((b'%window-', b'%session-window-changed')):
                    redraw_log('%s changed: %s' % (self.session, line[:90].decode('utf-8', 'replace')))
                    self.service.emit('changed', self.session)
                elif line.startswith(b'%pause '):
                    redraw_log('%s paused: %s' % (self.session, line[:40].decode('utf-8', 'replace')))
                    self.service.emit('paused', self.session, line.split()[1].decode('ascii'))
                elif line.startswith(b'%continue '):
                    self.service.emit('continued', self.session, line.split()[1].decode('ascii'))
                elif line.startswith(b'%exit'):
                    break
        except Exception as exc:
            print(str(exc)[:300], file=sys.stderr)
        finally:
            if self.proc.poll() is None:
                self.proc.terminate()
            self.service.emit('offline', self.session)

    def snapshot(self, size=None, why=''):
        # Capture and cursor queries go through the same control stream as output.
        before = self.size
        panes = self.command('list-panes -s -F "#{pane_id}\t#{window_id}\t#{pane_active}\t#{window_active}"')
        rows = [r.decode().split('\t') for r in panes.splitlines()]
        self.pane = next((r[0] for r in rows if r[2:] == ['1', '1']), rows[0][0])
        if size is not None:
            # Size the window to the console before the capture: a capture at the old size followed by a resize
            # and a second capture after the layout change drew every project switch twice.
            self.command('refresh-client -C %d,%d' % size)
            self.size = size
            self.claim(self.pane)
        self.service.emit('panes', self.session, self.pane, panes=rows)
        # Capture and cursor go in one command line, so tmux parses no pane output between them (a cursor read
        # after more output put the page's cursor rows away from the captured screen). Output read after the
        # capture is held, then sent after the snapshot: before, it reached the page ahead of the snapshot's reset
        # and was lost. Either way Claude Code's diff redraw (it rewrites only cells it thinks changed) left stale
        # rows and letters on the page, e.g. an old AskUserQuestion dialog under the reply (030312).
        mark = queue.Queue(1)
        with self.snap_lock:
            self.capture_screen(mark, why, size, before)

    def capture_screen(self, mark, why, size, before):
        with self.state_lock:
            self.capture_answer, self.capture_after = mark, False
            self.buffer, self.buffer_size = [], 0
        try:
            capture, cursor = self.commands([
                'capture-pane -e -p -J -S -2000 -t ' + self.pane,
                'display-message -p -t ' + self.pane + ' "#{cursor_x} #{cursor_y} #{pane_width} #{pane_height}"'],
                first=mark)
            # capture-pane -e leaves the last line's colour open (e.g. Claude Code's green "Update installed"); the
            # app's next writes assume default attributes, so close it or typed input inherits that colour.
            capture += b'\x1b[0m'
            x, y, cols, rows = map(int, cursor.split())
            redraw_log('%s %s snapshot why=%s asked=%s was=%s pane=%dx%d %d bytes' % (
                self.session, self.pane, why or '-', size, before, cols, rows, len(capture)))
            with self.state_lock:
                self.service.emit('snapshot', self.session, self.pane,
                                  data=base64.b64encode(capture.replace(b'\n', b'\r\n')).decode(),
                                  x=x, y=y, cols=cols, rows=rows)
                for pane, data in self.buffer:
                    self.service.emit('output', self.session, pane, data=base64.b64encode(data).decode())
                self.ready = True
        finally:
            with self.state_lock:
                self.capture_answer, self.capture_after = None, False
                self.buffer, self.buffer_size = [], 0

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.terminate()


CODEX_LIMITS_TTL = 30.0
CODEX_LIMITS_SCAN_MAX = 200  # newest session logs searched for a record with limits
CODEX_LIMITS_SCAN_AFTER_HIT = 4  # logs still read after the first hit (overlapping sessions)
_CODEX_LIMITS = dict(key=None, time=None, value=None)
_CODEX_LIMITS_LOCK = threading.Lock()


def codex_live_limit(limit, rows, clock=time.time):
    """The queue's limit record while it still holds: None once its reset time has passed or a Codex run
    is live (the delegate clears the record only when a run ends, so a running job kept a stale banner)."""
    if not isinstance(limit, dict):
        return None
    try:
        until = float(limit.get('until') or 0)
    except (TypeError, ValueError):
        until = 0
    if until and until <= clock():
        return None
    if any(r.get('state') == 'RUNNING' and r.get('alive') for r in rows):
        return None
    return limit


def _fresh_codex_limits(raw, now=None):
    if not isinstance(raw, dict):
        return None
    current = time.time() if now is None else now
    source_ts = _parse_source_ts(raw.get('as_of'))
    out = dict(raw)
    for key in ('primary', 'secondary'):
        window = raw.get(key)
        if isinstance(window, dict):
            w = dict(window)
            # Owner 2026-11-23: Codex limits are event-based (logged only when Codex runs); keep the last value.
            w['used_percent'] = finite_or_none(w.get('used_percent'))
            if 'resets_at' in w:
                w['resets_at'] = finite_or_none(w.get('resets_at'))
            if 'window_minutes' in w:
                w['window_minutes'] = finite_or_none(w.get('window_minutes'))
            out[key] = w
        else:
            out[key] = None
    return out


def codex_limits(now=None):
    """Newest Codex plan limits recorded in the CLI's session logs (no network, no Codex call).
    Reused for CODEX_LIMITS_TTL seconds while the newest session log's mtime is unchanged."""
    home = os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    homes = [home]
    if not os.environ.get('CODEX_HOME'):
        # Owner bug 2026-12-18: the Windows Codex (desktop app, editor extension) logs to C:\Users\<u>\.codex,
        # so its usage (100% week) never showed; the console showed the WSL CLI's older 41%. Read both homes;
        # codex_limits_scan keeps the newest record by its timestamp.
        homes += sorted(glob.glob(os.environ.get('HX_CODEX_WIN_GLOB', '/mnt/c/Users/*/.codex')))
    try:
        stamps = []
        for h in homes:
            for path in glob.glob(os.path.join(h, 'sessions', '*', '*', '*', '*.jsonl')):
                try:
                    stamps.append((os.path.getmtime(path), path))
                except OSError:
                    continue
        stamps.sort(reverse=True)
        key = (tuple(homes), stamps[0] if stamps else None)
        cache_now = cache_clock()
        with _CODEX_LIMITS_LOCK:
            cached = dict(_CODEX_LIMITS)
        if cached['key'] == key and cached['time'] is not None and cache_now - cached['time'] < CODEX_LIMITS_TTL:
            value = cached['value']
        else:
            value = codex_limits_scan([path for _, path in stamps[:CODEX_LIMITS_SCAN_MAX]])
            with _CODEX_LIMITS_LOCK:
                _CODEX_LIMITS.update(key=key, time=cache_now, value=value)
    except Exception:
        with _CODEX_LIMITS_LOCK:
            _CODEX_LIMITS.update(key=None, time=None, value=None)
        return None
    return telemetry_reply('limits', _fresh_codex_limits(value, now=now))


def codex_limits_scan(paths):
    """Newest rate_limits record across the given session logs (newest first).
    Records without limits (the 'premium' credits record with primary/secondary null, the only
    one in a log of a session that hit its limit) are skipped, so the search goes back to older
    logs until one holds limits, then reads CODEX_LIMITS_SCAN_AFTER_HIT more."""
    best = None
    best_key = None
    left = None
    for path in paths:
        if left is not None:
            if left <= 0:
                break
            left -= 1
        try:
            data, _ = read_tail_bounded(path, MAX_LOG_TAIL_BYTES)
            lines = (data or b'').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if b'"rate_limits"' not in line:
                continue
            try:
                record = json.loads(line)
                limits = record['payload']['rate_limits']
            except (ValueError, KeyError, TypeError):
                continue
            if not isinstance(limits, dict) or not limits.get('primary'):
                continue
            stamp = record.get('timestamp')
            stamp = '' if stamp is None else stamp
            parsed = _parse_source_ts(stamp)
            cand_key = (1, parsed, '') if parsed is not None else (0, 0.0, str(stamp))
            if best is None or cand_key > best_key:
                best = dict(as_of=stamp, primary=limits.get('primary'), secondary=limits.get('secondary'))
                best_key = cand_key
            if left is None:
                left = CODEX_LIMITS_SCAN_AFTER_HIT
            break
    return best


_ROUTE = {}
# The free key is one quota per account, but each project logs its own requests: sum every project's state.
GEMINI_STATE_GLOB = os.path.join(os.path.expanduser('~'), '*', '.claude', 'harness', 'state')


def gemini_state_dirs():
    """The console's own harness state plus every project's under the home folder, without duplicates."""
    seen, out = set(), []
    for path in [os.path.join(HARNESS_DIR, 'state')] + sorted(glob.glob(GEMINI_STATE_GLOB)):
        real = os.path.realpath(path)
        if real not in seen and os.path.isdir(real):
            seen.add(real)
            out.append(real)
    return out


def gemini_usage_reply():
    """Today's Gemini free-key requests per model (hx explore + the router) summed over every project's state,
    from the installed route.py; None on error."""
    path = os.path.join(HARNESS_DIR, 'route.py')
    try:
        if path not in _ROUTE:
            module = type(sys)('console_route')
            module.__file__ = path
            with open(path, 'rb') as source:  # exec source: no cache files beside the installed harness
                exec(compile(source.read(), path, 'exec'), module.__dict__)
            _ROUTE[path] = module
        try:
            with open(os.path.join(HARNESS_DIR, 'config.json')) as f:
                limits = (json.load(f).get('gemini') or {}).get('daily_limits') or {}
        except (OSError, ValueError):
            limits = {}
        total, rows = None, {}
        for state in gemini_state_dirs() or [os.path.join(HARNESS_DIR, 'state')]:
            part = _ROUTE[path].gemini_usage(state, limits=limits)
            if not isinstance(part, dict):
                continue
            total = total or part
            for m in part['models']:
                row = rows.setdefault(m['model'], dict(m, used=None, limit=finite_or_none(m.get('limit')), limited=False))
                used = finite_or_none(m.get('used'))
                if used is not None:
                    row['used'] = used if row['used'] is None else row['used'] + used
                row['limited'] = row['limited'] or bool(m.get('limited'))
        if total is None:
            return None
        total['models'] = list(rows.values())
        return total
    except Exception:
        return None


GEMINI_PLAN_STALE = 300.0  # seconds between background `agy -p /usage` reads of the Gemini subscription quota;
# MAX_AGE_S['gemini'] must exceed this plus the 90 s agy timeout, or the meter blanks while a refresh runs
_GEMINI_PLAN = dict(proc=None, last=0.0)


def gemini_plan_path():
    return os.environ.get('HARNESS_GEMINI_PLAN_CACHE') or os.path.join(HARNESS_DIR, 'state', 'gemini', 'plan.tsv')


def gemini_plan_parse(text, stamp, now=None):
    """Rows of `agy -p /usage` (group, label, N%, ISO reset; N is the share remaining) as plan windows."""
    rows = []
    for line in (text or '').splitlines():
        parts = line.split('\t')
        if len(parts) != 4 or not parts[2].strip().endswith('%'):
            continue
        try:
            remaining = finite_or_none(float(parts[2].strip()[:-1]))
        except ValueError:
            continue
        if remaining is None:
            continue
        label = parts[1].strip()
        window = '5h' if re.search(r'five hour', label, re.I) else 'wk' if re.search(r'week', label, re.I) else label
        used = max(0.0, min(100.0, 100.0 - remaining))
        if now is not None:
            used = fresh_or_none(used, stamp, MAX_AGE_S['gemini'], now)
        rows.append(dict(group=parts[0].strip(), window=window, used=used, resets=parts[3].strip()))
    return dict(rows=rows, asof=stamp) if rows else None


def gemini_plan_refresh(path=None, spawn=None, now=None):
    """Start one background `agy -p /usage` (a slash command, no model call) when the cache is stale."""
    path = path or gemini_plan_path()
    now = time.time() if now is None else now
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        stamp = 0.0
    proc = _GEMINI_PLAN['proc']
    if now - stamp < GEMINI_PLAN_STALE or (proc is not None and proc.poll() is None) \
            or now - _GEMINI_PLAN['last'] < GEMINI_PLAN_STALE:
        return False
    agy = shutil.which('agy') or os.path.expanduser('~/.local/bin/agy')  # the console's PATH may lack ~/.local/bin
    if not os.access(agy, os.X_OK):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    cmd = 'cd /tmp && timeout 90 %s -p /usage > %s 2>/dev/null && mv %s %s' % (
        shlex.quote(agy), shlex.quote(tmp), shlex.quote(tmp), shlex.quote(path))
    try:
        _GEMINI_PLAN.update(proc=(spawn or _spawn_detached)(['sh', '-c', cmd]), last=now)
    except OSError:
        _GEMINI_PLAN.update(proc=None, last=now)
        return False
    return True


def gemini_plan_reply(path=None, now=None):
    """The Gemini subscription quota (what agy/Neon uses) from the last `agy -p /usage`; None when unread."""
    path = path or gemini_plan_path()
    current = time.time() if now is None else now
    try:
        with open(path, encoding='utf-8') as f:
            return gemini_plan_parse(f.read(), os.path.getmtime(path), now=current)
    except OSError:
        return None


CLAUDE_QUOTA_STALE = 600.0  # seconds; older Claude quota caches are refreshed in the background;
# MAX_AGE_S['claude'] must exceed this plus the 60 s capture timeout, or the meters blank while a capture runs
CLAUDE_QUOTA_RETRY = 120.0  # seconds; a cache with no usage rows (capture while logged out) is retried sooner
_CLAUDE_REFRESH = dict(proc=None, last=0.0)
_CLAUDE_LAST_GOOD = {}  # cache path -> (cache, panel_text) of the last capture that had usage rows


def _spawn_detached(argv, env=None):
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def claude_account_dir(environ=None, state=None, home=None):
    """The Claude config dir whose /usage the capture must read: CLAUDE_CONFIG_DIR when this process has
    it, else the one the project's last session ran in (state/session_config_dir), else the ~/.claude*
    dir with the newest login. A console started from a plain shell has no CLAUDE_CONFIG_DIR; its
    capture then read the stale ~/.claude login and saved a /usage panel with no limits."""
    environ = os.environ if environ is None else environ
    if environ.get('CLAUDE_CONFIG_DIR'):
        return environ['CLAUDE_CONFIG_DIR']
    try:
        with open(os.path.join(state or os.path.join(HARNESS_DIR, 'state'), 'session_config_dir'), encoding='utf-8') as f:
            saved = f.read().strip()
        if saved and os.path.isdir(saved):
            return saved
    except OSError:
        pass
    logins = []
    for cred in glob.glob(os.path.join(home or os.path.expanduser('~'), '.claude*', '.credentials.json')):
        try:
            logins.append((os.path.getmtime(cred), os.path.dirname(cred)))
        except OSError:
            continue
    return max(logins)[1] if logins else ''


def claude_capture_env(account, environ=None, home=None):
    """Environment for the /usage capture of config dir `account`. The default dir (~/.claude) is passed by
    leaving CLAUDE_CONFIG_DIR unset: with it set, even to ~/.claude, Claude Code reads its global config from
    ~/.claude/.claude.json and not ~/.claude.json, so the captured session stopped at the first-run theme
    picker and every capture saved an empty panel (Claude week shown black)."""
    env = dict(os.environ if environ is None else environ)
    default = os.path.join(home or os.path.expanduser('~'), '.claude')
    if not account or os.path.realpath(account) == os.path.realpath(default):
        env.pop('CLAUDE_CONFIG_DIR', None)
    else:
        env['CLAUDE_CONFIG_DIR'] = account
    return env


def claude_quota_refresh(path=None, spawn=None, now=None):
    """Start one background `meter.py quota` (a headless /usage capture, no model tokens) when the
    usage2 cache is older than CLAUDE_QUOTA_STALE; at most one at a time and one per window."""
    path = path or os.environ.get('HARNESS_CLAUDE_QUOTA_CACHE') or os.path.expanduser('~/.claude/skills/usage2/quota_cache.json')
    now = time.time() if now is None else now
    try:
        with open(path, encoding='utf-8') as f:
            cache = json.load(f)
        stamp = float(cache.get('ts') or 0)
        # A capture taken while the login had expired saves a panel with no limits; after the owner logs in
        # again the console showed no Claude usage for the full window, so retry those sooner.
        stale = CLAUDE_QUOTA_STALE if '% used' in str(cache.get('panel_text') or '') else CLAUDE_QUOTA_RETRY
    except (OSError, ValueError, AttributeError, TypeError):
        stamp, stale = 0.0, CLAUDE_QUOTA_RETRY
    if now - stamp < stale:
        return False
    proc = _CLAUDE_REFRESH['proc']
    if proc is not None and proc.poll() is None:
        return False
    if now - _CLAUDE_REFRESH['last'] < stale:
        return False
    meter = os.path.join(os.path.dirname(path), 'meter.py')
    if not os.path.isfile(meter):
        return False
    try:
        env = claude_capture_env(claude_account_dir())
        _CLAUDE_REFRESH.update(proc=(spawn or _spawn_detached)([sys.executable, meter, 'quota'], env), last=now)
    except OSError:
        _CLAUDE_REFRESH.update(proc=None, last=now)
        return False
    return True


def claude_reset_epoch(text, as_of=None):
    """Epoch of a /usage 'Resets' text such as '2:39am (America/Los_Angeles)' or 'Nov 27, 3:59am (UTC)'.
    Claude Code 2.1.347 appends a progress note ('8:50am (America/Los_Angeles) · 1h 14m of 5h'); it is ignored.

    A time with no date is the next such time after the panel was read (as_of); a date with no year is the
    nearest one after it. None when the text does not parse. The console header counts down to it."""
    import datetime
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        return None
    m = re.match(r'\s*(?:([A-Z][a-z]{2}) (\d{1,2}), )?(\d{1,2})(?::(\d{2}))? ?([ap]m)\s*\(([^)]+)\)\s*(?:·.*)?$', str(text or ''), re.I)
    if not m:
        return None
    mon, day, hour, minute, ampm, zone = m.groups()
    try:
        tz = ZoneInfo(zone.strip())
        base = datetime.datetime.fromtimestamp(float(as_of) if as_of is not None else time.time(), tz)
        h = int(hour) % 12 + (12 if ampm.lower() == 'pm' else 0)
        if mon:
            month = datetime.datetime.strptime(mon.title(), '%b').month
            at = base.replace(month=month, day=int(day), hour=h, minute=int(minute or 0), second=0, microsecond=0)
            if at < base - datetime.timedelta(days=1):
                at = at.replace(year=at.year + 1)
        else:
            at = base.replace(hour=h, minute=int(minute or 0), second=0, microsecond=0)
            if at <= base:
                at += datetime.timedelta(days=1)
    except (ValueError, KeyError, OSError, TypeError):
        return None
    return int(at.timestamp())


def claude_usage(now=None):
    """Claude plan usage from the last captured /usage panel (usage2 meter cache); never starts a capture."""
    path = os.environ.get('HARNESS_CLAUDE_QUOTA_CACHE') or os.path.expanduser('~/.claude/skills/usage2/quota_cache.json')
    try:
        with open(path, encoding='utf-8') as f:
            cache = json.load(f)
        text = cache.get('panel_text') or ''
    except (OSError, ValueError, AttributeError):
        return None
    current = time.time() if now is None else now
    if '% used' not in text:
        # A failed capture saves an empty panel over the good one; keep showing the last good reading
        # (its own as_of, so it still goes blank once older than MAX_AGE_S['claude']).
        last = _CLAUDE_LAST_GOOD.get(path)
        if last is None:
            return None
        cache, text = last
    else:
        _CLAUDE_LAST_GOOD[path] = (cache, text)
    source_ts = cache.get('ts')
    rows = {}
    # 2026-12-22: Claude Code appended a promo note to two headings ('Current session · 2x', 'Current week
    # (all models) · Up to 2x') and prints no Resets line for a session at 0%; both rows were dropped.
    pattern = (r'^ *(Current session|Current week \(([^)\n]+)\))(?: *· *[^\n]*?)? *\n[^\n]*?(\d+)% used *\n'
               r'(?: *Resets ([^\n]+))?')
    for match in re.finditer(pattern, text, re.M):
        label, scope, used, reset = match.groups()
        reset = reset or ''
        name = 'Current session' if not scope else 'This week' if scope == 'all models' else scope
        resets_at = claude_reset_epoch(reset, source_ts) if reset else None
        # 2026-12-16: a panel read just before a reset kept showing 100% after it; past its reset the window is new
        passed = resets_at is not None and resets_at <= current
        rows[name] = dict(name=name,
                          used_percent=0 if passed else fresh_or_none(int(used), source_ts, MAX_AGE_S['claude'], current),
                          resets=reset.strip(),
                          resets_at=resets_at)
    if not rows:
        return None
    plan = re.search(r'Claude (Max|Pro|Team|Enterprise)\b', text)
    return dict(as_of=source_ts, plan=plan.group(1) if plan else None, windows=list(rows.values()))


def _session_modules():
    """(session_view, session_wait), imported on first use like quota_forecast below."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:  # backend.py loaded by path, not run as a script
        sys.path.append(here)
    import session_view
    import session_wait
    return session_view, session_wait


_QUOTA_FC_LAST_RUN = None  # epoch seconds of the last completed quota_forecast_for run
_QUOTA_FC_LAST = {}  # its forecast map


def quota_forecast_for(fields, now):
    """Forecast map {key: {state, eta_s, rate_per_h, pct, reset_at}} for the 'limits' reply fields, at most one
    sample per 60 s; also runs the provider auto-off step. {} on any error, and the next call then retries."""
    global _QUOTA_FC_LAST_RUN, _QUOTA_FC_LAST
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:  # backend.py loaded by path, not run as a script
            sys.path.append(here)
        import quota_forecast
        import quota_autooff
        if _QUOTA_FC_LAST_RUN is not None and now - _QUOTA_FC_LAST_RUN < 60:
            return _QUOTA_FC_LAST
        # Same rows as the quota chips: allowanceModel() in web/console.js, picked by METERS in web/mc_header.js.
        meters = {key: dict(pct=None, reset_at=None) for key in (
            'claude5h', 'claudewk', 'fablewk', 'codex5h', 'codexwk', 'geminipro5h', 'geminiprowk')}
        seen = set()

        def put(key, pct, reset_at):
            if key is not None and key not in seen:  # the chips show the first matching row
                seen.add(key)
                meters[key] = dict(pct=pct, reset_at=reset_at)

        def unless_stale(value, source_ts, max_age_s):
            """A reading without a source time counts as fresh, as in the page."""
            ts = _parse_source_ts(source_ts)
            return finite_or_none(value) if ts is None else fresh_or_none(value, ts, max_age_s, now)

        claude = fields.get('claude') or {}
        for w in claude.get('windows') or []:
            name = str(w.get('name') or '').lower()
            key = ('claude5h' if 'session' in name else 'claudewk' if name == 'this week'
                   else 'fablewk' if 'fable' in name else None)
            put(key, unless_stale(w.get('used_percent'), claude.get('as_of'), MAX_AGE_S['claude']),
                finite_or_none(w.get('resets_at')))
        codex = fields.get('codex') or {}
        for w in (codex.get('primary'), codex.get('secondary')):
            if not w:
                continue
            pct = unless_stale(w.get('used_percent'), codex.get('as_of'), MAX_AGE_S['codex'])
            reset_at = finite_or_none(w.get('resets_at'))
            if pct is not None and reset_at is not None and reset_at <= now:
                pct = 0  # a fresh reading whose window has since reset; a missing or stale one stays None
            put({300: 'codex5h', 10080: 'codexwk'}.get(w.get('window_minutes')), pct, reset_at)
        plan = fields.get('gemini_plan') or {}
        for r in plan.get('rows') or []:
            if str(r.get('group') or '').lower() != 'gemini models':
                continue
            put({'5h': 'geminipro5h', 'wk': 'geminiprowk'}.get(r.get('window')),
                unless_stale(r.get('used'), plan.get('asof'), MAX_AGE_S['gemini']), _parse_source_ts(r.get('resets')))
        data = quota_forecast.evaluate(meters, now)
        forecast = data['meters']
        _announce_path()
        import providers
        quota_autooff.step(data, now, providers)
        _QUOTA_FC_LAST = forecast
        _QUOTA_FC_LAST_RUN = now
        return forecast
    except Exception:
        return {}


class ComfyWatch(threading.Thread):
    """Follow one ComfyUI socket; retain images and coalesce progress off the input thread."""
    def __init__(self, service, entry):
        super().__init__(daemon=True)
        self.service, self.entry = service, entry
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.state = dict(running=False, busy=False, node='', value=None, max=None, prompt='', queue=None, error='')
        self.source_ts = dict(value=None, max=None, queue=None)
        self.nodes, self.last, self.dirty = {}, 0, False
        self.image_pending = False
        self.base = ''

    def _fresh_state(self, state, now=None):
        current = time.time() if now is None else now
        out = dict(state)
        for key in ('value', 'max', 'queue'):
            out[key] = fresh_or_none(out.get(key), self.source_ts.get(key), MAX_AGE_S['comfy'], current)
        return telemetry_reply('comfy', out)

    def snapshot(self, now=None):
        """Return an independent state snapshot for a request reply."""
        with self.lock:
            return self._fresh_state(self.state, now=now)

    def update(self, force=False, now=None, **fields):
        """Emit state transitions immediately and ordinary activity at most four times per second."""
        current = time.time() if now is None else now
        with self.lock:
            for key in ('value', 'max', 'queue'):
                if key in fields:
                    val = finite_or_none(fields[key])
                    fields[key] = val
                    self.source_ts[key] = current if val is not None else None
            changed = any(k in fields and self.state[k] != fields[k] for k in ('running', 'busy', 'error'))
            self.state.update(fields)
            self.image_pending = self.image_pending or 'image' in fields
            self.dirty = True
            if not (force or changed or time.monotonic() - self.last >= .25):
                return
            state = self._fresh_state(self.state, now=current)
            # Images are retained for requests, but only transmitted again when changed.
            if not self.image_pending:
                for key in ('image', 'mime', 'final'):
                    state.pop(key, None)
            self.last, self.dirty, self.image_pending = time.monotonic(), False, False
        self.service.emit('comfy', **state)

    def image(self, data, mime, final=False):
        """Retain and publish bounded base64 image data."""
        if len(data) > MAX_COMFY_IMAGE_B64_BYTES * 3 // 4:
            self.update(error='Image exceeds 8 MB base64 limit')
            return
        self.update(force=final, image=base64.b64encode(data).decode(), mime=mime, final=final)

    def text(self, data, now=None):
        """Apply ComfyUI text events, looking up the prompt and final image over HTTP."""
        event = json.loads(data)
        kind, d = event.get('type'), event.get('data') or {}
        if kind == 'execution_start':
            self.nodes = {}
            self.update(now=now, busy=True, error='', node='', value=None, max=None, prompt='')
            try:
                q = http_json(self.base + '/queue')
                jobs = q.get('queue_running', []) + q.get('queue_pending', [])
                job = next((j for j in jobs if len(j) > 2 and j[1] == d.get('prompt_id')), jobs[0] if jobs else None)
                graph = job[2] if job else {}
                self.nodes = {str(k): v.get('class_type', str(k)) for k, v in graph.items()}
                prompt = next((v.get('inputs', {}).get('text') for v in graph.values()
                               if v.get('class_type') == 'CLIPTextEncode' and isinstance(v.get('inputs', {}).get('text'), str)), '')
                self.update(now=now, queue=len(jobs), prompt=prompt[:300])
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                self.update(now=now, value=None, max=None, queue=None, error=str(exc)[:300])
        elif kind == 'executing':
            node = d.get('node')
            self.update(now=now, busy=node is not None, node=self.nodes.get(str(node), str(node)) if node is not None else '')
        elif kind == 'progress':
            self.update(now=now, value=finite_or_none(d.get('value')), max=finite_or_none(d.get('max')))
        elif kind == 'execution_error':
            self.update(now=now, busy=False, value=None, max=None, error=str(d.get('exception_message', d.get('message', 'Execution error')))[:1000])
        elif kind == 'status':
            status_obj = d.get('status') if isinstance(d.get('status'), dict) else {}
            exec_info = status_obj.get('exec_info') if isinstance(status_obj.get('exec_info'), dict) else {}
            self.update(now=now, queue=finite_or_none(exec_info.get('queue_remaining')))
        elif kind == 'executed':
            images = d.get('output', {}).get('images', [])
            if images:
                query = urllib.parse.urlencode({k: images[0].get(k, '') for k in ('filename', 'subfolder', 'type')})
                with urllib.request.urlopen(self.base + '/view?' + query, timeout=2) as response:
                    self.image(response.read(MAX_COMFY_IMAGE_B64_BYTES * 3 // 4 + 1), response.headers.get_content_type(), True)

    def binary(self, data):
        """Decode standard previews and previews carrying JSON metadata."""
        if len(data) < 8:
            return
        event, value = struct.unpack('>II', data[:8])
        if event == 1 and value in (1, 2):
            self.image(data[8:], 'image/jpeg' if value == 1 else 'image/png')
        elif event == 3 and value <= len(data) - 8:
            meta = json.loads(data[8:8+value])
            mime = meta.get('mime_type', meta.get('mime', 'image/jpeg'))
            self.image(data[8+value:], mime if mime in ('image/png', 'image/jpeg') else 'image/jpeg')

    def watch(self, host, port, pid):
        """Perform a validated websocket handshake and parse buffered, fragmented frames."""
        self.base = 'http://' + ('[' + host + ']' if ':' in host else host) + ':' + str(port)
        key = base64.b64encode(os.urandom(16)).decode()
        try:
            with socket.create_connection((host, port), timeout=10) as sock:
                sock.settimeout(10)
                sock.sendall(('GET /ws?clientId=harness-console-' + os.urandom(8).hex() + ' HTTP/1.1\r\nHost: ' + host + ':' + str(port) +
                              '\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: ' + key + '\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
                buf = bytearray()
                def take(n):
                    """Read exactly n bytes while retaining any bytes received beyond the frame."""
                    while len(buf) < n:
                        if self.stop.is_set():
                            raise EOFError('stopped')
                        try:
                            if not select.select([sock], [], [], .25)[0]:
                                raise socket.timeout()
                            part = sock.recv(65536)
                        except socket.timeout:
                            if self.dirty:
                                self.update()
                            if pid and not os.path.exists('/proc/' + str(pid)):
                                raise EOFError('process stopped')
                            continue
                        if not part:
                            raise EOFError('socket closed')
                        buf.extend(part)
                    result = bytes(buf[:n])
                    del buf[:n]
                    return result
                deadline = time.monotonic() + 10
                while b'\r\n\r\n' not in buf:
                    if time.monotonic() > deadline or len(buf) > 16384:
                        raise ValueError('websocket handshake timeout')
                    try:
                        part = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not part:
                        raise EOFError('handshake closed')
                    buf.extend(part)
                header, rest = bytes(buf).split(b'\r\n\r\n', 1)
                buf[:] = rest
                lines = header.decode().split('\r\n')
                headers = {k.lower(): v.strip() for k, v in (line.split(':', 1) for line in lines[1:] if ':' in line)}
                accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                if (lines[0].split()[1] != '101' or headers.get('sec-websocket-accept', '').strip() != accept
                        or headers.get('upgrade', '').lower() != 'websocket'
                        or 'upgrade' not in headers.get('connection', '').lower()):
                    raise ValueError('invalid websocket handshake')
                self.update(running=True, error='')
                fragments, opcode = bytearray(), None
                while not self.stop.is_set():
                    a, b = take(2)
                    op, size = a & 15, b & 127
                    if size == 126:
                        size = struct.unpack('>H', take(2))[0]
                    elif size == 127:
                        size = struct.unpack('>Q', take(8))[0]
                    if size > MAX_COMFY_IMAGE_B64_BYTES:
                        raise ValueError('websocket frame too large')
                    if op >= 8 and (not a & 128 or size > 125):
                        raise ValueError('invalid websocket control frame')
                    mask = take(4) if b & 128 else None
                    data = take(size)
                    if mask:
                        data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
                    if op == 8:
                        return
                    if op == 9:
                        mask = os.urandom(4)
                        sock.sendall(bytes([138, 128 | len(data)]) + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))
                        continue
                    if op == 10:
                        continue
                    if op in (1, 2):
                        opcode, fragments = op, bytearray(data)
                    elif op == 0 and opcode is not None:
                        fragments.extend(data)
                    else:
                        raise ValueError('invalid websocket continuation')
                    if len(fragments) > MAX_COMFY_IMAGE_B64_BYTES:
                        raise ValueError('websocket message too large')
                    if a & 128:
                        if opcode == 1:
                            self.text(fragments)
                        else:
                            self.binary(fragments)
                        opcode, fragments = None, bytearray()
        finally:
            self.update(running=False, busy=False, value=None, max=None, queue=None)

    def run(self):
        """Re-find the newest process on each reconnect, with bounded exponential backoff."""
        delay = 1
        while not self.stop.is_set():
            try:
                pid = process_pid(self.entry.get('process', 'ComfyUI/main.py'))
                if not pid:
                    raise OSError('ComfyUI process not found')
                with open('/proc/%s/cmdline' % pid, 'rb') as f:
                    args = f.read().decode().split('\0')
                port, host = 8188, '127.0.0.1'
                for i, arg in enumerate(args):
                    if arg == '--port' and i + 1 < len(args):
                        port = int(args[i+1])
                    elif arg.startswith('--port='):
                        port = int(arg.split('=', 1)[1])
                    elif arg == '--listen' and i + 1 < len(args) and args[i+1] and not args[i+1].startswith('--'):
                        host = args[i+1].split(',')[0]
                    elif arg.startswith('--listen='):
                        host = arg.split('=', 1)[1].split(',')[0]
                host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
                self.watch(host, port, pid)
                delay = 1
                self.update(running=False, busy=False, value=None, max=None, queue=None)
            except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
                self.update(running=False, busy=False, value=None, max=None, queue=None, error=str(exc)[:300])
            self.stop.wait(delay)
            delay = min(30, delay * 2)


DIFF_FILES = {}

IMAGE_EXT = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}


def file_rows(patterns, extensions=None):
    rows = {}
    for pattern in patterns:
        for path in glob.iglob(os.path.join(PROJECT, pattern), recursive=True):
            try:
                if not os.path.isfile(path) or (extensions and os.path.splitext(path)[1].lower() not in extensions):
                    continue
                st = os.stat(path)
                rows[path] = dict(path=os.path.relpath(path, PROJECT), mtime=st.st_mtime, size=st.st_size)
            except OSError:
                pass
    return sorted(rows.values(), key=lambda r: (r['mtime'], r['path']), reverse=True)


def images_reply(feed=None):
    feeds = console_config().get('image_feeds', [])
    rows = {}
    for entry in feeds:
        if feed and entry['name'] != feed:
            continue
        for row in file_rows([entry['glob']], IMAGE_EXT):
            path = os.path.realpath(os.path.join(PROJECT, row['path']))
            if os.path.commonpath([os.path.realpath(PROJECT), path]) == os.path.realpath(PROJECT):
                rows.setdefault(row['path'], dict(row, feed=entry['name']))
    return dict(feeds=[e['name'] for e in feeds], images=sorted(rows.values(), key=lambda r: r['mtime'], reverse=True)[:40])


def image_reply(path):
    candidate = os.path.abspath(os.path.join(PROJECT, path))
    root = os.path.realpath(PROJECT)
    if os.path.commonpath([root, os.path.realpath(candidate)]) != root:
        raise ValueError('image outside project')
    allowed = any(candidate == os.path.abspath(p) for e in console_config().get('image_feeds', [])
                  for p in glob.iglob(os.path.join(PROJECT, e['glob']), recursive=True))
    mime = IMAGE_EXT.get(os.path.splitext(candidate)[1].lower())
    if not allowed or not mime:
        raise ValueError('image does not match configured feeds')
    with open(candidate, 'rb') as f:
        # Check the opened descriptor too, so a swapped symlink cannot escape.
        if os.path.commonpath([root, os.path.realpath('/proc/self/fd/%s' % f.fileno())]) != root:
            raise ValueError('image outside project')
        data = f.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('image exceeds 8 MB')
    return dict(path=path, mime=mime, data=base64.b64encode(data).decode())


def container_ip(container, inspected=None):
    if inspected is None:
        inspected = json.loads(command_text(['docker', 'inspect', container]))[0]
    if not inspected['State']['Running']:
        raise ValueError('container stopped')
    return next((n['IPAddress'] for n in inspected['NetworkSettings']['Networks'].values() if n.get('IPAddress')), '127.0.0.1')


def parse_slots(slots):
    result = []
    for slot in slots:
        timings = slot.get('timings') or {}
        prompt = slot.get('prompt', '')
        if not isinstance(prompt, str):
            prompt = json.dumps(prompt, ensure_ascii=False)
        result.append(dict(id=slot.get('id'), is_processing=bool(slot.get('is_processing')),
                           n_ctx=slot.get('n_ctx'), n_decoded=slot.get('n_decoded', timings.get('predicted_n')),
                           tokens_per_second=timings.get('predicted_per_second', timings.get('tokens_per_second')),
                           prompt=prompt[-200:]))
    return result


def llm_reply():
    services = []
    for entry in ai_entries():
        probe = entry.get('probe')
        if probe not in ('llama', 'ollama'):
            continue
        row = dict(name=entry['name'], state='stopped')
        try:
            if probe == 'llama':
                host = container_ip(entry['container']) if entry.get('container') else '127.0.0.1'
                url = 'http://%s:%s' % (host, entry.get('port', 8080))
                props = http_json(url + '/props', 1.5)
                # /slots wakes a sleeping llama-server (loads the model onto the shared GPU); /props does not.
                if props.get('is_sleeping'):
                    row.update(props=props, slots=[], state='sleeping')
                else:
                    row.update(slots=parse_slots(http_json(url + '/slots', 1.5)), props=props, state='running')
            else:
                models = http_json(entry.get('url', 'http://127.0.0.1:11434').rstrip('/') + '/api/ps', 1.5).get('models', [])
                row.update(state='running', models=[{k: m.get(k) for k in ('name', 'size_vram', 'expires_at')} for m in models])
        except (OSError, ValueError, KeyError, IndexError) as exc:
            row['error'] = str(exc)[:200]
        services.append(row)
    return dict(services=services)


def hunyuan_reply():
    entry = next((e for e in ai_entries() if e['name'] == 'Hunyuan3D'), {})
    inputs = file_rows([entry['inputs']], IMAGE_EXT) if entry.get('inputs') else []
    outputs = file_rows([entry['outputs']], {'.glb'}) if entry.get('outputs') else []
    return dict(input=inputs[0] if inputs else None, output=outputs[0] if outputs else None,
                log=entry.get('log'), state='running' if entry.get('process') and process_pid(entry['process']) else 'stopped')


def runs_reply():
    rows = file_rows(console_config().get('run_logs', []))[:20]
    for row in rows:
        path = os.path.join(PROJECT, row['path'])
        try:
            with open(path, 'rb') as f:
                f.seek(max(0, row['size'] - 4096))
                lines = f.read(4096).decode('utf-8', 'replace').splitlines()
        except OSError:
            lines = []
        row.update(cmd=os.path.basename(path).split('-', 1)[0], time=row['mtime'],
                   running=time.time()-row['mtime'] < 5, last_line=lines[-1] if lines else '')
    return dict(runs=rows)


def _route_run_alive(name):
    if not isinstance(name, str) or not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]+', name):
        return False
    try:
        pid = int(name.rsplit('-', 1)[1])
        if pid <= 0:
            return False
        with open('/proc/%d/cmdline' % pid, 'rb') as f:
            return b'route_run' in f.read()
    except (OSError, ValueError):
        return False


def _run_times(run_id, report_path, live, status):
    """(started, ended) epoch seconds: started from the run id, ended from report.json's mtime once finished."""
    try:
        started = int(time.mktime(time.strptime('-'.join(run_id.split('-')[:2]), '%Y%m%d-%H%M%S')))
    except (AttributeError, ValueError, OverflowError):
        started = None
    ended = None
    if report_path and not live and status not in ('running', 'starting'):
        try:
            ended = int(os.path.getmtime(report_path))
        except (OSError, ValueError, OverflowError):
            ended = None
    return started, ended


def _route_project(session):
    if not isinstance(session, str) or not session:
        return PROJECT
    try:
        proj = session_project(session, fallback=False)
    except Exception:
        return PROJECT
    if not isinstance(proj, (str, os.PathLike)) or not proj:
        return PROJECT
    try:
        if os.path.isdir(proj) and (
            os.path.isdir(os.path.join(proj, '.claude', 'harness', 'state', 'route'))
            or os.path.isfile(os.path.join(proj, '.claude', 'harness', 'route_run.py'))
        ):
            return proj
    except (TypeError, ValueError, OSError):
        return PROJECT
    return PROJECT


def routeruns_reply(session=None):
    """Newest 30 route runs (read-only): one summary row per <runs>/<YYYYMMDD-HHMMSS-n>/report.json, nothing else is opened."""
    runs_dir = os.path.join(_route_project(session), '.claude', 'harness', 'state', 'route', 'runs')
    try:
        names = [n for n in os.listdir(runs_dir)
                 if re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]+', n) and os.path.isdir(os.path.join(runs_dir, n))]
    except OSError:
        return dict(runs=[])
    names.sort(key=lambda n: (n[:15], int(n[16:])), reverse=True)

    def S(v, n):
        return v[:n] if isinstance(v, str) else None

    def I(v):
        return v if isinstance(v, int) and not isinstance(v, bool) else 0

    rows = []
    for name in names[:30]:
        try:
            with open(os.path.join(runs_dir, name, 'report.json'), 'rb') as f:
                r = json.loads(f.read().decode('utf-8'))
        except (OSError, ValueError, RecursionError, MemoryError):
            r = None
        if not isinstance(r, dict):
            live = bool(_route_run_alive(name))
            started, ended = _run_times(name, None, live, 'starting' if live else 'unreadable')
            rows.append(dict(run=name, status='starting' if live else 'unreadable', live=live,
                             request=None, applied=None, lane=None, tag=None,
                             slices=0, attempts=0, tokens=0, error=None, started=started, ended=ended))
            continue
        status = S(r.get('status'), 300)
        if status == 'running':
            live = bool(_route_run_alive(name))
            if not live:
                status = 'stopped'
        else:
            live = False
        decision = r.get('decision') if isinstance(r.get('decision'), dict) else {}
        slices = r.get('slices') if isinstance(r.get('slices'), list) else None
        rep = r.get('report') if isinstance(r.get('report'), dict) else {}
        tbp = rep.get('tokens_by_provider')
        if isinstance(r.get('error'), str):
            error = S(r['error'], 200)
        else:
            errs = r.get('errors')
            error = S(next((e for e in errs if isinstance(e, str)), None), 200) if isinstance(errs, list) else None
        rows.append(dict(
            run=name, status=status, live=live, request=S(r.get('request'), 160),
            applied=r['applied'] if isinstance(r.get('applied'), bool) else None,
            lane=S(decision.get('lane'), 300), tag=S(decision.get('tag'), 300),
            slices=len(slices) if slices is not None else 0,
            attempts=sum(I(s.get('attempts')) for s in slices if isinstance(s, dict)) if slices is not None else 0,
            tokens=sum(I(v) for v in tbp.values()) if isinstance(tbp, dict) else 0,
            error=error))
        rows[-1]['started'], rows[-1]['ended'] = _run_times(
            name, os.path.join(runs_dir, name, 'report.json'), live, status)
    return dict(runs=rows)


ROUTERUN_EVENTS_WINDOW = 262144
ROUTERUN_EVENTS_LIMIT = 200


def routerun_reply(run, session=None):
    runs_dir = os.path.join(_route_project(session), '.claude', 'harness', 'state', 'route', 'runs')
    if not isinstance(run, str) or not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[0-9]+', run):
        raise ValueError('invalid route run id')
    run_dir = os.path.join(runs_dir, run)
    if not os.path.isdir(run_dir):
        raise ValueError('unknown route run')

    def S(v):
        return v[:300] if isinstance(v, str) else None

    def I(v):
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    def L(v):
        return v[:40] if isinstance(v, list) else []

    def D(v):
        return v if isinstance(v, dict) else {}

    def B(v):
        return v if isinstance(v, bool) else None

    def C(v):
        root = [None]
        pending = [(root, 0, v)]
        while pending:
            parent, key, value = pending.pop()
            if isinstance(value, list):
                items = L(value)
                cleaned = [None] * len(items)
                pending.extend((cleaned, i, item) for i, item in reversed(list(enumerate(items))))
            elif isinstance(value, dict):
                cleaned = {}
                pending.extend((cleaned, k, item) for k, item in reversed(value.items()))
            elif isinstance(value, (bool, int, float)):
                cleaned = value
            else:
                cleaned = S(value)
            parent[key] = cleaned
        return root[0]

    try:
        with open(os.path.join(run_dir, 'report.json'), encoding='utf-8') as f:
            r = json.load(f)
    except (OSError, ValueError, RecursionError, MemoryError):
        r = None
    parsed = isinstance(r, dict)
    if not parsed:
        live = bool(_route_run_alive(run))
        status = 'starting' if live else 'unreadable'
        r = {}
    else:
        status = S(r.get('status'))
        if status == 'running':
            live = bool(_route_run_alive(run))
            if not live:
                status = 'stopped'
        else:
            live = False

    try:
        evidence = sorted(name for name in os.listdir(run_dir)
                          if os.path.isfile(os.path.join(run_dir, name)))[:40]
    except OSError:
        evidence = []

    events = []
    try:
        events_path = os.path.join(run_dir, 'events.jsonl')
        if os.path.isfile(events_path):
            window = max(0, int(ROUTERUN_EVENTS_WINDOW))
            limit = max(0, int(ROUTERUN_EVENTS_LIMIT))
            with open(events_path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                start = max(0, size - window)
                if start > 0:
                    f.seek(start - 1)
                    at_boundary = f.read(1) == b'\n'
                    data = f.read(window)
                    if not at_boundary:
                        data = data.partition(b'\n')[2]
                else:
                    f.seek(0)
                    data = f.read(window)
            for raw_line in data.split(b'\n'):
                line = raw_line.decode('utf-8', 'replace')
                if line.endswith('\r'):
                    line = line[:-1]
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError, MemoryError):
                    continue
                if not isinstance(rec, dict):
                    continue
                ev = {}
                for k in [k for k in rec if isinstance(k, str)][:40]:
                    value = rec[k]
                    if k == 'ts':
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            ev[k] = value
                    elif isinstance(value, bool):
                        ev[k] = B(value)
                    elif isinstance(value, int):
                        ev[k] = I(value)
                    elif isinstance(value, str):
                        ev[k] = S(value)
                    elif isinstance(value, list):
                        ev[k] = C(L(value))
                    elif isinstance(value, dict):
                        ev[k] = C(dict(list(D(value).items())[:40]))
                    else:
                        ev[k] = C(value)
                events.append(ev)
            events = events[-limit:] if limit else []
    except Exception:
        events = []

    raw_picks = r.get('picks')
    if isinstance(raw_picks, dict):
        picks = C(dict(list(raw_picks.items())[:20]))
        try:
            if isinstance(picks, dict) and json_size(picks) > 8192:
                picks = cap_reply(picks, 8192, [k for k in ('applied', 'dropped') if isinstance(picks.get(k), list)])
                picks.pop('truncated', None)
                picks.pop('truncated_rows', None)
                picks.pop('truncated_strings', None)
        except (UnicodeError, RecursionError):
            pass
    else:
        picks = None

    rep = D(r.get('report'))
    decision = D(r.get('decision'))
    obj = dict(
        run=run, status=status, live=live, request_text=S(r.get('request')), applied=B(r.get('applied')),
        error=S(r.get('error')) or S(next((e for e in L(r.get('errors')) if isinstance(e, str)), None)),
        decision=dict(lane=S(decision.get('lane')), tag=S(decision.get('tag')),
                      needs_plan=B(decision.get('needs_plan')), why=S(decision.get('why'))),
        plan_slices=[dict(id=S(p.get('id')), goal=S(p.get('goal')),
                          files_owned=[S(x) for x in L(p.get('files_owned'))],
                          depends_on=[S(x) for x in L(p.get('depends_on'))])
                     for p in L(D(r.get('plan')).get('slices')) if isinstance(p, dict)],
        slices=[dict(id=S(s.get('slice_id')) or S(s.get('id')), status=S(s.get('status')),
                     attempts=I(s.get('attempts')), models=[S(x) for x in L(s.get('models'))],
                     author=S(s.get('author')), judge=S(s.get('judge')), tests_status=S(s.get('tests_status')),
                     defects=[S(x) for x in L(s.get('defects'))], action=S(s.get('action')),
                     fallback=C(s.get('fallback')))
                for s in L(r.get('slices')) if isinstance(s, dict)],
        calls=[dict(agent=S(c.get('agent')), provider=S(c.get('provider')), model=S(c.get('model')),
                    effort=S(c.get('effort')), tokens=I(c.get('tokens')), fresh=I(c.get('fresh')),
                    cached=I(c.get('cached')), out=I(c.get('out')), error=S(c.get('error')))
               for c in L(rep.get('calls')) if isinstance(c, dict)],
        verdicts=[dict(slice=S(v.get('slice')), attempt=I(v.get('attempt')),
                       verdict=S(v.get('verdict')), judge=S(v.get('judge')))
                  for v in L(rep.get('verdicts')) if isinstance(v, dict)],
        tokens_by_provider={k: v for k, v in D(rep.get('tokens_by_provider')).items() if I(v) is not None},
        fallback=C(r.get('fallback')), picks=picks, evidence=evidence, events=events)
    obj['started'], obj['ended'] = _run_times(
        run, os.path.join(run_dir, 'report.json') if parsed else None, live, status)

    try:
        obj = cap_reply(obj, 48*1024, [])
    except (UnicodeError, RecursionError):
        pass  # The cap's JSON encoder can reject surrogate strings or deep nesting.
    # Keep the feed's fixed key set after capping strings.
    obj.pop('truncated', None)
    obj.pop('truncated_strings', None)
    return obj


def _pick_cli(args, stdin=None, *, project=None):
    proj = PROJECT if project is None else project
    script = os.path.join(proj, '.claude', 'harness', 'route_run.py')
    argv = [sys.executable, script, 'pick', *args]
    try:
        proc = subprocess.run(argv, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=10, cwd=proj)
    except subprocess.TimeoutExpired:
        return 124, 'route pick timed out'
    except OSError as exc:
        return 1, str(exc)
    out = proc.stdout if (proc.returncode == 0 or (proc.stdout or '').strip()) else (proc.stderr or proc.stdout)
    return proc.returncode, out


_DEFAULT_PICK_CLI = _pick_cli


def _pick_err(reason):
    text = str(reason or 'pick failed').strip()
    return {'type': 'error', 'reason': (text or 'pick failed')[:300]}


def _valid_pick_row(row):
    if row is None:
        return True
    if not isinstance(row, str) or len(row) > 32 or row.startswith('-'):
        return False
    return not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in row)


def routepick_reply(row=None, run=_pick_cli, session=None):
    if not _valid_pick_row(row):
        return _pick_err('invalid row')
    if run is _DEFAULT_PICK_CLI:
        runner = functools.partial(_pick_cli, project=_route_project(session)) if _pick_cli is _DEFAULT_PICK_CLI else _pick_cli
    else:
        runner = run
    code, out = runner(['options', '--row', row] if row else ['options'])
    if code != 0:
        return _pick_err(out or ('pick options failed (%s)' % code))
    try:
        options = json.loads(out)
    except (ValueError, TypeError):
        return _pick_err('invalid pick options')
    if not isinstance(options, dict):
        return _pick_err('invalid pick options')
    code, out = runner(['show'])
    if code != 0:
        return _pick_err(out or ('pick show failed (%s)' % code))
    try:
        pending = json.loads(out)
    except (ValueError, TypeError):
        return _pick_err('invalid pick state')
    if pending is not None and not isinstance(pending, dict):
        return _pick_err('invalid pick state')
    return dict(options=options, pending=pending)


def routepickset_reply(msg, run=_pick_cli, session=None):
    if not isinstance(msg, dict):
        return _pick_err('invalid pick message')
    row = msg.get('row')
    if not _valid_pick_row(row):
        return _pick_err('invalid row')
    steps = msg.get('steps')
    if not isinstance(steps, dict):
        return _pick_err('steps must be an object')
    typed = msg.get('typed', '')
    if not isinstance(typed, str) or len(typed) > 16:
        return _pick_err('invalid typed phrase')
    payload = {'row': row, 'steps': steps, 'typed': typed}
    try:
        body = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError):
        return _pick_err('invalid pick payload')
    if len(body.encode('utf-8')) >= 4096:
        return _pick_err('pick payload too large')
    if run is _DEFAULT_PICK_CLI:
        runner = functools.partial(_pick_cli, project=_route_project(session)) if _pick_cli is _DEFAULT_PICK_CLI else _pick_cli
    else:
        runner = run
    code, out = runner(['set'], body)
    if code != 0:
        return _pick_err(out or ('pick set failed (%s)' % code))
    try:
        pending = json.loads(out)
    except (ValueError, TypeError):
        return _pick_err('invalid pick reply')
    if not isinstance(pending, dict):
        return _pick_err('invalid pick reply')
    return dict(ok=True, pending=pending)


def routepickclear_reply(run=_pick_cli, session=None):
    if run is _DEFAULT_PICK_CLI:
        runner = functools.partial(_pick_cli, project=_route_project(session)) if _pick_cli is _DEFAULT_PICK_CLI else _pick_cli
    else:
        runner = run
    code, out = runner(['clear'])
    if code != 0:
        return _pick_err(out or ('pick clear failed (%s)' % code))
    if (out or '').strip():
        try:
            data = json.loads(out)
        except (ValueError, TypeError):
            return _pick_err('invalid pick reply')
        if not isinstance(data, dict) or data.get('ok') is False:
            return _pick_err('pick clear failed')
    return dict(ok=True)


def _colab_cli(args, *, project=None):
    proj = PROJECT if project is None else project
    script = os.path.join(proj, '.claude', 'harness', 'colab.py')
    if not os.path.isfile(script):
        return 2, ''
    argv = [sys.executable, script, *args, '--json']
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=10, cwd=proj)
    except subprocess.TimeoutExpired:
        return 124, ''
    except OSError:
        return 1, ''
    return proc.returncode, proc.stdout


def _tickets_cli(args, *, project=None):
    proj = PROJECT if project is None else project
    script = os.path.join(proj, '.claude', 'harness', 'ticket_cli.py')
    if not os.path.isfile(script):
        return 2, ''
    argv = [sys.executable, script, *args, '--json']
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=10, cwd=proj)
    except subprocess.TimeoutExpired:
        return 124, ''
    except OSError:
        return 1, ''
    return proc.returncode, proc.stdout


def _colab_json(args, *, project=None):
    code, out = _colab_cli(args, project=project)
    if code == 2:  # The CLI uses 2 for a missing binary or sign-in.
        return dict(available=False)
    try:
        result = json.loads(out)
    except (ValueError, TypeError):
        result = None
    if isinstance(result, dict):
        if result.get('available') is False:
            return dict(available=False)
        if isinstance(result.get('error'), str):
            return dict(type='error', reason=result['error'])
        if code == 0:
            return result
    if code == 0 and args[0] == 'stop':  # The supervisor may return only an exit status.
        return dict(ok=True)
    return dict(type='error', reason='Colab command failed' if code else 'invalid Colab reply')


def colab_limits(*, project=None):
    status = _colab_json(['status'], project=project)
    return status if status.get('available') is True else dict(available=False)


_COLAB_ACTIONS = {'colabapprove': 'allow', 'colabdeny': 'deny', 'colabstop': 'stop', 'colabresume': 'resume'}


def colab_reply(kind, message):
    session = message.get('session')
    project = session_project(session, fallback=False) if session else PROJECT
    if project is None:
        return dict(available=False)
    if kind == 'colab':
        status = colab_limits(project=project)
        if not status['available']:
            return status
        jobs = _colab_json(['jobs'], project=project)
        return dict(status, jobs=jobs['jobs']) if 'jobs' in jobs else jobs
    command = _COLAB_ACTIONS[kind]
    args = [command]
    if command != 'resume':
        job_id = message.get('job', message.get('job_id'))
        if not isinstance(job_id, str) or not re.fullmatch(r'cj-[0-9a-f]{8}', job_id):
            return dict(type='error', reason='invalid job id')
        args.append(job_id)
    result = _colab_json(args, project=project)
    # Job IDs live in the job object so the frame can keep its request ID.
    return dict(job=result) if 'id' in result else result


def tickets_reply(kind, message):
    if kind == 'ticket':
        ticket_id = message.get('id')
        if not isinstance(ticket_id, str) or not re.fullmatch(r'T-\d{4,}', ticket_id):
            return dict(available=False, error='bad id')
        args, field, shape = ['show', ticket_id], 'ticket', dict
    else:
        args, field, shape = ['list'], 'tickets', list
        for key in ('status', 'project', 'kind'):
            value = message.get(key)
            if key == 'kind' and value in ('tickets', 'ticket'):  # The dispatch kind is not a filter.
                continue
            if isinstance(value, str) and value:
                args += ['--' + key, value]
    try:
        code, out = _tickets_cli(args)
        result = json.loads(out) if code == 0 else None
    except ValueError:  # Invalid JSON or undecodable output.
        result = None
    if not isinstance(result, shape):
        return dict(available=False)
    return {'available': True, field: result}


def valid_codex_id(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r'cx-[0-9]+', job_id):
        raise ValueError('invalid job id')
    return job_id


def codex_log_path(job_id, filename='events.jsonl'):
    root = os.path.realpath(os.path.join(HARNESS_DIR, 'state', 'codex', 'jobs'))
    path = os.path.realpath(os.path.join(root, valid_codex_id(job_id), filename))
    if os.path.commonpath([root, path]) != root:
        raise ValueError('invalid job log path')
    return path


def cp_entries(path, limit=200):
    """Every '## CP<n>' header of a RESUME file, newest first: n, title, time (epoch; the newest falls back to the file mtime)."""
    try:
        with open(path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - (2 << 20)))
            data = f.read()
            mtime = os.fstat(f.fileno()).st_mtime
    except OSError:
        return []
    out = []
    for m in CP_HEADER.finditer(data):
        title = m.group(0)[3:].decode('utf-8', 'replace').strip()
        when = None
        t = CP_TIME.search(title)
        if t:
            try:
                when = time.mktime(time.strptime(t.group(1) + ' ' + t.group(2), '%Y-%m-%d %H:%M'))
            except ValueError:
                when = None
        out.append(dict(n=int(re.match(r'CP(\d+)', title).group(1)), title=title[:160], time=when))
    out.reverse()
    if out and out[0]['time'] is None:
        out[0]['time'] = mtime
    return out[:limit]


PROJECT_INFO_CACHE = {}


def project_info(root):
    """Context ceiling in tokens (config ceiling x window) and newest checkpoint time of a project; cached on file stats."""
    cfg = os.path.join(root, '.claude', 'harness', 'config.json')
    try:
        with open(cfg) as f:
            c = json.load(f)
        window, ceiling, resume = c.get('window'), c.get('ceiling'), c.get('resume')
    except (OSError, ValueError, AttributeError):
        return dict(ceiling=None, cp_time=None, resume=None)
    tokens = None
    if isinstance(ceiling, (int, float)) and not isinstance(ceiling, bool) and ceiling > 0:
        tokens = int(ceiling) if ceiling > 1 else (int(ceiling * window) if isinstance(window, (int, float)) and window > 0 else None)
    if isinstance(resume, str) and resume and not os.path.isabs(resume):
        resume = os.path.join(root, resume)
    cp_time = None
    if isinstance(resume, str) and resume:
        try:
            st = os.stat(resume)
            sig = (resume, st.st_size, st.st_mtime_ns)
            cached = PROJECT_INFO_CACHE.get(root)
            if cached and cached[0] == sig:
                cp_time = cached[1]
            else:
                entries = cp_entries(resume, 1)
                cp_time = entries[0]['time'] if entries else None
                PROJECT_INFO_CACHE[root] = (sig, cp_time)
        except OSError:
            pass
    return dict(ceiling=tokens, cp_time=cp_time, resume=resume if isinstance(resume, str) else None)


def transcript_tool_line(path):
    """'Tool: argument' of the newest tool_use in the last 64 KiB of a transcript, or ''."""
    try:
        with open(path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - 65536))
            lines = f.read().splitlines()
    except OSError:
        return ''
    for raw in reversed(lines):
        try:
            rec = json.loads(raw)
            blocks = rec['message']['content']
        except (ValueError, KeyError, TypeError):
            continue
        if rec.get('type') != 'assistant' or not isinstance(blocks, list):
            continue
        for block in reversed(blocks):
            if isinstance(block, dict) and block.get('type') == 'tool_use':
                args = block.get('input') if isinstance(block.get('input'), dict) else {}
                detail = next((str(args[k]) for k in ('command', 'file_path', 'pattern', 'description', 'prompt', 'query', 'url') if args.get(k)), '')
                return ('%s: %s' % (block.get('name', '?'), detail.replace('\n', ' ')))[:120]
    return ''


def agenttree_reply():
    """Newest run of main and of each subagent role with its latest tool line, plus the running Codex jobs."""
    agents = []
    try:
        rows, mains = agent_index()
    except OSError:
        rows, mains = [], []
    picks = []
    if mains:
        stamp, path, _ = max(mains)
        picks.append(('main', stamp, path, ''))
    for role in AGENT_ROLES:
        found = [(stamp, path, desc) for stamp, path, desc, r in rows if r == role and os.path.isfile(path)]
        if found:
            stamp, path, desc = max(found)
            picks.append((role, stamp, path, desc))
    for role, stamp, path, desc in picks:
        try:
            updated = os.stat(path).st_mtime
        except OSError:
            continue
        agents.append(dict(role=role, desc=str(desc or '')[:120], started=stamp / 1e9 if role != 'main' else updated,
                           updated=updated, tool=transcript_tool_line(path)))
    codex = [r for r in codexqueue_reply()['rows'] if r.get('state') == 'RUNNING']
    return dict(agents=agents, codex=codex)


def codex_columns(rows):
    """Kanban columns of Codex queue rows: queued (QUEUED, READY), running, done (everything else)."""
    out = dict(queued=[], running=[], done=[])
    for r in rows:
        out['running' if r.get('state') == 'RUNNING' else 'queued' if r.get('state') in ('QUEUED', 'READY') else 'done'].append(r)
    return out


def codex_event_progress(job_id):
    """(finished items, last agent text) from the tail of a job's events.jsonl."""
    try:
        with open(codex_log_path(job_id), 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - (1 << 20)))
            lines = f.read().splitlines()
    except (OSError, ValueError):
        return None, ''
    done, last = 0, ''
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get('type') == 'item.completed':
            done += 1
            item = rec.get('item')
            if isinstance(item, dict):
                last = str(item.get('text') or item.get('command') or item.get('type') or '')[:80]
    return done, last


def _lease_status(name):
    """Run <HARNESS_DIR>/<name> status --json; return (dict or None, error str or None)."""
    path = os.path.join(HARNESS_DIR, name)
    try:
        if not os.path.isfile(path):
            return None, '%s: missing' % name
        proc = subprocess.run([sys.executable, path, 'status', '--json'], capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return None, '%s: exit %d' % (name, proc.returncode)
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            return None, '%s: bad json' % name
        return data, None
    except subprocess.TimeoutExpired:
        return None, '%s: timeout' % name
    except ValueError:
        return None, '%s: bad json' % name
    except Exception as e:
        return None, ('%s: %s' % (name, e))[:200]


def jobqueue_reply():
    errors = []
    gpu, err = _lease_status('gpu_lease.py')
    if err:
        errors.append(err)
    cpu, err = _lease_status('cpu_lease.py')
    if err:
        errors.append(err)
    for data, keys in ((gpu, ('last_watchdog_stop',)), (cpu, ('last_warning', 'last_forced_grant'))):
        if data is None:
            continue
        for key in keys:
            if isinstance(data.get(key), str):
                data[key] = data[key][:300]
    return {'gpu': gpu, 'cpu': cpu, 'errors': errors}


def codexqueue_reply():
    try:
        with open(os.path.join(HARNESS_DIR, 'state', 'codex', 'queue.json')) as f:
            queue = json.load(f)
        tasks = queue['tasks']
        if not isinstance(tasks, dict):
            raise ValueError('invalid tasks')
        rows = []
        skipped = 0
        for jid, task in tasks.items():
            # One malformed entry must not blank the whole panel.
            if not isinstance(jid, str) or not re.fullmatch(r'cx-[0-9]+', jid) or not isinstance(task, dict) or not isinstance(task.get('state'), str):
                skipped += 1
                continue
            state = task['state']
            row = dict(id=jid, state=state, mode=task.get('mode', ''),
                       title=str(task.get('title', ''))[:120], secs=task.get('secs'),
                       created=task.get('created', 0) or 0)
            if state == 'RUNNING':
                try:
                    row['elapsed'] = max(0, int(time.time() - float(task['started'])))
                except (KeyError, TypeError, ValueError):
                    row['elapsed'] = None
                row['events'], row['last'] = codex_event_progress(jid)
                row['alive'] = False
                pid = task.get('pid')
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    try:
                        os.kill(pid, 0)
                        row['alive'] = True
                    except PermissionError:
                        row['alive'] = True
                    except (OSError, OverflowError):
                        pass
            patch = codex_log_path(jid, 'changes.patch')
            try:
                row['has_patch'] = os.path.getsize(patch) > 0
            except OSError:
                row['has_patch'] = False
            rows.append(row)
        rank = {'RUNNING': 0, 'READY': 1, 'QUEUED': 1, 'WAITING_FOR_REVIEW': 2}
        active = [r for r in rows if r['state'] in rank]
        other = sorted((r for r in rows if r['state'] not in rank),
                       key=lambda r: (float(r['created']), int(r['id'][3:])), reverse=True)[:10]
        active.sort(key=lambda r: (rank[r['state']], -int(r['id'][3:])))
        shown = active + other
        return dict(rows=shown, columns=codex_columns(shown), limit=codex_live_limit(queue.get('limit'), rows), error='%d malformed entries skipped' % skipped if skipped else '')
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        return dict(rows=[], limit=None, error=str(e))


def codex_job(job_id=None):
    if job_id is not None:
        valid_codex_id(job_id)
    try:
        with open(os.path.join(HARNESS_DIR, 'state', 'codex', 'queue.json')) as f:
            jobs = json.load(f).get('tasks', {})
    except (OSError, ValueError):
        return None
    if job_id:
        return dict(jobs[job_id], id=job_id) if job_id in jobs else None
    for state in ('RUNNING', 'WAITING_FOR_REVIEW'):
        candidates = [dict(t, id=k) for k, t in jobs.items() if t.get('state') == state]
        if candidates:
            return max(candidates, key=lambda t: t['id'])
    return None


def codexdiff_reply(job_id=None, file=None, activity=False):
    job = codex_job(job_id)
    if not job:
        return dict(job=None, files=[], stat='', diff='')
    jid = job['id']
    if not re.fullmatch(r'cx-[0-9]+', jid):
        raise ValueError('invalid job id')
    root = os.path.realpath(os.path.join(HARNESS_DIR, 'state', 'codex', 'wt'))
    work = os.path.realpath(os.path.join(root, jid))
    if os.path.commonpath([root, work]) != root:
        raise ValueError('invalid worktree')
    result = dict(job=jid, state=job.get('state'))
    if not activity and not os.path.isdir(work):
        try:
            with open(codex_log_path(jid, 'changes.patch'), 'rb') as f:
                patch = f.read(256*1024+1)
            return dict(result, files=[], stat='Saved changes.patch',
                        diff=patch[:256*1024].decode('utf-8', 'replace'), file=None,
                        truncated=len(patch)>256*1024)
        except OSError:
            return dict(result, files=[], stat='Worktree not available yet', diff='', file=None, truncated=False)
    if activity:
        stamps = []
        for file in DIFF_FILES.get(jid, []):
            try:
                st = os.stat(os.path.join(work, file))
                stamps.append((file, st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append((file, None, None))
        return dict(result, files=stamps)
    def git(*args, cap=256*1024):
        # A temporary spool bounds memory even for a huge diff; timeout bounds the probe.
        import tempfile
        with tempfile.TemporaryFile() as out:
            subprocess.run(['git', '--no-pager', '--literal-pathspecs', '-C', work, '-c', 'core.quotePath=false', *args],
                           stdout=out, stderr=subprocess.DEVNULL, timeout=4, check=True)
            out.seek(0)
            data = out.read(cap+1)
        return data[:cap].decode('utf-8', 'replace'), len(data)>cap
    stat, _ = git('diff', 'HEAD', '--no-ext-diff', '--no-textconv', '--stat')
    names, _ = git('diff', 'HEAD', '--no-ext-diff', '--no-textconv', '--name-only', '-z')
    files = [f for f in names.split('\0') if f]
    DIFF_FILES[jid] = files
    if file and file not in files:
        file = None  # The automatic job or its changed-file set may have moved on.
    diff, truncated = git('diff', 'HEAD', '--no-ext-diff', '--no-textconv', '--', file) if file else ('', False)
    return dict(result, files=files, stat=stat, file=file, diff=diff, truncated=truncated)


LASTDECISION_CACHE = {}
CP_HEADER = re.compile(rb'(?m)^## CP\d+[^\n]*')
CP_TIME = re.compile(r'\((\d{4}-\d\d-\d\d) (\d\d:\d\d)\)')


_review_spec = importlib.util.spec_from_file_location(
    'console_review_store', os.path.join(os.path.dirname(__file__), 'review_store.py'))
_review_module = importlib.util.module_from_spec(_review_spec)
_review_spec.loader.exec_module(_review_module)
_REVIEW_STORES = {}
_REVIEW_LOCK = threading.Lock()


def review_reply(message):
    try:
        session = message.get('session')
        if not isinstance(session, str) or not session:
            return {'error': 'unknown session'}
        project = session_project(session, fallback=False)
        if not project:
            return {'error': 'unknown session'}
        project = os.path.realpath(project)
        config_path = os.path.join(project, '.claude/harness/config.json')
        with _REVIEW_LOCK:
            config_stat = os.stat(config_path)
            stamp = (config_stat.st_mtime_ns, config_stat.st_size)
            cached = _REVIEW_STORES.get(project)
            if cached is None or cached[0] != stamp:
                with open(config_path, encoding='utf-8') as stream:
                    config = json.load(stream)
                cached = (stamp, _review_module.ReviewStore(project, config))
                _REVIEW_STORES[project] = cached
            store = cached[1]
        kind = message['type']
        if kind in ('review_images', 'review_queue'):
            result = {'images': store.images()} if kind == 'review_images' else {'assets': store.queue()}
            if not any(store.roots.values()) and not store.reports:
                result['setup'] = ('Configure review.roots per kind (image, audio, text) and '
                                   'review.reports_json in .claude/harness/config.json.')
            return result
        if kind == 'review_completed':
            return {'assets': store.completed()}
        if kind == 'review_approve':
            return {'approval': store.approve(message['asset'], message['sha256'])}
        if kind == 'review_reopen':
            store.reopen(message['asset'])
            return {'ok': True}
        if kind == 'review_asset':
            data, mime, asset_kind = store.read_asset(message['path'])
            digest = hashlib.sha256(data).hexdigest()
            if digest != message['sha256']:
                return {'error': 'stale'}
            return dict(path=message['path'], kind=asset_kind, mime=mime, sha256=digest,
                        data_b64=base64.b64encode(data).decode('ascii'))
        if kind == 'review_image':
            data, mime = store.read_image(message['path'])
            digest = hashlib.sha256(data).hexdigest()
            if digest != message['sha256']:
                return {'error': 'stale'}
            return dict(path=message['path'], mime=mime, sha256=digest,
                        data_b64=base64.b64encode(data).decode('ascii'))
        if kind == 'review_comments':
            return {'comments': store.comments(message.get('asset'), image=message.get('image'))}
        if kind == 'review_save':
            return {'record': store.save(message['record'])}
        if kind == 'review_status':
            return {'record': store.set_status(message['id'], message['status'])}
        return {'error': 'unknown review kind'}
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError):
        return {'error': 'invalid review request'}


def session_project(session, fallback=True):
    """Project root of a tmux session: the nearest parent of its pane directory holding .claude/harness/config.json."""
    try:
        target = session if not session or session.startswith(('$', '%', '=')) else '=' + session + ':'
        path = os.fsdecode(tmux('display-message', '-p', '-t', target, '#{pane_current_path}')).rstrip('\n') if session else ''
    except (ValueError, OSError, subprocess.TimeoutExpired):
        path = ''
    path = os.path.abspath(path) if path else ''
    while path and path != os.path.dirname(path):
        if os.path.isfile(os.path.join(path, '.claude', 'harness', 'config.json')):
            return path
        path = os.path.dirname(path)
    return PROJECT if fallback else None


_last_recorded_sessions = None  # last list written to (or read from) OPEN_SESSIONS_FILE; None = not loaded yet


def read_open_sessions():
    """The recorded open-session list, or [] when the file is missing, unreadable or not a list."""
    try:
        with open(OPEN_SESSIONS_FILE, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def record_open_sessions(names):
    """Remember which harness tmux sessions are open so a later backend start can reopen them.
    Never writes an empty list and never raises."""
    global _last_recorded_sessions
    try:
        if not names:
            return
        entries = []
        for name in names:
            project = session_project(name, fallback=False)
            if project and os.path.isfile(os.path.join(project, '.claude', 'harness', 'config.json')):
                entries.append({'name': name, 'project': project})
        if not entries:
            return
        entries.sort(key=lambda e: e['name'])
        if _last_recorded_sessions is None:
            _last_recorded_sessions = read_open_sessions()
        if entries == _last_recorded_sessions:
            return
        directory = os.path.dirname(OPEN_SESSIONS_FILE)
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix='.console_open_sessions.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(entries, f, indent=2)
                f.write('\n')
            os.replace(tmp, OPEN_SESSIONS_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _last_recorded_sessions = entries
        redraw_log('open sessions recorded: %d' % len(entries))
    except Exception as exc:
        redraw_log('open sessions record failed: %s' % str(exc)[:200])


SHELL_NAMES = ('sh', 'bash', 'zsh', 'fish', 'dash', 'ksh')
# Sleep and clock used while waiting for a pane shell; tests replace them so nothing waits.
restore_sleep = time.sleep
restore_clock = time.monotonic
_restore_lock = threading.Lock()
_restore_thread = None


def restore_sessions_enabled(project_cfg):
    """console.restore_sessions of the project config; True unless it is explicitly false."""
    try:
        return project_cfg['console']['restore_sessions'] is not False
    except (KeyError, TypeError):
        return True


def _restore_done_file():
    return os.path.join(os.path.dirname(OPEN_SESSIONS_FILE), 'console_restore_done')


def tmux_server_pid():
    """PID string of the running tmux server, or None when no server is running or pid is unavailable."""
    try:
        pid = os.fsdecode(tmux('display-message', '-p', '#{pid}')).strip()
    except Exception:
        return None
    return pid if pid.isdigit() else None


def restore_needed():
    """True unless a restore has already completed for the current tmux server."""
    try:
        with open(_restore_done_file(), encoding='utf-8') as f:
            done_pid = f.read().strip()
    except OSError:
        return True
    if not done_pid:
        return True
    current_pid = tmux_server_pid()
    if current_pid is None:
        return True
    return current_pid != done_pid


def _mark_restore_done():
    pid = tmux_server_pid()
    if not pid:
        return
    path = _restore_done_file()
    try:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix='.console_restore_done.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(pid + '\n')
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        redraw_log('restore done marker failed: %s' % str(exc)[:200])


def live_session_names():
    """Names of the live tmux sessions, or [] when tmux cannot list them."""
    try:
        lines = tmux('list-sessions', '-F', '#{session_id} #{q:session_name}').decode().splitlines()
    except Exception:
        return []
    names = []
    for line in lines:
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) >= 2:
            names.append(parts[1])
    return names


def tmux_has_session(name):
    try:
        tmux('has-session', '-t', '=' + name)
        return True
    except Exception:
        return False


def wait_pane_shell(name, timeout=10.0, interval=0.2):
    """True once the session's pane runs a shell (so typed keys reach a prompt), False when the timeout expires."""
    target = name if name.startswith(('%', '=')) else '=' + name + ':'
    deadline = restore_clock() + timeout
    while True:
        try:
            current = os.fsdecode(tmux('display-message', '-p', '-t', target, '#{pane_current_command}')).strip().lstrip('-')
        except Exception:
            current = ''
        if current in SHELL_NAMES:
            return True
        if restore_clock() >= deadline:
            return False
        restore_sleep(interval)


# Shared with restore: serialize name/path checks and tmux creation.
_project_launch_lock = threading.RLock()


def launch_project(name, path):
    """Start a missing project, returning False if it already runs or its shell is not ready."""
    with _project_launch_lock:
        if tmux_has_session(name):
            return False
        for live in live_session_names():
            project = session_project(live, fallback=False)
            if project and os.path.realpath(project) == os.path.realpath(path):
                return False
        config_dir = claude_config_dir()
        tmux('new-session', '-d', '-s', name, '-c', path,
             *(('-e', 'CLAUDE_CONFIG_DIR=' + config_dir) if config_dir else ()))
        if not wait_pane_shell(name):
            return False
        tmux('send-keys', '-t', '=' + name + ':', './hx start', 'Enter')
        return True


def screen_kind(screen):
    text = screen.lower()
    if 'trust this folder' in text or 'quick safety check' in text:
        return 'trust'
    if any(word in text for word in ('sign in', 'sign-in', 'log in', 'login')):
        return 'login'
    return None


def claude_screen_kind(session):
    return screen_kind(os.fsdecode(tmux('capture-pane', '-p', '-t', '=' + session + ':0.0', '-S', '-35')))


def claude_config_dir():
    """The Claude config dir of the console's own account, or None for the default ~/.claude.

    The backend's environment and tmux's global one usually lack CLAUDE_CONFIG_DIR (an alias sets it per
    shell), so fall back to where the host project's Claude session keeps its transcript. Without this a
    project launched from the console ran Claude on ~/.claude: another login, settings and renderer
    (2026-11-23: fullscreen mode, no scrollback in the console)."""
    directory = os.environ.get('CLAUDE_CONFIG_DIR')
    if directory is None:
        try:
            value = os.fsdecode(tmux('show-environment', '-g', 'CLAUDE_CONFIG_DIR')).strip()
        except (ValueError, OSError, subprocess.SubprocessError):
            value = ''
        if value.startswith('CLAUDE_CONFIG_DIR='):
            directory = value.split('=', 1)[1]
    if directory is None:
        try:
            with open(os.path.join(HARNESS_DIR, 'state', 'session')) as f:
                sid = f.read().strip()
        except OSError:
            sid = ''
        if re.fullmatch(r'[0-9A-Za-z-]+', sid):
            hits = sorted(glob.glob(os.path.join(os.path.expanduser('~'), '.claude*', 'projects', '*', sid + '.jsonl')))
            if hits:
                directory = hits[0].split(os.sep + 'projects' + os.sep)[0]
    if directory and os.path.realpath(directory) == os.path.realpath(os.path.expanduser('~/.claude')):
        return None
    return directory or None


def claude_config_path():
    directory = claude_config_dir()
    return os.path.join(directory, '.claude.json') if directory else os.path.expanduser('~/.claude.json')


def accept_folder_trust(config_path, project_path):
    """Best effort atomic update; abandon malformed/missing config and retry concurrent writes."""
    for _ in range(3):
        temporary = None
        try:
            with open(config_path) as source:
                before = os.fstat(source.fileno())
                config = json.load(source)
            projects = config.setdefault('projects', {})
            project = projects.setdefault(os.path.realpath(project_path), {})
            project['hasTrustDialogAccepted'] = True
            with tempfile.NamedTemporaryFile(mode='w', dir=os.path.dirname(config_path),
                                             prefix='.claude-trust-', delete=False) as output:
                temporary = output.name
                os.chmod(temporary, stat.S_IMODE(before.st_mode))
                json.dump(config, output)
                output.flush()
                os.fsync(output.fileno())
            after = os.stat(config_path)
            if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
                continue
            os.replace(temporary, config_path)
            temporary = None
            return True
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        finally:
            if temporary is not None:
                os.unlink(temporary)
    return False


# An empty prompt line, or one holding only the 'Try "..."' hint a fresh session shows.
CLAUDE_IDLE_PROMPT = r'(?m)^\s*[❯>](?:\s*|\s+Try "[^\n]*)$'


def claude_ready(session):
    """Fail closed on onboarding and approval screens; inspect the main window's first pane."""
    target = '=' + session + ':0.0'
    command = os.fsdecode(tmux('display-message', '-p', '-t', target,
                               '#{pane_current_command}')).strip().lower()
    screen = os.fsdecode(tmux('capture-pane', '-p', '-t', target, '-S', '-35'))
    if any(word in screen.lower() for word in
           # Not 'permission'/'allow': the status line reads 'bypass permissions on' on a ready prompt.
           ('trust', 'quick safety check', 'do you want to', 'sign in', 'log in', 'login', 'yes, proceed')):
        return False
    return command in ('claude', 'node') and bool(re.search(CLAUDE_IDLE_PROMPT, screen))


def project_installer():
    source = os.environ.get('HARNESS_SOURCE')
    if not source:
        try:
            with open(os.path.join(HARNESS_DIR, 'config.json')) as f:
                source = json.load(f).get('source')
        except (OSError, ValueError):
            pass
    if not source:
        source = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    installer = os.path.join(source, 'install.py')
    if not os.path.isfile(installer):
        raise ValueError('harness installer unavailable')
    return installer


def redact_tail(stderr):
    """Last non-empty stderr line, credentials in URLs masked, at most 200 characters; '' when none."""
    if not isinstance(stderr, (bytes, str)):
        return ''
    text = os.fsdecode(stderr) if isinstance(stderr, bytes) else stderr
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ''
    line = re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@', r'\1***@', lines[-1])
    line = re.sub(r'(?i)(token|password|passwd|secret)[=:]\S+', r'\1=***', line)
    return ': ' + line[:200]


def import_target(raw, home, roots, source):
    """Validate and canonicalize an external folder path for import mode."""
    if not isinstance(raw, str):
        raise ValueError('path must be a string')
    if not raw:
        raise ValueError('path is empty')
    if '\x00' in raw:
        raise ValueError('path contains NUL')
    home_real = os.path.realpath(home)
    drive = re.fullmatch(r'([A-Za-z]):(?:[\\/](.*))?', raw)
    if drive:
        tail = (drive.group(2) or '').replace('\\', '/')
        candidate = '/mnt/' + drive.group(1).lower() + ('/' + tail if tail else '')
    elif raw == '~' or raw.startswith('~/'):
        candidate = home_real + raw[1:]
    else:
        candidate = raw
    if not candidate.startswith('/'):
        raise ValueError('relative path is not allowed')
    path = os.path.realpath(candidate)
    if path == '/':
        raise ValueError('cannot import filesystem root')
    if path == home_real:
        raise ValueError('cannot import home directory')
    parts = [p for p in path.split('/') if p]
    if len(parts) >= 2 and parts[0] == 'mnt' and len(parts[1]) == 1 and parts[1].isascii() and parts[1].isalpha():
        if len(parts) == 2:
            raise ValueError('cannot import drive mount root')
        top = parts[2].lower()
        if top == 'windows' or top.startswith('program files') or top == 'programdata':
            raise ValueError('cannot import Windows system directory')
    if parts and parts[0] in ('proc', 'sys', 'dev', 'etc', 'usr'):
        raise ValueError('cannot import system directory /%s' % parts[0])
    for root in (roots or ()):
        root_path = root['path'] if isinstance(root, dict) else root
        if not root_path:
            continue
        root_real = os.path.realpath(root_path)
        if os.path.commonpath([path, root_real]) == path:
            raise ValueError('cannot import configured project root or its ancestor')
    if source and path == os.path.realpath(source):
        raise ValueError('cannot import harness source folder')
    if not os.path.isdir(path):
        raise ValueError('path is not an existing directory')
    return path


class NewProjects:
    """Memory-only jobs. Inject runners/readiness in tests; never execute a shell."""
    NAME_RE = re.compile(r'[A-Za-z0-9_-]+')

    def __init__(self, home=None, runner=None, ready=None, clock=None, sleep=None,
                 config_path=None, trust_writer=None, blocked=None, remember=None):
        self.home = os.path.realpath(home or os.path.expanduser('~'))
        self.runner = runner or subprocess.run
        self.ready = ready or claude_ready
        self.config_path = config_path or claude_config_path
        self.trust_writer = trust_writer or accept_folder_trust
        self.blocked = blocked or claude_screen_kind
        self.remember = self._remember_import if remember is None else remember
        self.clock, self.sleep = clock or time.monotonic, sleep or time.sleep
        self.lock = threading.RLock()
        self.scans, self.jobs, self.keys, self.busy = {}, {}, {}, set()

    def _remember_import(self, path):
        cfg_path = os.path.join(HARNESS_DIR, 'config.json')
        temporary = None
        try:
            with self.lock:
                mode = None
                try:
                    with open(cfg_path, encoding='utf-8') as f:
                        mode = stat.S_IMODE(os.fstat(f.fileno()).st_mode)
                        config = json.load(f)
                except FileNotFoundError:
                    config = {}
                if not isinstance(config, dict):
                    return
                console = config.get('console')
                if console is None:
                    console = {}
                    config['console'] = console
                if not isinstance(console, dict):
                    return
                imported = console.get('imported_projects')
                if imported is None:
                    imported = []
                    console['imported_projects'] = imported
                if not isinstance(imported, list):
                    return
                if path in imported:
                    return
                imported.append(path)
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                                 dir=os.path.dirname(cfg_path),
                                                 prefix='.config-', suffix='.tmp',
                                                 delete=False) as out:
                    temporary = out.name
                    if mode is not None:
                        os.chmod(temporary, mode)
                    json.dump(config, out, indent=2)
                    out.write('\n')
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, cfg_path)
                temporary = None
        except Exception:
            pass
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def roots(self):
        configured = console_config().get('project_roots')
        if not isinstance(configured, list) or not configured or not all(isinstance(r, str) and r for r in configured):
            configured = ['~', '~/projects']
        roots, seen = [], set()
        for index, label in enumerate(configured):
            expanded = self.home + label[1:] if label == '~' or label.startswith('~/') else os.path.expanduser(label)
            path = os.path.realpath(expanded)
            if os.path.commonpath([self.home, path]) != self.home or path in seen:
                continue
            seen.add(path)
            roots.append(dict(id='r%s' % index, label=label, path=path, exists=os.path.isdir(path)))
        return roots

    def child(self, name, root=None):
        if not isinstance(name, str) or not self.NAME_RE.fullmatch(name):
            raise ValueError('invalid project name')
        root = root or self.home
        path = os.path.join(root, name)
        if (os.path.commonpath([self.home, os.path.realpath(root)]) != self.home
                or os.path.realpath(root) != root or os.path.islink(path)
                or os.path.realpath(path) != path):
            raise ValueError('unsafe project path')
        return path

    def live(self, path):
        for name in live_session_names():
            project = session_project(name, fallback=False)
            if project and os.path.realpath(project) == path:
                return name
        return None

    def listing(self):
        folders, mapping, seen = [], {}, set()
        roots = self.roots()
        for root in roots:
            if not root['exists']:
                continue
            for name in sorted(os.listdir(root['path'])):
                try:
                    path = self.child(name, root['path'])
                except ValueError:
                    continue
                hx = os.path.join(path, 'hx')
                if path in seen or not os.path.isdir(path) or not os.path.isfile(hx) or not os.access(hx, os.X_OK):
                    continue
                seen.add(path)
                fid = secrets.token_hex(12)
                mapping[fid] = (name, path, os.stat(path).st_ino)
                folders.append(dict(id=fid, name=name, path=path, session=self.live(path), root_id=root['id']))
        scan = secrets.token_hex(12)
        with self.lock:
            self.scans[scan] = mapping
            while len(self.scans) > 20:
                del self.scans[next(iter(self.scans))]
        imported, imported_seen = [], set()
        raw_imported = console_config().get('imported_projects')
        if isinstance(raw_imported, list):
            for item in raw_imported:
                if not isinstance(item, str) or not item or not os.path.isdir(item):
                    continue
                path = os.path.realpath(item)
                if path in imported_seen:
                    continue
                imported_seen.add(path)
                name = re.sub(r'[^A-Za-z0-9_-]', '-', os.path.basename(path))
                imported.append(dict(name=name, path=path, session=self.live(path)))
        return dict(scan_id=scan, roots=roots, folders=folders, imported=imported)

    def status(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            if job is None:
                return dict(state='lost', steps=[], error='job lost, backend restarted',
                            retryable=False, prompt='none', blocked=None)
            return json.loads(json.dumps({k: v for k, v in job.items() if not k.startswith('_')}))

    def submit(self, request):
        key = request.get('request_key')
        if not isinstance(key, str) or not key or len(key) > 256:
            raise ValueError('request_key required')
        with self.lock:
            if key in self.keys:
                return dict(job_id=self.keys[key])
            mode = request.get('mode')
            if mode == 'open':
                row = self.scans.get(request.get('scan_id'), {}).get(request.get('folder_id'))
                if row is None:
                    raise ValueError('folder scan expired')
                name, path, inode = row
                if self.child(name, os.path.dirname(path)) != path or not os.path.isdir(path) or os.stat(path).st_ino != inode:
                    raise ValueError('folder changed; scan again')
                if not os.access(os.path.join(path, 'hx'), os.X_OK):
                    raise ValueError('no executable hx')
            elif mode in ('new', 'clone'):
                name = request.get('name')
                roots = self.roots()
                root_id = request.get('root_id', roots[0]['id'] if roots else None)
                root = next((r for r in roots if r['id'] == root_id), None)
                if root is None:
                    raise ValueError('unknown project root_id')
                path = self.child(name, root['path'])
                if os.path.lexists(path):
                    raise ValueError('folder already exists')
                # The tmux session is named after the folder, so ~/foo and ~/projects/foo cannot both run:
                # reject before a clone or install is spent on a project that could not be launched.
                if tmux_has_session(name):
                    raise ValueError('a session named %s is already running' % name)
            elif mode == 'import':
                roots = [r['path'] for r in self.roots()]
                source = os.path.realpath(os.path.dirname(project_installer()))
                path = import_target(request.get('path'), self.home, roots, source)
                name = request.get('name')
                if not isinstance(name, str) or not self.NAME_RE.fullmatch(name):
                    raise ValueError('invalid project name')
                if tmux_has_session(name):
                    raise ValueError('a session named %s is already running' % name)
            else:
                raise ValueError('invalid mode')
            url = request.get('url', '')
            if mode == 'clone':
                if not isinstance(url, str) or not re.fullmatch(r'https://[^\s]+|git@[A-Za-z0-9_.-]+:[^\s]+', url):
                    raise ValueError('invalid clone URL')
            prompt = request.get('first_prompt') or ''
            if not isinstance(prompt, str) or len(prompt) > 100000 or '\x00' in prompt:
                raise ValueError('invalid first prompt')
            if request.get('retry_job'):
                old = self.jobs.get(request['retry_job'])
                if not old or not old['retryable'] or old['_path'] != path:
                    raise ValueError('job cannot be retried')
            # Name too: two roots can hold the same folder name, and both would need tmux session <name>.
            if path in self.busy or name in self.busy:
                raise ValueError('project busy')
            # Keep all running jobs; reject overload instead of losing an active job.
            while len(self.jobs) >= 20:
                victim = next((j for j, v in self.jobs.items() if v['state'] != 'running' and not v['_sending'] and v['prompt'] != 'pending'), None)
                if victim is None:
                    raise ValueError('too many running jobs')
                del self.jobs[victim]
                self.keys = {k: v for k, v in self.keys.items() if v != victim}
            jid = secrets.token_hex(16)
            self.jobs[jid] = dict(state='running', steps=[], retryable=False,
                                  prompt='pending' if prompt else 'none', blocked=None, path=path,
                                  _prompt=prompt, _path=path, _name=name, _sending=False,
                                  _inode=os.stat(path).st_ino if mode == 'open' else None)
            self.keys[key] = jid
            self.busy.update((name, path))
            threading.Thread(target=self.work, args=(jid, mode, url), daemon=True).start()
            return dict(job_id=jid)

    def run(self, argv, cwd):
        result = self.runner(argv, cwd=cwd, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'),
                             capture_output=True, timeout=600, check=False)
        if result.returncode:
            # Only the last stderr line, credentials in URLs masked: git and installers may echo them.
            raise ValueError('exit %s%s' % (result.returncode, redact_tail(getattr(result, 'stderr', b''))))

    def step(self, job, name, action):
        with self.lock:
            entry = dict(name=name, state='running')
            job['steps'].append(entry)
        try:
            result = action()
        except Exception:
            with self.lock:
                entry['state'] = 'failed'
            raise
        with self.lock:
            entry['state'] = 'done'
        return result

    def work(self, jid, mode, url):
        job = self.jobs[jid]
        name, path = job['_name'], job['_path']
        current = []
        try:
            # No global lock during clone or install (up to 10 minutes): busy guards this target path,
            # and launch_project() takes _project_launch_lock for the tmux part shared with restore.
            if mode != 'import':
                self.child(name, os.path.dirname(path))
            if mode == 'open':
                if os.stat(path).st_ino != job['_inode'] or not os.path.isfile(os.path.join(path, 'hx')) or not os.access(os.path.join(path, 'hx'), os.X_OK):
                    raise ValueError('folder changed; scan again')
            elif mode == 'import':
                probe = self.runner(
                    ['git', '-C', path, 'rev-parse', '--is-inside-work-tree'],
                    cwd=path, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'),
                    capture_output=True, timeout=600, check=False,
                )
                if probe.returncode:
                    current[:] = ['git init']
                    self.step(job, 'git init', lambda: self.run(['git', 'init', '-q'], path))
                hx = os.path.join(path, 'hx')
                harness_cfg = os.path.join(path, '.claude', 'harness', 'config.json')
                if os.path.isfile(hx) and os.access(hx, os.X_OK) and os.path.isfile(harness_cfg):
                    current[:] = ['update']
                    self.step(job, 'update', lambda: self.run(['./hx', 'update'], path))
                else:
                    current[:] = ['install']
                    self.step(job, 'install', lambda: self.run(
                        [sys.executable, project_installer(), '--project-dir', path, '--name', name], path))
            else:
                root = os.path.dirname(path)
                with self.lock:
                    if not os.path.exists(root):
                        parent = os.path.dirname(root)
                        if os.path.realpath(parent) != parent or os.path.commonpath([self.home, parent]) != self.home:
                            raise ValueError('unsafe project root parent')
                        os.mkdir(root)
                self.child(name, root)
                if mode == 'clone':
                    # git creates the folder and removes it again on failure, so a failed clone can be retried.
                    current[:] = ['clone']
                    self.step(job, 'clone', lambda: self.run(['git', 'clone', '--', url, path], root))
                else:
                    current[:] = ['folder']
                    self.step(job, 'folder', lambda: os.mkdir(path))
                    current[:] = ['git init']
                    self.step(job, 'git init', lambda: self.run(['git', 'init', '-q'], path))
                hx = os.path.join(path, 'hx')
                if os.path.isfile(hx) and os.access(hx, os.X_OK):
                    current[:] = ['update']
                    self.step(job, 'update', lambda: self.run(['./hx', 'update'], path))
                else:
                    current[:] = ['install']
                    self.step(job, 'install', lambda: self.run(
                        [sys.executable, project_installer(), '--project-dir', path, '--name', name], path))
            if mode != 'import':
                self.child(name, os.path.dirname(path))
            if mode in ('new', 'import'):
                try:
                    config = self.config_path() if callable(self.config_path) else self.config_path
                    self.trust_writer(config, job['_path'])
                except Exception:
                    pass  # Trust remains an interactive step if the best-effort config update fails.
            current[:] = ['launch']
            with _project_launch_lock:
                session = self.live(path)
                if not session:
                    if tmux_has_session(name):
                        raise ValueError('session name already in use')
                    if not self.step(job, 'launch', lambda: launch_project(name, path)):
                        raise ValueError('project shell not ready')
                    session = name
            if mode == 'import':
                self.remember(path)
            with self.lock:
                job['session'] = session
            if job['_prompt']:
                try:
                    self.deliver(jid)
                except Exception:
                    with self.lock:
                        job['prompt'] = 'not_sent'
            with self.lock:
                job['state'] = 'done'
        except Exception as e:
            kept = mode == 'import' or (mode != 'open' and os.path.lexists(path))
            reason = str(e) if isinstance(e, ValueError) else type(e).__name__
            if isinstance(e, subprocess.TimeoutExpired):
                reason = 'timed out after 10 minutes'
            error = '%s failed: %s' % (current[0] if current else 'setup', reason)
            if kept:
                if mode == 'import':
                    error += '; folder %s kept' % path
                else:
                    error += '; folder ~/%s kept' % os.path.relpath(path, self.home)
            with self.lock:
                job.update(state='failed', error=error, retryable=mode in ('open', 'import') or not kept)
                if job['prompt'] == 'pending':
                    job['prompt'] = 'not_sent'
        finally:
            with self.lock:
                self.busy.difference_update((name, path))

    def deliver(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            if not job or not job.get('session') or job['prompt'] not in ('pending', 'not_sent') or job['_sending']:
                raise ValueError('no held prompt')
            job['_sending'] = True
            job['prompt'] = 'pending'
        try:
            started = self.clock()
            deadline = started + 120
            trust_deadline = started + 600
            while True:
                try:
                    kind = self.blocked(job['session'])
                    with self.lock:
                        job['blocked'] = kind
                    ready = kind is None and self.ready(job['session'])
                except Exception:
                    ready = False
                if ready:
                    target = '=' + job['session'] + ':0.0'
                    tmux('send-keys', '-t', target, '-l', '--', job['_prompt'])
                    tmux('send-keys', '-t', target, 'Enter')
                    with self.lock:
                        job['prompt'] = 'sent'
                    break
                now = self.clock()
                if job.get('blocked') == 'trust':
                    deadline = min(trust_deadline, now + 120)
                if now >= (trust_deadline if job.get('blocked') == 'trust' else deadline):
                    break
                self.sleep(0.25)
        finally:
            with self.lock:
                job['_sending'] = False
                if job['prompt'] == 'pending':
                    job['prompt'] = 'not_sent'

    def send(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            if not job or job['prompt'] != 'not_sent' or job['_sending'] or not job.get('session'):
                raise ValueError('no held prompt')
            job['prompt'] = 'pending'
            threading.Thread(target=self.deliver, args=(jid,), daemon=True).start()
        return dict(job_id=jid)


new_projects = NewProjects()

class ProjectActions:
    """Close and trash jobs; only rename ever moves project data."""
    def __init__(self, projects=None, tmux_runner=None, clock=None, sleep=None, runner=None):
        self.projects = projects or new_projects
        self.tmux = tmux_runner or tmux
        self.clock, self.sleep = clock or time.monotonic, sleep or time.sleep
        self.runner = runner or subprocess.run
        self.jobs, self.previews = {}, {}
        self.lock = threading.RLock()

    def command(self, session):
        return os.fsdecode(self.tmux('display-message', '-p', '-t', '=' + session + ':0.0',
                                     '#{pane_current_command}')).strip().lower()

    def live(self, session):
        try:
            self.tmux('has-session', '-t', '=' + session)
            return True
        except (ValueError, OSError, subprocess.SubprocessError):
            return False

    def resolve(self, session):
        if not isinstance(session, str) or not session or not self.live(session):
            raise ValueError('unknown project session')
        path = session_project(session, fallback=False)
        if not path:
            raise ValueError('unknown project folder')
        backend_tmux = os.environ.get('TMUX', '').rsplit(',', 1)
        own = (os.fsdecode(self.tmux('display-message', '-p', '-t', '$' + backend_tmux[-1],
                                    '#{session_name}')).strip() if len(backend_tmux) == 2 else None)
        source = os.path.realpath(os.path.dirname(project_installer()))
        if session == own or os.path.realpath(path) == source:
            raise ValueError("cannot close the console's own session")
        return path

    def busy(self, session):
        if self.command(session) not in ('claude', 'node'):
            return False
        screen = os.fsdecode(self.tmux('capture-pane', '-p', '-t', '=' + session + ':0.0', '-S', '-35'))
        if any(w in screen.lower() for w in ('trust', 'quick safety check', 'do you want to', 'sign in', 'log in', 'login', 'yes, proceed')):
            return False
        return not bool(re.search(CLAUDE_IDLE_PROMPT, screen))

    def safe_path(self, path):
        real = os.path.realpath(path)
        trash = os.path.join(self.projects.home, '.harness-trash')
        roots = [r['path'] for r in self.projects.roots()]
        if (os.path.islink(path) or real != os.path.abspath(path) or not os.path.isdir(real)
                or os.path.dirname(real) not in roots or real in roots
                or real == self.projects.home or real == os.path.realpath(os.path.dirname(project_installer()))
                or os.path.commonpath([real, trash]) == trash):
            raise ValueError('unsafe project path')
        return real

    def warnings(self, path):
        warnings = []
        def git(args, label):
            try:
                result = self.runner(['git', '-C', path] + args, capture_output=True, text=True, timeout=10)
                if result.returncode:
                    warnings.append(label + ': git command failed')
                    return None
                return result.stdout
            except (OSError, subprocess.SubprocessError):
                warnings.append(label + ': git command failed')
                return None
        repo = git(['rev-parse', '--is-inside-work-tree'], 'Repository')
        if repo is None or repo.strip() != 'true':
            return ['not a git repository']
        def add(label, output):
            lines = (output or '').splitlines()
            warnings.extend(label + ': ' + line for line in lines[:20])
            if len(lines) > 20:
                warnings.append('and %d more' % (len(lines) - 20))
        add('Uncommitted', git(['status', '--porcelain'], 'Uncommitted'))
        try:
            upstream = self.runner(['git', '-C', path, 'rev-parse', '--verify', '@{u}'], capture_output=True, text=True, timeout=10)
            args = ['log', '--oneline', '@{u}..'] if upstream.returncode == 0 else ['log', '--oneline', '--branches', '--not', '--remotes']
            add('Unpushed', git(args, 'Unpushed'))
        except (OSError, subprocess.SubprocessError):
            warnings.append('Unpushed: git command failed')
        add('Stash', git(['stash', 'list'], 'Stash'))
        return warnings

    def preview(self, session):
        path = self.safe_path(self.resolve(session))
        name = os.path.basename(path)
        if name != session:
            raise ValueError('session name does not match folder')
        result = dict(name=name, path=path, busy=self.busy(session), warnings=self.warnings(path))
        with self.lock:
            self.previews = {k: v for k, v in self.previews.items() if self.clock() - v['created'] < 600}
            pid = secrets.token_hex(16)
            self.previews[pid] = dict(session=session, name=name, path=path, inode=os.stat(path).st_ino, created=self.clock())
        return dict(result, preview_id=pid)

    def forget(self, session):
        global _last_recorded_sessions
        entries = [e for e in read_open_sessions() if e.get('name') != session]
        directory = os.path.dirname(OPEN_SESSIONS_FILE)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=directory, prefix='.close-sessions-')
        with os.fdopen(fd, 'w') as out:
            json.dump(entries, out)
        os.replace(temporary, OPEN_SESSIONS_FILE)
        _last_recorded_sessions = entries

    def close_sync(self, session):
        if self.command(session) in ('claude', 'node'):
            target = '=' + session + ':0.0'
            self.tmux('send-keys', '-t', target, '-l', '/exit')
            self.tmux('send-keys', '-t', target, 'Enter')
            deadline = self.clock() + 15
            while self.clock() < deadline and self.live(session):
                if self.command(session) in SHELL_NAMES:
                    break
                self.sleep(0.5)
        if self.live(session):
            self.tmux('kill-session', '-t', '=' + session)
        if self.live(session):
            raise ValueError('session did not close')
        self.forget(session)

    def start(self, work):
        jid = secrets.token_hex(16)
        with self.lock:
            self.jobs[jid] = dict(state='running', error='')
        def run():
            try:
                result = work() or {}
                with self.lock:
                    self.jobs[jid].update(state='done', **result)
            except Exception:
                with self.lock:
                    self.jobs[jid].update(state='failed', error='project action failed; folder was not moved')
        threading.Thread(target=run, daemon=True).start()
        return dict(job_id=jid)

    def close(self, session, force=False):
        self.resolve(session)
        if not force and self.busy(session):
            return dict(needs_confirm='busy')
        return self.start(lambda: self.close_sync(session))

    def delete(self, preview_id, confirm_name):
        with self.lock:
            p = self.previews.get(preview_id)
            if not p or self.clock() - p['created'] >= 600:
                raise ValueError('preview expired')
            if confirm_name != p['name']:
                raise ValueError('name does not match')
            self.check_preview(p)
            del self.previews[preview_id]
        def work():
            if self.resolve(p['session']) != p['path']:
                raise ValueError('project folder changed')
            self.check_preview(p)
            self.close_sync(p['session'])
            self.check_preview(p)
            trash = os.path.join(self.projects.home, '.harness-trash')
            if not os.path.lexists(trash):
                os.mkdir(trash, 0o700)
            if os.path.islink(trash) or not os.path.isdir(trash) or os.path.realpath(trash) != trash:
                raise ValueError('unsafe trash path')
            with self.lock:
                base = os.path.join(trash, p['name'] + '-' + time.strftime('%Y%m%d-%H%M%S'))
                dest, n = base, 2
                while os.path.lexists(dest):
                    dest = base + '-' + str(n)
                    n += 1
                os.rename(p['path'], dest)
            return dict(trash_path=dest)
        return self.start(work)

    def check_preview(self, p):
        if self.safe_path(p['path']) != p['path'] or os.stat(p['path']).st_ino != p['inode']:
            raise ValueError('project folder changed')

    def status(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise ValueError('unknown project action')
            return dict(self.jobs[job_id])


project_actions = ProjectActions()



def restore_open_sessions():
    """Recreate the recorded tmux sessions that no longer exist and start the harness in each with './hx start'.
    Returns the restored session names; never raises."""
    restored = []
    try:
        if not restore_needed():
            redraw_log('restore sessions: already ran for this tmux server')
            return restored
        if not restore_sessions_enabled({'console': console_config()}):
            redraw_log('restore sessions: disabled by console.restore_sessions')
            return restored
        entries = read_open_sessions()
        if not entries:
            return restored
        # bug 1.0.82: a recorded entry whose project already runs in another live session (the record said
        # {test: DemoGame} while 'hg' ran DemoGame) started a second claude on the same transcript
        live = live_session_names()
        handled = set()
        for live_name in live:
            project = session_project(live_name, fallback=False)
            if project:
                handled.add(os.path.abspath(project))
        for entry in entries:
            name = None
            try:
                name = entry.get('name') if isinstance(entry, dict) else None
                project = entry.get('project') if isinstance(entry, dict) else None
                if not (isinstance(name, str) and name and isinstance(project, str) and os.path.isabs(project)):
                    redraw_log('restore sessions: skipped malformed entry')
                    continue
                project = os.path.abspath(project)
                if project in handled:
                    redraw_log('restore %s: skipped, project already handled (%s)' % (name, project))
                    continue
                if tmux_has_session(name):
                    redraw_log('restore %s: skipped, session exists' % name)
                    continue
                hx = os.path.join(project, 'hx')
                if not (os.path.isfile(hx) and os.access(hx, os.X_OK)):
                    redraw_log('restore %s: skipped, no executable hx in %s' % (name, project))
                    continue
                if not launch_project(name, project):
                    redraw_log('restore %s: created but shell not ready, hx start not sent' % name)
                    continue
                handled.add(project)
                restored.append(name)
                redraw_log('restore %s: restored in %s' % (name, project))
            except Exception as exc:
                redraw_log('restore %s: failed: %s' % (name, str(exc)[:200]))
        # rewrite the record from the sessions that now exist, so stale and duplicate entries are dropped
        record_open_sessions(live_session_names())
        _mark_restore_done()
    except Exception as exc:
        redraw_log('restore sessions failed: %s' % str(exc)[:200])
    return restored


def start_restore_thread():
    """Start restore_open_sessions() in a daemon thread at most once per process; return the thread."""
    global _restore_thread
    with _restore_lock:
        if _restore_thread is not None:
            return _restore_thread
        thread = threading.Thread(target=restore_open_sessions, name='restore-sessions', daemon=True)
        _restore_thread = thread
        thread.start()
        return thread


def main_transcript(root):
    """Newest main-session transcript of a project, over every ~/.claude* config dir (as AgentReader('main') finds it)."""
    slug = re.sub(r'[^A-Za-z0-9]', '-', root)
    best = None
    try:
        homes = list(os.scandir(os.path.expanduser('~')))
    except OSError:
        return None
    for home in homes:
        if not home.name.startswith('.claude') or not home.is_dir(follow_symlinks=False):
            continue
        try:
            with os.scandir(os.path.join(home.path, 'projects', slug)) as entries:
                for e in entries:
                    if e.name.endswith('.jsonl') and e.is_file(follow_symlinks=False):
                        stamp = e.stat().st_mtime_ns
                        if best is None or stamp > best[0]:
                            best = (stamp, e.path)
        except OSError:
            continue
    return best and best[1]


def last_question(path):
    """The last AskUserQuestion of a transcript: its questions, the reply text of the same message and the owner's answer."""
    import calendar
    import mmap
    with open(path, 'rb') as f:
        size = os.fstat(f.fileno()).st_size
        if not size:
            return None
        with mmap.mmap(f.fileno(), size, access=mmap.ACCESS_READ) as mm:
            floor = max(0, size - (256 << 20))  # A question older than the last 256 MB of transcript is not "last".
            pos = size
            while True:
                pos = mm.rfind(b'"name":"AskUserQuestion"', floor, pos)
                if pos < 0:
                    return None
                start = mm.rfind(b'\n', 0, pos) + 1
                end = mm.find(b'\n', pos)
                end = size if end < 0 else end
                try:
                    entry = json.loads(mm[start:end])
                except ValueError:
                    continue
                msg = entry.get('message') or {}
                use = next((b for b in msg.get('content') or [] if isinstance(b, dict) and b.get('type') == 'tool_use'
                            and b.get('name') == 'AskUserQuestion'), None)
                if entry.get('type') == 'assistant' and not entry.get('isSidechain') and use and use.get('id'):
                    break
            # The reply text the question belongs to: assistant text blocks back to the owner's last prompt
            # (each content block is its own transcript line; tool results are user lines too, so skip those).
            texts, back, kept = [], start, 0
            while back > 0 and start - back < (8 << 20) and kept < 6000:
                prev = mm.rfind(b'\n', 0, back - 1) + 1
                line = mm[prev:back - 1]
                back = prev
                if b'"type":"user"' not in line and b'"text"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get('isSidechain'):
                    continue
                blocks = (item.get('message') or {}).get('content')
                if item.get('type') == 'user':
                    if isinstance(blocks, str) or any(isinstance(b, dict) and b.get('type') == 'text' for b in blocks or []):
                        break
                    continue
                if item.get('type') == 'assistant' and isinstance(blocks, list):
                    new = [b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text']
                    texts[:0] = new
                    kept += sum(len(t) for t in new)
            # The answer is the tool_result naming this tool_use id, after it.
            answer, state, at = {}, 'pending', None
            needle = ('"tool_use_id":"%s"' % use['id']).encode()
            hit = mm.find(needle, end)
            if hit >= 0:
                rs = mm.rfind(b'\n', 0, hit) + 1
                re_ = mm.find(b'\n', hit)
                try:
                    result = json.loads(mm[rs:size if re_ < 0 else re_])
                except ValueError:
                    result = {}
                tur = result.get('toolUseResult')
                at = result.get('timestamp')
                if isinstance(tur, dict) and tur.get('answers'):
                    answer, state = dict(answers=tur['answers'], notes=tur.get('annotations') or {}), 'answered'
                else:
                    state = 'declined'
                    content = next((b.get('content') for b in (result.get('message') or {}).get('content') or []
                                    if isinstance(b, dict) and b.get('type') == 'tool_result'), '')
                    if isinstance(content, list):
                        content = ' '.join(c.get('text', '') for c in content if isinstance(c, dict))
                    answer = dict(reply=str(content)[:1500])

    def epoch(stamp):
        try:
            return calendar.timegm(time.strptime(stamp[:19], '%Y-%m-%dT%H:%M:%S')) if stamp else None
        except ValueError:
            return None
    questions = [dict(question=str(q.get('question', ''))[:2000], header=str(q.get('header', ''))[:40],
                      multiSelect=bool(q.get('multiSelect')),
                      options=[dict(label=str(o.get('label', ''))[:200], description=str(o.get('description', ''))[:600])
                               for o in q.get('options') or [] if isinstance(o, dict)])
                 for q in (use.get('input') or {}).get('questions') or [] if isinstance(q, dict)]
    return dict(time=epoch(entry.get('timestamp')), answered_at=epoch(at), state=state, questions=questions,
                text='\n\n'.join(t for t in texts if t.strip())[-6000:], **answer)


def last_checkpoint(path):
    """The last '## CP<n>' block of a RESUME file, with the amendment lines under it."""
    with open(path, 'rb') as f:
        size = os.fstat(f.fileno()).st_size
        f.seek(max(0, size - (512 << 10)))
        data = f.read()
        mtime = os.fstat(f.fileno()).st_mtime
    heads = list(CP_HEADER.finditer(data))
    if not heads:
        return None
    block = data[heads[-1].start():].decode('utf-8', 'replace').rstrip()
    title = block.split('\n', 1)[0][3:]
    m = CP_TIME.search(title)
    when = None
    if m:
        try:
            when = time.mktime(time.strptime(m.group(1) + ' ' + m.group(2), '%Y-%m-%d %H:%M'))
        except ValueError:
            when = None
    truncated = len(block) > 12000
    latest = None
    for line in block.split('\n')[1:]:
        if line.startswith('- ') and line[2:].strip():
            latest = line[2:].strip()[:160]
    return dict(time=when or mtime, updated=mtime, title=title, body=block[:12000], truncated=truncated, path=path,
                latest=latest)


def lastdecision_reply(session):
    """Newest of: the last AskUserQuestion (with its answer) and the last checkpoint of the session's project."""
    root = session_project(session)
    try:
        with open(os.path.join(root, '.claude', 'harness', 'config.json')) as f:
            resume = json.load(f).get('resume')
    except (OSError, ValueError, AttributeError):
        resume = None
    if resume and not os.path.isabs(resume):
        resume = os.path.join(root, resume)
    transcript = main_transcript(root)
    out = dict(project=root, transcript=transcript, resume=resume)
    for key, path, reader in (('question', transcript, last_question), ('checkpoint', resume, last_checkpoint)):
        if not path:
            out[key] = None
            continue
        try:
            st = os.stat(path)
            sig = (path, st.st_size, st.st_mtime_ns)
            cached = LASTDECISION_CACHE.get((key, root))
            if cached and cached[0] == sig:
                out[key] = cached[1]
                continue
            value = reader(path)
            LASTDECISION_CACHE[(key, root)] = (sig, value)
            out[key] = value
        except (OSError, ValueError) as exc:
            out[key] = dict(error=str(exc)[:200])
    out['timeline'] = []
    try:
        st = os.stat(resume) if resume else None
        if st:
            sig = (resume, st.st_size, st.st_mtime_ns)
            cached = LASTDECISION_CACHE.get(('timeline', root))
            if not cached or cached[0] != sig:
                cached = (sig, cp_entries(resume))
                LASTDECISION_CACHE[('timeline', root)] = cached
            out['timeline'] = cached[1]
    except OSError:
        pass
    out['ceiling'] = project_info(root)['ceiling']
    q, c = out.get('question'), out.get('checkpoint')
    qt = (q or {}).get('time') or 0
    ct = (c or {}).get('time') or 0
    out['newest'] = 'question' if (q and not q.get('error') and qt >= ct) or (q and q.get('state') == 'pending') else ('checkpoint' if c else None)
    return out


_scout_module = None
_doc_scout_module = None
_design_scout_module = None
_scout_workers = {}
_scout_workers_lock = threading.Lock()
_scout_apply_locks = {}
_SCOUT_MODES = ('bugfix', 'consolidate', 'design')
_SCOUT_REQUESTS = ('scoutqueue', 'scoutdetail', 'scoutrun', 'scoutcancel', 'scoutpause',
                   'scoutdecision', 'scoutplan', 'scoutreplan', 'scoutstop', 'scoutlog',
                   'scoutresume', 'scoutdismiss', 'scoutretryreport', 'scoutapply', 'scoutmerge', 'scoutdiscard', 'scoutrereview', 'scoutcleardropped')


def scout_shutdown():
    with _scout_workers_lock:
        workers = list(_scout_workers.values())
    for worker in workers:
        worker.shutdown()


def _load_code_scout():
    """Load the installed sibling, without relying on the server's import path."""
    global _scout_module
    if _scout_module is None:
        spec = importlib.util.spec_from_file_location(
            '_console_code_scout', os.path.join(os.path.dirname(__file__), 'code_scout.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _scout_module = module
    return _scout_module


def _load_doc_scout():
    """Load the installed sibling doc_scout.py, without relying on the server's import path."""
    global _doc_scout_module
    if _doc_scout_module is None:
        spec = importlib.util.spec_from_file_location(
            '_console_doc_scout', os.path.join(os.path.dirname(__file__), 'doc_scout.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _doc_scout_module = module
    return _doc_scout_module


def _load_design_scout():
    """Load the installed sibling design_scout.py, without relying on the server's import path."""
    global _design_scout_module
    if _design_scout_module is None:
        spec = importlib.util.spec_from_file_location(
            '_console_design_scout', os.path.join(os.path.dirname(__file__), 'design_scout.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _design_scout_module = module
    return _design_scout_module


def _load_scout_module(mode):
    if mode == 'consolidate':
        return _load_doc_scout()
    if mode == 'design':
        return _load_design_scout()
    return _load_code_scout()


def _load_planner_launch(root):
    path = os.path.join(root, '.claude', 'harness', 'planner_launch.py')
    spec = importlib.util.spec_from_file_location('_console_planner_launch', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, 'launch', None)):
        raise ValueError('missing launch function')
    return module


def _scout_usage_sum(*records):
    return {**{key: sum(rec.get(key, 0) for rec in records if rec)
               for key in ('input', 'output', 'cache_read', 'cache_write')},
            'partial': any(rec.get('partial', False) for rec in records if rec)}


class ScoutWorker:
    def __init__(self, root, module, mode='bugfix'):
        self.root = root
        self.mode = mode
        self.planner_thread = None
        scout_cls = {'consolidate': 'DocScout', 'design': 'DesignScout'}.get(mode, 'Scout')
        scout_cls = getattr(module, scout_cls)
        self.scout = scout_cls(root)
        self.directory = os.fspath(self.scout.directory)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.stop_thread = None
        self.last = dict(state='idle', detail='', at=time.time())
        self._last_logged = None
        self._reporting = set()
        self._checking = set()
        self._reconcile_failures = True
        self._deferred = []   # rows found while the worker is built under _scout_workers_lock; see flush_log
        try:
            with open(os.path.join(self.directory, 'guard.json'), encoding='utf-8') as f:
                self.guards = json.load(f)
        except FileNotFoundError:
            self.guards = {}
        self.planner = self._load_planner()
        self.apply_thread = None
        self.apply_lock = _scout_apply_locks.setdefault(os.path.realpath(root), threading.Lock())
        try:
            with open(os.path.join(self.directory, 'apply.json'), encoding='utf-8') as f:
                self.apply = json.load(f)
        except FileNotFoundError:
            self.apply = {}
        for ident, entry in self.apply.items():
            if entry.get('status') in ('queued', 'running'):
                self._count_apply_usage(ident, entry.get('run_dir'))
                entry.update(status='failed', reason='interrupted; inspect the run dir', at=time.time())
        if self.apply:
            self.save_apply()
        step = self.scout.step
        self._review_proc = None
        self._scout_file = getattr(module, '__file__', None)
        try:
            # Phase-aware scouts (bugfix Scout) review in a child under the yield lease.
            # Only bugfix: the review child runs code_scout.py, whose CLI builds a plain Scout; DocScout has no CLI.
            phase_aware = self.mode == 'bugfix' and 'phase' in inspect.signature(step).parameters
        except (TypeError, ValueError):
            phase_aware = False

        def tracked_step():
            try:
                if self.blocked('scan'):
                    return dict(state='paused', detail=self.guards['scan']['reason'])
                if phase_aware:
                    result = step(phase='scout')
                    if result.get('state') in ('idle', 'full') and any(
                            item.get('status') == 'candidate' and not item.get('step_failure')
                            for item in self.scout.snapshot().get('proposals', [])):
                        result = self._run_review_child()
                else:
                    result = step()
                snapshot = self.scout.snapshot()
                for proposal in snapshot.get('proposals', []):
                    if proposal.get('step_failure'):
                        failure = proposal['step_failure']
                        self.guard(proposal['id'], 'review', failure.get('error', 'review failed'), **{k: failure[k] for k in ('expected', 'actual', 'paths') if k in failure})
                if result.get('step_failure'):
                    failure = result['step_failure']
                    self.guard('scan', 'scout', failure.get('error', 'scan failed'), **{k: failure[k] for k in ('expected', 'actual', 'paths') if k in failure})
                    result = dict(state='paused', detail=self.guards['scan']['reason'])
            except Exception as exc:
                self.guard('scan', 'scout', str(exc))
                result = dict(state='paused', detail=str(exc))
            with self.lock:
                self.last = dict(state=result['state'], detail=result.get('detail', ''), at=time.time())
            state = str(result['state']).strip()
            if state != 'busy':
                detail = str(result.get('detail') or '').strip()
                pair = (state, detail)
                with self.lock:
                    fresh = pair != self._last_logged
                    if fresh:
                        self._last_logged = pair
                if fresh:
                    self._log('state', detail, state=result['state'])
            return result
        self.scout.step = tracked_step

    def _run_review_child(self):
        """Run one review batch as `hx gpu run --yield -- code_scout.py --phase review`; return its step result."""
        _announce_path()
        import proposer_daemon
        cmd = proposer_daemon.build_review_cmd(self._scout_file, self.root, self.mode)
        proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self._review_proc = proc
        try:
            if self.stop_event is not None and self.stop_event.is_set():
                self._stop_review_child()   # a Stop that landed before the handle was visible
            try:
                out, err = proc.communicate(timeout=3600)
            except subprocess.TimeoutExpired:
                self._stop_review_child()
                return dict(state='error', detail='review timed out')
        finally:
            self._review_proc = None
        parsed = proposer_daemon._parse_last_json(out)
        if parsed is not None and parsed.get('state') == 'preempted':
            return parsed   # the loop retries later
        if proc.returncode != 0 or parsed is None or 'state' not in parsed:
            lines = [line.strip() for line in (err or '').splitlines() if line.strip()]
            return dict(state='error', detail=lines[0] if lines else 'review failed (exit %s)' % proc.returncode)
        return parsed

    def _stop_review_child(self):
        """End a running review child: SIGTERM, wait up to 10 s, then SIGKILL. Never raises."""
        proc = self._review_proc
        if proc is None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        except Exception:
            pass

    def save_guards(self):
        os.makedirs(self.directory, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix='.guard-', dir=self.directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.guards, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, os.path.join(self.directory, 'guard.json'))
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def blocked(self, ident):
        return self.guards.get(ident, {}).get('state') in ('paused', 'dismissed')

    def guard(self, ident, stage, reason, **extra):
        with self.lock:
            if self.blocked(ident):
                return
            current = self.scout.detail(ident) if ident != 'scan' else {}
            prior = self.guards.get(ident, {})
            attempt = prior.get('attempt_id', 0) + 1
            key = hashlib.sha256(f'{ident}:{stage}:{attempt}'.encode()).hexdigest()
            prior_state = (current or {}).get('status')
            if stage == 'planner':
                prior_state = self.planner.get(ident, {}).get('status')
            elif stage in ('apply', 'merge', 'commit', 'discard'):
                prior_state = self.apply.get(ident, {}).get('status')
            elif ident == 'scan':
                prior_state = self.last.get('state')
            self.guards[ident] = dict(state='paused', stage=stage, reason=str(reason),
                expected=extra.get('expected', 'valid step result'), actual=extra.get('actual', str(reason)),
                error=str(reason), paths=extra.get('paths', (current or {}).get('paths', [])),
                prior_state=prior_state, attempt_id=attempt, incident=key,
                ticket=dict(status='pending', id=None, error=None))
            self.save_guards()
        threading.Thread(target=self.report_guard, args=(ident, dict(self.guards[ident])), daemon=True).start()

    def report_guard(self, ident, snapshot=None):
        with self.lock:
            if ident in self._reporting:
                return
            self._reporting.add(ident)
            entry = snapshot or self.guards[ident]
            incident = entry['incident']
            current = self.scout.detail(ident) if ident != 'scan' else {}
            title = f"Proposer {entry['stage']} step failed: {(current or {}).get('title', 'scan')}"
            detail = json.dumps(entry, indent=2)
        try:
            run = subprocess.run([os.path.join(self.root, 'hx'), 'harness-bug', title,
                '--detail', detail, '--tested', 'not run: Proposer backend auto-report',
                '--incident', incident, '--no-wait'], cwd=self.root, timeout=60, capture_output=True, text=True)
            match = re.search(r'^HARNESS_BUG_ID=(.+)$', run.stdout or '', re.M)
            if 'this is the harness repo' in (run.stdout or ''):
                # The harness repo cannot file a ticket to itself: the failure is fixed here.
                ticket = dict(status='not filed (harness repo: fix it here)', id=None, error=None)
            elif run.returncode or not match:
                # stdout carries the refusal; stderr may hold only warnings.
                raise RuntimeError(((run.stdout or '') + (run.stderr or '')).strip()[-1000:] or 'missing incident id')
            else:
                ticket = dict(status='filed', id=match[1].strip(), error=None)
        except Exception as exc:
            ticket = dict(status='error', id=None, error=str(exc))
        with self.lock:
            self._reporting.discard(ident)
            if self.guards[ident]['incident'] == incident:
                self.guards[ident]['ticket'] = ticket
                self.save_guards()

    def schedule_ticket_refresh(self, ident):
        with self.lock:
            entry = self.guards[ident]
            if ident in self._checking or ident in self._reporting or time.time() - entry.get('checked_at', 0) < 30:
                return
            self._checking.add(ident)
            entry['checked_at'] = time.time()
        def refresh():
            try:
                self.refresh_ticket(ident)
            finally:
                with self.lock:
                    self._checking.discard(ident)
        threading.Thread(target=refresh, daemon=True).start()

    def refresh_ticket(self, ident):
        with self.lock:
            entry = self.guards[ident]
            incident = entry['incident']
        try:
            run = subprocess.run([os.path.join(self.root, 'hx'), 'harness-bug', 'status',
                '--incident', incident], cwd=self.root, timeout=15, capture_output=True, text=True)
            match = re.search(r'^(\S+)  (open|closed)$', run.stdout or '', re.M)
            with self.lock:
                if self.guards[ident]['incident'] != incident:
                    return
                entry['checked_at'] = time.time()
                if match:
                    entry['ticket'].update(status='filed', id=match[1], state=match[2], error=None)
                self.save_guards()
            if not match and run.returncode == 1 and entry['ticket']['status'] == 'pending':
                self.report_guard(ident)
        except Exception:
            pass

    def guard_action(self, kind, ident):
        entry = self.guards.get(ident)
        if not entry or entry['state'] != 'paused':
            return dict(error='proposal not paused')
        if kind == 'scoutretryreport':
            if entry['ticket']['status'] != 'error':
                return dict(error='report not retryable')
            entry['ticket'].update(status='pending', error=None)
            self.save_guards()
            threading.Thread(target=self.report_guard, args=(ident,), daemon=True).start()
        elif kind == 'scoutdismiss':
            if hasattr(self.scout, 'resolve_step_failure'):
                self.scout.resolve_step_failure(ident, dismiss=True)
            entry['state'] = 'dismissed'
            self.save_guards()
        else:
            current = self.scout.detail(ident) if ident != 'scan' else None
            if current:
                try:
                    stale = self.stale_reason(current)
                except Exception as exc:
                    return dict(error=str(exc))
                if stale:
                    return dict(error=stale)
            if hasattr(self.scout, 'resolve_step_failure'):
                self.scout.resolve_step_failure(ident)
            entry['state'] = 'resumed'
            self.save_guards()
            if entry['stage'] == 'planner':
                self.planner[ident]['status'] = 'queued'
                self.save_planner()
                self.start_planner()
            elif entry['stage'] in ('merge', 'commit', 'discard'):
                self.apply[ident]['status'] = 'ready'
                return self.apply_action('scoutdiscard' if entry['stage'] == 'discard' else 'scoutmerge', current)
            elif entry['stage'] in ('apply', 'stale'):
                self.apply[ident]['status'] = 'failed'
                return self.apply_action('scoutapply', current)
        return dict(proposal=self.proposal(self.scout.detail(ident))) if ident != 'scan' else dict(resumed=True)

    def _log(self, kind, detail='', id=None, **extra):
        """Write one Proposer activity row; never raises, and does nothing for an old scout without log_event."""
        try:
            log_event = getattr(self.scout, 'log_event', None)
            if log_event is not None:
                log_event(kind, detail, id=id, **extra)
        except Exception:
            pass

    def flush_log(self):
        """Write rows deferred during construction; call it after _scout_workers_lock is released."""
        if self._reconcile_failures:
            self._reconcile_failures = False
            snapshot = self.scout.snapshot()
            for proposal in snapshot.get('proposals', []):
                if proposal.get('step_failure'):
                    self.guard(proposal['id'], 'review', proposal['step_failure'].get('error', 'review failed'))
            if snapshot.get('step_failure'):
                self.guard('scan', 'scout', snapshot['step_failure'].get('error', 'scan failed'))
            elif self.guards.get('scan', {}).get('state') == 'paused':
                # The scan failure was cleared by a later step (e.g. the proposer daemon): drop the stale pause.
                with self.lock:
                    self.guards.pop('scan', None)
                    self.save_guards()
        rows, self._deferred = self._deferred, []
        for kind, detail, ident, extra in rows:
            self._log(kind, detail, id=ident, **extra)

    def _load_planner(self):
        try:
            with open(os.path.join(self.directory, 'planner.json'), encoding='utf-8') as f:
                entries = json.load(f)
        except FileNotFoundError:
            return {}
        if not isinstance(entries, dict):
            raise ValueError('Invalid scout planner state')
        for ident, entry in entries.items():
            if entry.get('status') in ('queued', 'running'):
                entry.update(status='interrupted', at=time.time())
                self._deferred.append(('planner', '', ident, {'status': 'interrupted'}))
        return entries

    def save_planner(self):
        os.makedirs(self.directory, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix='.planner-', dir=self.directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.planner, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, os.path.join(self.directory, 'planner.json'))
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def save_apply(self):
        os.makedirs(self.directory, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix='.apply-', dir=self.directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.apply, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, os.path.join(self.directory, 'apply.json'))
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def stale_reason(self, current, stage='stale'):
        """'' while the text the proposal cites still matches the scan (sha1 per scout), else the reason.

        Each scout's _review_payload returns None when a cited file is gone or its cited lines changed.
        """
        check = getattr(self.scout, '_review_payload', None)
        if check is None:
            return ''
        try:
            fresh = check(current) is not None
        except Exception as exc:
            self.guard(current['id'], stage, str(exc))
            raise RuntimeError('stale checker failed: ' + str(exc)) from exc
        if fresh:
            return ''
        paths = ', '.join(str(p) for p in current.get('paths') or []) or 'the cited file'
        return f'stale: {paths} changed since the scan; dismiss it and let the scout look again'

    def _git_temp_index(self, index, *args, check=True, timeout=60):
        """Run git against a throwaway index file; returns (returncode, stdout, stderr text)."""
        env = dict(os.environ, GIT_INDEX_FILE=index)
        run = subprocess.run(['git', '--literal-pathspecs', *args], cwd=self.root, env=env,
                             capture_output=True, text=True, timeout=timeout)
        if check and run.returncode:
            raise RuntimeError((run.stderr or run.stdout or 'git failed').strip()[-1000:])
        return run.returncode, run.stdout, (run.stderr or run.stdout or '').strip()

    @staticmethod
    def _new_temp_index():
        """A path for a throwaway index; git needs the file to be absent so it writes a fresh one."""
        fd, index = tempfile.mkstemp(prefix='.merge-index-')
        os.close(fd)
        os.unlink(index)
        return index

    def _dirty_patch_conflict(self, patch):
        """None when the patch applies to both HEAD and the working tree, else git's error text."""
        index = self._new_temp_index()
        try:
            self._git_temp_index(index, 'read-tree', 'HEAD')
            code, _, error = self._git_temp_index(index, 'apply', '--cached', '--check', '--whitespace=nowarn', patch, check=False)
            if code:
                return error or 'patch does not apply to HEAD'
        finally:
            for leftover in (index, index + '.lock'):
                if os.path.exists(leftover):
                    os.unlink(leftover)
        checked = subprocess.run(['git', 'apply', '--check', '--whitespace=nowarn', patch],
            cwd=self.root, capture_output=True, text=True, timeout=60)
        if checked.returncode:
            return (checked.stderr or checked.stdout or 'patch does not apply to the working tree').strip()
        return None

    def _commit_patch_via_temp_index(self, entry, paths, message, git):
        """Commit HEAD + patch from a throwaway index; git commit runs the hooks, signs and moves HEAD itself."""
        old_head = git('rev-parse', 'HEAD').strip()
        index = self._new_temp_index()
        try:
            self._git_temp_index(index, 'read-tree', 'HEAD')
            self._git_temp_index(index, 'apply', '--cached', '--whitespace=nowarn', entry['patch'])
            # Hooks run in the real worktree with this index: a hook that runs git add stages the owner's whole file.
            try:
                self._git_temp_index(index, 'commit', '-q', '-m', message, timeout=600)
            except Exception:
                # git may die (timeout, signal) after HEAD moved: a new HEAD on old_head with our message is the commit.
                head = git('rev-parse', 'HEAD').strip()
                landed = (head != old_head and git('rev-parse', 'HEAD~1').strip() == old_head and
                          git('log', '-1', '--format=%B').strip() == subprocess.run(['git', 'stripspace'], input=message,
                              cwd=self.root, capture_output=True, text=True, timeout=60).stdout.strip())
                if not landed:
                    raise
        finally:
            for leftover in (index, index + '.lock'):
                if os.path.exists(leftover):
                    os.unlink(leftover)
        commit = git('rev-parse', 'HEAD').strip()
        # Real index: make the patch paths match the new HEAD; the owner's working-tree edits stay unstaged.
        # The commit already exists, so a failed reset is a warning, never a retry that would re-apply the patch.
        try:
            git('reset', '-q', '--', *paths)
        except Exception as exc:
            return commit, ('committed, but the index still shows the old ' + ', '.join(paths) +
                            '; run git reset -- ' + ' '.join(paths) + ' (' + str(exc)[-200:] + ')')
        return commit, ''

    def commit_patch(self, ident, current, entry, paths, git):
        usage = self.proposal(current).get('usage', {}).get('total', {})
        total = usage.get('input', 0) + usage.get('output', 0)
        cache = usage.get('cache_read', 0) + usage.get('cache_write', 0)
        def tokens(value):
            if value >= 1e6:
                return f'{value / 1e6:.1f}'.rstrip('0').rstrip('.') + 'M'
            if value >= 1e3:
                return f'{value / 1e3:.1f}'.rstrip('0').rstrip('.') + 'k'
            return str(value)
        token_text = tokens(total) + ('+' if usage.get('partial') else '') + ' tok'
        if cache:
            token_text += ' · ' + tokens(cache) + ' cache'
        message = (f"Proposer: {current.get('title', ident)}\n\nProposal: {ident}\nMode: {self.mode}"
                   f"\nTokens: {token_text}"
                   f"\nPlan: {self.planner.get(ident, {}).get('plan_path', '')}")
        if entry.get('merge_dirty'):
            # The owner has unstaged edits in patch paths: commit only the patch through a throwaway index.
            commit, warning = self._commit_patch_via_temp_index(entry, paths, message, git)
            entry.update(status='applied', reason=warning, commit_sha=commit, at=time.time(), merge_applied=False)
            entry.pop('merge_refusal', None)
            entry.pop('merge_dirty', None)
            return
        # -N is restricted to patch paths; commit -- paths excludes unrelated staged work.
        git('add', '-N', '--', *paths)
        git('commit', '-m', message, '--', *paths)
        entry.update(status='applied', reason='', commit_sha=git('rev-parse', 'HEAD').strip(), at=time.time(), merge_applied=False)
        entry.pop('merge_refusal', None)

    def apply_action(self, kind, current):
        if kind != 'scoutmerge':
            return self._apply_action(kind, current)
        if not self.apply_lock.acquire(blocking=False):
            return dict(error='apply or merge already running for this root')
        try:
            return self._apply_action(kind, current)
        finally:
            self.apply_lock.release()

    def _apply_action(self, kind, current):
        ident = current['id']
        if self.blocked(ident):
            return dict(error='proposal paused or dismissed')
        entry = self.apply.get(ident, {})
        if kind != 'scoutapply':
            if entry.get('status') != 'ready':
                return dict(error='apply not ready')
            if kind == 'scoutdiscard':
                entry.update(status='discarded', reason='', at=time.time())
            else:
                applied = False
                stage = 'merge'
                try:
                    def git(*args):
                        run = subprocess.run(['git', '--literal-pathspecs', *args], cwd=self.root, capture_output=True, text=True, timeout=60)
                        if run.returncode:
                            raise RuntimeError((run.stderr or run.stdout or 'git failed').strip()[-1000:])
                        return run.stdout
                    if entry.get('merge_applied'):
                        applied = True
                        git('apply', '--reverse', '--check', '--whitespace=nowarn', entry['patch'])
                        stage = 'commit'
                        self.commit_patch(ident, current, entry, entry['merge_paths'], git)
                        self.save_apply()
                        return dict(proposal=self.proposal(current))
                    # numstat -z handles spaces, additions, deletions, and both rename paths.
                    raw = (git('apply', '--numstat', '-z', entry['patch']) +
                           git('apply', '--reverse', '--numstat', '-z', entry['patch']))
                    paths = []
                    for record in raw.split('\0'):
                        if not record:
                            continue
                        path = record.split('\t', 2)[-1]
                        if path and path not in paths:
                            paths.append(path)
                    if not paths:
                        raise RuntimeError('empty patch')
                    # Only patch paths git reports are "dirty"; -z records are NUL-separated and renames carry the origin path.
                    reported, untracked = set(), set()
                    records = git('status', '--porcelain', '-z', '--untracked-files=all', '--', *paths).split('\0')
                    index = 0
                    while index < len(records):
                        record = records[index]
                        index += 1
                        if len(record) < 4:
                            continue
                        reported.add(record[3:])
                        if record.startswith('??'):
                            untracked.add(record[3:])
                        if record[0] in 'RC' or record[1] in 'RC':
                            if index < len(records) and records[index]:
                                reported.add(records[index])
                            index += 1
                    dirty_paths = [p for p in paths if p in reported]
                    if not dirty_paths:
                        entry.pop('merge_dirty', None)
                    else:
                        untracked_or_staged = any(p in untracked for p in dirty_paths)
                        if not untracked_or_staged:
                            for p in dirty_paths:
                                cached = subprocess.run(['git', '--literal-pathspecs', 'diff', '--cached', '--quiet', '--', p],
                                    cwd=self.root, capture_output=True, text=True, timeout=60)
                                if cached.returncode:
                                    untracked_or_staged = True
                                    break
                        if untracked_or_staged:
                            entry['merge_refusal'] = ('Merge refused: uncommitted changes in ' + ', '.join(dirty_paths) +
                                ' (staged or untracked). Commit them or Discard this proposal.')
                            self.save_apply()
                            return dict(proposal=self.proposal(current))
                        conflict = self._dirty_patch_conflict(entry['patch'])
                        if conflict is not None:
                            entry['merge_refusal'] = ('Merge refused: the patch conflicts with uncommitted changes in ' +
                                ', '.join(dirty_paths) + '. Commit them or Discard this proposal. ' + conflict[-300:])
                            self.save_apply()
                            return dict(proposal=self.proposal(current))
                        entry['merge_dirty'] = dirty_paths
                    stale = self.stale_reason(current, 'merge')
                    if stale:
                        entry.update(status='failed', reason=stale, at=time.time())
                        self.save_apply()
                        return dict(proposal=self.proposal(current))
                    checked = subprocess.run(['git', 'apply', '--check', '--whitespace=nowarn', entry['patch']],
                        cwd=self.root, capture_output=True, text=True, timeout=60)
                    if checked.returncode:
                        entry['merge_refusal'] = 'Merge refused: ' + (checked.stderr or checked.stdout)[-1000:]
                        self.save_apply()
                        return dict(proposal=self.proposal(current))
                    git('apply', '--whitespace=nowarn', entry['patch'])
                    applied = True
                    entry.update(merge_applied=True, merge_paths=paths)
                    git('apply', '--reverse', '--check', '--whitespace=nowarn', entry['patch'])
                    self.save_apply()
                    stage = 'commit'
                    self.commit_patch(ident, current, entry, paths, git)
                except Exception as exc:
                    reason = 'merge failed: ' + str(exc)
                    if applied:
                        reason += '; applied change left uncommitted'
                    entry.update(reason=reason, at=time.time())
                    self.guard(ident, stage, reason)
            try:
                self.save_apply()
            except Exception as exc:
                self.guard(ident, 'discard' if kind == 'scoutdiscard' else 'merge', str(exc))
            return dict(proposal=self.proposal(current))
        if entry.get('status') in ('queued', 'running', 'ready', 'applied', 'discarded'):
            return dict(error='apply already requested')
        planner = self.proposal(current)['planner']
        path = planner.get('plan_path')
        if current.get('owner', {}).get('decision') != 'agreed' or planner.get('status') != 'done' or not path or not os.path.isfile(path):
            return dict(error='agreed proposal with completed plan required')
        stale = self.stale_reason(current, 'apply')
        if stale:
            # Recorded, not just refused: the row moves to Finished with the reason instead of running an old plan.
            self.apply[ident] = dict(status='failed', reason=stale, at=time.time(), run_dir=None, patch=None, report=None)
            self.save_apply()
            return dict(proposal=self.proposal(current))
        try:
            if _load_planner_launch(self.root)._spend_tripped(self.root):
                return dict(error='spend guard tripped')
        except Exception as exc:
            return dict(error='spend guard unavailable: ' + str(exc)[:300])
        if not self.apply_lock.acquire(blocking=False):
            return dict(error='apply already running for this root')
        self.apply[ident] = dict(self.apply.get(ident, {}), status='queued', reason='', at=time.time(), run_dir=None, patch=None, report=None)
        try:
            self.save_apply()
            self.apply_thread = threading.Thread(target=self._run_apply, args=(ident, current.get('title', ident), path, self.guards.get(ident, {}).get('attempt_id', 0)), daemon=True)
            self.apply_thread.start()
        except Exception:
            self.apply_lock.release()
            raise
        return dict(proposal=self.proposal(current))

    def _run_apply(self, ident, title, plan_path, attempt=None):
        temporary = None
        result = dict(status='failed', reason='apply failed')
        if attempt is None:
            attempt = self.guards.get(ident, {}).get('attempt_id', 0)
        broken = None
        try:
            with self.lock:
                if self.blocked(ident) or self.guards.get(ident, {}).get('attempt_id', 0) != attempt:
                    return
                self.apply[ident].update(status='running', at=time.time())
                self.save_apply()
            with open(plan_path, encoding='utf-8') as f:
                plan = json.load(f)['plan']
            fd, temporary = tempfile.mkstemp(prefix='scout-plan-', suffix='.json')
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(plan, f)
            with open(os.path.join(self.root, '.claude/harness/config.json'), encoding='utf-8') as f:
                checks = json.load(f).get('checks', [])
            argv = [os.path.join(self.root, 'hx'), 'route', 'run', title, '--plan', temporary, '--root', self.root]
            if checks:
                argv += ['--test', ' && '.join(checks)]
            run = subprocess.run(argv, cwd=self.root,
                                 env=voice_env(os.environ, harness_dir=os.path.join(self.root, '.claude', 'harness')),
                                 capture_output=True, text=True, timeout=3600)
            paths = dict(re.findall(r'^\s*(report|patch):[ \t]*(.+)$', run.stdout or '', re.M))
            report = paths.get('report')
            if report:
                report = os.path.abspath(os.path.join(self.root, report.strip()))
            patch = paths.get('patch')
            if patch:
                patch = re.sub(r' \((?:not applied|applied)\)$', '', patch.strip())
            errors = []
            data = None
            if report:
                result.update(report=report, run_dir=os.path.dirname(report))
                try:
                    with open(report, encoding='utf-8') as f:
                        data = json.load(f)
                    if not isinstance(data, dict) or not isinstance(data.get('status'), str):
                        raise ValueError('report lacks a status')
                    patch = patch or data.get('patch')
                    errors = data.get('errors') or []
                except (OSError, ValueError, AttributeError) as exc:
                    broken = 'malformed report.json: ' + str(exc)
            if patch:
                patch = os.path.abspath(os.path.join(self.root, patch))
                result.update(patch=patch, run_dir=result.get('run_dir') or os.path.dirname(patch))
            if isinstance(data, dict) and data.get('status') in ('crashed', 'error', 'runner_error'):
                broken = 'runner error: ' + str(data.get('error') or data['status'])
            if run.returncode < 0:
                broken = 'runner terminated by signal'
            if run.returncode == 7 or (isinstance(data, dict) and (data.get('failure_kind') == 'harness_bug' or data.get('status') == 'harness_bug')):
                broken = 'route harness_bug: ' + (run.stderr or run.stdout or '')[-1000:]
            if run.returncode not in (3, 4, 5) and not isinstance(data, dict):
                broken = broken or 'missing or malformed report.json'
            if run.returncode == 0 and (not patch or not os.path.isfile(patch) or not os.path.getsize(patch)):
                broken = 'empty diff on reported success'
            if run.returncode == 0:
                result.update(status='ready' if patch and os.path.isfile(patch) else 'failed',
                              reason='' if patch and os.path.isfile(patch) else 'no changes')
            elif run.returncode == 5:
                broken = None
                result['reason'] = 'needs fallback approval: the owner runs ./hx route allow-fallback'
            elif run.returncode in (3, 4):
                broken = None
                result['reason'] = 'quota/spend pause'
            else:
                detail = (run.stderr or '\n'.join(map(str, errors)) or run.stdout or 'route run failed').strip()
                result['reason'] = detail.splitlines()[-1][-300:]
        except Exception as exc:
            broken = str(exc)
            result['reason'] = str(exc)[-300:]
        finally:
            try:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)
                with self.lock:
                    self._count_apply_usage(ident, result.get('run_dir'))
                    late = self.blocked(ident) or self.guards.get(ident, {}).get('attempt_id', 0) != attempt
                    if not late:
                        self.apply[ident].update(result, at=time.time())
                    self.save_apply()
                if broken and not late:
                    self.guard(ident, 'apply', broken)
            except Exception as exc:
                self.guard(ident, 'apply', str(exc))
            finally:
                self.apply_lock.release()

    def _count_apply_usage(self, ident, run_dir):
        """Persist the ledger and its run identities together via save_apply."""
        entry = self.apply[ident]
        run_dir = os.path.realpath(run_dir) if run_dir else None
        counted = entry.setdefault('usage_runs', [])
        if run_dir and run_dir in counted:
            return
        try:
            if not run_dir:
                raise ValueError('no report directory')
            with open(os.path.join(run_dir, 'report.json'), encoding='utf-8') as f:
                calls = json.load(f)['calls']
            rec = _scout_usage_sum(*(dict(input=call['fresh'], output=call['out'],
                                         cache_read=call['cached']) for call in calls))
        except (OSError, ValueError, KeyError, TypeError):
            rec = dict(partial=True)
        entry['usage'] = _scout_usage_sum(entry.get('usage'), rec)
        if run_dir:
            counted.append(run_dir)

    def start_planner(self):
        with self.lock:
            if self.planner_thread is None or not self.planner_thread.is_alive():
                self.planner_thread = threading.Thread(target=self._run_planner, daemon=True)
                self.planner_thread.start()

    def _run_planner(self):
        while True:
            with self.lock:
                ident = next((key for key, entry in self.planner.items()
                              if entry.get('status') == 'queued' and not self.blocked(key)), None)
                if ident is None:
                    self.planner_thread = None
                    return
                attempt = self.guards.get(ident, {}).get('attempt_id', 0)
                self.planner[ident].update(status='running', at=time.time())
                self.save_planner()
                self._log('planner', '', id=ident, status='running')
            try:
                # Stale check before planning (owner 2026-11-23): no Fable call for a proposal whose cited text changed.
                stale = self.stale_reason(self.scout.detail(ident), 'planner')
                if stale:
                    raise RuntimeError(stale)
                try:
                    launcher = _load_planner_launch(self.root)
                except Exception as exc:
                    raise RuntimeError('planner launcher not installed: ' + str(exc)) from exc
                plan_env = voice_env(os.environ, harness_dir=os.path.join(self.root, '.claude', 'harness'))
                try:
                    result = launcher.launch(self.root, self.scout.detail(ident),
                                             os.path.join(self.directory, 'plans'), env=plan_env)
                except TypeError as exc:   # an older installed planner_launch.py has no env parameter
                    if 'env' not in str(exc):
                        raise
                    result = launcher.launch(self.root, self.scout.detail(ident),
                                             os.path.join(self.directory, 'plans'))
                result = {key: result.get(key) for key in ('status', 'plan_path', 'error', 'usage', 'failure_kind') if key in result}
            except Exception as exc:
                result = dict(status='failed', plan_path=None, error=str(exc)[:2000], failure_kind=None if str(exc).startswith('stale:') else 'harness_bug')
            late = self.blocked(ident) or self.guards.get(ident, {}).get('attempt_id', 0) != attempt
            if not late and result.get('failure_kind') == 'harness_bug':
                self.guard(ident, 'planner', result.get('error') or 'planner failed')
            with self.lock:
                usage = result.pop('usage', None)
                if usage is not None:
                    self.planner[ident]['usage'] = _scout_usage_sum(self.planner[ident].get('usage'), usage)
                if not late:
                    self.planner[ident].update(result, at=time.time())
                self.save_planner()
                status = result.get('status')
                if status in ('done', 'failed', 'refused'):
                    self._log('planner', str(result.get('plan_path') or str(result.get('error') or '')[:300]),
                              id=ident, status=status)

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def stopping(self):
        return self.stop_thread is not None and self.stop_thread.is_alive()

    def start(self, wait_for=()):
        """Callers hold self.lock. The new loop first waits for wait_for, an unload in flight and the old loop."""
        if self.running() and not self.stop_event.is_set() and not self.stopping():
            return
        waits = list(wait_for)
        if self.stop_thread is not None and self.stop_thread.is_alive():
            waits.append(self.stop_thread)
        if self.thread is not None and self.thread.is_alive():
            waits.append(self.thread)
        event = threading.Event()
        self.stop_event = event
        self.thread = threading.Thread(target=self._run, args=(waits, event), daemon=True)
        self._last_logged = None
        self.thread.start()
        self._log('start')

    def _run(self, waits=(), stop_event=None):
        if stop_event is None:
            stop_event = self.stop_event
        for thread in waits:
            thread.join(330)
        if stop_event.is_set():
            detail = self._saved_detail()
            with self.lock:
                if (self.last or {}).get('state') not in ('stopped', 'error'):   # keep a Stop's own result
                    self.last = dict(state='paused', detail=detail, at=time.time())
            self._log('paused', detail)
            return
        try:
            self.scout.run_forever(stop_event, 10)   # short gap between scout steps; GPU waits use Scout.poll_interval
        except Exception as exc:
            with self.lock:
                self.last = dict(state='error', detail=str(exc), at=time.time())
            self._log('error', str(exc))
            return
        detail = self._saved_detail()
        with self.lock:
            self.last = dict(state='paused', detail=detail, at=time.time())
        if stop_event is not None and stop_event.is_set():
            self._log('paused', detail)

    def _saved_detail(self):
        try:
            cursor = self.scout.snapshot().get('cursor') or {}
            return 'saved at %s:%s' % (cursor['path'], cursor.get('start', 1)) if cursor.get('path') else 'saved'
        except Exception:
            return 'saved'

    def stop(self):
        """Owner Stop: end the loop, save the cursor and unload the models, without blocking the caller."""
        with self.lock:
            # Always end the current loop, also a restart queued behind a stop in flight.
            if self.stop_event is not None:
                self.stop_event.set()
        self._stop_review_child()   # outside the lock: may wait up to 10 s for the review child
        with self.lock:
            if self.stopping():
                return self.stop_thread
            self.stop_thread = threading.Thread(target=self._stop, args=(self.thread,), daemon=True)
            self.stop_thread.start()
            return self.stop_thread

    def _stop(self, thread=None):
        try:
            if thread is not None:
                thread.join(330)
            result = self.scout.stop()
            cursor = result.get('cursor') if isinstance(result, dict) else None
            if isinstance(cursor, dict) and cursor.get('path'):
                detail = 'saved at %s:%s, models unloaded' % (cursor['path'], cursor.get('start'))
            else:
                detail = 'saved, models unloaded'
            last = dict(state='stopped', detail=detail, at=time.time())
            self._log('stop', detail)
        except Exception as exc:
            last = dict(state='error', detail=str(exc), at=time.time())
            self._log('error', str(exc))
        with self.lock:
            self.last = last

    def pause(self):
        """Owner Pause: finish or cut short the current step, unload the reviewer, keep the saved cursor."""
        self.stop_event.set()
        self._log('pause')

    def shutdown(self):
        """Backend exit: stop the loop and free the GPU now if a review batch is running."""
        self.stop_event.set()
        if getattr(self.scout, 'reviewing', False):
            try:
                self.scout.unload_reviewer(attempts=5)
            except Exception:
                pass

    def proposal(self, proposal):
        if proposal is None:
            return None
        result = dict(proposal)
        guard = self.guards.get(result['id'])
        if guard and guard['state'] in ('paused', 'dismissed'):
            result.update(state=guard['state'], paused=dict(guard))
            if guard['state'] == 'dismissed':
                result['owner'] = dict(result.get('owner') or {}, decision='dismissed')
        planner = dict(result.get('planner') or {})
        if planner.get('status') == 'running':
            planner['status'] = 'interrupted'
        result['planner'] = dict(self.planner.get(result['id'], planner))
        result['apply'] = dict(self.apply.get(result['id'], {}))
        source = proposal.get('usage') or {}
        stages = {stage: rec for stage, rec in (
            ('scout', source.get('scout')), ('review', source.get('review')),
            ('planner', result['planner'].get('usage')), ('apply', result['apply'].get('usage')))
                  if rec is not None}
        if stages:
            result['usage'] = dict(stages={stage: _scout_usage_sum(stages.get(stage))
                                          for stage in ('scout', 'review', 'planner', 'apply')},
                                   total=_scout_usage_sum(*stages.values()))
        else:
            result.pop('usage', None)
        return result


def scout_reply(kind, m):
    mode = m.get('mode', 'bugfix')
    if not isinstance(mode, str) or mode not in _SCOUT_MODES:
        return dict(error='Invalid mode')
    try:
        module = _load_scout_module(mode)
    except Exception:
        return dict(error='Proposer not installed')
    try:
        session = m.get('session')
        if not isinstance(session, str) or not session:
            return dict(error='Invalid session')
        root = session_project(session, fallback=False)
        if not root:
            return dict(error='Unknown project')
        root = os.path.realpath(root)
        if kind in ('scoutdetail', 'scoutdecision', 'scoutplan', 'scoutreplan', 'scoutapply', 'scoutmerge', 'scoutdiscard', 'scoutresume', 'scoutdismiss', 'scoutretryreport'):
            proposal_id = m.get('proposal')
            if not isinstance(proposal_id, str) or not (re.fullmatch(r'[0-9a-f]{32}', proposal_id) or (proposal_id == 'scan' and kind in ('scoutresume', 'scoutdismiss', 'scoutretryreport'))):
                return dict(error='Invalid proposal id')
        if kind == 'scoutdecision':
            if type(m.get('revision')) is not int:
                return dict(error='Invalid revision')
            if m.get('decision') not in ('dismissed', 'agreed'):
                return dict(error='Invalid owner decision')
        if kind == 'scoutlog':
            limit = m.get('limit', 200)
            if type(limit) is not int or not 1 <= limit <= 2000:
                return dict(error='Invalid limit')
        key = (root, mode)
        with _scout_workers_lock:
            worker = _scout_workers.get(key)
            if worker is None:
                worker = ScoutWorker(root, module, mode)
                _scout_workers[key] = worker
            if kind == 'scoutrun':
                # One scout loop at a time: stop every other worker, then start this one behind their unloads.
                others = [w for w in _scout_workers.values() if w is not worker and (w.running() or w.stopping())]
                waits = [other.stop() for other in others]
                with worker.lock:
                    worker.start(wait_for=waits)
        worker.flush_log()
        if kind == 'scoutrun':
            return dict(running=True)
        if kind == 'scoutstop':
            worker.stop()
            return dict(stopping=True)
        if kind == 'scoutlog':
            rows = []
            read_activity = getattr(worker.scout, 'read_activity', None)
            if read_activity is not None:
                rows = read_activity(limit)
            return dict(mode=mode, rows=rows)
        for ident in list(worker.guards):
            if worker.guards[ident]['state'] == 'paused':
                worker.schedule_ticket_refresh(ident)
        with worker.lock:
            if kind in ('scoutpause', 'scoutcancel'):
                worker.pause()
                return dict(pausing=True, stopping=True)
            if kind == 'scoutqueue':
                result = worker.scout.snapshot()
                result['scan_paused'] = worker.guards.get('scan')
                result['mode'] = mode
                result['proposals'] = [worker.proposal(p) for p in result['proposals']]
                running = worker.running()
                stopping = worker.stopping()
                result['worker'] = dict(running=running, stopping=stopping,
                                        pausing=running and worker.stop_event.is_set() and not stopping,
                                        last=dict(worker.last),
                                        pending=worker.scout.pending_count(), target=10)
                result['proposer'] = proposer_block()
                return result
            if kind in ('scoutrereview', 'scoutcleardropped'):
                # Review dropped tab bulk buttons: every review-ended proposal with no owner decision.
                bulk = getattr(worker.scout, 'review_end_bulk', None)
                if bulk is None:
                    return dict(error='Proposer too old for bulk actions')
                return dict(count=bulk('rereview' if kind == 'scoutrereview' else 'clear'))
            if proposal_id == 'scan' and kind in ('scoutresume', 'scoutdismiss', 'scoutretryreport'):
                return worker.guard_action(kind, proposal_id)
            current = worker.scout.detail(proposal_id)
            if current is None:
                return dict(error='Unknown proposal')
            if kind in ('scoutresume', 'scoutdismiss', 'scoutretryreport'):
                return worker.guard_action(kind, proposal_id)
            if kind != 'scoutdetail' and worker.blocked(proposal_id):
                return dict(error='proposal paused or dismissed')
            if kind == 'scoutdetail':
                # Nested: a bare proposal carries its own 'id', which clashes with emit()'s request id.
                proposal = worker.proposal(current)
                patch = proposal['apply'].get('patch')
                if patch and proposal['apply'].get('status') == 'ready':
                    try:
                        with open(patch, 'rb') as f:
                            proposal['apply']['text'] = f.read(200 * 1024).decode('utf-8', errors='replace')
                    except OSError as exc:
                        proposal['apply']['text'] = str(exc)
                return dict(proposal=proposal)
            if kind in ('scoutapply', 'scoutmerge', 'scoutdiscard'):
                return worker.apply_action(kind, current)
            if kind == 'scoutreplan':
                if worker.proposal(current)['planner'].get('status') not in ('interrupted', 'failed', 'refused'):
                    return dict(error='planner not retryable', current=worker.proposal(current))
                worker.planner[proposal_id].update(status='queued', plan_path=None, error=None, at=time.time())
                worker.save_planner()
                worker._log('planner', '', id=proposal_id, status='queued')
                worker.start_planner()
                return dict(proposal=worker.proposal(current))
            if kind == 'scoutdecision':
                try:
                    revision = worker.scout.decide(proposal_id, m['decision'], m['revision'])
                except ValueError as exc:
                    return dict(error=str(exc), current=worker.proposal(worker.scout.detail(proposal_id)))
                if m['decision'] == 'agreed':
                    worker.planner[proposal_id] = dict(worker.planner.get(proposal_id, {}), status='queued', plan_path=None,
                                                      error=None, at=time.time())
                    worker.save_planner()
                    worker._log('planner', '', id=proposal_id, status='queued')
                    worker.start_planner()
                if m['decision'] == 'dismissed':
                    try:
                        _announce_path()
                        import proposer_inbox
                        proposer_inbox.dismiss(root, proposal_id)
                    except Exception as exc:
                        worker._log('error', 'proposer inbox dismiss failed: %s' % exc, id=proposal_id)
                return dict(revision=revision, proposal=worker.proposal(worker.scout.detail(proposal_id)))
            if kind == 'scoutplan':
                result = dict(worker.proposal(current)['planner'])
                path = os.path.join(worker.directory, 'plans', proposal_id + '.json')
                try:
                    with open(path, 'rb') as f:
                        result['text'] = f.read(64 * 1024).decode('utf-8', errors='replace')
                except FileNotFoundError:
                    pass
                return result
    except Exception as exc:
        return dict(error=str(exc))


def feed_reply(kind, m):
    if kind in _SCOUT_REQUESTS: return scout_reply(kind, m)
    if kind == 'colab' or kind in _COLAB_ACTIONS: return colab_reply(kind, m)
    if kind in ('tickets','ticket'): return tickets_reply(kind, m)
    if kind == 'lastdecision': return lastdecision_reply(m.get('session'))
    if kind == 'archived': return archived_reply()
    if kind == 'archivedset': return archivedset_reply(m)
    if kind == 'proposerdrive': return proposerdrive_reply(m)
    if kind == 'codexqueue': return codexqueue_reply()
    if kind == 'jobqueue': return jobqueue_reply()
    if kind == 'branches': return branches_reply()
    if kind == 'agenttree': return agenttree_reply()
    if kind == 'images': return images_reply(m.get('feed'))
    if kind == 'image': return image_reply(m.get('path', ''))
    if kind == 'llm': return llm_reply()
    if kind == 'hunyuan': return hunyuan_reply()
    if kind == 'runs': return runs_reply()
    if kind == 'routeruns': return routeruns_reply(session=m.get('session'))
    if kind == 'routerun': return routerun_reply(run=m.get('run'), session=m.get('session'))
    if kind == 'routepick': return routepick_reply(row=m.get('row'), session=m.get('session'))
    if kind == 'routepickset': return routepickset_reply(m, session=m.get('session'))
    if kind == 'routepickclear': return routepickclear_reply(session=m.get('session'))
    if kind == 'codexdiff': return codexdiff_reply(m.get('job', m.get('job_id', m.get('id') if isinstance(m.get('id'), str) and m['id'].startswith('cx-') else None)), m.get('file'))
    if kind == 'activity':
        # No subprocesses or HTTP here; hidden feeds only inspect local metadata.
        images = images_reply()['images']
        runs = file_rows(console_config().get('run_logs', []))[:20]
        h = hunyuan_reply()
        return dict(signatures=dict(images=[(r['path'], r['mtime']) for r in images],
                    runs=[(r['path'], r['mtime']) for r in runs], hunyuan=[h['input'], h['output']],
                    codexdiff=codexdiff_reply(activity=True)))
    if kind == 'tailrun':
        path = m.get('path')
        if path not in [r['path'] for r in runs_reply()['runs']]:
            raise ValueError('unknown run log')
        # glob.escape pins the follower even when the filename contains glob syntax.
        return dict(entry=dict(name='Runs', log=glob.escape(os.path.abspath(os.path.join(PROJECT, path)))))
    raise ValueError('unknown feed')


def claude_refresh_self_test():
    """A Claude quota cache older than CLAUDE_QUOTA_STALE starts one background /usage capture, never two."""
    with tempfile.TemporaryDirectory() as d:
        cache = os.path.join(d, 'quota_cache.json')
        open(os.path.join(d, 'meter.py'), 'w').close()
        calls = []
        spawn = lambda argv, env: calls.append(argv) or type('P', (), {'poll': lambda self: None})()
        _CLAUDE_REFRESH.update(proc=None, last=0.0)
        with open(cache, 'w') as f:
            json.dump(dict(ts=1000.0, panel_text='Current session\n  36% used\n'), f)
        assert not claude_quota_refresh(cache, spawn, now=1000.0 + CLAUDE_QUOTA_RETRY + 1), 'fresh cache starts nothing'
        assert claude_quota_refresh(cache, spawn, now=1000.0 + CLAUDE_QUOTA_STALE + 1)
        assert calls and calls[0][-2:] == [os.path.join(d, 'meter.py'), 'quota'], calls
        assert not claude_quota_refresh(cache, spawn, now=1000.0 + CLAUDE_QUOTA_STALE + 2), 'one at a time'
        _CLAUDE_REFRESH.update(proc=type('P', (), {'poll': lambda self: 0})())
        assert not claude_quota_refresh(cache, spawn, now=1000.0 + CLAUDE_QUOTA_STALE + 3), 'no retry inside the window'
        assert claude_quota_refresh(cache, spawn, now=1000.0 + 3 * CLAUDE_QUOTA_STALE), 'retries after the window'
        os.remove(os.path.join(d, 'meter.py'))
        _CLAUDE_REFRESH.update(proc=None, last=0.0)
        assert not claude_quota_refresh(cache, spawn, now=1000.0 + 9 * CLAUDE_QUOTA_STALE), 'no meter.py, no capture'
        open(os.path.join(d, 'meter.py'), 'w').close()
        with open(cache, 'w') as f:
            json.dump(dict(ts=1000.0, panel_text=''), f)
        _CLAUDE_REFRESH.update(proc=None, last=0.0)
        assert claude_quota_refresh(cache, spawn, now=1000.0 + CLAUDE_QUOTA_RETRY + 1), 'empty panel retried sooner'
    _CLAUDE_REFRESH.update(proc=None, last=0.0)
    with tempfile.TemporaryDirectory() as d:
        state, home = os.path.join(d, 'state'), os.path.join(d, 'home')
        for sub in ('.claude', '.claude-alt'):
            os.makedirs(os.path.join(home, sub))
            open(os.path.join(home, sub, '.credentials.json'), 'w').close()
        os.utime(os.path.join(home, '.claude', '.credentials.json'), (1, 1))
        os.makedirs(state)
        assert claude_account_dir({'CLAUDE_CONFIG_DIR': '/x'}, state, home) == '/x', 'own env wins'
        assert claude_account_dir({}, state, home) == os.path.join(home, '.claude-alt'), 'newest login'
        with open(os.path.join(state, 'session_config_dir'), 'w') as f:
            f.write(os.path.join(home, '.claude') + '\n')
        assert claude_account_dir({}, state, home) == os.path.join(home, '.claude'), "the session's own dir"
        env = claude_capture_env(os.path.join(home, '.claude'), {'CLAUDE_CONFIG_DIR': '/y', 'A': '1'}, home)
        assert 'CLAUDE_CONFIG_DIR' not in env and env['A'] == '1', 'default dir: CLAUDE_CONFIG_DIR unset'
        alt = os.path.join(home, '.claude-alt')
        assert claude_capture_env(alt, {}, home)['CLAUDE_CONFIG_DIR'] == alt, 'other dir passed'
    print('claude refresh self-test: PASS (stale cache refreshed once, fresh cache left alone)')


def gemini_self_test():
    """The limits reply carries today's Gemini requests from the installed harness's route.py."""
    import shutil
    global HARNESS_DIR, GEMINI_STATE_GLOB
    old, old_glob = HARNESS_DIR, GEMINI_STATE_GLOB
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = next(p for p in (os.path.join(here, 'route.py'), os.path.join(here, 'harness', 'route.py')) if os.path.exists(p))
    try:
        with tempfile.TemporaryDirectory() as d:
            HARNESS_DIR = d
            GEMINI_STATE_GLOB = os.path.join(d, '*', '.claude', 'harness', 'state')
            shutil.copy(src, os.path.join(d, 'route.py'))
            # route.py imports sibling modules at load (contract_gate 1.0.270, route_diag 1.0.369); an install ships
            # them beside it. Copy every one its top-level imports name, or the exec fails.
            with open(src) as f:
                mods = set(re.findall(r'^import (\w+)', f.read(), re.M))
            for mod in sorted(m + '.py' for m in mods):
                sib = os.path.join(os.path.dirname(src), mod)
                if os.path.exists(sib):
                    shutil.copy(sib, os.path.join(d, mod))
            os.makedirs(os.path.join(d, 'state', 'gemini'))
            now = time.time()
            with open(os.path.join(d, 'state', 'gemini', 'usage.json'), 'w') as f:
                json.dump([[now, 'gemini-3.5-flash-lite', False], [now, 'gemini-3.8-flash', True]], f)
            with open(os.path.join(d, 'config.json'), 'w') as f:
                json.dump(dict(gemini=dict(daily_limits={'gemini-3.8-flash': 25})), f)
            g = gemini_usage_reply()
            rows = {m['model']: m for m in g['models']}
            assert rows['gemini-3.5-flash-lite']['used'] == 1 and rows['gemini-3.8-flash']['limit'] == 25, g
            assert rows['gemini-3.8-flash']['limited'] and g['reset'] > now, g
            # Another project's log on the same free key counts too (bug 2026-11-23: meter stuck at 0%).
            other = os.path.join(d, 'proj', '.claude', 'harness', 'state')
            os.makedirs(os.path.join(other, 'route'))
            with open(os.path.join(other, 'route', 'health.json'), 'w') as f:
                json.dump(dict(free_log=[[now], [now]]), f)
            rows = {m['model']: m for m in gemini_usage_reply()['models']}
            assert rows['gemini-3.5-flash-lite']['used'] == 3 and rows['gemini-3.8-flash']['used'] == 1, rows
            os.remove(os.path.join(d, 'route.py'))
            _ROUTE.clear()
            assert gemini_usage_reply() is None
            plan = gemini_plan_parse('Gemini Models\tWeekly Limit Remaining\t87%\t2026-11-27T13:11:54Z\n'
                                     'Gemini Models\tFive Hour Limit Remaining\t73%\t2026-11-21T06:13:53Z\njunk\n', 5.0)
            assert [(r['group'], r['window'], r['used']) for r in plan['rows']] == [
                ('Gemini Models', 'wk', 13.0), ('Gemini Models', '5h', 27.0)], plan
            assert gemini_plan_parse('nothing', 1.0) is None and gemini_plan_reply(os.path.join(d, 'none.tsv')) is None
    finally:
        HARNESS_DIR, GEMINI_STATE_GLOB = old, old_glob
        _ROUTE.clear()
    print('gemini self-test: PASS (explore log counted, other projects summed, config limit, missing route.py gives None)')


def batch_c_self_test():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        resume = os.path.join(d, 'RESUME.md')
        with open(resume, 'w') as f:
            f.write('# R\n## CP1 (2026-11-01 10:00)\nx\n## CP2 (2026-11-02 11:30)\ny\n## CP3 no time\nz\n')
        entries = cp_entries(resume)
        assert [e['n'] for e in entries] == [3, 2, 1], entries
        assert entries[1]['time'] == time.mktime(time.strptime('2026-11-02 11:30', '%Y-%m-%d %H:%M'))
        assert entries[0]['time'] is not None and entries[0]['title'].startswith('CP3')
        assert cp_entries(os.path.join(d, 'missing')) == []
        os.makedirs(os.path.join(d, '.claude', 'harness'))
        with open(os.path.join(d, '.claude', 'harness', 'config.json'), 'w') as f:
            json.dump(dict(window=1000000, ceiling=0.2, resume='RESUME.md'), f)
        info = project_info(d)
        assert info['ceiling'] == 200000 and info['cp_time'] == entries[0]['time']
        transcript = os.path.join(d, 't.jsonl')
        with open(transcript, 'w') as f:
            f.write(json.dumps(dict(type='assistant', message=dict(content=[dict(type='tool_use', name='Bash', input=dict(command='ls -la'))]))) + '\n')
            f.write(json.dumps(dict(type='user', message=dict(content='x'))) + '\n')
        assert transcript_tool_line(transcript) == 'Bash: ls -la'
        assert transcript_tool_line(os.path.join(d, 'none')) == ''
    cols = codex_columns([dict(id='cx-1', state='QUEUED'), dict(id='cx-2', state='READY'), dict(id='cx-3', state='RUNNING'),
                          dict(id='cx-4', state='WAITING_FOR_REVIEW'), dict(id='cx-5', state='FAILED')])
    assert [len(cols[k]) for k in ('queued', 'running', 'done')] == [2, 1, 2]
    global HARNESS_DIR
    old = HARNESS_DIR
    try:
        with tempfile.TemporaryDirectory() as d:
            HARNESS_DIR = d
            os.makedirs(os.path.join(d, 'state', 'codex', 'jobs', 'cx-1'))
            with open(os.path.join(d, 'state', 'codex', 'queue.json'), 'w') as f:
                json.dump(dict(tasks={'cx-1': dict(state='RUNNING', started=time.time())}), f)
            with open(os.path.join(d, 'state', 'codex', 'jobs', 'cx-1', 'events.jsonl'), 'w') as f:
                for i in range(3):
                    f.write(json.dumps(dict(type='item.completed', item=dict(type='agent_message', text='step %d' % i))) + '\n')
            reply = codexqueue_reply()
            assert reply['rows'][0]['events'] == 3 and reply['rows'][0]['last'] == 'step 2', reply
            assert len(reply['columns']['running']) == 1
    finally:
        HARNESS_DIR = old
    print('batch C self-test: PASS (3 CP entries newest first, ceiling, tool line, kanban columns, event progress)')


def b2_self_test():
    import tempfile
    global PROJECT, HARNESS_DIR
    old_project, old_harness = PROJECT, HARNESS_DIR
    with tempfile.TemporaryDirectory() as d:
        try:
            PROJECT, HARNESS_DIR = d, os.path.join(d, '.claude', 'harness')
            os.makedirs(HARNESS_DIR)
            with open(os.path.join(HARNESS_DIR, 'config.json'), 'w') as f:
                json.dump(dict(console=dict(image_feeds=[dict(name='test', glob='*.png')], run_logs=['runs/*.log'])), f)
            with open(os.path.join(d, 'ok.png'), 'wb') as f: f.write(b'png')
            assert image_reply('ok.png')['data'] == base64.b64encode(b'png').decode()
            with open(os.path.join(d, 'large.png'), 'wb') as f:
                f.truncate(8 * 1024 * 1024)
            encode(dict(type='image', **image_reply('large.png')))
            with open(os.path.join(d, 'large.png'), 'ab') as f:
                f.write(b'x')
            try: image_reply('large.png')
            except ValueError: pass
            else: raise AssertionError('image size guard')
            os.symlink('/etc/hosts', os.path.join(d, 'escape.png'))
            for path in ('../escape.png', 'escape.png', 'not-allowed.jpg'):
                try: image_reply(path)
                except ValueError: pass
                else: raise AssertionError('path guard: '+path)
            os.makedirs(os.path.join(d, 'runs'))
            with open(os.path.join(d, 'runs', 'test-20261119-123456.log'), 'w') as f: f.write('first\nlast\n')
            assert runs_reply()['runs'][0]['last_line'] == 'last'
            work = os.path.join(HARNESS_DIR, 'state', 'codex', 'wt', 'cx-999')
            os.makedirs(work)
            def git(*args): subprocess.run(['git', '-C', work, *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            git('init'); git('config', 'user.email', 'test@example.invalid'); git('config', 'user.name', 'test')
            with open(os.path.join(work, 'file'), 'w') as f: f.write('before\n')
            git('add', 'file'); git('commit', '-m', 'test')
            with open(os.path.join(work, 'file'), 'w') as f: f.write('after\n')
            with open(os.path.join(HARNESS_DIR, 'state', 'codex', 'queue.json'), 'w') as f:
                json.dump(dict(tasks={'cx-999': dict(id='cx-999', state='RUNNING')}), f)
            reply = codexdiff_reply(file='file')
            assert reply['files'] == ['file'] and '+after' in reply['diff'] and 'file' in reply['stat']
            slot = parse_slots([dict(id=2, is_processing=True, n_ctx=8192, n_decoded=12, prompt='x'*300, timings=dict(predicted_per_second=42))])[0]
            assert slot['tokens_per_second'] == 42 and len(slot['prompt']) == 200 and slot['n_decoded'] == 12
        finally:
            PROJECT, HARNESS_DIR = old_project, old_harness
    print('B2 self-test: PASS (image guards + symlink, temp git diff, run logs, canned slots)')



NOTIFY_KINDS = ('waiting', 'permission', 'review', 'spend', 'run')


def notification_preferences(off):
    if not isinstance(off, list) or len(off) > 16 or any(
            not isinstance(kind, str) or kind not in NOTIFY_KINDS for kind in off):
        raise ValueError('invalid notification kinds')
    return list(dict.fromkeys(off))


class Notifier:
    """One poller, bounded event history; no protocol writes through the fatal queue path."""
    def __init__(self, service):
        self.service = service
        self.seen = {}
        self.seeded = False
        self.running = {}

    def scan(self):
        events = []
        def event(identity, kind, title, body, session=None):
            events.append(dict(id=identity, kind=kind, title=title, body=body, session=session))
        for row in inventory():
            mode = row.get('attention')
            if mode in ('waiting', 'permission'):
                event('%s:attention:%s:%s' % (row['session'], mode, row.get('attention_since')),
                      mode, 'Salacious Harness: ' + mode, row.get('name', row['session']), row['session'])
        for row in codexqueue_reply()['rows']:
            if row['state'] == 'WAITING_FOR_REVIEW':
                event(row['id'] + ':WAITING_FOR_REVIEW', 'review', 'Codex review ready', row['id'] + ': ' + row['title'])
        latch = os.path.join(HARNESS_DIR, 'state', 'spend', 'tripped.json')
        try:
            with open(latch) as f:
                trip = json.load(f)
            event('spend:' + str(trip['time']), 'spend', 'Spend guard tripped', str(trip.get('reason', 'Spend limit reached')))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        rows = runs_reply()['runs']
        # runs_reply calls a log "running" for 5 s after its last write; a quiet stretch is not an end,
        # so a run counts as finished only after 30 s without output.
        running = {}
        for row in rows:
            if row['running'] or (self.running.get(row['path']) and time.time() - row['mtime'] < 30):
                running[row['path']] = True
            elif self.running.get(row['path']):
                event('run:%s:%s' % (row['path'], row['mtime']), 'run', 'Pipeline run finished', row['path'])
        self.running = running
        for item in events:
            identity = item['id']
            if identity in self.seen:
                continue
            self.seen[identity] = None
            while len(self.seen) > 500:
                del self.seen[next(iter(self.seen))]
            if self.seeded and self.service.generation is not None and item['kind'] not in self.service.notify_off:
                message = dict(v=VERSION, generation=self.service.generation, pane=None, type='notify', **item)
                # Atomic occupancy check + insertion, reserving 32 slots for protocol traffic.
                with self.service.out.not_full:
                    if self.service.out._qsize() >= 224:
                        print('console notifier: dropped notification (outbound queue busy)', file=sys.stderr)
                    else:
                        self.service.out._put(message)
                        self.service.out.unfinished_tasks += 1
                        self.service.out.not_empty.notify()
        self.seeded = True

    def run(self):
        while True:
            try:
                self.scan()
            except Exception as exc:
                print('console notifier: ' + str(exc), file=sys.stderr)
            time.sleep(3)


def notifier_self_test():
    global inventory, codexqueue_reply, runs_reply, HARNESS_DIR
    old = inventory, codexqueue_reply, runs_reply, HARNESS_DIR
    try:
        with tempfile.TemporaryDirectory() as temp:
            HARNESS_DIR = temp
            sessions = [dict(session='$1', name='test', attention='waiting', attention_since=1)]
            tasks = []
            runs = [dict(path='run.log', mtime=1, running=True)]
            inventory = lambda: sessions
            codexqueue_reply = lambda: dict(rows=tasks)
            runs_reply = lambda: dict(runs=runs)
            class Stub:
                notify_off = []
                generation = 1
                out = queue.Queue(256)
            service = Stub()
            notifier = Notifier(service)
            notifier.scan()
            assert service.out.empty()
            sessions[0]['attention_since'] = 2
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'waiting'
            notifier.scan()
            assert service.out.empty()
            tasks.append(dict(id='cx-1', state='RUNNING', title='test'))
            notifier.scan()
            tasks[0]['state'] = 'WAITING_FOR_REVIEW'
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'review'
            assert notification_preferences(['review', 'review']) == ['review']
            for invalid in (None, 'review', ['unknown'], [None], ['run'] * 17):
                try:
                    notification_preferences(invalid)
                except ValueError:
                    pass
                else:
                    raise AssertionError('accepted invalid notification preferences')
            replies = []
            service.emit = lambda kind, **fields: replies.append(dict(type=kind, **fields))
            frame = dict(v=VERSION, id=1, generation=1, session=None, pane=None, type='notifyprefs')
            Service.handle(service, dict(frame, off=['unknown']))
            assert replies.pop()['type'] == 'error'
            Service.handle(service, dict(frame, off=['review']))
            assert replies.pop()['off'] == ['review']
            tasks.append(dict(id='cx-muted', state='WAITING_FOR_REVIEW', title='muted'))
            notifier.scan()
            assert service.out.empty()
            Service.handle(service, dict(frame, off=[]))
            notifier.scan()
            assert service.out.empty()
            tasks.append(dict(id='cx-new', state='WAITING_FOR_REVIEW', title='new'))
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'review'
            print('notifyprefs self-test: PASS (validation, echo, skip, no flood after re-enable)')
            latch = os.path.join(temp, 'state', 'spend', 'tripped.json')
            os.makedirs(os.path.dirname(latch))
            with open(latch, 'w') as f:
                json.dump(dict(time=1), f)
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'spend'
            notifier.scan()
            assert service.out.empty()
            runs[0].update(running=False, mtime=time.time())
            notifier.scan()
            assert service.out.empty()
            runs[0].update(running=False, mtime=2)
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'run'
            with open(latch, 'w') as f:
                json.dump(dict(time=2), f)
            notifier.scan()
            assert service.out.get_nowait()['kind'] == 'spend'
            with open(latch, 'w') as f:
                json.dump(dict(time=3), f)
            for _ in range(224):
                service.out.put_nowait({})
            notifier.scan()
            assert service.out.qsize() == 224
    finally:
        inventory, codexqueue_reply, runs_reply, HARNESS_DIR = old
    print('notifier self-test: PASS (seed, attention dedupe, review, spend, run, queue reserve)')


PASTE_MAX = 20 * 1024 * 1024
PASTE_CHUNK = 768 * 1024
PASTE_TYPES = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}
PASTE_NAME = re.compile(r'paste-\d{8}-\d{6}-[0-9a-f]{6}\.(png|jpg|webp)')
CLIP_SCRIPT = """Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$image = [System.Windows.Forms.Clipboard]::GetImage()
if ($null -ne $image) {
  $path = [System.IO.Path]::GetTempFileName()
  try { $image.Save($path, [System.Drawing.Imaging.ImageFormat]::Png); Write-Output $path }
  finally { $image.Dispose() }
}
"""


def prune_pastes():
    directory = os.path.join(HARNESS_DIR, 'state', 'paste')
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if PASTE_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    try:
                        if entry.stat(follow_symlinks=False).st_mtime < time.time() - 7 * 86400:
                            os.unlink(entry.path)
                    except FileNotFoundError:
                        pass
    except OSError:
        pass


def clipboard_image():
    try:
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Sta',
                                 '-Command', CLIP_SCRIPT], capture_output=True, timeout=10, check=True)
    except FileNotFoundError:
        raise ValueError('no Windows clipboard') from None
    except subprocess.TimeoutExpired:
        raise ValueError('clipboard read timed out') from None
    except subprocess.CalledProcessError:
        raise ValueError('clipboard read failed') from None
    windows_path = result.stdout.decode('utf-8-sig').strip()
    if not windows_path:
        raise ValueError('clipboard has no image')
    try:
        path = subprocess.run(['wslpath', '-u', windows_path], capture_output=True,
                              timeout=10, check=True).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError('clipboard path conversion failed') from None
    try:
        with open(path, 'rb') as stream:
            data = stream.read(PASTE_MAX + 1)
        if len(data) > PASTE_MAX:
            raise ValueError('image too large')
        return data
    finally:
        os.unlink(path)


def paste_magic(data, mime):
    return (mime == 'image/png' and data.startswith(b'\x89PNG') or
            mime == 'image/jpeg' and data.startswith(b'\xff\xd8\xff') or
            mime == 'image/webp' and data.startswith(b'RIFF') and data[8:12] == b'WEBP')


def git_run(cwd, *args, bounded=False):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    with subprocess.Popen(['git', '-C', cwd, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as process:
        if not bounded:
            try:
                data, _ = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            return process.returncode, data, False
        data = bytearray()
        deadline = time.monotonic() + 5
        try:
            while len(data) < 1024 * 1024:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired('git', 5)
                chunk = os.read(process.stdout.fileno(), min(65536, 1024 * 1024 - len(data)))
                if not chunk:
                    process.wait(timeout=max(0.001, deadline - time.monotonic()))
                    return process.returncode, bytes(data), False
                data.extend(chunk)
            process.kill()
            process.wait()
            return 0, bytes(data), True
        except BaseException:
            process.kill()
            process.wait()
            raise


# Branches feed: local refs only, no network; ahead/behind is against the upstream ref as last updated.
BRANCHES_TTL = 20
BRANCHES_MAX = 50
WORKTREES_MAX = 20
_BRANCHES_CACHE = {}
_TRACK_RE = re.compile(r'(ahead|behind) (\d+)')


def branch_track(track):
    """Parse %(upstream:track): '[ahead 1, behind 2]', '[gone]' or ''."""
    counts = dict((k, int(n)) for k, n in _TRACK_RE.findall(track or ''))
    return counts.get('ahead', 0), counts.get('behind', 0), track.strip() == '[gone]'


def branch_repo(path):
    """One repo row for a session path, from at most 4 git calls; returns (common_dir, row)."""
    row = dict(name=os.path.basename(path.rstrip('/')) or path, path=path, top=None, error=None,
               head=None, detached=False, dirty=False, branches=[], worktrees=[], more=0)
    try:
        code, data, _ = git_run(path, 'rev-parse', '--path-format=absolute', '--git-common-dir', '--show-toplevel')
        lines = os.fsdecode(data).splitlines()
        if code or len(lines) < 2:
            row['error'] = 'not a repo'
            return None, row
        common, top = lines[0], lines[1]
        row['top'] = top
        sep = '%00'
        code, refs, _ = git_run(top, 'for-each-ref', 'refs/heads', '--format=' + sep.join((
            '%(HEAD)', '%(refname:short)', '%(upstream:short)', '%(upstream:track)', '%(committerdate:unix)')))
        code_w, wt, _ = git_run(top, 'worktree', 'list', '--porcelain')
        code_s, status, truncated = git_run(top, 'status', '--porcelain=v1', '-z', '--untracked-files=no', bounded=True)
    except subprocess.TimeoutExpired:
        row['error'] = 'timeout'
        return None, row
    except OSError:
        row['error'] = 'not a repo'
        return None, row
    worktrees = []
    for block in os.fsdecode(wt if not code_w else b'').split('\n\n'):
        item = dict(path=None, branch=None, head=None, detached=False, locked=False, prunable=False)
        for line in block.splitlines():
            key, _, value = line.partition(' ')
            if key == 'worktree': item['path'] = value
            elif key == 'HEAD': item['head'] = value[:7]
            elif key == 'branch': item['branch'] = value[len('refs/heads/'):] if value.startswith('refs/heads/') else value
            elif key in ('detached', 'locked', 'prunable'): item[key] = True
        if item['path']:
            worktrees.append(item)
    by_branch = {w['branch']: w['path'] for w in worktrees if w['branch']}
    branches = []
    for line in os.fsdecode(refs if not code else b'').splitlines():
        parts = line.split('\0')
        if len(parts) != 5:
            continue
        mark, name, upstream, track, when = parts
        ahead, behind, gone = branch_track(track)
        branches.append(dict(name=name, current=mark == '*', upstream=upstream or None, ahead=ahead,
                             behind=behind, gone=gone, time=int(when) if when.isdigit() else 0,
                             worktree=by_branch.get(name)))
    current = next((br for br in branches if br['current']), None)
    here = next((w for w in worktrees if w['path'] == top), None)
    row['detached'] = current is None
    row['head'] = current['name'] if current else (here['head'] if here else None)
    row['dirty'] = not code_s and (truncated or bool(status))
    if worktrees:
        row['name'] = os.path.basename(worktrees[0]['path'].rstrip('/')) or row['name']
    keep = lambda br: (br['current'] or br['worktree'] or br['ahead'] or br['behind'] or br['gone']
                       or not br['upstream'])
    branches.sort(key=lambda br: (not keep(br), -br['time']))
    row['branches'] = branches[:BRANCHES_MAX]
    row['worktrees'] = worktrees[:WORKTREES_MAX]
    row['more'] = max(0, len(branches) - BRANCHES_MAX) + max(0, len(worktrees) - WORKTREES_MAX)
    return common, row


def branches_reply():
    """Branch and worktree rows for the repos of live tmux sessions, one row per git common dir."""
    try:
        lines = tmux('list-sessions', '-F', '#{q:session_name} #{q:session_path}').decode().splitlines()
    except (ValueError, OSError, subprocess.TimeoutExpired):
        lines = []
    repos, seen, commons = [], set(), set()
    now = cache_clock()
    for line in lines:
        try:
            _, path = shlex.split(line)
        except ValueError:
            continue
        if path in seen:
            continue
        seen.add(path)
        hit = _BRANCHES_CACHE.get(path)
        if hit and now - hit[0] < BRANCHES_TTL:
            common, row = hit[1], hit[2]
        else:
            common, row = branch_repo(path)
            _BRANCHES_CACHE[path] = (now, common, row)
        if common is not None:
            if common in commons:
                continue
            commons.add(common)
        repos.append(row)
    return dict(repos=repos)


def git_snapshot(session):
    cwd = os.fsdecode(tmux('display-message', '-p', '-t', session, '#{pane_current_path}')).rstrip('\n')
    code, data, _ = git_run(cwd, 'rev-parse', '--show-toplevel')
    if code:
        return dict(top=None)
    top = os.fsdecode(data).rstrip('\n')
    code, data, _ = git_run(top, 'symbolic-ref', '--short', '-q', 'HEAD')
    if code:
        code, data, _ = git_run(top, 'rev-parse', '--short', 'HEAD')
    branch = data.decode('utf-8', 'replace').strip()
    code, data, capped = git_run(top, 'status', '--porcelain=v1', '-z', '--untracked-files=normal', bounded=True)
    if code:
        raise ValueError('git status failed')
    entries = data.split(b'\0')[:-1]
    count, index = 0, 0
    while index < len(entries):
        entry = entries[index]
        count += 1
        index += 2 if b'R' in entry[:2] or b'C' in entry[:2] else 1
    dirty = '1000+' if capped or count > 1000 else count
    code, data, _ = git_run(top, 'rev-list', '--left-right', '--count', '@{u}...HEAD')
    behind, ahead = map(int, data.split()) if code == 0 else (None, None)
    code, data, _ = git_run(top, 'log', '--oneline', '-5', '--no-decorate')
    commits = [''.join(c for c in line if c.isprintable())[:120]
               for line in data.decode('utf-8', 'replace').splitlines()]
    return dict(top=top, branch=branch, dirty=dirty, behind=behind, ahead=ahead, commits=commits)



# Core data is deliberately independent of terminal formatting and tail selection.
def core_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')


def core_path(path, cwd, root):
    if not isinstance(path, str):
        return None
    full = os.path.realpath(os.path.join(cwd, path))
    try:
        return os.path.relpath(full, root).replace(os.sep, '/') if os.path.commonpath([root, full]) == root else None
    except ValueError:
        return None


def core_summary(graph):
    groups, nodes, pairs = {}, {}, {}
    for node in graph['nodes']:
        cid = node.get('community')
        if not isinstance(cid, int):
            continue
        group = groups.setdefault(cid, dict(id=cid, name=str(node.get('community_name', cid)), size=0, files=set()))
        group['name'] = min(group['name'], str(node.get('community_name', cid)))
        group['size'] += 1
        path = node.get('source_file')
        if isinstance(path, str) and not os.path.isabs(path) and '..' not in path.split('/'):
            group['files'].add(path.removeprefix('./'))
        nodes[node['id']] = cid
    for edge in graph.get('links', []):
        a, b = nodes.get(edge['source']), nodes.get(edge['target'])
        if a is not None and b is not None and a != b:
            key = tuple(sorted((a, b)))
            pairs[key] = pairs.get(key, 0) + 1
    return dict(clusters=[dict(g, files=sorted(g['files'])) for _, g in sorted(groups.items())],
                links=[[a, b, n] for (a, b), n in sorted(pairs.items())])


class CoreGraph:
    def __init__(self):
        self.stamp = None
        self.checked = -float('inf')
        self.value = dict(status='missing', clusters=[], links=[])
        self.revision = hashlib.sha256(core_bytes(self.value)).hexdigest()[:20]
        self.files = {}

    def refresh(self, root, now):
        if now - self.checked < 1:
            return
        self.checked = now
        path = os.path.join(root, 'graphify-out', 'graph.json') if root else None
        try:
            st = os.stat(path) if path else None
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino) if st else None
            if stamp == self.stamp and self.value['status'] == 'ready':
                return
            if not st:
                raise FileNotFoundError()
            raw = read_bounded(path, MAX_GRAPH_FILE_BYTES)
            if not stat.S_ISREG(st.st_mode) or raw is None:
                raise FileNotFoundError()
            value = dict(status='ready', **core_summary(json.loads(raw)))
            after = os.stat(path)
            if stamp != (after.st_mtime_ns, after.st_size, after.st_ino):
                return  # Writer changed it during parsing; retry next poll.
            self.stamp = stamp
        except FileNotFoundError:
            value = dict(status='missing' if root else 'not_repository', clusters=[], links=[])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            value = dict(status='malformed', clusters=[], links=[])
        self.value = telemetry_reply('core_graph', value)
        self.revision = hashlib.sha256(core_bytes(self.value)).hexdigest()[:20]
        self.files = {}
        for group in value['clusters']:
            for filename in group['files']:
                self.files.setdefault(filename, []).append(group['id'])

    def lookup(self, path, cwd, root, scope=False):
        path = core_path(path, cwd, root)
        if path is None:
            return []
        if not scope:
            return self.files.get(path, [])[:16]
        import fnmatch
        ids = set()
        for filename in list(self.files)[:20000]:
            if path == '.' or filename == path or filename.startswith(path.rstrip('/') + '/') or fnmatch.fnmatchcase(filename, path):
                ids.update(self.files[filename])
        return sorted(ids)[:16]


class CoreCursor:
    """Start at EOF, including after replacement/truncation. Never replay history."""
    def __init__(self):
        self.identity, self.offset, self.pending = None, 0, b''
        self.dropping = False
        self.complete = True

    def poll(self, path):
        try:
            with open(path, 'rb') as stream:
                st = os.fstat(stream.fileno())
                identity = (st.st_dev, st.st_ino)
                if identity != self.identity or st.st_size < self.offset:
                    self.identity, self.offset, self.pending = identity, st.st_size, b''
                    self.dropping = False
                    return []
                if st.st_size - self.offset > MAX_LOG_TAIL_BYTES:
                    chunk, self.complete = read_tail_bounded(path, MAX_LOG_TAIL_BYTES)
                    chunk = chunk or b''
                    self.pending = b''
                    self.offset = st.st_size
                else:
                    stream.seek(self.offset)
                    chunk = stream.read(MAX_LOG_TAIL_BYTES)
                    self.offset = stream.tell()
        except OSError:
            self.complete = False
            return []
        lines = (self.pending + chunk).split(b'\n')
        self.pending = lines.pop()
        if self.dropping:
            if lines:
                lines.pop(0)
                self.dropping = False
            else:
                self.pending = b''
        if len(self.pending) > MAX_LOG_TAIL_BYTES:
            self.pending, self.dropping = b'', True
            self.complete = False
        records = []
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
            except (ValueError, UnicodeError):
                pass
        return records


def core_command_clusters(command, cwd, root, graph):
    """Clusters of repository files named in a shell command. Nothing is run; `cd` is followed."""
    if not isinstance(command, str) or not graph.files or not isinstance(cwd, str):
        return []
    try:
        lexer = shlex.shlex(command[:20000], posix=True, punctuation_chars=';&|()<>')
        lexer.whitespace_split = True
        words = list(lexer)[:400]
    except ValueError:
        return []
    ids, after_cd = [], False
    for word in words:
        if not word.strip(';&|()<>'):
            after_cd = False
            continue
        word = os.path.expanduser(word)
        if after_cd:
            cwd, after_cd = os.path.join(cwd, word), False
            continue
        if word == 'cd':
            after_cd = True
            continue
        if word.startswith('-') or len(word) > 1024:
            continue
        for cid in graph.lookup(word, cwd, root):
            if cid not in ids:
                ids.append(cid)
        if len(ids) >= 16:
            break
    return ids[:16]


def core_events(record, agent, role, graph, root, usage_state=None):
    cwd = record.get('cwd') or root
    if not isinstance(cwd, str):
        cwd = root
    events = []
    def add(kind, path=None, scope=False, tokens=None, clusters=None):
        events.append(dict(agent=agent, role=role, kind=kind,
                           clusters=clusters if clusters is not None else graph.lookup(path, cwd, root, scope) if path else [],
                           toolDelta=int(kind != 'thinking'), tokenDelta=tokens))
    message = record.get('message', {})
    if not isinstance(message, dict):
        message = {}
    content = message.get('content', [])
    if isinstance(content, list):
        for block in content[:256]:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'thinking':
                add('thinking')
            elif block.get('type') == 'tool_use':
                args = block.get('input', {})
                if not isinstance(args, dict):
                    args = {}
                name = str(block.get('name', '')).lower()
                kind = {'read':'read', 'grep':'search', 'glob':'search', 'edit':'edit', 'write':'write', 'multiedit':'edit'}.get(name, 'tool')
                if name == 'bash' or (name.endswith('ctx_execute') and args.get('language') == 'shell'):
                    # Shell commands light the clusters of repository files they name.
                    ids = core_command_clusters(args.get('command') if name == 'bash' else args.get('code'), cwd, root, graph)
                    add('read' if ids else 'tool', clusters=ids)
                else:
                    add(kind, args.get('file_path') or args.get('path') or ('.' if kind == 'search' else None), kind == 'search')
    item = record.get('item', {})
    if isinstance(item, dict) and record.get('type') == 'item.completed':
        typ = item.get('type')
        if typ == 'reasoning':
            add('thinking')
        elif typ == 'command_execution':
            # Shell syntax is ambiguous: attribute only simple, recognizable commands.
            command = item.get('command', '')
            try:
                words = shlex.split(command)
                if len(words) == 3 and words[0] in ('bash', '/bin/bash', 'sh', '/bin/sh') and words[1] in ('-lc', '-c'):
                    words = shlex.split(words[2])
                simple = not re.search(r'[;&|<>$`\n]', command)
                name = os.path.basename(words[0]) if words else ''
                kind = 'read' if name in ('cat', 'head', 'tail', 'sed') else 'search' if name in ('rg', 'grep', 'find') else 'tool'
                paths = [w for w in words[1:] if not w.startswith('-')]
                if simple and paths and kind != 'tool':
                    add(kind, paths[-1], kind == 'search')
                else:
                    ids = core_command_clusters(command, cwd, root, graph)
                    add('read' if ids else kind, clusters=ids)
            except ValueError:
                add('tool')
        elif typ in ('file_change', 'tool_call', 'mcp_tool_call'):
            if typ == 'file_change':
                for change in item.get('changes', [])[:64]:
                    if isinstance(change, dict):
                        add('write' if change.get('kind') == 'add' else 'edit', change.get('path'))
            else:
                name = str(item.get('name', item.get('tool', ''))).lower()
                args = item.get('arguments', {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                if not isinstance(args, dict):
                    args = {}
                kind = {'read':'read', 'grep':'search', 'edit':'edit', 'write':'write'}.get(name, 'tool')
                add(kind, args.get('file_path') or args.get('path'), kind == 'search')
    usage = record.get('usage') if record.get('type') == 'turn.completed' else message.get('usage')
    if isinstance(usage, dict):
        parts = [usage.get(k) for k in ('input_tokens', 'output_tokens')]
        if all(type(v) is int and v >= 0 for v in parts):
            total = sum(parts, 0)
            deduped = False
            message_id = message.get('id')
            if usage_state is not None and isinstance(message_id, str):
                previous = usage_state.get(message_id, 0)
                deduped = previous > 0 and total <= previous
                usage_state[message_id] = max(previous, total)
                total = max(0, total - previous)
                if len(usage_state) > 4096:
                    usage_state.pop(next(iter(usage_state)))
            if total > 0 or not deduped:
                if not events:
                    add('thinking')
                events[0]['tokenDelta'] = total
    return events


class CoreFeed:
    def __init__(self, service):
        self.service = service
        self.lock = threading.RLock()
        self.session = None
        self.epoch = 0
        self.graphs = {}
        self.reset()

    def reset(self):
        self.cursors, self.sources, self.seen, self.usage = {}, [], {}, {}
        self.pending, self.window = [], []
        self.sent, self.seq, self.last = None, 0, -float('inf')
        self.scanned = -float('inf')
        self.root = None

    def subscribe(self, session, enabled):
        if not isinstance(enabled, bool) or (enabled and (not isinstance(session, str) or not session)):
            raise ValueError('invalid core subscription')
        with self.lock:
            self.epoch += 1
            self.session = session if enabled else None
            self.reset()

    def discover(self):
        sources = []
        for role in ('main',) + AGENT_ROLES:
            reader = AgentReader(role, None)
            newest = reader.newest()
            if newest:
                sources.append((newest[1], role, role))
        for row in codexqueue_reply()['rows']:
            if row['state'] == 'RUNNING':
                sources.append((codex_log_path(row['id']), row['id'], 'codex'))
        return sources[:32]

    def tick(self, now, session, epoch):
        with self.lock:
            if epoch != self.epoch:
                return
            scan = now - self.scanned >= 1
            if scan:
                self.scanned = now
        if scan:
            cwd = os.fsdecode(tmux('display-message', '-p', '-t', session, '#{pane_current_path}')).rstrip('\n')
            code, data, _ = git_run(cwd, 'rev-parse', '--show-toplevel')
            root = os.path.realpath(os.fsdecode(data).strip()) if code == 0 else None
            sources = self.discover() if root else []
            with self.lock:
                if epoch != self.epoch:
                    return
                if root != self.root:
                    self.reset()
                    self.scanned = now
                    self.root = root
                self.sources = sources
                live = {p for p, _, _ in sources}
                self.cursors = {p:c for p,c in self.cursors.items() if p in live}
                self.usage = {p:u for p,u in self.usage.items() if p in live}
        with self.lock:
            if epoch != self.epoch:
                return
            root = self.root
            sources, cursors, seen, usage = list(self.sources), self.cursors, self.seen, self.usage
        graph = self.graphs.setdefault(root, CoreGraph())
        # One worker owns the per-root caches; no cache lock is held during I/O.
        graph.refresh(root, now)
        gathered = []
        for path, agent, role in sources:
            cursor = cursors.setdefault(path, CoreCursor())
            for record in cursor.poll(path):
                key = hashlib.sha256(core_bytes([path, record])).digest()
                if key in seen:
                    continue
                seen[key] = None
                if len(seen) > 4096:
                    seen.pop(next(iter(seen)))
                gathered.extend(core_events(record, agent, role, graph, root, usage.setdefault(path, {})))
        with self.lock:
            if epoch != self.epoch:
                return
            if graph.revision != self.sent and now - self.last >= .25:
                self.pending.clear()
                self.service.emit('core_graph', session=session, revision=graph.revision, **graph.value)
                self.sent = graph.revision
                self.last = now
            for event in gathered:
                self.window.append((now, event['toolDelta'], event['tokenDelta']))
                if len(gathered) > MAX_ACTIVITY_EVENTS or len(self.pending) < CORE_ACTIVITY_COALESCE_EVENTS:
                    self.pending.append(event)
                else:
                    # Preserve the existing activity coalescing and full-data totals.
                    self.pending[-1]['toolDelta'] += event['toolDelta']
                    prev_tokens = self.pending[-1]['tokenDelta']
                    tokens = event['tokenDelta']
                    if type(prev_tokens) is int and type(tokens) is int:
                        self.pending[-1]['tokenDelta'] = prev_tokens + tokens
                    else:
                        self.pending[-1]['tokenDelta'] = None
            self.window = [row for row in self.window if now-row[0] < 60]
            if now - self.last >= .25 and (self.pending or now-self.last >= 1):
                self.seq += 1
                known_tokens = [r[2] for r in self.window if type(r[2]) is int]
                window = dict(seconds=60, tools=sum((r[1] for r in self.window), 0),
                              tokens=sum(known_tokens, 0) if known_tokens else None)
                if known_tokens and len(known_tokens) < len(self.window):
                    window['partial'] = True
                activity = dict(events=self.pending, window=window)
                if any(not cursor.complete for cursor in cursors.values()):
                    window['tools'] = window['tokens'] = None
                    activity['truncated'] = True
                self.service.emit('core_activity', session=session, revision=graph.revision, seq=self.seq,
                                  **telemetry_reply('core_activity', activity))
                self.pending = []
                self.last = now
        while len(self.graphs) > 8:
            self.graphs.pop(next(iter(self.graphs)))

    def run(self):
        while True:
            with self.lock:
                session, epoch = self.session, self.epoch
            if session:
                try:
                    self.tick(time.monotonic(), session, epoch)
                except Exception:  # Keep the Core worker alive; a bad record must not stop it.
                    pass
            time.sleep(.05)


VOICE_PYTHON = os.path.expanduser('~/ai-shared/venvs/voice/bin/python')
VOICE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'voice', 'jarvis_voice.py')


VOICE_SNAPSHOT_CAP = 24000
OLLAMA_UNLOAD_URL = 'http://127.0.0.1:11434/api/generate'
OLLAMA_MODEL = 'hf.co/empero-ai/Qwen3.8-4B-Distill-GGUF:Q4_K_M'


def ollama_unload():
    """Ask Ollama to drop the voice model from VRAM now. Best effort: any failure is ignored."""
    try:
        body = json.dumps(dict(model=OLLAMA_MODEL, keep_alive=0)).encode()
        request = urllib.request.Request(OLLAMA_UNLOAD_URL, data=body, headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=5).close()
    except Exception:
        pass


OLLAMA_KEEP_ALIVE = '30m'   # same as voice/brain.py KEEP_ALIVE
OLLAMA_OPTIONS = {'num_gpu': 0}   # same as voice/brain.py OPTIONS (CPU mode); other options would reload the model


def ollama_warm(timeout=600):
    """Load the Jarvis model into VRAM so its first question does not wait for a cold load (minutes
    from G:). A generate request without a prompt only loads the model. Best effort: any failure is ignored."""
    start = time.monotonic()
    try:
        body = json.dumps(dict(model=OLLAMA_MODEL, keep_alive=OLLAMA_KEEP_ALIVE, options=OLLAMA_OPTIONS)).encode()
        request = urllib.request.Request(OLLAMA_UNLOAD_URL, data=body, headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=timeout).close()
        redraw_log('ollama warm: %s loaded in %.0fs' % (OLLAMA_MODEL, time.monotonic() - start))
    except Exception as exc:
        redraw_log('ollama warm: %s failed: %s' % (OLLAMA_MODEL, str(exc)[:200]))


def voice_status_word(status):
    if isinstance(status, dict):
        for key in ('label', 'state', 'status'):
            if isinstance(status.get(key), str) and status[key]:
                return status[key]
        return ''
    return status if isinstance(status, str) else ''


def voice_env(base, harness_dir=HARNESS_DIR, home=None):
    """Worker env: a console-started backend lacks the login shell's ~/.local/bin (claude) and
    CLAUDE_CONFIG_DIR. The account is the one the harness was installed from (config 'claude_config_dir',
    else the folder above skills/ in config 'source'); never guessed past that."""
    env = dict(base)
    local = os.path.join(home or os.path.expanduser('~'), '.local', 'bin')
    if local not in env.get('PATH', '').split(':'):
        env['PATH'] = local + (':' + env['PATH'] if env.get('PATH') else '')
    try:
        with open(os.path.join(harness_dir, 'config.json')) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    # Jarvis voice isolation (owner 2026-12-10): config 'jarvis_isolate', e.g. {"mode": "offline",
    # "device": "cuda"}; true means the defaults (streaming, cpu). JARVIS_ISOLATE* already in the env win.
    iso = cfg.get('jarvis_isolate')
    if iso and 'JARVIS_ISOLATE' not in env:
        env['JARVIS_ISOLATE'] = '1'
        if isinstance(iso, dict):
            for key in ('mode', 'device'):
                if iso.get(key) and 'JARVIS_ISOLATE_' + key.upper() not in env:
                    env['JARVIS_ISOLATE_' + key.upper()] = str(iso[key])
    if not env.get('CLAUDE_CONFIG_DIR'):
        d = cfg.get('claude_config_dir') or ''
        src = str(cfg.get('source') or '')
        if not d and os.sep + 'skills' + os.sep in src:
            d = src.split(os.sep + 'skills' + os.sep)[0]
        if d and os.path.isdir(d):
            env['CLAUDE_CONFIG_DIR'] = d
    return env


def open_console_sessions(clients):
    """Session ids with a live console control client (what Jarvis may send "tell" input to)."""
    return {k for k, c in list(clients.items()) if c.proc.poll() is None}


def voice_snapshot(project_path=None, open_sessions=()):
    """What Jarvis may know: {text, sessions:[{name,open,status}], project_path, spend_tripped}.
    Each section is built on its own, so one failing source leaves the others in place."""
    project_path = project_path or PROJECT
    sessions, parts = [], []
    try:
        for row in inventory():
            sessions.append(dict(name=row.get('name', ''), open=row.get('session') in open_sessions,
                                 status=voice_status_word(row.get('status'))))
        if sessions:
            parts.append('Sessions:\n' + '\n'.join('- %s (%s)%s' % (r['name'], r['status'] or 'no status',
                         ', open in console' if r['open'] else '') for r in sessions))
    except Exception:
        pass
    try:
        rows = codexqueue_reply().get('rows') or []
        if rows:
            parts.append('Codex queue:\n' + '\n'.join('- %s %s %s: %s' % (r.get('id'), r.get('state'), r.get('mode', ''),
                         r.get('title', '')) for r in rows))
    except Exception:
        pass
    try:
        lim = codex_limits()
        if lim:
            lines = ['Codex %s window: %s%% used' % (k, (lim.get(k) or {}).get('used_percent', '?'))
                     for k in ('primary', 'secondary') if lim.get(k)]
            parts.append('Allowance:\n' + '\n'.join(lines))
    except Exception:
        pass
    try:
        use = claude_usage()
        if use:
            parts.append('Claude plan %s:\n' % (use.get('plan') or '') + '\n'.join(
                '- %s: %s%% used, resets %s' % (w['name'], w['used_percent'], w['resets']) for w in use['windows']))
    except Exception:
        pass
    try:
        with open(os.path.join(project_path, 'docs', 'RESUME.md'), 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - (512 << 10)))
            heads = CP_HEADER.findall(f.read())
        if heads:
            parts.append('Last checkpoint: ' + heads[-1].decode('utf-8', 'replace')[3:])
    except Exception:
        pass
    tripped = os.path.exists(os.path.join(HARNESS_DIR, 'state', 'spend', 'tripped.json'))
    if tripped:
        parts.append('Spend guard: TRIPPED')
    return dict(text='\n\n'.join(parts)[:VOICE_SNAPSHOT_CAP], sessions=sessions, project_path=project_path,
                spend_tripped=tripped)


class VoiceWorker:
    """The Jarvis voice worker process (voice/jarvis_voice.py in the voice venv).

    It runs only while the Jarvis tab is shown: enable() starts it (or re-sends the port and token of
    the running one), disable() stops it, which frees the Whisper and VAD models.
    emit(kind, request=..., **fields) sends voice_ready {port, token} or voice_error {message}.
    """

    def __init__(self, emit, command=None, log_path=None, timeout=60.0, snapshot=None, unload=None,
                 snapshot_path=None, interval=3.0):
        self.emit = emit
        self.snapshot = snapshot or voice_snapshot
        self.unload = unload or ollama_unload
        self.snapshot_path = snapshot_path or os.path.join(HARNESS_DIR, 'state', 'voice_snapshot.json')
        self.interval = interval
        self.snapshot_run = None     # run number the snapshot writer belongs to; None = no writer
        self.unload_due = False
        self.command = command or [VOICE_PYTHON, VOICE_SCRIPT]
        self.log_path = log_path or os.path.join(HARNESS_DIR, 'state', 'voice.log')
        self.timeout = timeout
        self.lock = threading.Lock()
        self.proc = None
        self.port = None
        self.token = None
        self.request = None
        self.run = 0          # bumped on every start and stop, so a stale reader stays quiet

    def enable(self, request):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                if self.port is not None:
                    self.emit('voice_ready', request=request, port=self.port, token=self.token)
                else:
                    self.request = request    # still starting: its reader answers this request
                return
            python = self.command[0]
            if not os.path.isfile(python):
                self.emit('voice_error', request=request, message='voice venv python missing: %s' % python)
                return
            self.run += 1
            self.port, self.token, self.request = None, secrets.token_urlsafe(24), request
            self.write_snapshot()
            try:
                os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
                with open(self.log_path, 'ab') as log:
                    self.proc = subprocess.Popen(
                        self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                        env=dict(voice_env(os.environ), JARVIS_VOICE_TOKEN=self.token, JARVIS_SNAPSHOT=self.snapshot_path),
                        text=True)
            except OSError as exc:
                self.proc = None
                self.emit('voice_error', request=request, message='voice worker did not start: %s' % exc)
                return
            proc, run = self.proc, self.run
            self.snapshot_run, self.unload_due = run, True
        threading.Thread(target=self.snapshot_loop, args=(run,), daemon=True).start()
        threading.Thread(target=self.read_port, args=(proc, run), daemon=True).start()
        threading.Thread(target=self.start_timer, args=(proc, run), daemon=True).start()

    def write_snapshot(self):
        """Atomically write the snapshot file; a builder or disk error is swallowed (the old file stays)."""
        try:
            data = json.dumps(self.snapshot())
            os.makedirs(os.path.dirname(self.snapshot_path), exist_ok=True)
            tmp = '%s.%d.tmp' % (self.snapshot_path, threading.get_ident())
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(data)
            os.replace(tmp, self.snapshot_path)
        except Exception:
            pass

    def snapshot_loop(self, run):
        while True:
            time.sleep(self.interval)
            with self.lock:
                if self.snapshot_run != run or self.run != run:
                    return
            self.write_snapshot()
            with self.lock:     # disable() may have run during the write: remove what it left
                if self.snapshot_run != run or self.run != run:
                    try:
                        os.remove(self.snapshot_path)
                    except OSError:
                        pass
                    return

    def fail(self, proc, run, message):
        """Report a failure of the current run once, and stop its process."""
        with self.lock:
            if run != self.run:
                return
            self.run += 1
            request, self.proc, self.port = self.request, None, None
        self.stop(proc)
        self.emit('voice_error', request=request, message=message)

    def read_port(self, proc, run):
        line = proc.stdout.readline().strip()
        if line.startswith('PORT ') and line[5:].isdigit():
            with self.lock:
                if run != self.run:
                    return
                self.port = int(line[5:])
                request = self.request
            self.emit('voice_ready', request=request, port=self.port, token=self.token)
            proc.stdout.read()       # until the worker exits
            proc.wait()
            if proc.returncode == 0:     # idle exit (no client for 60 s): quiet; the next enable starts a new one
                with self.lock:
                    if run == self.run:
                        self.run += 1
                        self.proc, self.port = None, None
                return
            self.fail(proc, run, 'voice worker exited (rc %s); see %s' % (proc.returncode, self.log_path))
            return
        proc.wait()
        self.fail(proc, run, 'voice worker exited (rc %s) before its PORT line; see %s'
                  % (proc.returncode, self.log_path))

    def start_timer(self, proc, run):
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            time.sleep(0.1)
            with self.lock:
                if run != self.run or self.port is not None:
                    return
        self.fail(proc, run, 'voice worker timed out after %d s before its PORT line' % self.timeout)

    @staticmethod
    def stop(proc):
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def disable(self, wait=False):
        with self.lock:
            self.run += 1
            proc, self.proc, self.port = self.proc, None, None
            self.snapshot_run = None
            unload, self.unload_due = self.unload_due, False
        try:
            os.remove(self.snapshot_path)
        except OSError:
            pass
        if unload:
            threading.Thread(target=self.unload, daemon=True).start()
        if wait:
            self.stop(proc)
        else:
            threading.Thread(target=self.stop, args=(proc,), daemon=True).start()


# Both source layout (templates/console) and installed layout (harness/console).
_perm_source = os.path.join(os.path.dirname(__file__), '..', 'perm_console.py')
if not os.path.isfile(_perm_source):
    _perm_source = os.path.join(os.path.dirname(__file__), '..', 'harness', 'perm_console.py')
_perm_spec = importlib.util.spec_from_file_location('_permission_transport', _perm_source)
permission_transport = importlib.util.module_from_spec(_perm_spec)
_perm_spec.loader.exec_module(permission_transport)


class PermissionRegistry:
    """Socket submits only; web capability decisions are serialized under one lock.

    emit uses Service's shared event stream: every web consumer receives the same
    permission/resolved events. No tool details are persisted or logged.
    """
    def __init__(self, emit, path=None, limit=32):
        self.emit = emit
        self.lock = threading.RLock()
        self.pending = {}
        self.ready_at = float('-inf')
        self.limit = limit
        self.listener = None
        self.lock_fd = None
        self.stopped = threading.Event()
        self.workers = threading.BoundedSemaphore(limit + 8)
        self.path = path

    def start(self):
        import fcntl
        try:
            self.path = permission_transport.socket_path(self.path)
            fd = os.open(self.path + '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            self.lock_fd = fd
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError('unsafe permission lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(self.path):
                info = os.lstat(self.path)
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise ValueError('unsafe permission socket')
                os.unlink(self.path)
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(self.path)
            os.chmod(self.path, 0o600)
            self.listener.listen(32)
            self.listener.settimeout(0.2)
        except (OSError, ValueError):
            self.close()
            return False
        threading.Thread(target=self._accept, daemon=True).start()
        return True

    def close(self):
        self.stopped.set()
        if self.listener is not None:
            self.listener.close()
            self.listener = None
        with self.lock:
            for entry in self.pending.values():
                entry['conn'].close()
            self.pending.clear()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def ready(self):
        with self.lock:
            self.ready_at = time.monotonic()

    def snapshot(self):
        with self.lock:
            return [dict(e['public']) for e in self.pending.values()
                    if e['until'] > time.monotonic()]

    def decide(self, request_id, capability, decision):
        with self.lock:
            entry = self.pending.get(request_id) if isinstance(request_id, str) else None
            if (entry is None or not isinstance(capability, str)
                    or not secrets.compare_digest(entry['public']['capability'].encode(), capability.encode())
                    or time.monotonic() >= entry['until']
                    or decision not in ('once', 'forever', 'deny')
                    or (decision == 'forever' and not entry['public']['forever_ok'])):
                raise ValueError('invalid or expired permission decision')
            self._resolve(request_id, decision)

    def _resolve(self, request_id, decision):
        entry = self.pending.pop(request_id, None)
        if entry is None:
            return
        try:
            if decision != 'cancelled':
                entry['conn'].sendall(permission_transport.pack(dict(decision=decision)))
        except OSError:
            pass
        finally:
            entry['conn'].close()
        self.emit('permissionresolved', permission=request_id, decision=decision)

    def _accept(self):
        listener = self.listener
        if listener is None:
            return
        while not self.stopped.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self.workers.acquire(False):
                conn.close()
                continue
            threading.Thread(target=self._submit, args=(conn,), daemon=True).start()

    def _submit(self, conn):
        request_id = None
        try:
            conn.settimeout(1)
            # Unbuffered: bytes after submit cannot hide a disconnect from select.
            with conn.makefile('rb', buffering=0) as stream:
                message = permission_transport.read_line(stream)
            fields = ('tool', 'detail', 'label', 'project_name', 'project_root', 'session_id')
            if (message.get('op') != 'submit'
                    or any(not isinstance(message.get(k), str) for k in fields)
                    or type(message.get('forever_ok')) is not bool
                    or type(message.get('timeout')) not in (int, float)
                    or not 0 < message['timeout'] <= 540):
                raise ValueError('invalid permission submit')
            conn.setblocking(False)
            with self.lock:
                if time.monotonic() - self.ready_at >= 10 or len(self.pending) >= self.limit:
                    conn.sendall(permission_transport.pack(dict(status='no_client')))
                    return
                request_id = secrets.token_hex(16)
                timeout = message['timeout']
                public = {k: message[k] for k in fields + ('forever_ok',)}
                public.update(permission=request_id, capability=secrets.token_hex(32), deadline=time.time() + timeout)
                self.pending[request_id] = dict(public=public, until=time.monotonic() + timeout, conn=conn)
                conn.sendall(permission_transport.pack(dict(status='queued')))
                self.emit('permission', **public)
            while not self.stopped.is_set():
                with self.lock:
                    entry = self.pending.get(request_id)
                    if entry is None:
                        return
                    if time.monotonic() >= entry['until']:
                        self._resolve(request_id, 'timeout')
                        return
                try:
                    readable, _, _ = select.select([conn], [], [], 0.1)
                    if readable:
                        # Hook may only cancel (EOF); any extra socket input cancels too.
                        conn.recv(1)
                        break
                except (OSError, ValueError):
                    break
        except (OSError, ValueError, TypeError):
            pass
        finally:
            with self.lock:
                if request_id in self.pending:
                    self._resolve(request_id, 'cancelled')
            conn.close()
            self.workers.release()


class Service:
    def __init__(self):
        lease = aug_input.InputLease(os.path.join(HARNESS_DIR, 'state', 'aug_input'))
        self.aug = aug_input.AugmentedInput(lease, aug_input.Sender(lease, after_write=self.console_written))
        self.aug_paths = {}
        self.notify_off = []
        self.inventory_lock = threading.Lock()
        self.inventory_cache = []
        self.inventory_pending = None
        self.feed_lock = threading.Lock()
        self.feed_busy = set()
        self.paste_uploads = {}
        threading.Thread(target=prune_pastes, daemon=True).start()
        self.tail_revision = 0
        self.comfy = None
        self.cpu_prev = None
        self.system_lock = threading.Lock()
        self.init_replies()
        self.tail = None
        self.tail_commands = queue.Queue()
        self.tail_worker = threading.Thread(target=self.follow_logs, daemon=True)
        self.tail_worker.start()
        self.generation = None
        self.clients = {}
        self.out = queue.Queue(256)
        self.credit_lock = threading.Lock()
        self.outstanding = {}
        self.output_sent_at = {}  # output id -> monotonic send time; an ack lost for 10 s frees its credit
        self.output_bytes = 0
        self.dropped = {}  # (session, pane) -> 'paused' queued; output dropped until the page resumes
        self.sequence = 0
        self.writer_thread = threading.Thread(target=self.writer, daemon=True)
        self.writer_thread.start()
        threading.Thread(target=Notifier(self).run, daemon=True).start()
        self.core = CoreFeed(self)
        threading.Thread(target=self.core.run, daemon=True).start()
        self.permissions = PermissionRegistry(self.emit)
        self.permissions.start()
        self.voice = VoiceWorker(self.emit,
                                 snapshot=lambda: voice_snapshot(open_sessions=open_console_sessions(self.clients)))

    def writer(self):
        try:
            while True:
                message = self.out.get()
                if message is None:
                    return
                sys.stdout.buffer.write(encode(message))
                sys.stdout.buffer.flush()
        except (OSError, ValueError):
            os._exit(1)

    def flush_paused(self):
        """Queue 'paused' for panes whose output was dropped; called with credit_lock held. The page
        answers 'paused' with 'resume', which resnapshots the pane, as it does for a tmux %pause."""
        now = time.monotonic()
        for key, state in list(self.dropped.items()):
            sent_at, attempts = state if state else (None, 0)
            if sent_at is not None and now - sent_at < 3:
                continue
            if attempts >= 3:
                del self.dropped[key]  # bounded retries; let a responsive stream try again
                continue
            try:
                self.out.put_nowait(dict(v=VERSION, id=None, generation=self.generation,
                                         session=key[0], pane=key[1], type='paused'))
            except queue.Full:
                return
            self.dropped[key] = (now, attempts + 1)

    def emit(self, reply_type, session=None, pane=None, request=None, **fields):
        if reply_type in ('limits', 'status', 'system', 'comfy', 'core_activity', 'core_graph'):
            fields = telemetry_reply(reply_type, fields)
        # Review replies are exempt from terminal output credit, including oversize images.
        if reply_type == 'output':
            with self.credit_lock:
                now = time.monotonic()
                for output, sent_at in list(self.output_sent_at.items()):
                    if output not in self.outstanding or now - sent_at >= 10:
                        self.output_bytes -= self.outstanding.pop(output, 0)
                        del self.output_sent_at[output]
                self.flush_paused()
                key = (session, pane)
                if key in self.dropped:
                    return  # the pane already lost a frame; its output resumes with the resnapshot
                self.sequence += 1
                request = 'output-' + str(self.sequence)
                size = len(fields['data'])
                message = dict(v=VERSION, id=request, generation=self.generation, session=session, pane=pane, type=reply_type, **fields)
                if self.output_bytes + size > 2 * MAX_FRAME:
                    queued = False  # credit overflow: the page stopped acknowledging
                else:
                    try:
                        self.out.put_nowait(message)
                        queued = True
                    except queue.Full:
                        queued = False
                if not queued:
                    # Drop this frame for this pane only and ask the page for a fresh snapshot.
                    self.dropped[key] = False
                    self.flush_paused()
                    return
                self.outstanding[request] = size
                self.output_sent_at[request] = now
                self.output_bytes += size
            return
        if self.dropped:
            with self.credit_lock:
                self.flush_paused()
        message = dict(v=VERSION, id=request, generation=self.generation, session=session, pane=pane, type=reply_type, **fields)
        try:
            self.out.put(message, timeout=2)
            if reply_type == 'permission' and 'permission' not in self.notify_off:
                self.out.put(dict(v=VERSION, generation=self.generation, session=None, pane=None,
                                  type='notify', id='permission-' + fields['permission'], kind='permission',
                                  title=('Claude wants to use ' + str(fields.get('tool') or 'a tool'))[:80],
                                  body=(str(fields.get('project_name') or '') + ': ' + str(fields.get('label') or ''))[:200]),
                             timeout=2)
        except queue.Full:
            print('console: out queue full; dropped %s event' % reply_type, file=sys.stderr)

    def follow_logs(self):
        """Serialize follower changes off the input thread, stopping the old source first."""
        while True:
            entry = self.tail_commands.get()
            if self.tail:
                self.tail.stop.set()
                self.tail.join()
                self.tail = None
            if entry is None:
                return
            if entry:
                self.tail = Tail(self, entry)
                self.tail.start()

    def system(self, request):
        """Probe off the input thread, skipping overlapping polls."""
        if not self.system_lock.acquire(blocking=False):
            return
        try:
            self.emit('system', request=request, **system_probe(self))
        except Exception as exc:
            self.cpu_prev = None
            self.cpu_prev_ts = None
            self.emit('error', request=request, message=str(exc)[:300])
        finally:
            self.system_lock.release()

    def init_replies(self):
        """State of the off-loop 'limits' and 'status' replies, shared with their worker threads."""
        self.reply_lock = threading.Lock()
        self.reply_running = set()  # kinds with a worker in flight
        self.reply_waiting = {}  # kind -> [(scope, request, session, pane)] awaiting a result
        self.reply_last = {}  # (kind, scope) -> (cache_clock() time, fields) of the last success

    def reply_compute(self, kind, session, now=None):
        if kind == 'limits':
            claude_quota_refresh()
            gemini_plan_refresh()
            fields = dict(codex=codex_limits(now=now) if now is not None else codex_limits(),
                        claude=claude_usage(now=now) if now is not None else claude_usage(),
                        gemini=gemini_usage_reply(),
                        gemini_plan=gemini_plan_reply(now=now) if now is not None else gemini_plan_reply(),
                        colab=colab_limits())
            fields['forecast'] = quota_forecast_for(fields, time.time() if now is None else now)
            return telemetry_reply('limits', fields)
        status = tmux_status(session)
        if isinstance(status, dict):
            status = dict(status, harness_version=harness_version())
        return telemetry_reply('status', status)

    def request_reply(self, kind, request, session, pane):
        """Answer from a result under REPLY_FRESH_S old, else queue for the kind's single worker."""
        scope = None if kind == 'limits' else session  # limits are global; a status line is per session
        with self.reply_lock:
            last = self.reply_last.get((kind, scope))
            fresh = last is not None and cache_clock() - last[0] < REPLY_FRESH_S
            start = False
            if not fresh:
                self.reply_waiting.setdefault(kind, []).append((scope, request, session, pane))
                start = kind not in self.reply_running
                self.reply_running.add(kind)
        if fresh:
            fields = {k: v for k, v in last[1].items() if k != 'session'} if 'session' in last[1] else last[1]
            self.emit(kind, session, pane, request, **fields)
            return
        if start:
            try:
                threading.Thread(target=self.reply_worker, args=(kind,), daemon=True).start()
            except Exception:
                with self.reply_lock:
                    self.reply_running.discard(kind)
                    self.reply_waiting.pop(kind, None)
                raise

    def reply_worker(self, kind):
        """Compute one result per waiting scope; every request queued meanwhile shares it."""
        finished = False
        try:
            while True:
                with self.reply_lock:
                    pending = self.reply_waiting.get(kind)
                    if not pending:
                        self.reply_waiting.pop(kind, None)
                        self.reply_running.discard(kind)
                        finished = True
                        return
                    scope, session = pending[0][0], pending[0][2]
                try:
                    fields, failure = self.reply_compute(kind, session), None
                except Exception as exc:
                    fields, failure = None, str(exc)[:300]
                with self.reply_lock:
                    if failure is None:
                        self.reply_last[(kind, scope)] = (cache_clock(), fields)
                    else:
                        self.reply_last.pop((kind, scope), None)
                    pending = self.reply_waiting.get(kind, [])
                    answered = [p for p in pending if p[0] == scope]
                    self.reply_waiting[kind] = [p for p in pending if p[0] != scope]
                for _, request, session, pane in answered:
                    if failure is None:
                        emit_fields = {k: v for k, v in fields.items() if k != 'session'} if 'session' in fields else fields
                        self.emit(kind, session, pane, request, **emit_fields)
                    else:
                        self.emit('error', request=request, message=failure)  # as system() reports failure
        finally:
            if not finished:
                with self.reply_lock:
                    self.reply_running.discard(kind)

    def git_probe(self, m):
        try:
            self.emit('git', request=m['id'], session=m['session'], **git_snapshot(m['session']))
        except FileNotFoundError:
            self.emit('error', request=m['id'], message='git missing')
        except subprocess.TimeoutExpired:
            self.emit('error', request=m['id'], message='git timeout')
        except Exception as exc:
            self.emit('error', request=m['id'], message=str(exc)[:150])
        finally:
            with self.feed_lock:
                self.feed_busy.discard(('git', m['session']))

    def feed_probe(self, kind, m):
        try:
            fields = feed_reply(kind, m)
            if kind == 'tailrun':
                entry = fields.pop('entry')
                with self.feed_lock:
                    if m.get('_tail_revision') == self.tail_revision:
                        self.tail_commands.put(entry)
                    else:
                        fields['cancelled'] = True
            if isinstance(fields, dict) and fields.get('type') == 'error':
                reason = fields.get('reason')
                self.emit('error', request=m['id'], reason=reason, message=str(reason or 'error')[:300])
                return
            self.emit(kind, request=m['id'], **fields)
        except Exception as exc:
            self.emit('error', request=m['id'], message=str(exc)[:300])
        finally:
            with self.feed_lock:
                self.feed_busy.discard(kind)

    def inventory_probe(self):
        while True:
            with self.inventory_lock:
                request = self.inventory_pending
                self.inventory_pending = None
            try:
                self.inventory_cache = inventory()
                self.emit('inventory', request=request, sessions=self.inventory_cache,
                          harness_version=harness_version(), comfy=any(e.get('comfy') for e in ai_entries()))
            except Exception as exc:
                self.emit('error', request=request, message=str(exc)[:300])
            with self.inventory_lock:
                if self.inventory_pending is None:
                    self.inventory_running = False
                    return

    def pane_activity(self, pane):
        try:
            return float(os.fsdecode(tmux('display-message', '-p', '-t', pane,
                                          '#{window_activity}')).strip())
        except (ValueError, OSError, subprocess.SubprocessError):
            return None

    def console_written(self, session, pane):
        self.aug.lease.last_console_write = time.time()
        previous = getattr(self, 'aug_activity', {})
        previous[session] = self.pane_activity(pane)
        self.aug_activity = previous

    def paste_target(self, m):
        session, pane = m['session'], m['pane']
        if session not in self.clients:
            raise ValueError('session not open')
        if not self.clients[session].pane_allowed(pane):
            raise ValueError('pane not in session')
        hex_commands(pane, b'x')
        return self.clients[session]

    def save_paste(self, m, data, mime):
        if not paste_magic(data, mime):
            raise ValueError('image magic mismatch')
        client = self.paste_target(m)
        prune_pastes()
        directory = os.path.join(HARNESS_DIR, 'state', 'paste')
        os.makedirs(directory, mode=0o700, exist_ok=True)
        path = os.path.join(directory, 'paste-' + time.strftime('%Y%m%d-%H%M%S-') +
                            os.urandom(3).hex() + '.' + PASTE_TYPES[mime])
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        with self.aug.lease.writing('terminal'):
            owner = self.aug.lease.get()
            if owner['owner'] != 'terminal' or owner['session'] != m['session']:
                self.aug.lease.take('terminal', m['session'], str(self.generation))
            self.aug.lease.last_console_write = time.time()
            try:
                for command in hex_commands(m['pane'], (shlex.quote(path) + ' ').encode()):
                    client.command(command)
            finally:
                self.console_written(m['session'], m['pane'])
        if time.time() - client.claimed > 1:
            client.claim(m['pane'])
        return path

    def paste_probe(self, m):
        replies = []
        reply = lambda kind, **fields: replies.append((kind, fields))
        upload = m.get('upload')
        try:
            prune_pastes()
            now = time.monotonic()
            for key, entry in list(self.paste_uploads.items()):
                if now - entry['time'] > 60:
                    del self.paste_uploads[key]
            if m['type'] == 'pasteclip':
                data = clipboard_image()
                path = self.save_paste(m, data, 'image/png')
            else:
                if not isinstance(upload, str) or not re.fullmatch(r'[A-Za-z0-9]{8,32}', upload):
                    raise ValueError('invalid upload id')
                seq, total, mime = m.get('seq'), m.get('total'), m.get('mime')
                if type(seq) is not int or type(total) is not int or not 1 <= total <= 32 or not 0 <= seq < total:
                    raise ValueError('invalid upload sequence')
                if mime not in PASTE_TYPES:
                    raise ValueError('invalid image type')
                encoded = m.get('data')
                if not isinstance(encoded, str) or len(encoded) > 4 * ((PASTE_CHUNK + 2) // 3):
                    raise ValueError('image chunk too large')
                data = base64.b64decode(encoded, validate=True)
                if len(data) > PASTE_CHUNK:
                    raise ValueError('image chunk too large')
                entry = self.paste_uploads.get(upload)
                if entry is None:
                    if seq != 0:
                        raise ValueError('out of order upload')
                    if len(self.paste_uploads) >= 2:
                        del self.paste_uploads[next(iter(self.paste_uploads))]
                    entry = dict(time=now, seq=0, total=total, mime=mime,
                                 target=(m['session'], m['pane']), data=bytearray())
                    self.paste_uploads[upload] = entry
                if (seq != entry['seq'] or total != entry['total'] or mime != entry['mime'] or
                        entry['target'] != (m['session'], m['pane'])):
                    raise ValueError('out of order upload')
                if len(entry['data']) + len(data) > PASTE_MAX:
                    raise ValueError('image too large')
                entry['data'].extend(data)
                entry['seq'] += 1
                if seq + 1 < total:
                    reply('pasteack', request=m['id'], upload=upload, seq=seq)
                    return
                data = bytes(self.paste_uploads.pop(upload)['data'])
                path = self.save_paste(m, data, mime)
                reply('pasteack', request=m['id'], upload=upload, seq=seq)
            reply('pasted', request=m['id'], upload=upload, path=path)
        except Exception as exc:
            if isinstance(upload, str):
                self.paste_uploads.pop(upload, None)
            if isinstance(exc, TimeoutError):
                print('console: paste input busy', file=sys.stderr)
            reply('error', request=m['id'],
                  message='busy' if isinstance(exc, TimeoutError) else str(exc)[:160])
        finally:
            with self.feed_lock:
                self.feed_busy.discard('paste')
            for kind, fields in replies:
                self.emit(kind, **fields)

    def augmented_refs(self, m):
        prefix, query = m.get('prefix'), m.get('query', '')
        if prefix not in ('@', '#P', '#cx', '#bug') or not isinstance(query, str):
            return []
        if prefix == '#bug':
            try:
                harness_repo = os.path.dirname(os.path.realpath(project_installer()))
            except ValueError:
                return []
            return aug_input.bug_refs(os.path.join(harness_repo, 'docs', 'inbox'), query)
        if prefix == '#P':
            proposals, seen = [], set()
            modes = (m['mode'],) if 'mode' in m else _SCOUT_MODES
            for mode in modes:
                reply = scout_reply('scoutqueue', dict(m, mode=mode))
                if 'error' in reply:
                    continue
                for proposal in reply.get('proposals', []):
                    ident = proposal.get('id')
                    if ident not in seen:
                        seen.add(ident)
                        proposals.append(proposal)
            return aug_input.list_refs(proposals, query)
        if prefix == '#cx':
            return aug_input.list_refs(codexqueue_reply().get('rows', []), query)
        if '..' in query or query.startswith('/') or '\x00' in query:
            return []
        project = session_project(m['session'], fallback=False)
        if not project:
            return []
        try:
            result = subprocess.run(['git', 'ls-files', '-z'], cwd=project, timeout=5,
                                    capture_output=True, text=True, check=True)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return []
        paths = [path for path in result.stdout.split('\x00') if path][:5000]
        return aug_input.file_refs(paths, query, aug_input.graph_names(project))

    def live_wait(self, session):
        """(wait kind, screen facts) of the session's live pane, captured at most once per second per session.
        A failed capture is 'unknown', never 'input'."""
        session_wait = _session_modules()[1]
        screens = self.__dict__.setdefault('aug_screens', {})
        now = cache_clock()
        at, text = screens.get(session, (None, None))
        if at is None or now - at >= 1:
            try:
                text = os.fsdecode(tmux('capture-pane', '-p', '-t', '=' + session + ':0.0'))
            except (ValueError, OSError, subprocess.SubprocessError):
                text = None
            screens[session] = (now, text)
        return 'unknown' if text is None else session_wait.classify(text), session_wait.screen_facts(text)

    def view_store(self, session, path):
        """The session's ViewStore, kept for the life of this backend and replaced only when its pinned transcript
        changes; None without a transcript."""
        stores = self.__dict__.setdefault('aug_views', {})
        if not path:
            stores.pop(session, None)
            return None
        if session not in stores or stores[session][0] != path:
            stores[session] = (path, _session_modules()[0].ViewStore(path))
        return stores[session][1]

    def session_view_reply(self, session, path, after, row, telemetry, state):
        """{items, reset, facts, wait} for the session view."""
        store = self.view_store(session, path)
        view = store.since(after) if store else dict(items=[], reset=bool(after))
        wait, screen = self.live_wait(session)
        # The live footer is newer than the telemetry record; a fact it does not show leaves the record's own.
        telemetry = dict(telemetry, **{key: value for key, value in screen.items() if value is not None})
        facts = _session_modules()[0].header_facts(row, telemetry, state, wait, store.cursor if store else None)
        return dict(items=view['items'], reset=view['reset'], facts=facts, wait=wait)

    def augmented_request(self, m):
        session, kind = m['session'], m['type']
        row = next((row for row in inventory() if row['session'] == session), None)
        if row is None:
            raise ValueError('unknown session')
        panes = list_panes(session)
        if not panes:
            raise ValueError('unknown session')
        telemetry = row.get('status') or {}
        pane = telemetry.get('pane') if telemetry.get('pane') in panes else panes[0]
        permissions = [p for p in self.permissions.snapshot()
                       if p.get('pane') in panes or p.get('session') == session
                       or (telemetry.get('session_id') and p.get('session_id') == telemetry['session_id'])]
        state = aug_input.session_state(telemetry, row, permissions, time.time())
        if kind in ('aug_state', 'aug_stream'):
            try:
                with self.aug.lease.writing('outside'):
                    activity = self.pane_activity(pane)
                    previous = getattr(self, 'aug_activity', {})
                    if activity is not None:
                        if aug_input.outside_activity(previous.get(session), activity,
                                                      self.aug.lease.last_console_write,
                                                      time.time(), state['state']):
                            self.aug.lease.mark_outside(session)
                        previous[session] = activity
                        self.aug_activity = previous
            except TimeoutError:
                pass
        # Prefer the telemetry pin; never follow a newer sibling transcript on polls.
        pinned = telemetry.get('transcript')
        if pinned:
            self.aug_paths[session] = pinned
        elif session not in self.aug_paths:
            self.aug_paths[session] = main_transcript(row['path'])
        path = self.aug_paths.get(session)
        if kind == 'aug_view':
            return self.session_view_reply(session, path, m.get('after'), row, telemetry, state)
        if kind == 'aug_view_image':
            store = self.view_store(session, path)
            if store is None:
                raise ValueError('unknown image')
            store.refresh()
            return store.image(m.get('ref'))  # ValueError when unknown or over 4 MiB
        result = {}
        if kind == 'aug_take':
            self.aug.lease.take('composer', session, str(self.generation))
        elif kind == 'aug_interrupt':
            with self.aug.lease.writing('composer'):
                lease = self.aug.lease.get()
                if str(m.get('generation')) != str(self.generation) or lease['generation'] != str(self.generation):
                    result = dict(ok=False, reason='generation')
                elif lease['owner'] != 'composer' or lease['session'] != session:
                    result = dict(ok=False, reason='owner')
                else:
                    self.aug.lease.last_console_write = time.time()
                    try:
                        aug_input.interrupt(pane, self.aug.sender.run)
                    finally:
                        self.console_written(session, pane)
                    result['ok'] = True
        elif kind == 'aug_send':
            if self.live_wait(session)[0] != 'input':
                result = dict(ok=False, reason='wait')
            else:
                result = self.aug.send(session, str(m['generation']), pane, m.get('client_id'),
                                       m.get('text'), str(self.generation), state, path)
        stream = self.aug.stream(session, path, m.get('after_uuid'))
        return dict(stream, **result, state=state, lease=self.aug.lease.get())

    def handle(self, m):
        for field in ('v', 'id', 'generation', 'session', 'pane', 'type'):
            if field not in m:
                raise ValueError('missing ' + field)
        if m['v'] != VERSION:
            raise ValueError('protocol mismatch; update HarnessConsole and harness together')
        kind = m['type']
        if kind == 'hello':
            if self.generation is not None and m['generation'] != self.generation:
                raise ValueError('already negotiated')
            if self.generation is not None:
                # Same generation again: the page reloaded. Drop the old page's unacknowledged output and panes.
                with self.credit_lock:
                    self.outstanding.clear()
                    self.output_bytes = 0
                    self.dropped.clear()
                for client in list(self.clients.values()):
                    client.close()
                self.clients.clear()
            self.generation = m['generation']
        elif self.generation is None or m['generation'] != self.generation:
            raise ValueError('stale generation')
        if kind in ('review_images', 'review_image', 'review_comments', 'review_save', 'review_status',
                    'review_queue', 'review_completed', 'review_asset', 'review_approve', 'review_reopen'):
            self.emit(kind, session=m['session'], request=m['id'], **review_reply(m))
            return
        if kind == 'aug_refs':
            self.emit(kind, session=m['session'], request=m['id'], refs=self.augmented_refs(m))
            return
        if kind in ('aug_state', 'aug_send', 'aug_take', 'aug_interrupt', 'aug_stream', 'aug_view', 'aug_view_image'):
            try:
                result = self.augmented_request(m)
                self.emit(kind, session=m['session'], request=m['id'], **result)
            except (ValueError, OSError, subprocess.SubprocessError, TimeoutError) as exc:
                self.emit('error', request=m['id'], message=str(exc)[:160])
            return
        if kind == 'core_subscribe':
            self.core.subscribe(m['session'], m.get('enabled'))
            return
        if kind == 'hello' and hasattr(self, 'core'):
            self.core.subscribe(None, False)
        if kind in ('permissionready', 'permissionsnapshot', 'permissiondecide'):
            try:
                if kind == 'permissionready':
                    self.permissions.ready()
                    self.emit(kind, request=m['id'])
                elif kind == 'permissionsnapshot':
                    self.emit(kind, request=m['id'], permissions=self.permissions.snapshot())
                else:
                    self.permissions.decide(m.get('permission'), m.get('capability'), m.get('decision'))
                    self.emit(kind, request=m['id'])
            except ValueError as exc:
                self.emit('error', request=m['id'], message=str(exc))
            return
        if kind == 'api':
            try:
                self.emit(kind, request=m['id'], result=api_request(m.get('method'), m.get('path'), m.get('body')))
            except ValueError as exc:
                self.emit('error', request=m['id'], message=str(exc)[:160])
            return
        if kind == 'notifyprefs':
            try:
                accepted = notification_preferences(m.get('off'))
            except ValueError as exc:
                self.emit('error', request=m['id'], message=str(exc))
                return
            self.notify_off = accepted
            self.emit('notifyprefs', request=m['id'], off=accepted)
            return
        if kind in ('closeproject', 'closeprojectstatus', 'deleteprojectpreview', 'deleteproject'):
            try:
                if kind == 'closeproject':
                    result = project_actions.close(m.get('session'), m.get('force') is True)
                elif kind == 'closeprojectstatus':
                    result = project_actions.status(m.get('job_id'))
                elif kind == 'deleteprojectpreview':
                    result = project_actions.preview(m.get('session'))
                else:
                    result = project_actions.delete(m.get('preview_id'), m.get('confirm_name'))
                self.emit(kind, request=m['id'], **result)
            except ValueError as exc:
                allowed = ('unknown project session', 'unknown project folder',
                           "cannot close the console's own session", 'unsafe project path',
                           'session name does not match folder', 'preview expired',
                           'name does not match', 'project folder changed', 'unknown project action',
                           'harness installer unavailable')
                message = str(exc) if str(exc) in allowed else 'project action rejected'
                self.emit('error', request=m['id'], message=message)
            except OSError:
                self.emit('error', request=m['id'], message='project action rejected')
            return
        if kind in ('newprojectlist', 'newproject', 'newprojectstatus', 'newprojectsend'):
            try:
                if kind == 'newprojectlist':
                    result = new_projects.listing()
                elif kind == 'newproject':
                    result = new_projects.submit(m)
                elif kind == 'newprojectstatus':
                    result = new_projects.status(m.get('job_id'))
                else:
                    result = new_projects.send(m.get('job_id'))
                self.emit(kind, request=m['id'], **result)
            except (ValueError, OSError) as e:
                # ValueError texts are fixed strings or redact_tail() output (credentials masked).
                self.emit('error', request=m['id'], message='new session request rejected: %s' % e)
            return
        if kind == 'reload':
            self.emit('reload', request=m['id'])
            return
        if kind == 'voice':
            if m.get('enabled'):
                self.voice.enable(m['id'])
            else:
                self.voice.disable()
            return
        session, pane = m['session'], m['pane']
        if kind == 'git':
            if session not in self.clients:
                self.emit('error', request=m['id'], message='unknown session')
                return
            key = ('git', session)
            with self.feed_lock:
                busy = key in self.feed_busy
                if not busy:
                    self.feed_busy.add(key)
            if busy:
                self.emit('error', request=m['id'], message='git busy')
            else:
                threading.Thread(target=self.git_probe, args=(dict(m),), daemon=True).start()
            return
        if kind in ('pasteimage', 'pasteclip'):
            with self.feed_lock:
                busy = 'paste' in self.feed_busy
                if not busy:
                    self.feed_busy.add('paste')
            if busy:
                self.emit('error', request=m['id'], message='paste busy')
            else:
                threading.Thread(target=self.paste_probe, args=(dict(m),), daemon=True).start()
            return
        if kind in ('hello', 'inventory'):
            with self.inventory_lock:
                self.inventory_pending = m['id']
                if not getattr(self, 'inventory_running', False):
                    self.inventory_running = True
                    threading.Thread(target=self.inventory_probe, daemon=True).start()
            return
        if kind in _SCOUT_REQUESTS + ('images', 'image', 'llm', 'hunyuan', 'codexdiff', 'codexqueue', 'jobqueue', 'runs', 'activity', 'tailrun', 'lastdecision', 'agenttree', 'branches', 'routeruns',
                                      'routerun', 'routepick', 'routepickset', 'routepickclear', 'archived', 'archivedset', 'proposerdrive',
                                      'colab', 'colabapprove', 'colabdeny', 'colabstop', 'colabresume', 'tickets', 'ticket'):
            with self.feed_lock:
                busy = kind in self.feed_busy
                if not busy:
                    self.feed_busy.add(kind)
                    if kind == 'tailrun':
                        self.tail_revision += 1
                        m = dict(m, _tail_revision=self.tail_revision)
            if busy:
                self.emit('error', request=m['id'], message='feed probe already in flight')
            else:
                threading.Thread(target=self.feed_probe, args=(kind, dict(m)), daemon=True).start()
            return
        if kind == 'comfy':
            entry = next((e for e in ai_entries() if e.get('comfy')), None)
            if entry is None:
                self.emit('comfy', request=m['id'], available=False)
                return
            if self.comfy is None:
                self.comfy = ComfyWatch(self, entry)
                self.comfy.start()
            self.emit('comfy', request=m['id'], available=True, **self.comfy.snapshot())
            return
        if kind == 'system':
            threading.Thread(target=self.system, args=(m['id'],), daemon=True).start()
            return
        if kind in ('tail', 'untail'):
            entry = {}
            if kind == 'tail':
                entry = log_source(m.get('ai'))
                if entry is None:
                    raise ValueError('unknown log source')
                if m.get('job') is not None:
                    if entry['log'] != 'codex':
                        raise ValueError('job requires Codex log')
                    valid_codex_id(m['job'])
                    entry = dict(entry, job=m['job'])
            with self.feed_lock:
                self.tail_revision += 1
                self.tail_commands.put(entry)
            return
        if kind == 'open':
            sessions = self.inventory_cache
            match = next((s for s in sessions if session in (s['session'], s['name'])), None)
            if match is None:
                # The cache can lag a just-created session (or be empty before the first probe).
                sessions = inventory()
                match = next((s for s in sessions if session in (s['session'], s['name'])), None)
            if match is None:
                raise ValueError('unknown session')
            session = match['session']
            if session in self.clients and self.clients[session].proc.poll() is not None:
                self.clients.pop(session).close()
            if session not in self.clients:
                self.clients[session] = Control(self, session)
            with self.credit_lock:
                for key in [k for k in self.dropped if k[0] == session]:
                    del self.dropped[key]  # the snapshot below is fresh
            size = None
            if 'cols' in m or 'rows' in m:
                size = (int(m['cols']), int(m['rows']))
                if not (2 <= size[0] <= 1000 and 2 <= size[1] <= 500):
                    raise ValueError('invalid dimensions')
            self.clients[session].snapshot(size, str(m.get('why', ''))[:20])
            self.clients[session].command('refresh-client -f pause-after=2')
        elif kind == 'resume':
            with self.credit_lock:
                self.dropped.pop((session, pane), None)  # always release, even if the client has closed
            if session not in self.clients or not re.fullmatch(r'%\d+', pane or ''):
                raise ValueError('invalid resume target')
            client = self.clients[session]
            if pane == client.pane:
                client.snapshot(why='resume')
            client.command('refresh-client -A ' + pane + ':continue')
        elif kind == 'input':
            if session not in self.clients:
                raise ValueError('session not open')
            if pane is None:
                pane = getattr(self.clients[session], 'pane', None)  # session-only input (Jarvis): active pane
            if not self.clients[session].pane_allowed(pane):
                raise ValueError('pane not in session')
            data = base64.b64decode(m['data'], validate=True)
            if len(data) > 16384:
                raise ValueError('input too large')
            try:
                with self.aug.lease.writing('terminal'):
                    owner = self.aug.lease.get()
                    if owner['owner'] != 'terminal' or owner['session'] != session:
                        self.aug.lease.take('terminal', session, str(self.generation))
                    self.aug.lease.last_console_write = time.time()
                    try:
                        for command in hex_commands(pane, data):
                            self.clients[session].command(command)
                    finally:
                        self.console_written(session, pane)
            except TimeoutError:
                print('console: terminal input busy', file=sys.stderr)
                self.emit('error', request=m['id'], message='busy')
                return
            if time.time() - self.clients[session].claimed > 1:
                self.clients[session].claim(pane)
        elif kind == 'resize':
            cols, rows = int(m['cols']), int(m['rows'])
            if not (2 <= cols <= 1000 and 2 <= rows <= 500):
                raise ValueError('invalid dimensions')
            if session not in self.clients:
                raise ValueError('session not open')
            client = self.clients[session]
            if client.size != (cols, rows):
                redraw_log('%s resize %s -> %s' % (session, client.size, (cols, rows)))
            client.command('refresh-client -C %d,%d' % (cols, rows))
            client.size = (cols, rows)
            if re.fullmatch(r'%\d+', pane or ''):
                client.claim(pane)
        elif kind in ('status', 'limits'):
            self.request_reply(kind, m['id'], session, pane)
            return
        elif kind == 'ack':
            with self.credit_lock:
                self.output_bytes -= self.outstanding.pop(m.get('output'), 0)
                self.output_sent_at.pop(m.get('output'), None)
            return
        else:
            raise ValueError('unknown request')
        self.emit('ack', session, pane, m['id'])


VOICE_STUB = r'''
import os, sys, time
mode, token_file = sys.argv[1], sys.argv[2]
with open(token_file, 'w') as f:
    f.write(os.environ.get('JARVIS_VOICE_TOKEN', ''))
if mode == 'early':
    print('no port here', file=sys.stderr)
    sys.exit(3)
if mode != 'silent':
    print('PORT 4242', flush=True)
if mode == 'die':
    time.sleep(0.3)
    sys.exit(4)
if mode == 'idle':
    time.sleep(0.3)
    sys.exit(0)
time.sleep(30)
'''


def voice_self_test():
    """VoiceWorker against a stub worker: ready, reuse, stop, and each start failure."""
    events = []

    def sink(kind, request=None, **fields):
        events.append(dict(fields, type=kind, request=request))

    def wait_for(kind, count=1, limit=5.0):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            got = [e for e in events if e['type'] == kind]
            if len(got) >= count:
                return got
            time.sleep(0.02)
        raise AssertionError('no %d %s event in %.1f s: %r' % (count, kind, limit, events))

    with tempfile.TemporaryDirectory() as d:
        stub = os.path.join(d, 'stub.py')
        with open(stub, 'w') as f:
            f.write(VOICE_STUB)
        token_file = os.path.join(d, 'token')
        log = os.path.join(d, 'voice.log')

        def worker(mode, timeout=60.0, python=sys.executable):
            return VoiceWorker(sink, [python, stub, mode, token_file], log, timeout)

        v = worker('ok')
        v.enable('r1')
        ready = wait_for('voice_ready')[0]
        assert ready['port'] == 4242 and ready['request'] == 'r1', ready
        assert len(ready['token']) >= 32, ready
        with open(token_file) as f:
            assert f.read() == ready['token']
        proc = v.proc
        v.enable('r2')
        second = wait_for('voice_ready', 2)[1]
        assert (second['port'], second['token'], second['request']) == (4242, ready['token'], 'r2'), second
        assert v.proc is proc, 'second enable started a second process'
        t0 = time.monotonic()
        v.disable()
        while proc.poll() is None and time.monotonic() - t0 < 2.0:
            time.sleep(0.02)
        assert proc.poll() is not None, 'worker still running 2 s after disable'
        time.sleep(0.3)
        assert not [e for e in events if e['type'] == 'voice_error'], events

        events.clear()
        missing = os.path.join(d, 'no-venv', 'python')
        worker('ok', python=missing).enable('r3')
        err = wait_for('voice_error')[0]
        assert missing in err['message'] and err['request'] == 'r3', err

        events.clear()
        worker('early').enable('r4')
        err = wait_for('voice_error')[0]
        assert 'PORT' in err['message'] and err['request'] == 'r4', err
        with open(log) as f:
            assert 'no port here' in f.read()

        events.clear()
        v = worker('silent', timeout=0.5)
        v.enable('r5')
        err = wait_for('voice_error')[0]
        assert 'timed out' in err['message'], err
        assert v.proc is None or v.proc.poll() is not None

        events.clear()
        v = worker('die')
        v.enable('r6')
        wait_for('voice_ready')
        err = wait_for('voice_error')[0]
        assert 'exited' in err['message'], err
        v.enable('r7')
        assert len(wait_for('voice_ready', 2)) == 2, 'enable after a crash did not restart'
        v.disable()

        events.clear()
        v = worker('idle')
        v.enable('r8')
        wait_for('voice_ready')
        t0 = time.monotonic()
        while v.proc is not None and time.monotonic() - t0 < 3.0:
            time.sleep(0.02)
        time.sleep(0.2)
        assert v.proc is None, 'idle exit left the process recorded'
        assert not [e for e in events if e['type'] == 'voice_error'], 'idle exit (rc 0) reported as an error: %r' % events
        v.enable('r9')
        assert len(wait_for('voice_ready', 2)) == 2, 'enable after an idle exit did not restart'
        v.disable()
    print('voice worker self-test: PASS (ready, reuse, stop, missing python, early exit, timeout, crash, idle exit)')


VOICE_SNAPSHOT_STUB = r"""
import json, os, sys, time
path = os.environ.get('JARVIS_SNAPSHOT', '')
with open(sys.argv[1] + '.tmp', 'w') as f:  # the test reads as soon as the file exists
    json.dump(dict(path=path, data=json.load(open(path))), f)
os.replace(sys.argv[1] + '.tmp', sys.argv[1])
print('PORT 4242', flush=True)
time.sleep(30)
"""


def voice_snapshot_self_test():
    """voice_snapshot() content and cap; VoiceWorker writes, refreshes, cleans up and survives a builder error."""
    global HARNESS_DIR, inventory, codexqueue_reply, codex_limits, claude_usage
    saved = HARNESS_DIR, inventory, codexqueue_reply, codex_limits, claude_usage
    events = []
    with tempfile.TemporaryDirectory() as d:
        try:
            HARNESS_DIR = os.path.join(d, 'harness')
            os.makedirs(os.path.join(HARNESS_DIR, 'state', 'spend'))
            fixture = dict(name='alpha')
            inventory = lambda: [dict(session='$1', name=fixture['name'], path=d, harness=True, attention='',
                                      status=dict(state='working', label='editing backend'))]
            codexqueue_reply = lambda: dict(rows=[dict(id='cx-7', state='RUNNING', mode='impl', title='voice slice')])
            codex_limits = lambda: dict(as_of='t', primary=dict(used_percent=41, window_minutes=300), secondary=None)
            claude_usage = lambda: dict(as_of=1, plan='Max', windows=[dict(name='This week', used_percent=63, resets='Mon')])
            proc = lambda rc: type('P', (), {'poll': lambda self: rc})()
            clients = {'$1': type('C', (), {'proc': proc(None)})(), '$2': type('C', (), {'proc': proc(0)})()}
            assert open_console_sessions(clients) == {'$1'}, 'only live console clients count as open'
            assert voice_snapshot(project_path=d, open_sessions=open_console_sessions(clients))['sessions'][0]['open'] is True
            resume = os.path.join(d, 'docs', 'RESUME.md')
            os.makedirs(os.path.dirname(resume))
            with open(resume, 'w') as f:
                f.write('# Resume\n## CP1 old\nx\n## CP2 2026-11-20 10:00 voice snapshot line\nbody\n')
            snap = voice_snapshot(project_path=d)
            assert snap['project_path'] == d and snap['spend_tripped'] is False, snap
            assert snap['sessions'] == [dict(name='alpha', open=False, status='editing backend')], snap['sessions']
            text = snap['text']
            for needle in ('voice slice', 'cx-7', '41', '63', 'CP2 2026-11-20 10:00 voice snapshot line', 'alpha'):
                assert needle in text, (needle, text)
            assert 'CP1 old' not in text
            with open(os.path.join(HARNESS_DIR, 'state', 'spend', 'tripped.json'), 'w') as f:
                json.dump(dict(time=1, reason='x'), f)
            assert voice_snapshot(project_path=d)['spend_tripped'] is True
            os.remove(os.path.join(HARNESS_DIR, 'state', 'spend', 'tripped.json'))
            codexqueue_reply = lambda: dict(rows=[dict(id='cx-%d' % i, state='QUEUED', mode='m', title='t' * 100)
                                                  for i in range(2000)])
            assert len(voice_snapshot(project_path=d)['text']) <= 24000
            codexqueue_reply = lambda: dict(rows=[])

            stub = os.path.join(d, 'stub.py')
            with open(stub, 'w') as f:
                f.write(VOICE_SNAPSHOT_STUB)
            seen = os.path.join(d, 'seen.json')
            target = os.path.join(d, 'state', 'voice_snapshot.json')
            unloads = []
            calls = []
            fail = []

            def build():
                calls.append(1)
                if fail:
                    raise RuntimeError('builder broke')
                return voice_snapshot(project_path=d)

            v = VoiceWorker(lambda kind, request=None, **fields: events.append((kind, fields)),
                            [sys.executable, stub, seen], os.path.join(d, 'voice.log'), 10.0,
                            snapshot=build, unload=lambda: unloads.append(1), snapshot_path=target, interval=0.1)
            v.enable('r1')
            assert self_test_wait(lambda: os.path.exists(seen), 5), 'stub never ran'
            with open(seen) as f:
                got = json.load(f)
            assert got['path'] == target and 'alpha' in got['data']['text'], got

            def current():
                with open(target) as f:
                    return json.load(f)
            fixture['name'] = 'beta'
            assert self_test_wait(lambda: 'beta' in current()['text'], 3), 'snapshot not refreshed'
            fail.append(1)
            n = len(calls)
            assert self_test_wait(lambda: len(calls) >= n + 3, 3), 'worker stopped after builder error'
            fail.clear()
            fixture['name'] = 'gamma'
            assert self_test_wait(lambda: 'gamma' in current()['text'], 3), 'no recovery after builder error'
            v.disable(wait=True)
            assert self_test_wait(lambda: not os.path.exists(target), 2), 'snapshot file left behind'
            assert self_test_wait(lambda: len(unloads) == 1, 2), 'unload not called'
            time.sleep(0.4)
            n = len(calls)
            time.sleep(0.4)
            assert len(calls) == n and not os.path.exists(target), 'writer kept running after disable'
            v.disable(wait=True)
            time.sleep(0.2)
            assert len(unloads) == 1, 'unload called twice'

            slow = []
            w = VoiceWorker(lambda *a, **k: None, [sys.executable, stub, seen], os.path.join(d, 'voice.log'), 10.0,
                            snapshot=lambda: dict(text='', sessions=[], project_path=d, spend_tripped=False),
                            unload=lambda: (time.sleep(2), slow.append(1)), snapshot_path=target, interval=0.1)
            w.enable('r2')
            t0 = time.monotonic()
            w.disable(wait=True)
            assert time.monotonic() - t0 < 1.5, 'disable blocked on unload'
        finally:
            HARNESS_DIR, inventory, codexqueue_reply, codex_limits, claude_usage = saved
    # owner 2026-11-20: "he could not find claude": a console-started worker lacked ~/.local/bin and CLAUDE_CONFIG_DIR
    with tempfile.TemporaryDirectory() as d:
        acct = os.path.join(d, '.claude-acct'); os.makedirs(os.path.join(acct, 'skills', 'setup-harness'))
        with open(os.path.join(d, 'config.json'), 'w') as f:
            json.dump({'source': os.path.join(acct, 'skills', 'setup-harness')}, f)
        e = voice_env({'PATH': '/usr/bin'}, harness_dir=d, home=d)
        assert e['PATH'].split(':')[0] == os.path.join(d, '.local', 'bin') and '/usr/bin' in e['PATH'], e['PATH']
        assert e['CLAUDE_CONFIG_DIR'] == acct, e
        assert voice_env({'PATH': '/x', 'CLAUDE_CONFIG_DIR': '/keep'}, harness_dir=d, home=d)['CLAUDE_CONFIG_DIR'] == '/keep'
        assert 'CLAUDE_CONFIG_DIR' not in voice_env({'PATH': '/x'}, harness_dir=os.path.join(d, 'none'), home=d)
    print('voice snapshot self-test: PASS (content, cap, env, refresh, cleanup, unload once, builder error)')


def comfy_self_test():
    """Exercise ComfyWatch with real loopback HTTP/websocket framing, never a GPU service."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    frames, failures = [], []
    jpeg = b'\xff\xd8preview\xff\xd9'
    png = b'\x89PNG\r\nfinal'
    pong = threading.Event()
    done = threading.Event()

    class Sink:
        """Capture the watcher's outbound protocol frames."""
        def emit(self, kind, **fields):
            """Record a snapshot without starting Service or tmux."""
            assert kind == 'comfy'
            frames.append(fields)

    class Handler(BaseHTTPRequestHandler):
        """Serve the websocket and its queue/image HTTP endpoints on one random port."""
        def log_message(self, *args):
            """Keep the self-test output deterministic."""
            pass

        def do_GET(self):
            """Send fragmented events, both extended lengths, previews and a ping."""
            try:
                if self.path.startswith('/queue'):
                    body = json.dumps(dict(queue_running=[[0, 'p', {
                        '1': dict(class_type='CLIPTextEncode', inputs=dict(text='test prompt')),
                        '2': dict(class_type='KSampler', inputs={})}]], queue_pending=[])).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith('/view?'):
                    assert urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)['filename'] == ['a b.png']
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.end_headers()
                    self.wfile.write(png)
                    return
                assert self.path.startswith('/ws?clientId=harness-console-')
                key = self.headers['Sec-WebSocket-Key']
                accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
                self.send_response(101)
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'Upgrade')
                self.send_header('Sec-WebSocket-Accept', accept)
                self.end_headers()

                def frame(op, data, final=True):
                    """Write an unmasked server frame using the required length encoding."""
                    n = len(data)
                    head = bytes([(128 if final else 0) | op])
                    head += bytes([n]) if n < 126 else b'\x7e' + struct.pack('>H', n) if n <= 65535 else b'\x7f' + struct.pack('>Q', n)
                    self.wfile.write(head + data)
                    self.wfile.flush()

                def event(kind, data, padding=0):
                    """Send a JSON event with optional whitespace to exercise extended lengths."""
                    frame(1, json.dumps(dict(type=kind, data=data)).encode() + b' ' * padding)

                event('execution_start', dict(prompt_id='p'), 150)
                event('executing', dict(node='2'))
                frame(1, b'{"type":"progress",', False)
                frame(9, b'check')
                a, b = read_exact(self.rfile, 2)
                assert a == 138 and b == 133, 'pong must be masked'
                mask = read_exact(self.rfile, 4)
                data = read_exact(self.rfile, 5)
                assert bytes(c ^ mask[i % 4] for i, c in enumerate(data)) == b'check'
                pong.set()
                frame(0, b'"data":{"value":2,"max":5}}')
                frame(2, struct.pack('>II', 1, 1) + jpeg)
                # Allow the coalescing timeout to publish the retained preview.
                time.sleep(.4)
                meta = json.dumps(dict(mime_type='image/png')).encode()
                frame(2, struct.pack('>II', 3, len(meta)) + meta + png)
                event('progress', dict(value=5, max=5), 65536)
                event('executed', dict(output=dict(images=[dict(filename='a b.png', subfolder='', type='output')])))
                event('execution_error', dict(exception_message='test error'))
                event('executing', dict(node=None))
                frame(8, b'')
            except Exception as exc:
                failures.append(exc)
            finally:
                if self.path.startswith('/ws'):
                    done.set()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    watch = ComfyWatch(Sink(), {})
    def follow():
        """Run the socket reader in a thread and surface any parser failure."""
        try:
            watch.watch('127.0.0.1', server.server_port, os.getpid())
            watch.update(running=False, busy=False)
        except Exception as exc:
            failures.append(exc)
    worker = threading.Thread(target=follow, daemon=True)
    worker.start()
    try:
        worker.join(6)
        assert not worker.is_alive(), 'watcher did not handle close'
        assert done.wait(1) and pong.is_set()
        assert not failures, failures
        assert any(m['running'] and m['busy'] for m in frames)
        assert any(m['node'] == 'KSampler' and m['prompt'] == 'test prompt' and m['queue'] == 1 for m in frames)
        assert any(m['value'] == 2 and m['max'] == 5 and m.get('image') == base64.b64encode(jpeg).decode() for m in frames)
        assert any(m.get('final') and m.get('mime') == 'image/png' and m['value'] == 5 for m in frames)
        assert any(m['error'] == 'test error' and not m['busy'] for m in frames)
        assert frames[-1]['running'] is False
        assert watch.snapshot()['image'] == base64.b64encode(png).decode()
        # A burst of progress must not flood the bounded Service queue.
        count = len(frames)
        for value in range(1000):
            watch.update(value=value)
        assert len(frames) <= count + 1
        encode(dict(type='comfy', image='A' * (8 * 1024 * 1024)))
    finally:
        watch.stop.set()
        server.shutdown()
        server.server_close()
    print('ComfyWatch fake-server self-test: PASS')


def codexqueue_self_test():
    import tempfile
    global HARNESS_DIR
    old = HARNESS_DIR
    try:
        with tempfile.TemporaryDirectory() as d:
            HARNESS_DIR = d
            root = os.path.join(d, 'state', 'codex')
            os.makedirs(os.path.join(root, 'jobs', 'cx-1'))
            queue = os.path.join(root, 'queue.json')
            assert codexqueue_reply()['error']
            with open(queue, 'w') as f:
                json.dump(dict(tasks={'cx-1': dict(state='RUNNING', pid=2147483647, started=time.time()-5),
                                      'cx-2': dict(state='RUNNING', pid=os.getpid(), started=time.time())},
                               limit={'reset': 123}), f)
            with open(os.path.join(root, 'jobs', 'cx-1', 'changes.patch'), 'w') as f:
                f.write('patch')
            reply = codexqueue_reply()
            rows = {r['id']: r for r in reply['rows']}
            assert not reply['error'] and reply['limit'] is None, 'limit banner kept while cx-2 runs'
            held = dict(until=2000)
            assert codex_live_limit(held, [], clock=lambda: 1000) is held
            assert codex_live_limit(held, [], clock=lambda: 2000) is None, 'reset passed'
            assert codex_live_limit(held, [dict(state='RUNNING', alive=False)], clock=lambda: 1000) is held
            assert codex_live_limit(held, [dict(state='RUNNING', alive=True)], clock=lambda: 1000) is None
            assert codex_live_limit({'reset': 123}, [], clock=lambda: 1000)['reset'] == 123
            assert codex_live_limit(None, []) is None and codex_live_limit(dict(until='x'), [])['until'] == 'x'
            assert not rows['cx-1']['alive'] and rows['cx-1']['elapsed'] >= 5 and rows['cx-1']['has_patch']
            assert rows['cx-2']['alive'] and not rows['cx-2']['has_patch']
            with open(queue, 'w') as f:
                json.dump(dict(tasks={'cx-3': dict(state='RUNNING'), 'bad': dict(state='READY'), 'cx-4': 'junk'}), f)
            reply = codexqueue_reply()
            assert [r['id'] for r in reply['rows']] == ['cx-3'] and reply['rows'][0]['elapsed'] is None and 'skipped' in reply['error']
            for content in ('{', '{}', '{"tasks": []}'):
                with open(queue, 'w') as f: f.write(content)
                assert codexqueue_reply()['rows'] == [] and codexqueue_reply()['error']
            try:
                codex_log_path('../escape')
                raise AssertionError('invalid id accepted')
            except ValueError:
                pass
    finally:
        HARNESS_DIR = old
    print('Codex queue self-test: PASS (stale, alive, patch, invalid queue, id guard)')


def session_status_self_test():
    import tempfile
    global tmux, _status_socket
    original = tmux, _status_socket
    try:
        with tempfile.TemporaryDirectory() as root:
            directory = os.path.join(root, '.claude', 'harness', 'state', 'sessions')
            os.makedirs(directory)
            now = int(time.time())
            def put(name, **fields):
                r = dict(v=1, session_id=name, pane='%1', tmux_socket='/test/socket', boot_id=current_boot_id(),
                         tokens=142000, zone='near', model='model', busy='busy', time=now)
                r.update(fields)
                with open(os.path.join(directory, name + '.json'), 'w') as f:
                    json.dump(r, f)
            def fake(*args):
                if args[0] == 'list-sessions':
                    return ('$1 test ' + shlex.quote(root)).encode()
                if args[0] == 'display':
                    return b'/test/socket'
                return b'$1 %1'
            tmux, _status_socket = fake, None
            put('wrongpane', pane='%2', time=now+20)
            put('wrongsocket', tmux_socket='/other', time=now+20)
            assert inventory()[0]['status'] is None
            put('old', time=now-2000)
            assert inventory()[0]['status']['stale']
            put('new', time=now-10)
            assert inventory()[0]['status']['time'] == now-10
            assert not inventory()[0]['status']['stale']
            put('oversize', model='x'*(MAX_STATUS_FILE_BYTES+1), time=now+30)
            assert inventory()[0]['status']['time'] == now-10
            put('new', busy='idle', time=now-90000)
            put('old', busy='idle', time=now-90001)
            assert inventory()[0]['status']['stale']
    finally:
        tmux, _status_socket = original
    print('session status self-test: PASS (pane, socket, newest, stale, oversize)')


def agent_tails_self_test():
    global PROJECT, HARNESS_DIR, command_text, ai_state
    old = PROJECT, HARNESS_DIR, command_text, ai_state
    old_home = os.environ.get('HOME')
    readers = []
    try:
        HARNESS_DIR = os.path.join(HARNESS_DIR, 'harness') if not os.path.isfile(os.path.join(HARNESS_DIR, 'agent_watch.py')) else HARNESS_DIR
        watch = agent_watch()
        with tempfile.TemporaryDirectory(prefix='agent-tails-') as tmp:
            os.environ['HOME'] = tmp
            PROJECT = os.path.join(tmp, 'project')
            HARNESS_DIR = os.path.join(PROJECT, '.claude', 'harness')
            os.makedirs(HARNESS_DIR)
            agents = os.path.join(PROJECT, '.claude', 'agents')
            os.makedirs(agents)
            for role in AGENT_ROLES:
                with open(os.path.join(agents, role + '.md'), 'w') as f:
                    f.write(role)
            slug = re.sub(r'[^A-Za-z0-9]', '-', PROJECT)
            def run(session, name, role, stamp, content):
                folder = os.path.join(tmp, '.claude', 'projects', slug, session, 'subagents')
                os.makedirs(folder, exist_ok=True)
                meta = os.path.join(folder, name + '.meta.json')
                with open(meta, 'w') as f:
                    json.dump(dict(agentType=role, description=name), f)
                os.utime(meta, (stamp, stamp))
                path = meta[:-10] + '.jsonl'
                with open(path, 'wb') as f:
                    f.write(content)
                return path
            lines = [json.dumps(dict(type='user', message=dict(content='task'))),
                     json.dumps(dict(type='assistant', message=dict(content=[dict(type='text', text='hello\nworld'),
                     dict(type='tool_use', name='Read', input=dict(file_path='file'))]))),
                     json.dumps(dict(type='user', message=dict(content=[dict(type='tool_result', content='result')])))]
            raw = ('\n'.join(lines) + '\n').encode()
            run('one', 'old', 'worker', 1, b'{}\n')
            path = run('two', 'new', 'worker', 3, raw)
            run('one', 'test', 'tester', 2, b'{}\n')
            reader = AgentReader('worker', watch)
            readers.append(reader)
            output = reader.poll()
            assert reader.path == path and b'== worker: new' in output
            expected = ''.join(text + '\n' for line in lines for text in watch.format_lines(watch.parse(line)[1], 160)).replace('\n', '\r\n').encode()
            assert output.endswith(expected)
            partial = json.dumps(dict(type='user', message=dict(content='partial'))).encode()
            with open(path, 'ab') as f:
                f.write(partial[:20])
            assert reader.poll() == b''
            with open(path, 'ab') as f:
                f.write(partial[20:] + b'\n')
            assert b'task: partial' in reader.poll()
            with open(path, 'wb') as f:
                f.write(b'{"type":"user","message":{"content":"reset"}}\n')
            assert b'task: reset' in reader.poll()
            os.unlink(path)
            assert b'transcript deleted' in reader.poll()
            waiting = AgentReader('explorer', watch)
            readers.append(waiting)
            assert b'waiting for a explorer run' in waiting.poll()
            assert waiting.poll() == b''
            for name in ('agent:../x', 'agent:codexx'):
                try:
                    log_source(name)
                    raise AssertionError('accepted invalid role')
                except ValueError as exc:
                    assert str(exc) == 'unknown log source'
            command_text = lambda args: ''
            ai_state = lambda entry, table=None: entry
            service = type('Probe', (), dict(cpu_prev=None))()
            reply = system_probe(service)
            assert not any(e['name'].startswith('agent:') for e in reply['ai'])
            assert len(reply['agents']) == 4
            for r in readers:
                r.close()
    finally:
        for r in readers:
            r.close()
        PROJECT, HARNESS_DIR, command_text, ai_state = old
        if old_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = old_home
    print('agent tails self-test: PASS (newest, formatter, partial, truncation, deletion, waiting, validation, system)')


def agent_index_self_test():
    """Shared AgentReader index and one /proc snapshot per system probe; fake home in a temp dir, fake /proc."""
    import builtins
    import io
    global PROJECT, HARNESS_DIR, AGENT_CLOCK, console_config, command_text
    saved = PROJECT, HARNESS_DIR, globals().get('AGENT_CLOCK'), console_config, command_text
    real = dict(scandir=os.scandir, listdir=os.listdir, stat=os.stat, getpid=os.getpid, glob=glob.glob)
    old_home = os.environ.get('HOME')
    readers = []
    try:
        HARNESS_DIR = os.path.join(HARNESS_DIR, 'harness') if not os.path.isfile(os.path.join(HARNESS_DIR, 'agent_watch.py')) else HARNESS_DIR
        watch = agent_watch()
        with tempfile.TemporaryDirectory(prefix='agent-index-') as tmp:
            os.environ['HOME'] = tmp
            PROJECT = os.path.join(tmp, 'project')
            HARNESS_DIR = os.path.join(PROJECT, '.claude', 'harness')
            os.makedirs(HARNESS_DIR)
            slug = re.sub(r'[^A-Za-z0-9]', '-', PROJECT)
            projects = [os.path.join(tmp, home, 'projects', slug) for home in ('.claude', '.claude-alt')]
            mine, alt = projects
            os.makedirs(os.path.join(tmp, '.other', 'projects', slug, 'ignored', 'subagents'))
            line = (json.dumps(dict(type='user', message=dict(content='task'))) + '\n').encode()
            sec = 10 ** 9

            def stamp(path, seconds):
                os.utime(path, ns=(seconds * sec, seconds * sec))

            def subagents(project, session):
                return os.path.join(project, session, 'subagents')

            def agent(project, session, name, role, seconds, transcript=True, raw=None):
                folder = subagents(project, session)
                os.makedirs(folder, exist_ok=True)
                meta = os.path.join(folder, name + '.meta.json')
                with open(meta, 'w') as f:
                    f.write(json.dumps(dict(agentType=role, description=name)) if raw is None else raw)
                stamp(meta, seconds)
                path = meta[:-10] + '.jsonl'
                if transcript:
                    with open(path, 'wb') as f:
                        f.write(line)
                return (seconds * sec, path, name)

            for i in range(22):
                os.makedirs(subagents(mine, 's%02d' % i))
            hidden = agent(mine, 's01', 'e0', 'explorer', 9999)  # newest meta, but s01 is older than the top 20 sessions
            explorer = agent(mine, 's05', 'e1', 'explorer', 2000)
            agent(mine, 's10', 'w1', 'worker', 1100)
            worker = agent(mine, 's12', 'w2', 'worker', 1300)
            agent(alt, 's99', 'w3', 'worker', 1200)
            agent(mine, 's15', 't1', 'tester', 1400, transcript=False)  # no transcript: never chosen
            tester = agent(mine, 's03', 't2', 'tester', 900)
            agent(mine, 's06', 'list', 'planner', 3000, raw='[1]')  # not a dict
            agent(mine, 's06', 'broken', 'planner', 3001, raw='{broken')  # invalid JSON
            os.makedirs(os.path.join(subagents(mine, 's06'), 'dir.meta.json'))  # not a file
            mains = []
            for project, name, seconds in ((mine, 'main-a', 500), (mine, 'main-b', 600), (alt, 'main-c', 550)):
                path = os.path.join(project, name + '.jsonl')
                with open(path, 'wb') as f:
                    f.write(line)
                stamp(path, seconds)
                mains.append((seconds * sec, path, ''))
            for i in range(22):
                stamp(subagents(mine, 's%02d' % i), 1000 + 10 * i)
            stamp(subagents(alt, 's99'), 5000)  # 23 sessions: s00, s01 and s02 fall outside the top 20
            expected = dict(main=mains[1], explorer=explorer, worker=worker, tester=tester, planner=None)

            calls = []

            def counted(name):
                def call(path='.', *args, **kw):
                    calls.append((name, path if isinstance(path, int) else os.fspath(path)))
                    return real[name](path, *args, **kw)
                return call
            os.scandir, os.listdir, os.stat = counted('scandir'), counted('listdir'), counted('stat')

            def count(names, predicate, start=0):
                return sum(1 for n, p in calls[start:] if n in names and isinstance(p, str) and predicate(p))

            def is_subagents(p):
                return p.startswith(tmp) and os.path.basename(p) == 'subagents'

            def check():
                for role, want in expected.items():
                    got = AgentReader(role, None).newest()
                    assert got == want, (role, got, want)
            clock = [1000.0]
            AGENT_CLOCK = lambda: clock[0]

            # 4 readers, 3 polls each inside one second: one shared listing of each projects dir.
            readers.extend(AgentReader(role, watch) for role in AGENT_ROLES)
            for _ in range(3):
                for reader in readers:
                    reader.poll()
            for project in projects:
                assert count(('scandir', 'listdir'), lambda p: p == project) == 1, [c for c in calls if c[1] == project]
            assert count(('stat',), is_subagents) == 23, count(('stat',), is_subagents)
            for reader in readers:
                want = expected[reader.role]
                assert reader.path == (want[1] if want else None), (reader.role, reader.path)
            check()  # same window: still no second listing
            for project in projects:
                assert count(('scandir', 'listdir'), lambda p: p == project) == 1
            assert hidden[1] not in {row[1] for row in agent_index()[0]}

            # A rebuild after the window with no subagents/ change: zero subagents/ scans, same rows.
            clock[0] += 1.5
            mark = len(calls)
            check()
            for project in projects:
                assert count(('scandir', 'listdir'), lambda p: p == project, mark) == 1
            assert count(('scandir', 'listdir'), is_subagents, mark) == 0, calls[mark:]

            # A new agent changes one subagents/ dir: only that dir is re-scanned, the new run is returned.
            added = agent(mine, 's07', 'w9', 'worker', 3000)
            stamp(subagents(mine, 's07'), 1075)
            expected['worker'] = added
            clock[0] += 1.5
            mark = len(calls)
            check()
            assert [p for n, p in calls[mark:] if n in ('scandir', 'listdir') and is_subagents(p)] == [subagents(mine, 's07')], calls[mark:]
            by_role = {reader.role: reader for reader in readers}
            by_role['worker'].poll()
            assert by_role['worker'].path == added[1]
            clock[0] += 1.5
            mark = len(calls)
            check()
            assert count(('scandir', 'listdir'), is_subagents, mark) == 0, calls[mark:]

            # Sessions older than the top 20 stay excluded and are never scanned.
            for old in ('s00', 's01', 's02'):
                assert count(('scandir', 'listdir'), lambda p: p == subagents(mine, old)) == 0, old
            assert AgentReader('explorer', None).newest() == explorer
            stamp(subagents(mine, 's01'), 6000)  # s01 enters the top 20, s03 drops out
            clock[0] += 1.5
            assert AgentReader('explorer', None).newest() == hidden
            assert AgentReader('tester', None).newest() is None
            os.scandir, os.listdir, os.stat = real['scandir'], real['listdir'], real['stat']

            # One /proc snapshot per system probe; newest matching pid, never the backend's own pid.
            fake_own = 10 ** 7 + 9
            procs = {fake_own: b'python3\0backend.py\0ComfyUI/main.py\0only-own\0',
                     10 ** 7 + 5: b'python3\0ComfyUI/main.py\0--listen\0',
                     10 ** 7 + 3: b'ollama\0serve\0',
                     10 ** 7 + 1: b'python3\0ComfyUI/main.py\0old\0'}
            listed = [10 ** 7 + 1, fake_own, 10 ** 7 + 3, 10 ** 7 + 8, 10 ** 7 + 5]  # 10**7+8 vanished
            opened = []

            def fake_glob(pattern, *args, **kw):
                if pattern == '/proc/[0-9]*/cmdline':
                    return ['/proc/%d/cmdline' % pid for pid in listed]
                return real['glob'](pattern, *args, **kw)

            def fake_open(path, *args, **kw):
                text = '' if isinstance(path, int) else os.fsdecode(path)
                if text.startswith('/proc/'):
                    opened.append(text)
                    match = re.fullmatch(r'/proc/(\d+)/cmdline', text)
                    if match and int(match[1]) in procs:
                        return io.BytesIO(procs[int(match[1])])
                    raise FileNotFoundError(text)
                return builtins.open(path, *args, **kw)
            glob.glob = fake_glob
            globals()['open'] = fake_open
            os.getpid = lambda: fake_own
            config = dict(local_ai=[dict(name='Comfy', process='ComfyUI/main.py'), dict(name='Ollama', process='ollama serve'),
                                    dict(name='Gone', process='no-such-process')])
            console_config = lambda: config
            command_text = lambda args: ''
            reply = system_probe(type('Probe', (), dict(cpu_prev=None))())
            states = {row['name']: row['state'] for row in reply['ai']}
            assert states == dict(Comfy='running', Ollama='running', Gone='stopped', Codex='idle'), states
            cmdlines = [p for p in opened if p.endswith('/cmdline')]
            assert cmdlines and all(cmdlines.count(p) == 1 for p in cmdlines), opened
            assert '/proc/%d/cmdline' % fake_own not in opened
            assert process_pid('ComfyUI/main.py') == 10 ** 7 + 5
            assert process_pid('only-own') is None and process_pid('no-such-process') is None
            table = process_table()
            assert [pid for pid, _ in table] == [10 ** 7 + 5, 10 ** 7 + 3, 10 ** 7 + 1], table
            assert dict(table)[10 ** 7 + 5] == 'python3 ComfyUI/main.py --listen '
            assert process_pid('ComfyUI/main.py', table) == 10 ** 7 + 5
            assert process_pid('ollama serve', table) == 10 ** 7 + 3
            assert process_pid('only-own', table) is None and process_pid('no-such-process', table) is None
            assert process_pid('ComfyUI/main.py', [(3, 'ComfyUI/main.py'), (fake_own, 'ComfyUI/main.py')]) == 3
            assert process_pid('ComfyUI/main.py', [(fake_own, 'ComfyUI/main.py')]) is None
            for r in readers:
                r.close()
    finally:
        os.scandir, os.listdir, os.stat, os.getpid, glob.glob = real['scandir'], real['listdir'], real['stat'], real['getpid'], real['glob']
        globals().pop('open', None)
        for r in readers:
            r.close()
        PROJECT, HARNESS_DIR, AGENT_CLOCK, console_config, command_text = saved
        if '_AGENT_INDEX' in globals():
            with _AGENT_INDEX['lock']:
                _AGENT_INDEX.update(key=None, at=None, rows=[], mains=[], sessions={})
        if old_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = old_home
    print('agent index self-test: PASS (shared listing, cached subagents, new run, top 20, roles, one /proc snapshot, own pid)')


def banners_self_test():
    global HARNESS_DIR, PROJECT, PROC_LOCKS, console_config
    saved = HARNESS_DIR, PROJECT, PROC_LOCKS, console_config
    try:
        with tempfile.TemporaryDirectory(prefix='console-banners-') as temp:
            HARNESS_DIR = PROJECT = temp
            config = {}
            console_config = lambda: config
            assert banners() == []
            directory = os.path.join(temp, 'state', 'spend')
            os.makedirs(directory)
            latch = os.path.join(directory, 'tripped.json')
            for data, reason in [(b'{"reason":"limit\\nreached","time":123}', 'limitreached'), (b'garbage', 'unreadable latch')]:
                with open(latch, 'wb') as f:
                    f.write(data)
                stamp = os.stat(latch).st_mtime_ns
                reply = banners()
                assert reply[0]['detail'] == reason
                assert reply[0]['since'] == (123 if reason == 'limitreached' else None)
                with open(latch, 'rb') as f:
                    assert f.read() == data
                assert os.stat(latch).st_mtime_ns == stamp
            os.unlink(latch)
            os.symlink(os.path.join(temp, 'missing'), latch)
            before = os.lstat(latch)
            assert banners()[0]['detail'] == 'unreadable latch'
            assert os.lstat(latch) == before
            os.unlink(latch)
            os.mkfifo(latch)
            assert banners()[0]['detail'] == 'unreadable latch'  # returns instead of blocking on open
            os.unlink(latch)
            argv = ['flock', '-o', '-w', '9', '-E', '4', '/p/.aimodels/gpu.lock', '/usr/bin/python3', '/p/gpu_wait.py', '_locked', '--', './hg', 'gen3d']
            assert banner_holder(argv, '/p/.aimodels/gpu.lock') == 'flock -> hg gen3d'
            assert banner_holder(['flock', 'x.lock', '/bin/sleep', '9'], 'x.lock') == 'flock -> sleep 9'
            assert banner_holder(['python3', '-c', 'x'], 'x.lock') == 'python3 -c x' and banner_holder([], 'x') == 'unknown'
            config['gpu_lock'] = 'gpu.lock'
            path = os.path.join(temp, 'gpu.lock')
            script = "import fcntl,sys; f=open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX); print('ready', flush=True); sys.stdin.read()"
            child = subprocess.Popen([sys.executable, '-c', script, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                assert child.stdout.readline().strip() == 'ready'
                reply = banners()[0]
                assert reply['state'] == 'held' and reply['pid'] == child.pid, reply
                assert isinstance(reply['since'], int) and reply['holder'] != 'unknown'
                PROC_LOCKS = os.path.join(temp, 'missing-locks')
                assert banners()[0]['state'] == 'held'
            finally:
                child.communicate(timeout=5)
            assert banners()[0]['state'] == 'free'
            PROC_LOCKS = saved[2]
            assert banners()[0]['state'] == 'free'
            config.clear()
            assert banners() == []
    finally:
        HARNESS_DIR, PROJECT, PROC_LOCKS, console_config = saved
    print('banners self-test: PASS (latch absent/JSON/garbage/symlink, read-only, GPU held/free, fallback, FIFO, flock holder)')


def paste_self_test():
    global HARNESS_DIR, tmux
    old_harness, old_tmux, old_run = HARNESS_DIR, tmux, subprocess.run
    class Client:
        claimed = time.time()
        session = '$1'
        # The real Control pane cache, filled from the patched tmux below.
        pane_allowed, refresh_panes, invalidate_panes = Control.pane_allowed, Control.refresh_panes, Control.invalidate_panes
        def __init__(self):
            self.commands = []
            self.pane_lock = threading.Lock()
            self.pane_ids, self.pane_stamp, self.pane_dirty = frozenset(), 0.0, True
        def command(self, text):
            self.commands.append(text)
        def claim(self, pane):
            self.claimed = time.time()
    try:
        with tempfile.TemporaryDirectory() as root:
            HARNESS_DIR = root
            tmux = lambda *args: b'%1\n'
            service = bare_service()
            service.clients = {'$1': Client()}
            service.feed_lock = threading.Lock()
            service.feed_busy = set()
            service.paste_uploads = {}
            events = []
            service.emit = lambda kind, **fields: events.append(dict(type=kind, **fields))
            def chunk(upload='Upload000', seq=0, total=1, data=b'\x89PNGtest', **fields):
                message = dict(type='pasteimage', id=123, session='$1', pane='%1',
                               upload=upload, seq=seq, total=total, mime='image/png',
                               data=base64.b64encode(data).decode())
                message.update(fields)
                service.paste_probe(message)
                return events[-1]
            for seq, data in enumerate((b'\x89PNG', b'hello', b'world')):
                result = chunk(seq=seq, total=3, data=data)
            assert result['type'] == 'pasted', events
            path = result['path']
            with open(path, 'rb') as stream:
                assert stream.read() == b'\x89PNGhelloworld'
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            typed = bytes(int(h, 16) for command in service.clients['$1'].commands
                          for h in command.split()[4:]).decode()
            assert typed == shlex.quote(path) + ' ' and '\r' not in typed and '\n' not in typed
            directory = os.path.dirname(path)
            for fields in (dict(seq=1, total=3), dict(data=b'bad'),
                           dict(data=b'x' * (PASTE_CHUNK + 1)), dict(total=33),
                           dict(upload='../bad'), dict(pane='%2')):
                before = set(os.listdir(directory))
                assert chunk(**fields)['type'] == 'error', fields
                assert set(os.listdir(directory)) == before
            for upload in ('Oldest00', 'Second00', 'Third000'):
                assert chunk(upload=upload, total=2)['type'] == 'pasteack'
            assert list(service.paste_uploads) == ['Second00', 'Third000']
            service.paste_uploads['Second00']['time'] -= 61
            chunk(upload='Fourth00', total=2)
            assert 'Second00' not in service.paste_uploads
            old = os.path.join(directory, 'paste-20000101-000000-abcdef.png')
            other = os.path.join(directory, 'keep.txt')
            link = os.path.join(directory, 'paste-20000101-000000-123456.png')
            for name in (old, other):
                with open(name, 'wb') as stream:
                    stream.write(b'x')
                os.utime(name, (time.time()-8*86400,) * 2)
            os.symlink(other, link)
            prune_pastes()
            assert not os.path.exists(old)
            assert os.path.isfile(path) and os.path.isfile(other) and os.path.islink(link)
            clip = os.path.join(root, 'windows-temp')
            class Result:
                def __init__(self, stdout):
                    self.stdout = stdout
            def runner(args, **kwargs):
                if args[0] == 'powershell.exe':
                    assert args[1:5] == ['-NoProfile', '-NonInteractive', '-Sta', '-Command']
                    return Result(b'C:\\temp\\image.png\n')
                assert args[0] == 'wslpath'
                return Result(clip.encode())
            subprocess.run = runner
            with open(clip, 'wb') as stream:
                stream.write(b'\x89PNGclipboard')
            request = dict(type='pasteclip', id=124, session='$1', pane='%1')
            service.paste_probe(request)
            assert events[-1]['type'] == 'pasted', events[-1]
            assert not os.path.exists(clip)
            subprocess.run = lambda *args, **kwargs: Result(b'')
            service.paste_probe(request)
            assert events[-1]['message'] == 'clipboard has no image'
            def missing(*args, **kwargs):
                raise FileNotFoundError()
            subprocess.run = missing
            service.paste_probe(request)
            assert events[-1]['message'] == 'no Windows clipboard'
    finally:
        HARNESS_DIR, tmux, subprocess.run = old_harness, old_tmux, old_run
    print('paste self-test: PASS (chunks, mode, quoting, validation, eviction, retention, clipboard stubs)')


def git_self_test():
    global tmux
    old_tmux = tmux
    try:
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, 'repo')
            os.mkdir(repo)
            tmux = lambda *args: os.fsencode(repo) + b'\n'
            assert git_snapshot('$1') == dict(top=None)
            def run(*args):
                code, data, _ = git_run(repo, *args)
                assert code == 0, args
                return data
            run('init', '-b', 'main')
            path = os.path.join(repo, 'file')
            with open(path, 'w') as stream:
                stream.write('one')
            run('add', 'file')
            def commit():
                run('-c', 'user.name=Console Test', '-c', 'user.email=console@example.invalid', 'commit', '-m', 'test')
            commit()
            result = git_snapshot('$1')
            assert result['branch'] == 'main' and result['dirty'] == 0
            assert result['ahead'] is None and result['behind'] is None
            remote = os.path.join(root, 'remote.git')
            run('init', '--bare', remote)
            run('remote', 'add', 'origin', remote)
            run('push', '-u', 'origin', 'main')
            with open(path, 'a') as stream:
                stream.write('two')
            assert git_snapshot('$1')['dirty'] == 1
            run('add', 'file')
            commit()
            result = git_snapshot('$1')
            assert result['ahead'] == 1 and result['behind'] == 0
            run('checkout', '--detach')
            result = git_snapshot('$1')
            assert result['branch'] == run('rev-parse', '--short', 'HEAD').decode().strip()
            assert len(result['commits']) == 2
    finally:
        tmux = old_tmux
    print('git self-test: PASS (clean, dirty, no upstream, ahead 1, not-a-repo, detached HEAD; fake tmux)')



def core_self_test():
    global tmux, git_run
    from types import SimpleNamespace
    old_tmux, old_git = tmux, git_run
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        graphdir = os.path.join(root, 'graphify-out')
        os.mkdir(graphdir)
        path = os.path.join(graphdir, 'graph.json')
        fake = dict(nodes=[dict(id='a', community=1, community_name='one', source_file='src/a.py'),
                           dict(id='b', community=2, community_name='two', source_file='src/a.py'),
                           dict(id='c', community=2, community_name='two', source_file='src/b.py')],
                    links=[dict(source='a', target='b'), dict(source='c', target='a'), dict(source='b', target='c')])
        def write(filename, value):
            with open(filename, 'w') as stream:
                json.dump(value, stream)
        write(path, fake)
        graph = CoreGraph()
        graph.refresh(root, 0)
        assert graph.value['status'] == 'ready'
        assert [c['size'] for c in graph.value['clusters']] == [1, 2]
        assert graph.value['links'] == [[1, 2, 2]]
        assert core_bytes(core_summary(fake)) == core_bytes(core_summary(dict(nodes=list(reversed(fake['nodes'])), links=list(reversed(fake['links'])))))
        assert graph.lookup('a.py', root+'/src', root) == [1, 2]
        assert graph.lookup('src', root, root, True) == [1, 2]
        assert graph.lookup('src/*.py', root, root, True) == [1, 2]
        assert graph.lookup('../escape', root, root) == []
        assert graph.lookup('a.py', root, root) == []
        revision = graph.revision
        graph.refresh(root, 1)
        assert graph.revision == revision
        replacement = path + '.new'
        write(replacement, dict(fake, links=[]))
        os.replace(replacement, path)
        graph.refresh(root, 2)
        assert graph.revision != revision and graph.value['links'] == []
        with open(path, 'w') as stream:
            stream.write('{')
        graph.refresh(root, 3)
        assert graph.value['status'] == 'malformed' and not graph.files
        os.unlink(path)
        graph.refresh(root, 4)
        assert graph.value['status'] == 'missing'
        graph.refresh(None, 5)
        assert graph.value['status'] == 'not_repository'
        write(path, fake)
        graph.refresh(root, 6)
        transcript, codex = root+'/main.jsonl', root+'/events.jsonl'
        private = 'PRIVATE_TRANSCRIPT_TEXT'
        main = dict(uuid='m1', cwd=root, message=dict(content=[
            dict(type='tool_use', name='Read', input=dict(file_path='src/a.py')),
            dict(type='tool_use', name='Grep', input=dict(path='src')),
            dict(type='tool_use', name='Edit', input=dict(file_path='src/a.py', new_string=private)),
            dict(type='thinking', thinking=private)], usage=dict(input_tokens=10, output_tokens=5)))
        usage_state = {}
        first = dict(main, message=dict(main['message'], id='message-1'))
        assert sum(e['tokenDelta'] or 0 for e in core_events(first, 'main', 'main', graph, root, usage_state)) == 15
        assert sum(e['tokenDelta'] or 0 for e in core_events(first, 'main', 'main', graph, root, usage_state)) == 0
        shell = dict(cwd='/', message=dict(content=[
            dict(type='tool_use', name='Bash', input=dict(command=f"cd {root}; sed -n 1,5p src/a.py | head -3; echo 'src/b.py' > /dev/null")),
            dict(type='tool_use', name='Bash', input=dict(command='ls -la /tmp && echo done')),
            dict(type='tool_use', name='mcp__x__ctx_execute', input=dict(language='shell', code=f'cat {root}/src/a.py')),
            dict(type='tool_use', name='Bash', input=dict(command='echo "unterminated'))]))
        found = core_events(shell, 'main', 'main', graph, root)
        assert [e['kind'] for e in found] == ['read', 'tool', 'read', 'tool'], found
        expected = list(dict.fromkeys(graph.files['src/a.py'] + graph.files.get('src/b.py', [])))
        assert expected and found[0]['clusters'] == expected, found
        assert found[2]['clusters'] == graph.files['src/a.py'] and found[1]['clusters'] == [] == found[3]['clusters']
        assert sum(e['toolDelta'] for e in found) == 4
        records = [dict(type='item.completed', item=dict(id='1', type='command_execution', command='cat src/a.py', aggregated_output=private)),
                   dict(type='item.completed', item=dict(id='2', type='command_execution', command='rg needle src')),
                   dict(type='item.completed', item=dict(id='3', type='file_change', changes=[dict(path='src/a.py', kind='update')])),
                   dict(type='item.completed', item=dict(id='4', type='reasoning', text=private)),
                   dict(type='turn.completed', usage=dict(input_tokens=20, output_tokens=2))]
        for filename in (transcript, codex):
            with open(filename, 'w') as stream:
                stream.write(json.dumps(main)+'\n')
        cursor = CoreCursor()
        assert cursor.poll(transcript) == []  # Live starts at EOF.
        with open(transcript, 'a') as stream:
            stream.write(json.dumps(main)+'\n')
        assert cursor.poll(transcript) == [main]
        with open(transcript, 'w') as stream:
            stream.write('{}\n')
        assert cursor.poll(transcript) == []
        write(transcript+'.new', main)
        os.replace(transcript+'.new', transcript)
        assert cursor.poll(transcript) == []
        pushes = []
        service = SimpleNamespace(emit=lambda kind, **fields: pushes.append(dict(type=kind, **fields)))
        feed = CoreFeed(service)
        feed.discover = lambda: [(transcript, 'main', 'main'), (codex, 'cx-1', 'codex')]
        tmux = lambda *args: root.encode()
        git_run = lambda *args, **kw: (0, root.encode(), False)
        try:
            feed.subscribe('$1', True)
            epoch = feed.epoch
            feed.tick(10, '$1', epoch)
            assert len(pushes) == 1 and pushes[0]['type'] == 'core_graph'
            with open(transcript, 'a') as stream:
                stream.write('\n'+json.dumps(main)+'\n')
            with open(codex, 'a') as stream:
                stream.write(''.join(json.dumps(r)+'\n' for r in records))
            for i in range(1, 21):
                feed.tick(10+i*.05, '$1', epoch)
            activity = [p for p in pushes if p['type'] == 'core_activity']
            assert len([p for p in pushes if p['type'] == 'core_graph']) == 1
            assert activity and len(pushes) <= 4
            events = [e for push in activity for e in push['events']]
            for agent in ('main', 'cx-1'):
                assert {'read', 'search', 'edit', 'thinking'} <= {e['kind'] for e in events if e['agent'] == agent}
            assert sum(e['toolDelta'] for e in events) == 6
            assert sum(e['tokenDelta'] or 0 for e in events) == 37
            assert any(e['clusters'] == [1, 2] for e in events)
            assert private not in core_bytes(pushes).decode()
            assert all(set(e) == {'agent','role','kind','clusters','toolDelta','tokenDelta'} for e in events)
            with open(transcript, 'a') as stream:
                stream.write(json.dumps(main)+'\n')
            feed.tick(11.25, '$1', epoch)
            assert not feed.pending  # Record deduplication includes usage.
            burst = dict(uuid='burst', cwd=root, message=dict(content=[dict(type='tool_use', name='Write', input=dict(file_path='src/b.py')) for _ in range(100)]))
            with open(transcript, 'a') as stream:
                stream.write(json.dumps(burst)+'\n')
            feed.tick(11.5, '$1', epoch)
            assert len(pushes[-1]['events']) == 64
            assert sum(e['toolDelta'] for e in pushes[-1]['events']) == 100
            assert pushes[-1]['events'][0]['kind'] == 'write'
            assert all(len(e['clusters']) <= 16 for e in pushes[-1]['events'])
            count = len(pushes)
            feed.subscribe('$2', True)
            feed.tick(12, '$1', epoch)
            assert len(pushes) == count
            feed.subscribe(None, False)
            feed.tick(13, '$2', feed.epoch-1)
            assert len(pushes) == count
            git_run = lambda *args, **kw: (1, b'', False)
            feed.subscribe('$3', True)
            feed.tick(14, '$3', feed.epoch)
            assert pushes[-1]['status'] == 'not_repository'
        finally:
            tmux, git_run = old_tmux, old_git
    print('core self-test: PASS (summary, deterministic bytes, revision suppression, multi-cluster paths, graph replacement/errors, non-repository, main/Codex activity, redaction, usage dedupe, EOF/rotation, 4 pushes/s, isolation)')


def control_emit_self_test():
    """Control reply alignment, unsolicited blocks, output overflow, resize on a closed session, codex row.
    Each case runs on its own so a failure report names every broken case."""
    import io

    def wait_for(predicate, seconds=3):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.01)
        return predicate()

    def fake_control():
        events = []

        class FakeService:
            def emit(self, kind, session=None, pane=None, request=None, **fields):
                events.append(kind)

        class FakeProc:
            def __init__(self, stdout):
                self.stdin, self.stdout = io.BytesIO(), stdout

            def poll(self):
                return 0

            def terminate(self):
                pass

        r, w = os.pipe()
        proc = FakeProc(os.fdopen(r, 'rb'))
        feed = os.fdopen(w, 'wb', buffering=0)
        real_popen = subprocess.Popen
        subprocess.Popen = lambda *args, **kwargs: proc
        try:
            control = Control(FakeService(), '$9')
        finally:
            subprocess.Popen = real_popen
        feed.write(b'%begin 1 1 0\n%end 1 1 0\n')  # the attach reply is consumed as startup
        return control, feed, events

    def command_async(control, text):
        result = []
        thread = threading.Thread(target=lambda: result.append(control.command(text, timeout=5)), daemon=True)
        thread.start()
        return thread, result

    def case_command_timeout():
        control, feed, events = fake_control()
        try:
            try:
                control.command('first', timeout=0.2)
                raised = None
            except Exception as exc:
                raised = exc
            assert isinstance(raised, ValueError) and 'timed out' in str(raised), 'unclear timeout: %r' % (raised,)
            thread, result = command_async(control, 'second')
            assert wait_for(lambda: control.pending.qsize() == 2), 'second command not pending'
            feed.write(b'%begin 2 2 0\nlate first\n%end 2 2 0\n%begin 3 3 0\nsecond reply\n%end 3 3 0\n')
            thread.join(6)
            assert result == [b'second reply'], 'misaligned reply: %r' % (result,)
        finally:
            feed.close()

    def case_unsolicited_block():
        control, feed, events = fake_control()
        try:
            feed.write(b'%begin 4 4 0\nunsolicited\n%end 4 4 0\n%window-add @1\n')
            wait_for(lambda: 'changed' in events or 'offline' in events)
            assert 'offline' not in events and 'changed' in events, 'reader died: %r' % (events,)
            thread, result = command_async(control, 'third')
            assert wait_for(lambda: control.pending.qsize() == 1), 'third command not pending'
            feed.write(b'%begin 5 5 0\nthird reply\n%end 5 5 0\n')
            thread.join(6)
            assert result == [b'third reply'], 'command after unsolicited block: %r' % (result,)
        finally:
            feed.close()

    def case_snapshot_holds_output():
        # 030312: output tmux parsed after the capture reached the page before the snapshot's reset and
        # was lost, and the cursor was read by a later command. Now capture and cursor share one command line,
        # output before the capture reply is dropped (the capture holds it) and output after it follows the snapshot.
        control, feed, events = fake_control()
        sent = []
        control.service.emit = lambda kind, session=None, pane=None, **f: sent.append((kind, f.get('data')))
        try:
            assert wait_for(lambda: not control.startup), 'startup reply not consumed'
            control.pane, control.ready = '%1', True
            thread = threading.Thread(target=lambda: control.capture_screen(queue.Queue(1), 't', None, None), daemon=True)
            thread.start()
            assert wait_for(lambda: control.pending.qsize() == 2), 'capture and cursor not sent as one line'
            line = control.proc.stdin.getvalue().decode()
            assert line.count('\n') == 1 and 'capture-pane' in line and ' ; display-message' in line, line
            feed.write(b'%output %1 old\n%begin 6 6 0\nscreen\n%end 6 6 0\n%output %1 new\n'
                       b'%begin 7 7 0\n3 4 80 24\n%end 7 7 0\n')
            thread.join(6)
            kinds = [k for k, _ in sent]
            assert kinds == ['snapshot', 'output'], sent
            assert base64.b64decode(sent[1][1]) == b'new', sent
            feed.write(b'%output %1 live\n')
            assert wait_for(lambda: len(sent) == 3) and base64.b64decode(sent[2][1]) == b'live', sent
        finally:
            feed.close()

    def case_output_overflow():
        real_exit = os._exit

        def fake_exit(code):
            raise AssertionError('os._exit(%r) called' % code)

        def drain(service):
            items = []
            while True:
                try:
                    items.append(service.out.get_nowait())
                except queue.Empty:
                    return items

        service = bare_service()
        service.generation, service.clients, service.credit_lock = 1, {}, threading.Lock()
        service.outstanding, service.output_bytes, service.sequence = {}, 0, 0
        service.output_sent_at = {}
        service.out, service.dropped = queue.Queue(4), {}
        os._exit = fake_exit
        try:
            # Credit overflow: the client has not acknowledged two frames' worth of output.
            service.output_bytes = 2 * MAX_FRAME
            service.emit('output', '$1', '%1', data='QUJD')
            sent = drain(service)
            assert [(m['type'], m['session'], m['pane']) for m in sent] == [('paused', '$1', '%1')], sent
            assert service.output_bytes == 2 * MAX_FRAME and not service.outstanding
            service.output_bytes = 0  # acknowledged
            service.emit('output', '$2', '%2', data='QUJD')
            service.emit('output', '$1', '%1', data='QUJD')  # still awaiting the resnapshot
            service.emit('status', '$1', '%1', 'st1')
            sent = drain(service)
            assert [(m['type'], m['session']) for m in sent] == [('output', '$2'), ('status', '$1')], sent
            assert service.output_bytes == 4 and list(service.outstanding) == [sent[0]['id']]

            # The resume request clears the drop; output for that pane flows again.
            class Client:
                pane = '%7'
                commands = []

                def command(self, text):
                    self.commands.append(text)
            service.clients['$1'] = Client()
            service.handle(dict(v=VERSION, id='r1', generation=1, session='$1', pane='%1', type='resume'))
            drain(service)
            service.emit('output', '$1', '%1', data='QUJD')
            assert [m['type'] for m in drain(service)] == ['output']

            # Full out queue: the frame is dropped uncharged, 'paused' goes out once there is room.
            service.outstanding, service.output_bytes = {}, 0
            for i in range(4):
                service.out.put_nowait({'filler': i})
            service.emit('output', '$3', '%3', data='QUJD')
            assert service.output_bytes == 0 and not service.outstanding
            assert len(drain(service)) == 4
            service.emit('output', '$2', '%2', data='QUJD')
            sent = drain(service)
            assert [(m['type'], m['session']) for m in sent] == [('paused', '$3'), ('output', '$2')], sent
        finally:
            os._exit = real_exit

    def case_resize_closed():
        service = bare_service()
        service.generation, service.clients = 1, {}
        try:
            service.handle(dict(v=VERSION, id='z1', generation=1, session='$5', pane='%5', type='resize', cols=80, rows=24))
            raised = None
        except Exception as exc:
            raised = exc
        assert isinstance(raised, ValueError) and str(raised) == 'session not open', repr(raised)

    def case_open_sized():
        # 'open' with the console's size resizes tmux before the capture (one snapshot per project switch).
        class FakeControl:
            def __init__(self):
                self.proc, self.sizes, self.commands = type('P', (), {'poll': lambda self: None})(), [], []
            def snapshot(self, size=None, why=''):
                self.sizes.append(size)
            def command(self, text):
                self.commands.append(text)
        service = bare_service()
        service.generation, service.credit_lock, service.dropped, service.out = 1, threading.Lock(), {}, queue.Queue()
        service.inventory_cache = [{'session': '$5', 'name': 'proj'}]
        service.clients = {'$5': FakeControl()}
        service.handle(dict(v=VERSION, id='o1', generation=1, session='$5', pane=None, type='open', cols=120, rows=40))
        service.handle(dict(v=VERSION, id='o2', generation=1, session='$5', pane=None, type='open'))
        assert service.clients['$5'].sizes == [(120, 40), None], service.clients['$5'].sizes
        try:
            service.handle(dict(v=VERSION, id='o3', generation=1, session='$5', pane=None, type='open', cols=1, rows=40))
            raised = None
        except Exception as exc:
            raised = exc
        assert isinstance(raised, ValueError) and str(raised) == 'invalid dimensions', repr(raised)

    def case_codex_row():
        global HARNESS_DIR
        old_harness = HARNESS_DIR
        try:
            with tempfile.TemporaryDirectory() as root:
                HARNESS_DIR = root
                os.makedirs(os.path.join(root, 'state', 'codex'))
                with open(os.path.join(root, 'state', 'codex', 'queue.json'), 'w') as f:
                    json.dump({'tasks': {'a': {'state': 'RUNNING', 'pid': os.getpid()},
                                         'b': {'state': 'RUNNING', 'pid': os.getpid(), 'id': 'job-1'}}}, f)
                row = ai_state({'name': 'codex', 'log': 'codex'})
                assert row['state'] == 'running' and 'job-1' in row['detail'], row
        finally:
            HARNESS_DIR = old_harness

    failures = []
    for case in (case_command_timeout, case_unsolicited_block, case_snapshot_holds_output, case_output_overflow, case_resize_closed, case_open_sized, case_codex_row):
        try:
            case()
        except Exception as exc:
            failures.append('%s: %s: %s' % (case.__name__, type(exc).__name__, exc))
    if failures:
        raise AssertionError('control/emit self-test FAIL\n  ' + '\n  '.join(failures))
    print('control/emit self-test: PASS (timeout alignment, unsolicited block, output overflow, closed resize, sized open, codex row)')


class patch_globals:
    """Temporarily replace module globals (tmux, the cache clock, probes) for a self-test case."""
    MISSING = object()

    def __init__(self, **values):
        self.values, self.old = values, {}

    def __enter__(self):
        g = globals()
        self.old = {k: g.get(k, self.MISSING) for k in self.values}
        g.update(self.values)
        return self

    def __exit__(self, *exc):
        g = globals()
        for k, v in self.old.items():
            if v is self.MISSING:
                g.pop(k, None)
            else:
                g[k] = v
        return False


_SELFTEST_ROOT = []


def _selftest_root():
    """One parent dir per process for the self-test leases, removed at exit: each lease used to stay in /tmp, and
    thousands of them helped fill the tmpfs inode table (./hx verify then failed with ENOSPC)."""
    if not _SELFTEST_ROOT:
        import atexit
        root, owner = tempfile.mkdtemp(prefix='hx-aug-selftest-'), os.getpid()
        atexit.register(lambda: os.getpid() == owner and shutil.rmtree(root, ignore_errors=True))
        _SELFTEST_ROOT.append(root)
    return _SELFTEST_ROOT[0]


def bare_service():
    """A Service for the self-tests without __init__ (no threads, no tmux), with the composer lease the input and
    paste paths now use, in a throwaway directory."""
    service = Service.__new__(Service)
    service.generation = None                  # as __init__; tests that need one set it
    lease = aug_input.InputLease(tempfile.mkdtemp(prefix='hx-aug-selftest-', dir=_selftest_root()))
    service.aug = aug_input.AugmentedInput(lease, aug_input.Sender(lease, after_write=lambda *a, **k: None))
    return service


def self_test_wait(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        time.sleep(.005)
    return predicate()


def pane_cache_self_test():
    """Per-session pane cache on the Control client: no list-panes fork per keystroke batch,
    refresh on pane/window notifications, on a miss and after the 2 s fallback; same refusals."""
    import io
    forks, panes, now = [], {'$9': ['%1', '%2']}, [100.0]

    def fake_tmux(*args):
        if args[:3] == ('list-panes', '-s', '-t') and args[4:] == ('-F', '#{pane_id}'):
            forks.append(args[3])
            return ''.join(p + '\n' for p in panes[args[3]]).encode()
        if args[:2] == ('display-message', '-p') and args[4:] == ('#{window_activity}',):
            return b'0\n'                      # composer lease: activity stamp after a console write
        raise AssertionError('unexpected tmux call: %r' % (args,))

    def setup():
        events = []

        class FakeService:
            def emit(self, kind, session=None, pane=None, request=None, **fields):
                events.append(kind)

        class FakeProc:
            def __init__(self, stdout):
                self.stdin, self.stdout = io.BytesIO(), stdout

            def poll(self):
                return 0

            def terminate(self):
                pass

        class QuietControl(Control):
            def command(self, text, timeout=5):
                self.sent.append(text)
                return b''

        r, w = os.pipe()
        proc = FakeProc(os.fdopen(r, 'rb'))
        feed = os.fdopen(w, 'wb', buffering=0)
        real_popen = subprocess.Popen
        subprocess.Popen = lambda *args, **kwargs: proc
        try:
            control = QuietControl(FakeService(), '$9')
        finally:
            subprocess.Popen = real_popen
        control.sent = []
        feed.write(b'%begin 1 1 0\n%end 1 1 0\n')
        service = bare_service()
        service.generation, service.clients = 1, {'$9': control}
        replies = []
        service.emit = lambda kind, session=None, pane=None, request=None, **fields: replies.append((kind, request))
        del forks[:]
        panes['$9'] = ['%1', '%2']
        now[0] = 100.0
        return service, control, feed, events, replies

    def send(service, pane, session='$9', rid='i'):
        service.handle(dict(v=VERSION, id=rid, generation=1, session=session, pane=pane, type='input', data='eA=='))

    def refused(call):
        try:
            call()
        except ValueError as exc:
            return str(exc)
        return None

    def case_input_no_pane():
        # A spoken Jarvis action names only the session: input goes to that session's active pane.
        service, control, feed, events, replies = setup()
        try:
            control.pane = '%2'
            send(service, None, rid='v1')
            assert len(control.sent) == 1 and '%2' in control.sent[0] and replies == [('ack', 'v1')], (control.sent, replies)
        finally:
            feed.close()

    def case_input_cached():
        service, control, feed, events, replies = setup()
        try:
            for i in range(50):
                send(service, '%1', rid='i%d' % i)
            assert len(forks) <= 1, '50 inputs forked list-panes %d times' % len(forks)
            assert len(control.sent) == 50 and replies == [('ack', 'i%d' % i) for i in range(50)], replies[-3:]
        finally:
            feed.close()

    def case_added_pane():
        service, control, feed, events, replies = setup()
        try:
            send(service, '%1')
            assert len(forks) == 1, forks
            panes['$9'].append('%3')
            send(service, '%3', rid='new')
            assert len(forks) == 2, 'new pane: %d forks' % len(forks)
            assert replies[-1] == ('ack', 'new'), replies
            send(service, '%3', rid='again')
            assert len(forks) == 2, 'refreshed set not cached: %d forks' % len(forks)
        finally:
            feed.close()

    def case_refusals():
        service, control, feed, events, replies = setup()
        try:
            send(service, '%1')
            send(service, '%1')
            assert len(forks) == 1, 'cached pane forked: %d' % len(forks)
            assert refused(lambda: send(service, '%99')) == 'pane not in session'
            assert len(forks) == 2, 'unknown pane: %d forks, expected one refresh' % len(forks)
            assert refused(lambda: send(service, '%1', session='$8')) == 'session not open'
            assert len(forks) == 2 and len(control.sent) == 2, (forks, control.sent)
        finally:
            feed.close()

    def case_notifications():
        service, control, feed, events, replies = setup()
        try:
            send(service, '%1')
            lines = (b'%window-add @2', b'%window-close @2', b'%unlinked-window-close @3',
                     b'%layout-change @1 b25d,80x24,0,0,1 b25d,80x24,0,0,1 *',
                     b'%session-window-changed $9 @1', b'%window-pane-changed @1 %2')
            for i, line in enumerate(lines):
                before = len(forks)
                send(service, '%1')
                assert len(forks) == before, 'refresh without a notification before %r' % line
                feed.write(line + b'\n%pause %1\n')  # the reader handles lines in order: %pause marks it done
                assert self_test_wait(lambda: events.count('paused') == i + 1), 'reader stalled: %r' % events
                send(service, '%1')
                assert len(forks) == before + 1, 'no refresh after %r' % line
            before = len(forks)
            now[0] += 1.9
            send(service, '%1')
            assert len(forks) == before, 'refreshed before the 2 s fallback'
            now[0] += 0.2
            send(service, '%1')
            assert len(forks) == before + 1, 'no refresh after the 2 s fallback'
            send(service, '%1')
            assert len(forks) == before + 1
        finally:
            feed.close()

    def case_paste_target():
        service, control, feed, events, replies = setup()
        try:
            send(service, '%1')
            assert len(forks) == 1, forks
            assert service.paste_target(dict(session='$9', pane='%1')) is control
            assert len(forks) == 1, 'paste_target forked list-panes for a cached pane'
            assert refused(lambda: service.paste_target(dict(session='$9', pane='%99'))) == 'pane not in session'
            assert len(forks) == 2, forks
            assert refused(lambda: service.paste_target(dict(session='$8', pane='%1'))) == 'session not open'
        finally:
            feed.close()

    failures = []
    with patch_globals(tmux=fake_tmux, cache_clock=lambda: now[0]):
        for case in (case_input_no_pane, case_input_cached, case_added_pane, case_refusals, case_notifications, case_paste_target):
            try:
                case()
            except Exception as exc:
                failures.append('%s: %s: %s' % (case.__name__, type(exc).__name__, exc))
    if failures:
        raise AssertionError('pane cache self-test FAIL\n  ' + '\n  '.join(failures))
    print('pane cache self-test: PASS (50 inputs one fork, added pane, refusals, six notifications, 2 s fallback, paste_target)')


def reply_self_test():
    """'limits' and 'status' run on daemon workers: one in flight per kind, shared and 5 s reused results,
    worker errors in the system() shape; codex_limits() cached 30 s per newest session log mtime."""
    now = [1000.0]

    def setup():
        service = bare_service()
        service.generation, service.clients = 1, {}
        service.system_lock = threading.Lock()
        if hasattr(service, 'init_replies'):
            service.init_replies()
        events, lock = [], threading.Lock()

        def emit(kind, session=None, pane=None, request=None, **fields):
            with lock:
                events.append((kind, session, pane, request, fields))
        service.emit = emit
        now[0] = 1000.0
        return service, events

    def req(kind, rid, session='$1', pane='%1'):
        return dict(v=VERSION, id=rid, generation=1, session=session, pane=pane, type=kind)

    def of(events, kind):
        return [e for e in list(events) if e[0] == kind]

    def case_limits_off_loop():
        service, events = setup()

        def slow():
            time.sleep(1)
            return {'slow': True}
        with patch_globals(codex_limits=slow, claude_usage=lambda: None, gemini_usage_reply=lambda: None,
                           gemini_plan_refresh=lambda: False, gemini_plan_reply=lambda: None, quota_forecast_for=lambda f, n: {}):
            start = time.perf_counter()
            service.handle(req('limits', 'l1'))
            elapsed = time.perf_counter() - start
            emitted = self_test_wait(lambda: of(events, 'limits'))
        assert elapsed < 0.05, 'handle(limits) blocked %.3f s' % elapsed
        expected = dict(codex={'slow': True}, claude=None, gemini=None, gemini_plan=None, colab={'available': False}, forecast={})
        assert emitted and events == [('limits', '$1', '%1', 'l1', expected)], events

    def case_limits_shared():
        service, events = setup()
        gate, calls = threading.Event(), []

        def gated():
            calls.append(1)
            gate.wait(1)
            return {'n': len(calls)}
        with patch_globals(codex_limits=gated, claude_usage=lambda: None, gemini_usage_reply=lambda: None,
                           gemini_plan_refresh=lambda: False, gemini_plan_reply=lambda: None, quota_forecast_for=lambda f, n: {}):
            service.handle(req('limits', 'a'))
            assert self_test_wait(lambda: len(calls) == 1), 'worker never started'
            service.handle(req('limits', 'b', '$2', '%2'))
            gate.set()
            assert self_test_wait(lambda: len(of(events, 'limits')) == 2), events
            assert len(calls) == 1, 'overlapping requests ran codex_limits %d times' % len(calls)
            got = sorted((e[3], e[1], e[2]) for e in of(events, 'limits'))
            assert got == [('a', '$1', '%1'), ('b', '$2', '%2')], got
            now[0] += 4.9
            service.handle(req('limits', 'c'))
            assert self_test_wait(lambda: len(of(events, 'limits')) == 3, 1), events
            assert len(calls) == 1 and of(events, 'limits')[-1][3] == 'c', 'fresh result not reused'
            now[0] += 0.2
            service.handle(req('limits', 'd'))
            assert self_test_wait(lambda: len(of(events, 'limits')) == 4), events
            assert len(calls) == 2 and of(events, 'limits')[-1][3] == 'd', 'stale result reused'

    def case_status_off_loop():
        service, events = setup()
        threads = []

        def status(session):
            threads.append(threading.get_ident())
            return dict(fg='a', bg='b', segments=[], seen=session)
        with patch_globals(tmux_status=status):
            service.handle(req('status', 'st1'))
            emitted = self_test_wait(lambda: of(events, 'status'))
        assert threads and threading.get_ident() not in threads, 'tmux_status ran on the calling thread'
        assert emitted and events == [('status', '$1', '%1', 'st1', dict(fg='a', bg='b', segments=[], seen='$1', harness_version=harness_version()))], events

    def case_worker_errors():
        service, events = setup()

        def boom(*args):
            raise RuntimeError('boom')
        with patch_globals(codex_limits=boom, claude_usage=lambda: None, tmux_status=boom, system_probe=boom):
            service.system('s9')
            service.handle(req('limits', 'l9'))
            service.handle(req('status', 't9'))
            assert self_test_wait(lambda: len(events) == 3), events
        got = sorted((k, s, p, r, tuple(sorted(f.items()))) for k, s, p, r, f in events)
        assert got == [('error', None, None, rid, (('message', 'boom'),)) for rid in ('l9', 's9', 't9')], got

    def case_codex_cache():
        old_home = os.environ.get('CODEX_HOME')
        with tempfile.TemporaryDirectory() as home:
            day = os.path.join(home, 'sessions', '2026', '11', '20')
            os.makedirs(day)
            path = os.path.join(day, 'rollout-1.jsonl')

            def write(percent, mtime):
                with open(path, 'w') as f:
                    f.write(json.dumps({'timestamp': '2026-11-20T00:00:%02dZ' % percent,
                                        'payload': {'rate_limits': {'primary': {'used_percent': percent}}}}) + '\n')
                os.utime(path, (mtime, mtime))

            def used():
                return codex_limits()['primary']['used_percent']
            os.environ['CODEX_HOME'] = home
            try:
                write(10, 1000000)
                assert used() == 10
                write(20, 1000000)
                now[0] += 10
                assert used() == 10, 'not reused within 30 s at the same mtime'
                write(30, 1000100)
                assert used() == 30, 'not recomputed after the mtime changed'
                write(40, 1000100)
                now[0] += 29
                assert used() == 30, 'not reused within 30 s of the recompute'
                now[0] += 2
                assert used() == 40, 'not recomputed after 30 s'
                # 1.0.103: newer logs holding only the null 'premium' record are skipped
                for i in range(7):
                    empty = os.path.join(day, 'rollout-empty-%d.jsonl' % i)
                    with open(empty, 'w') as f:
                        f.write(json.dumps({'timestamp': '2026-11-21T00:00:%02dZ' % i, 'payload': {'rate_limits': {
                            'limit_id': 'premium', 'primary': None, 'secondary': None}}}) + '\n')
                    os.utime(empty, (1000200 + i, 1000200 + i))
                now[0] += 31
                assert used() == 40, 'empty premium logs hid the older limits'
                assert codex_limits_scan([]) is None
            finally:
                if old_home is None:
                    os.environ.pop('CODEX_HOME', None)
                else:
                    os.environ['CODEX_HOME'] = old_home

    failures = []
    with patch_globals(cache_clock=lambda: now[0], colab_limits=lambda: dict(available=False)):
        for case in (case_limits_off_loop, case_limits_shared, case_status_off_loop, case_worker_errors, case_codex_cache):
            now[0] = 1000.0
            try:
                case()
            except Exception as exc:
                failures.append('%s: %s: %s' % (case.__name__, type(exc).__name__, exc))
    if failures:
        raise AssertionError('limits/status self-test FAIL\n  ' + '\n  '.join(failures))
    print('limits/status self-test: PASS (off-loop limits and status, one worker per kind, 5 s reuse, worker errors, codex 30 s cache)')


def self_test():
    control_emit_self_test()
    pane_cache_self_test()
    reply_self_test()
    core_self_test()
    git_self_test()
    paste_self_test()
    banners_self_test()
    agent_tails_self_test()
    agent_index_self_test()
    session_status_self_test()
    notifier_self_test()
    b2_self_test()
    batch_c_self_test()
    gemini_self_test()
    claude_refresh_self_test()
    codexqueue_self_test()
    comfy_self_test()
    voice_self_test()
    voice_snapshot_self_test()
    import io
    m = dict(v=1, id='unicode-λ', generation=1, session='$1', pane='%1')
    assert read_frame(io.BytesIO(encode(m))) == m
    assert unescape(rb'a\033\134\000') == b'a\x1b\\\0'
    assert output_line(rb'%extended-output %1 0 ignored : a\033') == ('%1', b'a\x1b')
    b = Blocks()
    assert b.feed(b'%begin 1 2 0') == (True, None)
    b.feed(b'%output opaque')
    assert b.feed(b'%end 1 2 0') == (True, (False, [b'%output opaque']))
    commands = hex_commands('%1', bytes(range(256)) + b'x')
    assert len(commands) == 3 and commands[-1].endswith('78')
    assert bytes.fromhex(' '.join(c.split(' ', 4)[4] for c in commands)) == bytes(range(256)) + b'x'
    assert attention_parse('$1 %1 waiting 10\n$1 %2 permission 20\n$1 %3 permission 30\n$2 %4 invalid 4') == {'$1': ('permission', 20.0)}
    assert codex_text({'type': 'item.started', 'item': {'type': 'command_execution', 'command': '/bin/bash -lc "echo hi"'}}) == '\x1b[33m$ echo hi\x1b[0m\n'
    assert '\x1b[31mexit 1' in codex_text({'type': 'item.completed', 'item': {'type': 'command_execution', 'exit_code': '1'}})
    assert '\x1b[31mexit' not in codex_text({'type': 'item.completed', 'item': {'type': 'command_execution', 'exit_code': 0}})
    assert attention_parse('$1 %1 waiting 20\n$1 %2 waiting 10\n$2 %3 permission nope') == {'$1': ('waiting', 10.0)}
    formatted = codex_text({'type': 'item.completed', 'item': {'type': 'command_execution', 'exit_code': '0', 'aggregated_output': '\n'.join('line%d' % i for i in range(10))}})
    assert 'line3' not in formatted and 'line4' in formatted and 'line9' in formatted
    assert '\x1b[2mthinking' in codex_text({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': 'thinking'}})
    assert '\x1b[31mturn.failed' in codex_text({'type': 'turn.failed', 'error': {'message': 'failed'}})
    assert '● hi' in codex_text({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hi'}})
    print('console self-test: PASS (frames, octal, extended-output, correlation, hex chunks, attention, codex_text)')


class ReloadCheck:
    """Stat at most once per two seconds; remember rejected edits until changed."""
    def __init__(self, path):
        self.path = path
        self.stamp = os.stat(path).st_mtime_ns
        self.next_check = 0.0

    def changed(self, now=None):
        now = time.monotonic() if now is None else now
        if now < self.next_check:
            return False
        self.next_check = now + 2.0
        try:
            stamp = os.stat(self.path).st_mtime_ns
            if stamp == self.stamp:
                return False
            self.stamp = stamp
            # Avoid __pycache__ writes beside the installed backend.
            with tempfile.TemporaryDirectory(prefix='console-compile-') as tmp:
                py_compile.compile(self.path, cfile=os.path.join(tmp, 'backend.pyc'), doraise=True)
            # An updater may have replaced the source during compilation.
            return os.stat(self.path).st_mtime_ns == stamp
        except (OSError, py_compile.PyCompileError) as exc:
            print('backend reload rejected: ' + str(exc), file=sys.stderr)
            return False


MARKER_GRACE_S = 30.0


def initial_marker_stamp(marker, now=None):
    """Starting stamp of the page-reload marker. `hx console update --web-only` replaces backend.py
    before it touches the marker, so the old backend restarts first and the new one would take the
    touch as already seen; a touch within MARKER_GRACE_S before start therefore stays pending (0)."""
    try:
        stamp = os.stat(marker).st_mtime_ns
    except OSError:
        return 0
    now = time.time() if now is None else now
    return 0 if stamp >= (now - MARKER_GRACE_S) * 1e9 else stamp


def console_view_stamp(path):
    """(view, n) of the console_view stamp JSON {view, n} that `hx console view` writes; None when absent or bad."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('view'), str) or 'n' not in data:
        return None
    return data['view'], data['n']


class ConsoleViewCheck:
    """Polls state/console_view every 2 s; a new `n` emits one `ui` frame {type:'ui', view}.
    The stamp already present at start is recorded and never emitted."""

    def __init__(self, path):
        self.path = path
        start = console_view_stamp(path)
        self.n = None if start is None else start[1]
        self.next_at = 0.0

    def poll(self, now=None):
        """The view of a new stamp, else None (throttled to one file read per 2 s)."""
        now = time.monotonic() if now is None else now
        if now < self.next_at:
            return None
        self.next_at = now + 2.0
        stamp = console_view_stamp(self.path)
        if stamp is None or stamp[1] == self.n:
            return None
        self.n = stamp[1]
        return stamp[0]

    def emit_if_changed(self, service, now=None):
        view = self.poll(now)
        if view is not None:
            service.emit('ui', view=view)
        return view


def self_test_reload():
    import contextlib
    import io
    with tempfile.TemporaryDirectory() as tmp:
        # Page-reload marker: a touch just before this backend started (the deploy replaced backend.py,
        # the old backend restarted, then the marker was touched) still counts as a pending page reload.
        marker = os.path.join(tmp, 'console_reload')
        assert initial_marker_stamp(marker, 1000.0) == 0
        open(marker, 'w').close()
        os.utime(marker, ns=(990 * 10**9,) * 2)
        assert initial_marker_stamp(marker, 1000.0) == 0  # touched 10 s before start: pending
        assert initial_marker_stamp(marker, 1000.0 + MARKER_GRACE_S + 1) == 990 * 10**9  # old touch: seen
        path = os.path.join(tmp, 'backend.py')
        with open(__file__, 'rb') as source, open(path, 'wb') as target:
            target.write(source.read())
        check = ReloadCheck(path)
        assert not check.changed(0)
        os.utime(path, ns=(check.stamp + 1000000000,) * 2)
        assert not check.changed(1)  # throttled even after a touch
        assert check.changed(2)
        with open(path, 'w') as target:
            target.write('def broken(:')
        os.utime(path, ns=(check.stamp + 1000000000,) * 2)
        diagnostic = io.StringIO()
        with contextlib.redirect_stderr(diagnostic):
            assert not check.changed(4)
        assert 'backend reload rejected:' in diagnostic.getvalue()
        assert not check.changed(6)
        with open(path, 'w') as target:
            target.write('pass\n')
        os.utime(path, ns=(check.stamp + 1000000000,) * 2)
        assert check.changed(8)
    global inventory
    real_inventory = inventory
    inventory = lambda: []  # never touch a real tmux server in the self-test
    try:
        service = bare_service()
        service.inventory_lock = threading.Lock()
        service.inventory_cache = []
        service.inventory_pending = None
        service.generation, service.clients, service.credit_lock = None, {}, threading.Lock()
        service.outstanding, service.output_bytes, service.out = {}, 0, queue.Queue(8)
        service.output_sent_at = {}
        service.dropped = {}
        closed = []
        service.clients['s'] = type('C', (), {'close': lambda self: closed.append(1)})()
        hello = dict(v=VERSION, id='h1', generation=3, session=None, pane=None, type='hello')
        service.handle(hello)
        service.outstanding, service.output_bytes = {'output-1': 10}, 10
        service.handle(dict(hello, id='h2'))  # page reload: same generation
        assert service.output_bytes == 0 and not service.outstanding and closed == [1] and not service.clients
        try:
            service.handle(dict(hello, id='h3', generation=4))
            raise AssertionError('foreign generation accepted')
        except ValueError as exc:
            assert 'already negotiated' in str(exc)
    finally:
        deadline = time.monotonic() + 5
        while getattr(service, 'inventory_running', False) and time.monotonic() < deadline:
            time.sleep(.01)
        assert not getattr(service, 'inventory_running', False)
        inventory = real_inventory
    print('backend reload self-test: PASS (touch, throttle, compile failure, recovery, page re-hello)')


def main():
    if '--self-test-reload' in sys.argv:
        self_test_reload()
        return
    if '--self-test' in sys.argv:
        self_test()
        return
    try:
        start_restore_thread()
    except Exception as exc:
        redraw_log('restore sessions failed: %s' % str(exc)[:200])
    threading.Thread(target=ollama_warm, daemon=True).start()   # Jarvis model warm before the first question
    threading.Thread(target=console_proposer_ensure, daemon=True).start()   # proposer daemon; the window never waits on it
    reload_check = ReloadCheck(os.path.abspath(__file__))
    # `hx console update --web-only` touches this marker; every console then reloads its page.
    reload_marker = os.path.join(HARNESS_DIR, 'state', 'console_reload')
    marker_stamp = [initial_marker_stamp(reload_marker), 0.0]

    def web_reload_requested():
        now = time.monotonic()
        if now < marker_stamp[1]:
            return False
        marker_stamp[1] = now + 2.0
        try:
            stamp = os.stat(reload_marker).st_mtime_ns
        except OSError:
            return False
        if stamp == marker_stamp[0]:
            return False
        marker_stamp[0] = stamp
        return True
    # `hx console view NAME` writes this stamp; a new `n` switches the open console's view (no input, no focus).
    view_check = ConsoleViewCheck(os.path.join(HARNESS_DIR, 'state', 'console_view'))
    # `hx console update` holds this marker while it builds and swaps the exe; open consoles show the updating screen.
    updating_marker = os.path.join(HARNESS_DIR, 'state', 'console_updating')
    updating_seen = [None, None, 0.0]

    def updating_changed():
        now = time.monotonic()
        if now < updating_seen[2]:
            return None
        updating_seen[2] = now + 1.0
        try:
            active = time.time() - os.stat(updating_marker).st_mtime < 1200
        except OSError:
            active = False
        if (service.generation, active) == tuple(updating_seen[:2]):
            return None
        updating_seen[0], updating_seen[1] = service.generation, active
        return active
    service = Service()
    reload_pending = False
    incoming = queue.Queue(1)

    def reader():
        try:
            while True:
                message = read_frame(sys.stdin.buffer)
                incoming.put(message)
                if message is None:
                    return
        except (ValueError, EOFError, OSError) as exc:
            incoming.put(exc)

    threading.Thread(target=reader, daemon=True).start()
    stdin_eof = False
    try:
        while True:
            reload_pending = reload_check.changed() or reload_pending
            if reload_pending and service.generation is not None:
                service.emit('restart')
                break
            if service.generation is not None and web_reload_requested():
                service.emit('reload')
            if service.generation is not None:
                view_check.emit_if_changed(service)
            if service.generation is not None:
                active = updating_changed()
                if active is not None:
                    service.emit('updating', active=active)
            try:
                m = incoming.get(timeout=0.25)
            except queue.Empty:
                continue
            if isinstance(m, Exception):
                raise m
            if m is None:
                stdin_eof = True
                break
            if not isinstance(m, dict):
                raise ValueError('message must be an object')
            try:
                service.handle(m)
            except Exception as exc:
                service.emit('error', m.get('session'), m.get('pane'), m.get('id'), message=str(exc)[:300])
    except (ValueError, EOFError, OSError) as exc:
        print(str(exc)[:300], file=sys.stderr)
    finally:
        if service.comfy:
            service.comfy.stop.set()
        scout_shutdown()
        service.voice.disable(wait=True)
        service.tail_commands.put(None)
        service.tail_worker.join()
        for client in service.clients.values():
            client.close()
        service.out.put(None)
        service.writer_thread.join()
        if stdin_eof:
            # Console window closed (stdin EOF): stop the proposer daemon. Restart/reload exits keep it.
            try:
                _announce_path()
                import proposer_daemon
                proposer_daemon.stop()
            except Exception:
                pass


if __name__ == '__main__':
    main()
