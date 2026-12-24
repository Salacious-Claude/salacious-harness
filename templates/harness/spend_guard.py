#!/usr/bin/env python3
"""Project spend accounting and cooperative gate helpers. No network or quota refresh.

Public functions mirror Guard methods: scan(), record(event, source='claude',
job=None), register_rollout(job, path), check(source), tripped(), trip(reason,
numbers, source), resume(by). check returns {status: ok|warn|trip, reason, numbers}.
HARNESS_SPEND_ROOT (or HARNESS_CODEX_ROOT) selects the canonical project. Explicit
Guard(root, ...) instances are useful to callers and isolated tests. Config keys
under `spend` match DEFAULTS below; usage_cache is an optional read-only JSON path
(session_percent/week_percent, also usage2 five_hour/seven_day.utilization).
alerts_dir holds one alert record per machine, shared by every project.
Only registered rollout paths are read; no global Codex directory scan occurs.
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import uuid
import tempfile
import time

DEFAULTS = {
    'enabled': True,
    'claude': {'120': [1000000, 1600000], '600': [3500000, 6000000],
               '3600': [None, 16000000]},
    'codex': {'120': [450000, 700000], '600': [2000000, 2800000]},
    'job_input': 15000000, 'job_turns': 150, 'result_bytes': 200000,
    'session_points': 25, 'week_percent': 90,
    # Hard allowance stop: at or above these the guard trips (week_percent stays a warning).
    'week_stop_percent': 98, 'session_stop_percent': 98,
    'usage_cache': '~/.claude/skills/usage2/quota_cache.json',
    'gemini_plan_cache': None, 'week_max_age': 21600,
    'alert_methods': ['toast', 'bell', 'tmux'],
    'alerts_dir': '~/.local/state/harness-spend',
    # Approval gates, counted per session: allowed live agents, allowed agent spawns in 10 minutes,
    # allowed web calls in 60 seconds. One more than the limit asks the owner.
    'gates': {'live_agents': 4, 'spawns_10min': 6, 'web_60s': 4},
}
WEEK_WARNING = 'cached week allowance above threshold'
MAX_READ = 1024 * 1024
INITIAL_TAIL = 8 * MAX_READ
HORIZON = 3600
_bell_fd = None


def _session_api():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import session_api
    return session_api


def _root():
    root = Path(os.environ.get('HARNESS_SPEND_ROOT') or
                os.environ.get('HARNESS_CODEX_ROOT') or Path(__file__).resolve().parents[2])
    # Resolve a linked worktree to the main project's state without invoking git.
    marker = root / '.git'
    if marker.is_file():
        gitdir = (root / marker.read_text().strip().split(':', 1)[1].strip()).resolve()
        common = gitdir / 'commondir'
        if common.exists():
            root = (gitdir / common.read_text().strip()).resolve().parent
    return root.resolve()


def _atomic(path, data, *, durable=True):
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(json.dumps(data, separators=(',', ':')))
            if durable:
                out.flush()
                os.fsync(out.fileno())
        os.replace(name, path)
        if durable:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _first(data, *keys):
    """The first non-null value among keys; a (group, key) pair reads inside a group. A null is not a reading."""
    for key in keys:
        value = (data.get(key[0]) or {}).get(key[1]) if isinstance(key, tuple) else data.get(key)
        if value is not None:
            return value
    return None


def _at(value, fallback):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return fallback


def _n(value):
    return max(0, float(value or 0))


def _run_gemini_usage(cmd, cwd='/tmp', timeout=90):
    return subprocess.run(cmd, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)


def _gemini_provider_off():
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import providers
        return 'gemini' in providers.off_providers()
    except Exception:
        return False


class Guard:
    def __init__(self, root=None, *, config=None, transcripts=None, clock=time.time, gemini_runner=None):
        self.root = Path(root) if root is not None else _root()
        self.directory = self.root / '.claude/harness/state/spend'
        self.latch = self.directory / 'tripped.json'
        self.clock = clock
        self.gemini_runner = _run_gemini_usage if gemini_runner is None else gemini_runner
        if config is None:
            try:
                config = json.loads((self.root / '.claude/harness/config.json').read_text()).get('spend', {})
            except (OSError, ValueError, AttributeError):
                config = {}
        if not isinstance(config, dict):
            config = {}
        self.config = json.loads(json.dumps(DEFAULTS))
        for key, value in config.items():
            if isinstance(value, dict) and isinstance(self.config.get(key), dict):
                self.config[key].update(value)
            else:
                self.config[key] = value
        slug = re.sub(r'[^a-zA-Z0-9-]', '-', str(self.root.resolve()))
        self.transcripts = Path(transcripts) if transcripts is not None else (
            Path(os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude'))) / 'projects' / slug)

    @contextlib.contextmanager
    def _transaction(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.directory / '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.directory / 'accounting.json'
            state = None
            if path.exists():
                try:
                    state = json.loads(path.read_text())
                except ValueError:
                    # A corrupt ledger used to switch the guard off for good; keep it aside and start a new one.
                    os.replace(path, self.directory / ('accounting.json.corrupt-%d' % int(self.clock())))
            if state is None:
                state = {'files': {}, 'messages': {}, 'buckets': {}, 'jobs': {},
                         'baseline': 0, 'quota': [], 'notices': []}
            self._prune(state)
            yield state
            _atomic(path, state, durable=False)

    def _prune(self, s):
        cutoff = self.clock() - HORIZON
        buckets = {}
        for minute, bucket in s['buckets'].items():
            live = {at: values for at, values in bucket.items() if float(at) > cutoff}
            if live:
                buckets[minute] = live
        s['buckets'] = buckets
        s['messages'] = {k: v for k, v in s['messages'].items() if v['at'] > cutoff}
        s['quota'] = [v for v in s['quota'] if v[0] > cutoff]
        s['notices'] = [v for v in s['notices'] if v[0] > self.clock() - 120]
        g = s.get('gates')
        if g:
            g['seen'] = {k: v for k, v in g['seen'].items() if v > self.clock() - 600}
            g['spawns'] = [t for t in g['spawns'] if _gate_time(t) > self.clock() - 600]
            g['web'] = [t for t in g['web'] if _gate_time(t) > self.clock() - 60]
            g['agents'] = {k: v for k, v in g['agents'].items() if v['until'] > self.clock()}

    def _add(self, s, source, at, amount):
        if at <= max(s['baseline'], self.clock() - HORIZON) or at > self.clock() + 5:
            return
        bucket = s['buckets'].setdefault(str(int(at) // 60), {})
        second = bucket.setdefault(str(at), {})
        second[source] = second.get(source, 0) + amount

    def _record(self, s, event, source, job):
        at = _at(event.get('timestamp'), self.clock())
        if source == 'claude':
            self._observe_tools(s, event, at)
            msg = event.get('message', {})
            usage = msg.get('usage')
            if event.get('type') != 'assistant' or not isinstance(usage, dict):
                return
            identity = msg.get('id') or event.get('uuid')
            if not identity:
                return  # no stable identity: cannot safely deduplicate
            key = 'claude:' + str(identity)
            old = s['messages'].get(key)
            values = {k: _n(v) for k, v in usage.items() if k in (
                'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens')}
            if old:
                values = {k: max(values.get(k, 0), old['usage'].get(k, 0))
                          for k in values.keys() | old['usage'].keys()}
                at = old['at']
            weight = (values.get('input_tokens', 0) + 1.25 * values.get('cache_creation_input_tokens', 0)
                      + .1 * values.get('cache_read_input_tokens', 0) + 5 * values.get('output_tokens', 0))
            self._add(s, source, at, weight - (old['weight'] if old else 0))
            if at > self.clock() - HORIZON:
                s['messages'][key] = {'at': at, 'weight': weight, 'usage': values}
        elif source == 'codex':
            payload = event.get('payload', {})
            if payload.get('type') != 'token_count' or not job:
                return
            total = (payload.get('info') or {}).get('total_token_usage')
            if not isinstance(total, dict):
                return
            j = s['jobs'].setdefault(str(job), {})
            values = {k: _n(total.get(k)) for k in ('input_tokens', 'cached_input_tokens', 'output_tokens')}
            # Totals are lifetime counters, including resumed rollouts; stale/replayed
            # snapshots cannot move them backwards or create another turn.
            previous = j.get('total', {})
            delta = {k: max(0, v - previous.get(k, 0)) for k, v in values.items()}
            j['total'] = {k: max(v, previous.get(k, 0)) for k, v in values.items()}
            if any(delta.values()):
                if at > s['baseline']:
                    j['input'] = j.get('input', 0) + delta['input_tokens']
                    j['turns'] = j.get('turns', 0) + 1
                cached = min(delta['input_tokens'], delta['cached_input_tokens'])
                self._add(s, source, at, delta['input_tokens'] - .9 * cached + 5 * delta['output_tokens'])

    def _observe_tools(self, s, event, at):
        """Reconcile hook reservations with transcript tool starts/results once."""
        if at <= self.clock() - 600 or at > self.clock() + 5:
            return
        g = s.setdefault('gates', {'agents': {}, 'spawns': [], 'web': [], 'seen': {}})
        content = (event.get('message') or {}).get('content', [])
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            key = block.get('id')
            if block.get('type') == 'tool_use' and key and key not in g['seen']:
                name = tool_name(block.get('name', ''))
                if name not in ('agent', 'webfetch', 'websearch'):
                    continue
                g['seen'][key] = at
                session = str(event.get('sessionId') or '')
                if name == 'agent':
                    g['spawns'].append([at, session])
                    g['agents'][key] = {'until': at + 1800, 'session': session}
                elif name in ('webfetch', 'websearch'):
                    g['web'].append([at, session])
            elif block.get('type') == 'tool_result':
                g['agents'].pop(block.get('tool_use_id'), None)
                result = event.get('toolUseResult') or {}
                if isinstance(result, dict) and result.get('isAsync') and result.get('agentId'):
                    agent = 'agent:' + str(event.get('sessionId', '')) + ':' + str(result['agentId'])
                    g['agents'][agent] = {'until': at + 1800}

    def record(self, event, source='claude', job=None):
        """Record a usage event, or result_bytes / limit_text notice, atomically."""
        with self._transaction() as s:
            self._record(s, event, source, job)
            if _n(event.get('result_bytes')) > self.config['result_bytes']:
                s['notices'].append([self.clock(), 'single result exceeds byte threshold'])
            if source == 'codex' and event.get('limit_text'):
                s['notices'].append([self.clock(), 'recorded Codex limit: ' + str(event['limit_text'])[:200]])

    def register_rollout(self, job, path):
        """Register an explicit rollout, retaining cumulative totals across resume."""
        with self._transaction() as s:
            j = s['jobs'].setdefault(str(job), {})
            j.setdefault('paths', [])
            path = str(Path(path).resolve())
            if path not in j['paths']:
                j['paths'].append(path)

    def _scan_file(self, s, path, source, job, budget):
        """Stat first; consume complete lines only, never persist transcript bytes.

        New files bypass the incremental budget so every live tail is seen on the
        first call. Later calls share a budget; unfinished backlogs retain their
        previous metadata so they are eligible even if the writer is now idle.
        """
        try:
            st = os.stat(path)
            key = str(path)
            cursor = s['files'].get(key)
            inode = [st.st_dev, st.st_ino]
            if (cursor and cursor.get('inode') == inode
                    and cursor.get('size') == st.st_size
                    and cursor.get('mtime_ns') == st.st_mtime_ns
                    and 'pending' not in cursor):
                return 0
            fresh = cursor is None or cursor.get('inode') != inode
            if not fresh and budget <= 0:
                return 0
            if fresh and st.st_mtime < self.clock() - HORIZON:
                s['files'][key] = {'inode': inode, 'offset': st.st_size,
                                   'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
                return 0
            with open(path, 'rb') as stream:
                # Use metadata from the opened inode if a writer rotated it.
                st = os.fstat(stream.fileno())
                inode = [st.st_dev, st.st_ino]
                fresh = cursor is None or cursor.get('inode') != inode
                if fresh:
                    cursor = {'inode': inode, 'offset': 0}
                    offset = max(0, st.st_size - INITIAL_TAIL)
                    stream.seek(offset)
                    if offset:
                        # The tail can start inside JSON or a UTF-8 sequence.
                        # Discard through the first newline with bounded memory.
                        while True:
                            line = stream.readline(MAX_READ + 1)
                            if not line or line.endswith(b'\n'):
                                break
                        if line.endswith(b'\n'):
                            cursor['offset'] = stream.tell()
                        else:
                            cursor.update(offset=0, skip_first=True)
                else:
                    cursor = dict(cursor)
                    # Migrate cursors written by the previous pending-hex format.
                    pending = cursor.pop('pending', '')
                    cursor['offset'] -= len(pending) // 2
                    if cursor.pop('dropping', False):
                        cursor['skip_first'] = True
                    offset = cursor['offset']
                    stream.seek(max(0, offset - 64))
                    anchor = cursor.get('anchor')
                    if (st.st_size < offset or (anchor is not None and not pending
                            and stream.read(min(offset, 64)).hex() != anchor)):
                        cursor['offset'] = 0
                        cursor.pop('skip_first', None)
                    stream.seek(cursor['offset'])
                consumed = 0
                limit = INITIAL_TAIL if fresh else budget
                while stream.tell() < st.st_size and consumed < limit:
                    start = stream.tell()
                    line = stream.readline(min(MAX_READ + 1, st.st_size - start))
                    consumed += len(line)
                    overlong = len(line) > MAX_READ
                    if overlong:
                        # Skip a long line in bounded chunks, including its final
                        # fragment; no fragment may become a standalone event.
                        while not line.endswith(b'\n') and stream.tell() < st.st_size:
                            line = stream.readline(min(MAX_READ + 1, st.st_size - stream.tell()))
                            consumed += len(line)
                    if not line.endswith(b'\n'):
                        # Leave offset at the preceding complete line. On append,
                        # reread this unfinished line instead of serializing it.
                        break
                    cursor['offset'] = stream.tell()
                    skip_first = cursor.pop('skip_first', False)
                    if not overlong and not skip_first:
                        try:
                            self._record(s, json.loads(line), source, job)
                        except (ValueError, TypeError, AttributeError):
                            pass
                if stream.tell() >= st.st_size:
                    cursor.update(size=st.st_size, mtime_ns=st.st_mtime_ns)
                else:
                    cursor.pop('size', None)
                    cursor.pop('mtime_ns', None)
                stream.seek(max(0, cursor['offset'] - 64))
                cursor['anchor'] = stream.read(min(cursor['offset'], 64)).hex()
                s['files'][key] = cursor
                return consumed
        except OSError:
            return 0

    def _scan(self, s):
        now = self.clock()
        if now - s.get('discovered', 0) >= 10 or 'claude_paths' not in s:
            s['claude_paths'] = [str(p) for p in self.transcripts.rglob('*.jsonl')]
            s['discovered'] = now
        paths = [(p, 'claude', None) for p in s['claude_paths']]
        paths += [(p, 'codex', job) for job, j in s['jobs'].items() for p in j.get('paths', [])]
        budget = 4 * MAX_READ
        start = s.get('scan_start', 0) % max(1, len(paths))
        for path, source, job in paths[start:] + paths[:start]:
            budget -= self._scan_file(s, path, source, job, budget)
        s['scan_start'] = start + 1
        self._prune(s)
        s['last_scan'] = now

    def scan(self):
        """Incrementally ingest project transcripts and explicitly registered rollouts."""
        with self._transaction() as s:
            self._scan(s)

    def tripped(self):
        # lexists also treats an accidentally dangling latch symlink as latched.
        if not os.path.lexists(self.latch):
            return False
        return not self._allowance_release()

    def _trip(self, reason, numbers, source, allowance=None):
        if not self.tripped():
            latch = {'reason': reason, 'numbers': numbers, 'source': source, 'time': self.clock()}
            if allowance:
                # Only a trip made of allowance stops alone clears by itself (_allowance_release).
                latch['allowance_stop'] = list(allowance)
            _atomic(self.latch, latch)

    def _usage_reading(self, after, missing_ts=None):
        """The usage_cache reading (the data _quota reads) when it is fresh and newer than `after`."""
        path = self.config.get('usage_cache')
        if not path:
            return None
        try:
            path = Path(path).expanduser()
            with open(path, 'rb') as stream:
                data = json.loads(stream.read(65536))
            if not isinstance(data, dict):
                return None
            now = self.clock()
            fallback = os.stat(path).st_mtime if missing_ts == 'mtime' else now
            observed = _at(data.get('ts'), fallback)
            if not max(after, now - HORIZON) < observed <= now:
                return None
            return data
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _allowance_levels(self, data):
        """[(name, label, percent, stop level, reset)] for the week and 5h session allowances."""
        week = _first(data, 'week_all_pct', 'week_percent', ('seven_day', 'utilization'))
        session = _first(data, 'session_pct', 'session_percent', ('five_hour', 'utilization'))
        return [('week', 'week', week, self.config.get('week_stop_percent', DEFAULTS['week_stop_percent']),
                 data.get('week_reset', (data.get('seven_day') or {}).get('resets_at'))),
                ('session', '5h session', session,
                 self.config.get('session_stop_percent', DEFAULTS['session_stop_percent']),
                 data.get('session_reset', (data.get('five_hour') or {}).get('resets_at')))]

    def _allowance_stops(self, s):
        """(names, reasons) of the allowances at or above their stop level in a fresh reading."""
        data = self._usage_reading(s['baseline'])
        if data is None:
            return [], []
        names, reasons = [], []
        try:
            for name, label, value, level, reset in self._allowance_levels(data):
                if (isinstance(value, bool) or not isinstance(value, (float, int))
                        or not isinstance(level, (float, int)) or value < level):
                    continue
                when = ', resets %s' % reset if reset not in (None, '') else ''
                names.append(name)
                reasons.append('Claude %s allowance at %g%% (stop level %g%%)%s; '
                               'checkpoint and park until the reset' % (label, value, level, when))
        except (TypeError, AttributeError, ValueError):
            return [], []
        return names, reasons

    def _allowance_release(self):
        """Clear an allowance-stop latch once a reading newer than the trip is under the stop level.

        Only for a latch whose every reason is an allowance stop; any other trip needs the owner.
        Lock free: tripped() is also called while the state lock is held.
        """
        try:
            latch = json.loads(self.latch.read_text())
            names = latch.get('allowance_stop') if isinstance(latch, dict) else None
            if not names or not isinstance(names, list):
                return False
            data = self._usage_reading(_at(latch.get('time'), self.clock()), missing_ts='mtime')
            if data is None:
                return False
            levels = {row[0]: row for row in self._allowance_levels(data)}
            for name in names:
                _, _, value, level, _ = levels[name]
                if (isinstance(value, bool) or not isinstance(value, (float, int))
                        or not isinstance(level, (float, int)) or value >= level):
                    return False
            with open(self.directory / 'history.jsonl', 'a') as out:
                out.write(json.dumps({'time': self.clock(), 'by': 'allowance reset', 'latch': latch}) + '\n')
            self.latch.unlink()
            return True
        except FileNotFoundError:
            return not os.path.lexists(self.latch)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return False

    def trip(self, reason, numbers, source):
        self.directory.mkdir(parents=True, exist_ok=True)
        # Deliberately independent of accounting JSON: a broken ledger cannot
        # prevent a durable trip or clear an existing latch.
        with open(self.directory / '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._trip(reason, numbers, source)

    def week_high(self):
        """True while the cached Claude week allowance is above week_percent (a fresh cache only).

        bug 1.0.207: ./hx route put Sonnet first at 92% week; above this line it puts Codex first.
        """
        path = self.config.get('usage_cache')
        if not path:
            return False
        try:
            with open(Path(path).expanduser(), 'rb') as stream:
                data = json.loads(stream.read(65536))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or not 0 <= self.clock() - _at(data.get('ts'), 0) <= HORIZON:
            return False
        week = _first(data, 'week_all_pct', 'week_percent', ('seven_day', 'utilization'))
        return isinstance(week, (float, int)) and week > self.config['week_percent']

    def _gemini_cache_path(self):
        cache = self.config.get('gemini_plan_cache')
        if cache is False or cache == '':
            return None
        if cache is not None:
            return Path(cache).expanduser() if isinstance(cache, (str, os.PathLike)) else None
        env = os.environ.get('HARNESS_GEMINI_PLAN_CACHE')
        if env:
            return Path(env).expanduser()
        return self.root / '.claude/harness/state/gemini/plan.tsv'

    def gemini_week(self):
        """Return provider_week.gemini_week reading or None; never raises on a missing or broken module."""
        cache = self.config.get('gemini_plan_cache')
        if cache is False or cache == '':
            return None
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import provider_week
            if cache is not None:
                paths = (str(Path(cache).expanduser()) if isinstance(cache, (str, os.PathLike))
                         else [str(Path(p).expanduser()) for p in cache])
            elif hasattr(provider_week, 'gemini_plan_paths'):
                paths = provider_week.gemini_plan_paths(harness_dir=self.root / '.claude' / 'harness')
            else:
                paths = None
            reading = provider_week.gemini_week(
                paths=paths, now=self.clock(), max_age=self.config.get('week_max_age', DEFAULTS['week_max_age']))
            if not isinstance(reading, dict):
                return None
            used = reading.get('used')
            asof = reading.get('asof')
            if (isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used)
                    or isinstance(asof, bool) or not isinstance(asof, (int, float)) or not math.isfinite(asof)):
                return None
            return reading
        except Exception:
            return None

    def gemini_line(self):
        """The active ./hx gemini-cap override, else week_percent; never raises."""
        default = self.config['week_percent']
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import provider_week
            line = provider_week.gemini_line(default, now=self.clock())
            if isinstance(line, (int, float)) and not isinstance(line, bool) and math.isfinite(line):
                return line
        except Exception:
            pass
        return default

    def gemini_week_high(self):
        """True while the cached Gemini week allowance is above gemini_line() (a fresh cache only)."""
        reading = self.gemini_week()
        if not reading:
            return False
        used = reading.get('used')
        return (isinstance(used, (float, int)) and not isinstance(used, bool)
                and used > self.gemini_line())

    def gemini_refresh(self):
        """Refresh plan.tsv via `agy -p /usage` when missing or older than 3600 s, at most once per 300 s."""
        try:
            now = self.clock()
            reading = self.gemini_week()
            if reading is not None and now - reading['asof'] <= 3600:
                return False
            if _gemini_provider_off():
                return False
            agy = shutil.which('agy')
            if not agy:
                return False
            stamp = self.directory / 'gemini_refresh.stamp'
            try:
                raw = stamp.read_text().strip()
                last = float(raw) if raw else stamp.stat().st_mtime
            except (OSError, ValueError):
                last = None
            if last is not None and 0 <= now - last < 300:
                return False
            self.directory.mkdir(parents=True, exist_ok=True)
            stamp.write_text(str(now))
            cache = self._gemini_cache_path()
            if cache is None:
                return False
            res = self.gemini_runner([agy, '-p', '/usage'], cwd='/tmp', timeout=90)
            if isinstance(res, str):
                text = res
            elif isinstance(res, bytes):
                text = res.decode('utf-8', errors='replace')
            elif getattr(res, 'returncode', 1) == 0:
                out = getattr(res, 'stdout', '')
                text = out.decode('utf-8', errors='replace') if isinstance(out, bytes) else (out or '')
            else:
                return False
            if not text:
                return False
            cache.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix='.' + cache.name, dir=cache.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as out:
                    out.write(text)
                os.replace(tmp, cache)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            try:
                done = self.clock()
                os.utime(cache, (done, done))
            except OSError:
                pass
            return True
        except Exception:
            return False

    def _store_week_reading(self, provider, used, asof):
        path = self.directory / 'week_readings.jsonl'
        try:
            lines = [line for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        except OSError:
            lines = []
        if lines:
            try:
                last = json.loads(lines[-1])
                if isinstance(last, dict) and last.get('provider') == provider and last.get('asof') == asof:
                    return
            except ValueError:
                pass
        entry = json.dumps({'provider': provider, 'used': used, 'asof': asof, 'ts': self.clock()},
                           separators=(',', ':'))
        lines.append(entry)
        if len(lines) > 500:
            lines = lines[-500:]
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix='.' + path.name, dir=self.directory)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as out:
                    out.write('\n'.join(lines) + '\n')
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError:
            pass

    def _gemini_quota(self, numbers):
        reading = self.gemini_week()
        if not reading:
            return []
        used = reading['used']
        asof = reading['asof']
        numbers['gemini_week'] = used
        self._store_week_reading('gemini', used, asof)
        if used > self.gemini_line():
            return ['Gemini week allowance above threshold (%d%%); Neon writes paused' % round(used)]
        return []

    def _quota(self, s):
        path = self.config.get('usage_cache')
        if not path:
            return []
        try:
            with open(Path(path).expanduser(), 'rb') as stream:
                data = json.loads(stream.read(65536))
            observed = _at(data.get('ts'), self.clock())
            if not max(s['baseline'], self.clock() - HORIZON) < observed <= self.clock():
                return []
            session = data.get('session_pct', data.get('session_percent',
                               (data.get('five_hour') or {}).get('utilization')))
            week = data.get('week_all_pct', data.get('week_percent',
                            (data.get('seven_day') or {}).get('utilization')))
            reset = data.get('session_reset')
            if reset != s.get('quota_reset'):
                s['quota'] = []
                s['quota_reset'] = reset
            warnings = []
            if isinstance(week, (float, int)) and week > self.config['week_percent']:
                warnings.append('%s (%d%%)' % (WEEK_WARNING, round(week)))
            if isinstance(session, (float, int)):
                if s['quota'] and session - min(v[1] for v in s['quota']) >= self.config['session_points']:
                    warnings.append('cached session allowance rose by threshold')
                if not s['quota'] or s['quota'][-1][1] != session:
                    s['quota'].append([observed, session])
            return warnings
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def check(self, source):
        """Check all aggregate/job limits; source labels the caller, not a filter.

        A durable latch wins over disabled configuration and accounting failure.
        Threshold rate equality trips; per-job and week backstops use strict >.
        """
        if self.tripped():
            return {'status': 'trip', 'reason': 'spend latch present', 'numbers': {}}
        try:
            with self._transaction() as s:
                if self.tripped():
                    return {'status': 'trip', 'reason': 'spend latch present', 'numbers': {}}
                if not self.config['enabled']:
                    return {'status': 'ok', 'reason': 'spend guard disabled', 'numbers': {}}
                self._scan(s)
                numbers, warnings, trips = {}, [], []
                for kind in ('claude', 'codex'):
                    for window, (warn, limit) in self.config[kind].items():
                        cutoff = self.clock() - int(window)
                        value = sum(v.get(kind, 0) for b in s['buckets'].values()
                                    for t, v in b.items() if cutoff < float(t) <= self.clock())
                        key = kind + '_' + window
                        numbers[key] = value
                        if limit is not None and value >= limit:
                            trips.append(key + ' weighted tokens reached trip threshold')
                        elif warn is not None and value >= warn:
                            warnings.append(key + ' weighted tokens reached warning threshold')
                for job, j in s['jobs'].items():
                    numbers['job:' + job] = {'input': j.get('input', 0), 'turns': j.get('turns', 0)}
                    if j.get('input', 0) > self.config['job_input'] or j.get('turns', 0) > self.config['job_turns']:
                        trips.append('Codex job ' + job + ' exceeds backstop')
                warnings += [v[1] for v in s['notices']] + self._quota(s) + self._gemini_quota(numbers)
                stop_names, stop_reasons = self._allowance_stops(s)
                only_stops = bool(stop_names) and not trips
                trips += stop_reasons
                reason = '; '.join(trips or warnings) or 'below spend thresholds'
                if trips:
                    self._trip(reason, numbers, source, stop_names if only_stops else None)
                return {'status': 'trip' if trips else 'warn' if warnings else 'ok',
                        'reason': reason, 'numbers': numbers}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            return {'status': 'trip' if self.tripped() else 'ok',
                    'reason': 'accounting unavailable: ' + type(error).__name__, 'numbers': {}}

    def resume(self, by):
        """Cooperative release: archive latch and reset measurement baseline.

        Preserve cursors and lifetime Codex counters, so old bytes cannot retrip.
        The audit write and new baseline reach disk before removing the latch.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.directory / '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                prior = json.loads(self.latch.read_text())
            except (OSError, ValueError):
                prior = {'present': self.tripped(), 'unreadable': True}
            try:
                s = json.loads((self.directory / 'accounting.json').read_text())
            except (OSError, ValueError):
                s = {'files': {}, 'jobs': {}}
            now = self.clock()
            s.update(baseline=now, buckets={}, messages={}, quota=[], notices=[])
            for j in s['jobs'].values():
                j.update(input=0, turns=0)
            with open(self.directory / 'history.jsonl', 'a') as out:
                out.write(json.dumps({'time': now, 'by': by, 'latch': prior, 'baseline': now}) + '\n')
                out.flush()
                os.fsync(out.fileno())
            _atomic(self.directory / 'accounting.json', s, durable=False)
            if self.tripped():
                self.latch.unlink()
                fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)


def _json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {} if default is None else default


def _watch_lock(guard):
    guard.directory.mkdir(parents=True, exist_ok=True)
    lock = open(guard.directory / 'watch.lock', 'a+')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def watcher_alive(guard):
    lock = _watch_lock(guard)
    if lock is None:
        return True
    lock.close()
    return False


def start_watcher(guard=None):
    """Transfer the singleton lock to a detached interpreter; never wait in a hook."""
    guard = guard or _guard()
    lock = _watch_lock(guard)
    if lock is None:
        return False
    terminal = None
    try:
        # Capture the controlling terminal before setsid removes it.
        try:
            terminal = os.open('/dev/tty', os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            pass
        env = dict(os.environ, HARNESS_SPEND_ROOT=str(guard.root))
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'watch',
                          '--lock-fd', str(lock.fileno())] +
                         (['--bell-fd', str(terminal)] if terminal is not None else []), env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         pass_fds=(lock.fileno(),) + ((terminal,) if terminal is not None else ()))
        return True
    finally:
        lock.close()
        if terminal is not None:
            os.close(terminal)


def send_alert(guard, message):
    """Best effort local notifications, each bounded independently to five seconds."""
    methods = guard.config.get('alert_methods', [])
    commands = []
    if 'toast' in methods and shutil.which('powershell.exe'):
        # Message is data in an environment variable, never PowerShell source.
        commands.append(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
            "$x = New-Object Windows.Data.Xml.Dom.XmlDocument; "
            "$x.LoadXml('<toast><visual><binding template=\"ToastText01\"><text id=\"1\"></text></binding></visual></toast>'); "
            "$x.GetElementsByTagName('text').Item(0).InnerText = $env:HARNESS_SPEND_ALERT; "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Harness spend guard').Show("
            "[Windows.UI.Notifications.ToastNotification]::new($x))"])
    if 'tmux' in methods and shutil.which('tmux'):
        cfg = _json(guard.root / '.claude/harness/config.json')
        # Same default as harness.py when the config names no session.
        session = cfg.get('tmux_session') or re.sub(r'\W', '-', guard.root.name)
        if session:
            commands.append(_session_api().argv('display-message', '-t', str(session), message))
    if 'bell' in methods and _bell_fd is not None:
        commands.append([sys.executable, '-c',
                         'import os; os.write(%d, bytes([7]))' % _bell_fd])
    env = dict(os.environ, HARNESS_SPEND_ALERT=message)
    # WSL only forwards custom environment variables to Windows through WSLENV.
    env['WSLENV'] = ':'.join(filter(None, (env.get('WSLENV', ''), 'HARNESS_SPEND_ALERT')))
    for command in commands:
        try:
            subprocess.run(command, env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5,
                           pass_fds=(_bell_fd,) if command[0] == sys.executable and _bell_fd is not None else ())
        except (OSError, subprocess.TimeoutExpired):
            pass


def alert(guard, result):
    if result['status'] not in ('trip', 'warn'):
        return
    # One record per machine: every project reads the same cached allowance, so a warning
    # alerts once on the machine, not once per project. The week warning carries its percent
    # and alerts again only when that changes; other warnings repeat at most hourly; trips are
    # keyed by project and latch time. Separate lock keeps notification delays out of
    # accounting/hook transactions.
    directory = Path(guard.config.get('alerts_dir') or DEFAULTS['alerts_dir']).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    own = 'trip:%s:' % guard.root.resolve()
    with open(directory / 'alerts.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / 'alerts.json'
        sent = _json(path)
        if not isinstance(sent, dict):
            sent = {}
        latch = _json(guard.latch) if result['status'] == 'trip' else {}
        current = own + str(latch.get('time', 'unknown')) if latch else None
        reasons = [latch.get('reason', result['reason'])] if latch else result['reason'].split('; ')
        now = guard.clock()
        # An allowance stop is one event for the whole machine, not one per project, and a release
        # that trips again in the same reset window is not news.
        names = latch.get('allowance_stop') if latch else None
        if isinstance(names, list) and names:
            key = 'allowance:' + ','.join(map(str, names))
            resets = [r.strip() for r in re.findall(r'resets ([^;·]*)', reasons[0])]
            window = 7 * 86400 if 'week' in names else 5 * 3600
            previous = sent.get(key)
            if not (isinstance(previous, dict) and previous.get('resets') == resets
                    and now - _at(previous.get('at'), 0) < window):
                send_alert(guard, 'SPEND TRIP: ' + reasons[0])
                sent[key] = {'resets': resets, 'at': now}
            reasons = []
        for reason in reasons:
            key = current or ('week' if reason.startswith(WEEK_WARNING) else 'warn:' + reason)
            previous = sent.get(key)
            if key == 'week':
                if isinstance(previous, dict) and previous.get('reason') == reason:
                    continue
            elif isinstance(previous, (int, float)) and (latch or now - previous < 3600):
                continue
            send_alert(guard, 'SPEND ' + result['status'].upper() + ': ' + reason)
            sent[key] = {'reason': reason, 'at': now} if key == 'week' else now
        # Keep the week record, the current trip, other trips for a week (a project's older
        # trip goes once it has a newer one) and warnings from the last hour.
        def keep(k, v):
            if k == 'week' or k == current:
                return True
            if k.startswith('allowance:'):
                return isinstance(v, dict) and now - _at(v.get('at'), 0) < 7 * 86400
            if not isinstance(v, (int, float)):
                return False
            if k.startswith('warn:'):
                return now - v < 3600
            return (k.startswith('trip:') and now - v < 7 * 86400
                    and (current is None or not k.startswith(own)))
        sent = {k: v for k, v in sent.items() if keep(k, v)}
        _atomic(path, sent, durable=False)


_offer_seen = {}


def _rename_offer(guard):
    """/rename NAME is a local command and runs no hook, so an idle session would not hear of it: when the
    session title changed, start rename_project --offer, which types the folder rename offer into its pane."""
    try:
        root = str(guard.directory.parents[3])
        state = os.path.join(root, '.claude', 'harness', 'state')
        sid = open(os.path.join(state, 'session')).read().strip()
        rec = json.load(open(os.path.join(state, 'sessions', sid + '.json')))
        here = os.path.dirname(os.path.abspath(__file__))
        sys.path.insert(0, here)
        import rename_project
        env = rename_project.Env(root)
        transcript = os.path.join(env.claude_dir, 'projects', rename_project.slug(env.root), sid + '.jsonl')
        mtime = os.path.getmtime(transcript)
        if _offer_seen.get(transcript) == mtime:
            return
        _offer_seen[transcript] = mtime
        name = rename_project.title_offer(env.root, sid, transcript)
        if name and rec.get('pane'):
            subprocess.Popen([sys.executable, os.path.join(here, 'rename_project.py'), '--offer', rec['pane'], name],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             cwd='/', start_new_session=True)
    except Exception:
        pass


def watch(guard=None, *, lock_fd=None, bell_fd=None, interval=30, idle=1800, wait=time.sleep):
    global _bell_fd
    _bell_fd = bell_fd
    guard = guard or _guard()
    lock = os.fdopen(lock_fd, 'a+') if lock_fd is not None else _watch_lock(guard)
    if lock is None:
        return 0
    with lock:
        _atomic(guard.directory / 'watcher.json', {'pid': os.getpid(), 'started': guard.clock()})
        last_growth, signature = guard.clock(), None
        while True:
            if not guard.directory.is_dir():
                return 0  # project (or test fixture) removed
            guard.gemini_refresh()
            result = guard.check('watch')
            # A latch bypasses check's scan, but growth must still keep the watcher alive.
            if guard.tripped():
                guard.scan()
            state = _json(guard.directory / 'accounting.json')
            current = {p: (v.get('inode'), v.get('offset'), v.get('size'), v.get('mtime_ns'))
                       for p, v in state.get('files', {}).items()}
            if current != signature:
                last_growth, signature = guard.clock(), current
            alert(guard, result)
            if guard.clock() - last_growth >= idle:
                return 0
            _rename_offer(guard)
            wait(interval)


def status(guard=None):
    guard = guard or _guard()
    result = guard.check('status')
    guard.scan()
    state = _json(guard.directory / 'accounting.json')
    result['numbers'] = {kind + '_' + window: sum(v.get(kind, 0)
        for b in state.get('buckets', {}).values() for t, v in b.items()
        if guard.clock() - int(window) < float(t) <= guard.clock())
        for kind in ('claude', 'codex') for window in guard.config[kind]}
    gw = guard.gemini_week()
    gemini_week = ({'used': gw['used'], 'asof': gw['asof'],
                    'high': bool(gw['used'] > guard.gemini_line())}
                   if gw is not None else None)
    return dict(result, latch=_json(guard.latch), thresholds=guard.config,
                scan_age=max(0, guard.clock() - state['last_scan']) if 'last_scan' in state else None,
                watcher=watcher_alive(guard), gemini_week=gemini_week)


# Weekly waste line (owner 2026-11-30, 1.0.250 audit item 1): a report, never a cap. One weight for every class:
# input + cache writes + 0.1 x cache reads + output (cache reads at 0.1, owner 2026-11-29); no output multiplier.
# Route attempt reasons that are table routing, not a fallback: the size tier, the estimate cap, a dropped pick, the
# no-change retry and the one Sonnet attempt (owner rule 2026-11-29, no Fallback prompt). Every other reason is a
# model that ran in place of the table's model (a provider skip, the owner's off switch, Opus to Neon).
# A kept attempt is logged with status 'done' (route.Engine); 'pass' is kept for old records. Before 1.0.267 only
# 'pass' counted as kept, so every successful attempt was reported as failed waste.
WASTE_KEPT_STATUSES = ('done', 'pass')
WASTE_ROUTING_REASONS = ('table', 'estimate_over_cap', 'pick_dropped', 'no_change', 'sonnet_once')
WASTE_BUG_FILED = re.compile(r'hx harness-bug\s+(?!(?:list|status|close|help|-h|--help)\b)')


def _jsonl(path):
    try:
        with open(path, 'rb') as stream:
            for line in stream:
                if len(line) > MAX_READ:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def _route_waste(route_dir, cutoff, end):
    """Failed, discarded and fallback route attempt tokens since cutoff; each attempt in one class only,
    discarded first, then failed (status other than pass), then fallback."""
    out = {'failed': 0, 'discarded': 0, 'fallback': 0}
    discards = {}
    for rec in _jsonl(route_dir / 'route_log.jsonl'):
        if rec.get('event') != 'attempt' or not cutoff <= _at(rec.get('ts'), 0) <= end:
            continue
        run = str(rec.get('run'))
        if run not in discards:
            discards[run] = [(d.get('slice'), d.get('attempt')) for d in _jsonl(route_dir / 'runs' /
                             os.path.basename(run) / 'refusals.jsonl') if d.get('kind') == 'discard']
        tokens = rec.get('tokens') if isinstance(rec.get('tokens'), dict) else {}
        weight = _n(tokens.get('fresh')) + _n(tokens.get('out')) + .1 * _n(tokens.get('cached'))
        sid, attempt = str(rec.get('slice')), str(rec.get('attempt'))
        if any(s in (None, '') or (str(s) == sid and (a in (None, '') or str(a) == attempt))
               for s, a in discards[run]):
            out['discarded'] += weight
        elif rec.get('status') not in WASTE_KEPT_STATUSES:
            out['failed'] += weight
        elif rec.get('route_reason', 'table') not in WASTE_ROUTING_REASONS:
            out['fallback'] += weight
    return out


def _user_prompt(event):
    """A user line the owner (or a continue prompt) typed: not a tool result and not a meta line."""
    if event.get('type') != 'user' or event.get('isMeta'):
        return False
    msg = event.get('message') if isinstance(event.get('message'), dict) else {}
    content = msg.get('content')
    return isinstance(content, str) or (isinstance(content, list) and not any(
        isinstance(part, dict) and part.get('type') == 'tool_result' for part in content))


def _bug_filing_waste(transcripts, cutoff, end):
    """Tokens of the bug-filing work in Claude sessions, not of the whole session (owner 2026-11-30). Bug-filing
    work is the API call whose Bash tool_use runs a filing `hx harness-bug "<title>"` (list, status, close and help
    are not filing) and every later API call of that same turn (reading the result, the checkpoint, ending the
    turn, as CLAUDE.md asks), up to the next user prompt. The drafting before the filing call is not counted.
    Each API call (message id) once, over every transcript, with the largest value of each usage field over its
    repeated lines; only calls inside the window count."""
    usage = {}
    for path in transcripts.rglob('*.jsonl'):
        try:
            if path.stat().st_mtime < cutoff:
                continue
            with open(path, 'rb') as stream:
                if b'harness-bug' not in stream.read():
                    continue
        except OSError:
            continue
        filing = set()       # message ids of the filing turns' API calls
        in_turn = False
        for event in _jsonl(path):
            if _user_prompt(event):
                in_turn = False
                continue
            msg = event.get('message') if isinstance(event.get('message'), dict) else {}
            ident = msg.get('id') or event.get('uuid')
            content = msg.get('content') if isinstance(msg.get('content'), list) else []
            if event.get('type') == 'assistant' and any(
                    isinstance(part, dict) and part.get('type') == 'tool_use' and part.get('name') == 'Bash' and
                    WASTE_BUG_FILED.search(str((part.get('input') or {}).get('command', ''))) for part in content):
                in_turn = True
            u = msg.get('usage')
            if event.get('type') != 'assistant' or not ident or not isinstance(u, dict) or \
                    not (in_turn or ident in filing) or not cutoff <= _at(event.get('timestamp'), 0) <= end:
                continue
            filing.add(ident)
            values = [_n(u.get(k)) for k in ('input_tokens', 'cache_creation_input_tokens',
                                              'cache_read_input_tokens', 'output_tokens')]
            usage[ident] = [max(a, b) for a, b in zip(usage.get(ident, values), values)]
    return sum(a + b + .1 * c + d for a, b, c, d in usage.values())


def waste(guard=None, days=7):
    """The last days' tokens spent in failed or discarded route attempts, in fallbacks and in harness-bug filing
    work (the filing turns only, not whole sessions). Read only; no cap and no state change."""
    guard = guard or _guard()
    end = guard.clock()
    cutoff = end - days * 86400
    out = _route_waste(guard.root / '.claude/harness/state/route', cutoff, end)
    out['harness_bug'] = _bug_filing_waste(guard.transcripts, cutoff, end)
    return {k: int(round(v)) for k, v in out.items()}


def waste_line(guard=None, days=7):
    w = waste(guard, days)
    return ('spend: week waste (last %d days, no cap; tokens = input + cache writes + 0.1 x cache reads + output): '
            'failed %d, discarded %d, fallback %d, harness-bug filing %d'
            % (days, w['failed'], w['discarded'], w['fallback'], w['harness_bug']))


def calibrate(guard=None, days=21):
    """Disk-backed streaming deduplication; sample rolling totals at event seconds.

    SQLite holds history/sorted samples; RAM contains at most one hour of seconds.
    No accounting state or configuration is changed.
    """
    import sqlite3
    from collections import deque
    guard = guard or _guard()
    cutoff, end = guard.clock() - days * 86400, guard.clock()
    state = _json(guard.directory / 'accounting.json')
    paths = ((str(p), 'claude', '') for p in guard.transcripts.rglob('*.jsonl'))
    import itertools
    paths = itertools.chain(paths, ((p, 'codex', job) for job, j in state.get('jobs', {}).items()
                                   for p in j.get('paths', [])))
    with tempfile.TemporaryDirectory(prefix='spend-calibrate-') as tmp:
        db = sqlite3.connect(str(Path(tmp) / 'samples.db'))
        try:
            db.execute('CREATE TABLE events (kind TEXT, ident TEXT, at REAL, a REAL, b REAL, c REAL, d REAL, PRIMARY KEY(kind, ident))')
            for path, kind, job in paths:
                try:
                    with open(path, 'rb') as stream:
                        while True:
                            line = stream.readline(MAX_READ + 1)
                            if not line:
                                break
                            if len(line) > MAX_READ:
                                while line and not line.endswith(b'\n'):
                                    line = stream.readline(MAX_READ + 1)
                                continue
                            try:
                                event = json.loads(line)
                                at = _at(event.get('timestamp'), 0)
                                if at > end or (kind == 'claude' and at < cutoff):
                                    continue
                                if kind == 'claude':
                                    msg = event.get('message') or {}
                                    u = msg.get('usage')
                                    ident = msg.get('id') or event.get('uuid')
                                    if event.get('type') != 'assistant' or not ident or not isinstance(u, dict):
                                        continue
                                    values = [_n(u.get(k)) for k in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens')]
                                else:
                                    payload = event.get('payload') or {}
                                    u = (payload.get('info') or {}).get('total_token_usage')
                                    if payload.get('type') != 'token_count' or not isinstance(u, dict):
                                        continue
                                    ident = job + ':' + str(at)
                                    values = [_n(u.get(k)) for k in ('input_tokens', 'cached_input_tokens', 'output_tokens')] + [0]
                                db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind,ident) DO UPDATE SET a=max(a,excluded.a), b=max(b,excluded.b), c=max(c,excluded.c), d=max(d,excluded.d)',
                                           (kind, str(ident), at, *values))
                            except (ValueError, TypeError, AttributeError):
                                continue
                except OSError:
                    continue
            db.execute('CREATE TABLE weights (kind TEXT, at INTEGER, value REAL)')
            db.execute('CREATE TABLE totals (job TEXT PRIMARY KEY, a REAL, b REAL, c REAL)')
            for kind, ident, at, a, b, c, d in db.execute('SELECT * FROM events ORDER BY at'):
                if kind == 'claude':
                    value = a + 1.25*b + .1*c + 5*d
                else:
                    job = ident.rsplit(':', 1)[0]
                    old = db.execute('SELECT a,b,c FROM totals WHERE job=?', (job,)).fetchone() or (0,0,0)
                    delta = [max(0, v-o) for v, o in zip((a,b,c), old)]
                    db.execute('INSERT OR REPLACE INTO totals VALUES (?,?,?,?)',
                               (job, *(max(v,o) for v,o in zip((a,b,c), old))))
                    value = delta[0] - .9*min(delta[0], delta[1]) + 5*delta[2]
                if at >= cutoff:
                    db.execute('INSERT INTO weights VALUES (?,?,?)', (kind, int(at), value))
            db.execute('CREATE TABLE samples (kind TEXT, window TEXT, value REAL)')
            for kind in ('claude', 'codex'):
                for window in guard.config[kind]:
                    queue, total = deque(), 0
                    for at, value in db.execute('SELECT at,sum(value) FROM weights WHERE kind=? GROUP BY at ORDER BY at', (kind,)):
                        queue.append((at, value)); total += value
                        while queue and queue[0][0] <= at-int(window):
                            total -= queue.popleft()[1]
                        db.execute('INSERT INTO samples VALUES (?,?,?)', (kind, window, total))
                    count = db.execute('SELECT count(*) FROM samples WHERE kind=? AND window=?', (kind, window)).fetchone()[0]
                    def percentile(f):
                        if not count:
                            return 0
                        return db.execute('SELECT value FROM samples WHERE kind=? AND window=? ORDER BY value LIMIT 1 OFFSET ?',
                                          (kind, window, max(0, math.ceil(count*f)-1))).fetchone()[0]
                    p50, p99, maximum = percentile(.5), percentile(.99), percentile(1)
                    print('%s %ss: p50=%g p99=%g max=%g suggested warn=%g trip=%g (event-second samples=%d)' %
                          (kind, window, p50, p99, maximum, p99, p99*2, count))
        finally:
            db.close()


# A command word that runs a string as code: inside such a command quoted text may be an invocation.
_RUNS_STRINGS = re.compile(r"\b(?:sh|bash|zsh|dash|eval|exec|xargs|source|env|ssh|tmux|watch|nohup|timeout|sudo|"
                           r"python\d*(?:\.\d+)?|node|perl|ruby|php|pwsh|powershell|cmd|"
                           r"subprocess|system|popen|spawn|execv\w*)\b|(?:^|\s)-c\b|(?:^|[;&|(]\s*)\.\s")


def _quoted_word(m):
    """A quoted string with a space in it is one argument, never a command line; keep a one-word string
    ('"./hx" route ...' still runs) and a double-quoted one that holds a $( ) or ` substitution."""
    text = m.group(0)
    if not re.search(r"\s", text) or (text[0] == '"' and ('$(' in text or '`' in text)):
        return text
    return ' '


def _invocation_text(tool, command):
    """The command text an owner-only guard matches. A Bash command that runs no string as code has its
    quoted strings and heredoc bodies dropped first: a note or commit message that names an owner-only
    command does not run it. Python code and string-running commands keep them.
    Only a runner outside the dropped text counts: a note whose prose says 'timeout', 'env' or 'system'
    runs nothing."""
    if tool == 'bash':
        stripped = re.sub(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?(?:^|\n)\s*\2\s*(?:\n|$)", ' \n', command, flags=re.S)
        stripped = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", _quoted_word, stripped)
        if not _RUNS_STRINGS.search(stripped):
            command = stripped
    return re.sub(r"[\\'\",\[\]]", ' ', command)


def owner_resume_command(payload):
    if tool_name(payload.get('tool_name', '')) not in ('bash', 'ctx_execute'):
        return False
    data = payload.get('tool_input') or {}
    command = str(data.get('command') or data.get('code') or '')
    # Conservative about quoted/wrapped invocations of the harness command itself, but the words alone
    # (a commit message, a grep pattern, a note) are not a release.
    normalized = _invocation_text(tool_name(payload.get('tool_name', '')), command)
    return bool(re.search(r"(?:^|[\s/;&|(`])(?:hx|hg|harness\.py)\s+spend\s+resume\b", normalized))


FALLBACK_HEADER = 'fallback'


def _fallback_questions(questions):
    return [q for q in questions or [] if isinstance(q, dict)
            and str(q.get('header', '')).strip().lower() == FALLBACK_HEADER]


def fallback_prompt_forged(payload):
    """A Fallback question sent with its answer already filled in: only the owner's own click approves."""
    if payload.get('tool_name') != 'AskUserQuestion':
        return False
    data = payload.get('tool_input') or {}
    return bool(_fallback_questions(data.get('questions')) and data.get('answers'))


def fallback_answer_minutes(payload):
    """Minutes the owner approved by answering a Fallback question ('Approve N min'), else 0."""
    if payload.get('tool_name') != 'AskUserQuestion':
        return 0
    resp = payload.get('tool_response')
    if not isinstance(resp, dict) or not isinstance(resp.get('answers'), dict):
        return 0
    for q in _fallback_questions(resp.get('questions')):
        answer = str(resp['answers'].get(q.get('question'), '')).strip()
        if answer.lower().startswith('approve'):
            m = re.search(r'\d+', answer)
            return max(1, min(int(m.group()), 240)) if m else 30
    return 0


def owner_only_command(payload):
    """A route fallback approval (owner 2026-11-20: a fallback needs the owner's approval, lasting 30 minutes)."""
    if tool_name(payload.get('tool_name', '')) not in ('bash', 'ctx_execute'):
        return False
    data = payload.get('tool_input') or {}
    command = str(data.get('command') or data.get('code') or '')
    normalized = _invocation_text(tool_name(payload.get('tool_name', '')), command)
    return bool(re.search(r"(?:^|[\s/;&|(`])(?:hx\s+route|route_run\.py)\s+allow-fallback\b", normalized))


_PICK_WRITE = re.compile(
    r">|\b(?:rm|mv|cp|tee|touch|truncate|ln|dd|shred|unlink|remove|rename|replace|write_text|write_bytes)\b"
    r"|\bsed\s+-i|\bnext_pick\.json\s+[wax]\+?(?=[\s)])")


def _pick_file_write(segment):
    """One command segment that names the pick file and writes, moves or deletes it.
    A bare mention (a commit message, grep, cat) is not a write."""
    return bool(re.search(r"\bnext_pick\.json\b", segment)) and bool(_PICK_WRITE.search(segment))


def pick_forged(payload):
    """A route pick write/clear: only the owner sets or clears a pick in the console Route view."""
    name = tool_name(payload.get('tool_name', ''))
    data = payload.get('tool_input') or {}
    if not isinstance(data, dict):
        return False
    if name in ('bash', 'ctx_execute'):
        command = str(data.get('command') or data.get('code') or '')
        normalized = re.sub(r"[\\'\",\[\]]", ' ', command)
        return bool(
            re.search(r"(?:^|[\s/;&|(`])(?:hx\s+route|route_run\.py)\s+pick\s+(?:set|clear)\b", normalized)
            or any(_pick_file_write(seg) for seg in re.split(r"[;&|\n]", normalized))
        )
    if name in ('write', 'edit', 'multiedit', 'notebookedit'):
        path = str(data.get('file_path') or data.get('notebook_path') or '')
        return bool(path) and Path(path).name == 'next_pick.json'
    return False


_ENV_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_INTERP_NAME = re.compile(r'^(?:python\d*(?:\.\d+)?|pypy\d*|sh|bash|zsh|dash)$')
_SHELL_KEYWORDS = frozenset(('then', 'do', 'else', 'elif', '!', 'time', 'coproc', 'builtin', 'nocorrect', 'noglob'))
_WRAPPER_ARG_FLAGS = {
    'env': frozenset(('-u', '-C', '--unset', '--chdir')),
    'exec': frozenset(('-a',)),
    'nice': frozenset(('-n', '--adjustment')),
    'sudo': frozenset(('-u', '-g', '-C', '-h', '-p', '-r', '-t', '-T')),
    'timeout': frozenset(('-k', '-s', '--kill-after', '--signal')),
    'watch': frozenset(('-n', '-d', '--interval', '--differences')),
    'xargs': frozenset(('-I', '-L', '-n', '-P', '-d', '-E', '-s', '-a')),
}
_WRAPPER_CMDS = frozenset(('env', 'exec', 'nohup', 'nice', 'sudo', 'timeout', 'watch', 'xargs', 'setsid'))
_STEER_CMD = re.compile(r"(?:^|[\s/;&|(`{])(?:hx\s+route|route_run\.py)\s+steer\b")
_BASH_REDIR = re.compile(
    r'(\d*)(&>>|&>|>>|>\||>&(?:\d+|-)(?=$|[\s;|&()<>])|>&|<>|>|<<<|<<-|<<|<&(?:\d+|-)(?=$|[\s;|&()<>])|<)'
)
_CODE_STEER_PATH = re.compile(r"(?:^|[\s'\"/\\])steer\.jsonl(?=$|[\s'\"),;])")
_CODE_STEER_WRITE = re.compile(
    r"\b(?:write|writelines|write_text|write_bytes|unlink|remove|rename|replace|touch|truncate|"
    r"copy|copy2|copyfile|move|rmtree|open_file|writeFile|writeFileSync|appendFile|appendFileSync|"
    r"unlinkSync|rmSync|renameSync)\b"
    r"|['\"][wax]\+?b?['\"]|['\"]r\+b?['\"]"
    r"|\b(?:subprocess|system|popen|spawn|execv\w*)\b"
)


def _split_bash_pipelines(command):
    """Split a Bash command into independent pipelines on top-level ;, &&, ||, &, and newlines,
    keeping quotes, parens, backticks, pipelines (|) and heredoc bodies attached to their command."""
    parts, buf = [], []
    quote = None
    in_backtick = False
    paren = 0
    heredocs = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == '\\' and i + 1 < n:
                buf.append(command[i:i + 2])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch == '\\' and i + 1 < n:
            buf.append(command[i:i + 2])
            i += 2
            continue
        if ch == '#' and (i == 0 or command[i - 1] in ' \t\n;&|(`{'):
            j = command.find('\n', i)
            if j == -1:
                buf.append(command[i:])
                break
            buf.append(command[i:j])
            i = j
            continue
        if ch == '`':
            in_backtick = not in_backtick
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"') and not in_backtick:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if not in_backtick:
            if ch == '(':
                paren += 1
                buf.append(ch)
                i += 1
                continue
            if ch == ')' and paren > 0:
                paren -= 1
                buf.append(ch)
                i += 1
                continue
            if ch == '<' and i + 1 < n and command[i + 1] == '<' and (i + 2 >= n or command[i + 2] != '<'):
                m = _HEREDOC.match(command, i)
                if m:
                    heredocs.append((m.group(1) == '-', m.group(3)))
                    buf.append(m.group(0))
                    i = m.end()
                    continue
        if ch == '\n' and heredocs:
            buf.append(ch)
            i += 1
            while heredocs and i < n:
                j = command.find('\n', i)
                line = command[i:] if j == -1 else command[i:j]
                buf.append(line if j == -1 else command[i:j + 1])
                i = n if j == -1 else j + 1
                if (line.lstrip('\t') if heredocs[0][0] else line) == heredocs[0][1]:
                    heredocs.pop(0)
            if not heredocs and paren == 0 and not in_backtick:
                seg = ''.join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
            continue
        if paren == 0 and not in_backtick and not heredocs:
            if ch in (';', '\n'):
                seg = ''.join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 1
                continue
            if ch == '&' and i + 1 < n and command[i + 1] == '&':
                seg = ''.join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 2
                continue
            if ch == '|' and i + 1 < n and command[i + 1] == '|':
                seg = ''.join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 2
                continue
            if ch == '&' and (i == 0 or command[i - 1] not in '><|') and (i + 1 >= n or command[i + 1] != '>'):
                seg = ''.join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    seg = ''.join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _unwrap_command(words, *, unwrap_interpreters=False):
    """Strip shell keywords, VAR=val assignments and wrapper commands to reach the invoked command."""
    i, n = 0, len(words)
    while i < n:
        w = words[i]
        if w in _SHELL_KEYWORDS or _ENV_ASSIGN.match(w):
            i += 1
            continue
        base = Path(w).name
        if base == 'command':
            i += 1
            while i < n and words[i].startswith('-') and words[i] != '-':
                opt = words[i]
                i += 1
                if opt == '--':
                    break
                if any(c in opt[1:] for c in 'vV'):
                    return []
            continue
        if base in _WRAPPER_CMDS:
            arg_flags = _WRAPPER_ARG_FLAGS.get(base, frozenset())
            i += 1
            while i < n and words[i].startswith('-') and words[i] != '-':
                opt = words[i]
                i += 1
                if opt == '--':
                    break
                if opt in arg_flags and i < n:
                    i += 1
            if base == 'timeout' and i < n:
                i += 1
            continue
        if unwrap_interpreters and base in ('eval', 'source', '.'):
            i += 1
            while i < n and words[i].startswith('-') and words[i] != '-':
                opt = words[i]
                i += 1
                if opt == '--':
                    break
            continue
        if unwrap_interpreters and _INTERP_NAME.match(base):
            is_py = base.startswith(('python', 'pypy'))
            i += 1
            stop = False
            while i < n and words[i].startswith('-') and words[i] != '-':
                opt = words[i]
                i += 1
                if opt == '--':
                    break
                if opt == '-c' or (not is_py and not opt.startswith('--') and 'c' in opt[1:]):
                    break
                if is_py and opt == '-m':
                    if i < n and words[i] == 'route_steer':
                        return ['route_steer.py']
                    stop = True
                    break
                if is_py and opt in ('-W', '-X', '-Q', '--check-hash-based-pycs') and i < n:
                    i += 1
            if stop:
                return words[i - 1:]
            continue
        break
    return words[i:]


def _steer_invocation(normalized):
    if _STEER_CMD.search(normalized):
        return True
    for chunk in re.split(r"[\n;&|(`{})]", normalized):
        words = _unwrap_command(chunk.split(), unwrap_interpreters=True)
        if words and Path(words[0]).name == 'route_steer.py':
            return True
    return False


def owner_steer_command(payload):
    """A route steer: only the owner steers a running route (the owner types ! ./hx route steer RUN "text").
    The words alone (a note, a commit message) do not steer."""
    name = tool_name(payload.get('tool_name', ''))
    if name not in ('bash', 'ctx_execute'):
        return False
    data = payload.get('tool_input') or {}
    if not isinstance(data, dict):
        return False
    command = str(data.get('command') or data.get('code') or '')
    if name == 'bash':
        return any(_steer_invocation(_invocation_text(name, seg)) for seg in _split_bash_pipelines(command))
    return _steer_invocation(_invocation_text(name, command))


def _is_steer_path(path):
    return bool(path) and Path(path).name == 'steer.jsonl'


def _read_cmdsub(command, start):
    depth, quote, i, n = 1, None, start, len(command)
    while i < n and depth > 0:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif quote == '"':
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == '"':
                quote = None
        else:
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
            elif c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    return command[start:i], i + 1
        i += 1
    return command[start:i], i


def _bash_tokens(command):
    """Tokenize a Bash command into (kind, value) tokens (OP, REDIR, IN_REDIR, WORD) while
    preserving quoted paths with spaces and collecting $(...) / backtick / heredoc bodies."""
    tokens, subcmds, heredoc_bodies = [], [], []
    pending_heredocs = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch in ' \t\r':
            i += 1
            continue
        if ch == '#':
            j = command.find('\n', i)
            i = n if j == -1 else j
            continue
        if ch == '\n':
            tokens.append(('OP', '\n'))
            i += 1
            while pending_heredocs and i < n:
                strip_tabs, delim = pending_heredocs[0]
                body_lines = []
                while i < n:
                    j = command.find('\n', i)
                    line = command[i:] if j == -1 else command[i:j]
                    i = n if j == -1 else j + 1
                    if (line.lstrip('\t') if strip_tabs else line) == delim:
                        pending_heredocs.pop(0)
                        break
                    body_lines.append(line)
                if body_lines:
                    heredoc_bodies.append('\n'.join(body_lines))
            continue
        if ch == ';' or ch in '()':
            tokens.append(('OP', ch))
            i += 1
            continue
        if ch == '&' and i + 1 < n and command[i + 1] == '&':
            tokens.append(('OP', '&&'))
            i += 2
            continue
        if ch == '|' and i + 1 < n and command[i + 1] in ('|', '&'):
            tokens.append(('OP', command[i:i + 2]))
            i += 2
            continue
        if ch == '|':
            tokens.append(('OP', '|'))
            i += 1
            continue
        m = _BASH_REDIR.match(command, i)
        if m:
            op = m.group(2)
            i = m.end()
            if op in ('>', '>>', '>|', '<>', '&>', '&>>', '>&'):
                tokens.append(('REDIR', op))
            elif op in ('<<', '<<-'):
                while i < n and command[i] in ' \t':
                    i += 1
                delim = []
                while i < n and command[i] not in ' \t\r\n;|&()<>':
                    if command[i] in ("'", '"'):
                        q = command[i]
                        i += 1
                        while i < n and command[i] != q:
                            if q == '"' and command[i] == '\\' and i + 1 < n:
                                i += 1
                            delim.append(command[i])
                            i += 1
                        if i < n:
                            i += 1
                    elif command[i] == '\\' and i + 1 < n:
                        delim.append(command[i + 1])
                        i += 2
                    else:
                        delim.append(command[i])
                        i += 1
                if delim:
                    pending_heredocs.append((op == '<<-', ''.join(delim)))
            elif op in ('<', '<<<'):
                tokens.append(('IN_REDIR', op))
            continue
        if ch == '&':
            tokens.append(('OP', '&'))
            i += 1
            continue
        word = []
        while i < n and command[i] not in ' \t\r\n;|&()<>':
            c = command[i]
            if c == "'":
                i += 1
                while i < n and command[i] != "'":
                    word.append(command[i])
                    i += 1
                if i < n:
                    i += 1
            elif c == '"':
                i += 1
                while i < n and command[i] != '"':
                    if command[i] == '\\' and i + 1 < n:
                        nxt = command[i + 1]
                        if nxt in ('"', '\\', '$', '`'):
                            word.append(nxt)
                            i += 2
                        elif nxt == '\n':
                            i += 2
                        else:
                            word.append(command[i:i + 2])
                            i += 2
                    elif command[i] == '$' and i + 1 < n and command[i + 1] == '(':
                        sub, i = _read_cmdsub(command, i + 2)
                        subcmds.append(sub)
                        word.append('$(' + sub + ')')
                    elif command[i] == '`':
                        j = command.find('`', i + 1)
                        if j == -1:
                            word.append(command[i:])
                            i = n
                        else:
                            subcmds.append(command[i + 1:j])
                            word.append(command[i:j + 1])
                            i = j + 1
                    else:
                        word.append(command[i])
                        i += 1
                if i < n:
                    i += 1
            elif c == '\\' and i + 1 < n:
                if command[i + 1] != '\n':
                    word.append(command[i + 1])
                i += 2
            elif c == '$' and i + 1 < n and command[i + 1] == '(':
                sub, i = _read_cmdsub(command, i + 2)
                subcmds.append(sub)
                word.append('$(' + sub + ')')
            elif c == '`':
                j = command.find('`', i + 1)
                if j == -1:
                    word.append(command[i:])
                    i = n
                else:
                    subcmds.append(command[i + 1:j])
                    word.append(command[i:j + 1])
                    i = j + 1
            else:
                word.append(c)
                i += 1
        tokens.append(('WORD', ''.join(word)))
    return tokens, subcmds, heredoc_bodies


def _extract_operands(args, arg_flags=frozenset()):
    """Return positional operands from argv[1:], skipping options and their separate values."""
    operands = []
    i, n = 0, len(args)
    opts = True
    while i < n:
        a = args[i]
        if opts and a == '--':
            opts = False
            i += 1
            continue
        if opts and a.startswith('-') and a != '-':
            i += 1
            if a in arg_flags and i < n:
                i += 1
            continue
        operands.append(a)
        i += 1
    return operands


def _code_writes_steer(code):
    return bool(_CODE_STEER_PATH.search(code) and _CODE_STEER_WRITE.search(code))


def _cmd_writes_steer(argv, heredoc_bodies, depth):
    argv = _unwrap_command(argv, unwrap_interpreters=False)
    if not argv:
        return False
    cmd = Path(argv[0]).name
    args = argv[1:]
    if cmd in ('tee', 'rm', 'unlink', 'sponge'):
        return any(_is_steer_path(p) for p in _extract_operands(args))
    if cmd == 'touch':
        return any(_is_steer_path(p) for p in _extract_operands(args, frozenset(('-d', '-r', '-t', '--date', '--reference'))))
    if cmd == 'shred':
        return any(_is_steer_path(p) for p in _extract_operands(args, frozenset(('-n', '-s', '--iterations', '--size', '--random-source'))))
    if cmd == 'truncate':
        return any(_is_steer_path(p) for p in _extract_operands(args, frozenset(('-s', '-r', '--size', '--reference'))))
    if cmd == 'mv':
        ops = _extract_operands(args, frozenset(('-t', '-S', '--target-directory', '--suffix')))
        return any(_is_steer_path(p) for p in ops)
    if cmd in ('cp', 'install', 'ln', 'rsync'):
        arg_flags = frozenset(('-t', '-S', '--target-directory', '--suffix', '-m', '-o', '-g'))
        has_target_dir = any(a in ('-t', '--target-directory') or a.startswith('--target-directory=') for a in args)
        ops = _extract_operands(args, arg_flags)
        if has_target_dir:
            return any(_is_steer_path(p) for p in ops)
        if cmd == 'ln' and len(ops) == 1:
            return _is_steer_path(ops[0])
        if len(ops) >= 2:
            if _is_steer_path(ops[-1]):
                return True
            if ops[-1].endswith('/') and any(_is_steer_path(p) for p in ops[:-1]):
                return True
        return False
    if cmd == 'dd':
        return any(a.startswith('of=') and _is_steer_path(a[3:]) for a in args)
    if cmd == 'sed':
        in_place = False
        for a in args:
            if a == '--':
                break
            if a == '--in-place' or a.startswith('--in-place=') or (a.startswith('-') and not a.startswith('--') and 'i' in a[1:]):
                in_place = True
                break
        return in_place and any(_is_steer_path(p) for p in args)
    if cmd in ('curl', 'wget'):
        out_flags = ('-o', '--output') if cmd == 'curl' else ('-O', '--output-document')
        for idx, a in enumerate(args):
            if a in out_flags and idx + 1 < len(args) and _is_steer_path(args[idx + 1]):
                return True
            for f in out_flags:
                if f.startswith('--') and a.startswith(f + '=') and _is_steer_path(a.split('=', 1)[1]):
                    return True
        return False
    if cmd in ('sh', 'bash', 'zsh', 'dash'):
        if depth < 4:
            for idx, a in enumerate(args):
                if a == '--':
                    break
                if a == '-c' or (a.startswith('-') and not a.startswith('--') and 'c' in a[1:]):
                    if idx + 1 < len(args) and _bash_writes_steer(args[idx + 1], depth + 1):
                        return True
                    break
            for body in heredoc_bodies:
                if _bash_writes_steer(body, depth + 1):
                    return True
        return False
    if cmd == 'eval':
        return depth < 4 and _bash_writes_steer(' '.join(args), depth + 1)
    if re.fullmatch(r'(?:python\d*(?:\.\d+)?|pypy\d*|node|perl|ruby|php)', cmd):
        if cmd == 'perl':
            for a in args:
                if a == '--':
                    break
                if a.startswith('-') and not a.startswith('--') and 'i' in a[1:]:
                    if any(_is_steer_path(p) for p in args):
                        return True
                    break
        for idx, a in enumerate(args):
            if a == '--':
                break
            if a in ('-c', '-e', '-r') and idx + 1 < len(args) and _code_writes_steer(args[idx + 1]):
                return True
        return any(_code_writes_steer(body) for body in heredoc_bodies)
    return False


def _bash_writes_steer(command, depth=0):
    tokens, subcmds, heredoc_bodies = _bash_tokens(command)
    i, n = 0, len(tokens)
    while i < n:
        argv = []
        while i < n and tokens[i][0] != 'OP':
            kind, val = tokens[i]
            if kind == 'REDIR':
                if i + 1 < n and tokens[i + 1][0] == 'WORD':
                    if _is_steer_path(tokens[i + 1][1]):
                        return True
                    i += 2
                    continue
            elif kind == 'IN_REDIR':
                if i + 1 < n and tokens[i + 1][0] == 'WORD':
                    i += 2
                    continue
            elif kind == 'WORD':
                argv.append(val)
            i += 1
        if argv and _cmd_writes_steer(argv, heredoc_bodies, depth):
            return True
        if i < n and tokens[i][0] == 'OP':
            i += 1
    if depth < 4:
        for sub in subcmds:
            if _bash_writes_steer(sub, depth + 1):
                return True
    return False


def steer_forged(payload):
    """A write to a route steer queue (steer.jsonl): only the owner's steer command adds to it."""
    name = tool_name(payload.get('tool_name', ''))
    data = payload.get('tool_input') or {}
    if not isinstance(data, dict):
        return False
    if name == 'bash':
        command = str(data.get('command') or data.get('code') or '')
        return any(_bash_writes_steer(seg) for seg in _split_bash_pipelines(command))
    if name == 'ctx_execute':
        code = str(data.get('code') or data.get('command') or '')
        return _code_writes_steer(code)
    if name in ('write', 'edit', 'multiedit', 'notebookedit'):
        path = str(data.get('file_path') or data.get('notebook_path') or '')
        return _is_steer_path(path)
    return False


def tool_name(name):
    """MCP namespaces do not change the underlying tool's policy."""
    name = str(name).split('__')[-1].lower()
    return 'agent' if name == 'task' else name


def _output_cap(words):
    if words and words[0] == _FILE_CAP:
        return True
    if not words or Path(words[0]).name not in ('head', 'tail', 'wc'):
        return False
    exe, args = Path(words[0]).name, words[1:]
    j = 0
    while j < len(args):
        arg = args[j]
        if arg in ('-n', '-c', '--lines', '--bytes') and exe != 'wc':
            j += 1
            if j == len(args) or not args[j].isdigit():
                return False
        elif arg.startswith(('--lines=', '--bytes=')):
            if not arg.split('=', 1)[1].isdigit():
                return False
        elif not (exe == 'wc' and arg in ('-l', '-c', '-m', '-w', '-L') or
                  exe != 'wc' and re.fullmatch(r'-(?:[nc])?[0-9]+', arg)):
            return False  # file operands, follow, and +N/-N ranges aren't caps
        j += 1
    return True


_SHELL_PIECE = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^'"\\]+""", re.S)
_FD_DUP = re.compile(r'\d*>&\d+')
_TO_FILE = re.compile(r'(?<![\d>])(?:1|&)?>>?\s*[^\s|;&()<>]+')
_FILE_CAP = '__hx_to_file__'


def _plain_redirects(command):
    """Outside quotes: drop fd dups (2>&1) and turn a stdout redirect to a file into a capping consumer."""
    out = []
    for piece in _SHELL_PIECE.findall(command):
        if piece[0] not in '\'"\\':
            piece = _TO_FILE.sub(' | %s ' % _FILE_CAP, _FD_DUP.sub(' ', piece))
        out.append(piece)
    return ''.join(out)


_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _strip_heredocs(command):
    """Drop heredoc bodies: their lines are data for the command, never commands (a bug)."""
    lines, out, ends = command.split('\n'), [], []
    for line in lines:
        if ends:
            if (line.lstrip('\t') if ends[0][0] else line) == ends[0][1]:
                ends.pop(0)
            continue
        out.append(line)
        ends.extend((dash == '-', word) for dash, _q, word in _HEREDOC.findall(line))
    return '\n'.join(out)


def uncapped_tree(command, cwd):
    """Inspect each shell pipeline independently; quoted strings are not caps."""
    command = _plain_redirects(_strip_heredocs(command))
    # Bug 20261217-060414-DeviceHostLab: find's escaped or quoted \( \) lexed as subshell parens and split
    # `find ... | head` into pieces, so the cap was not seen. They are words, not grouping.
    command = re.sub(r'\\[()]|\'[()]\'|"[()]"', ' FINDPAREN ', command)
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars='|;&()')
        lex.whitespace_split = True
        lex.commenters = '#'
        tokens = list(lex)
    except ValueError:
        # shlex cannot read heredoc bodies (an apostrophe in prose ends here); not a tree command.
        return False
    groups, pipeline, segment = [], [], []
    for token in tokens + [';']:
        if token == '|':
            pipeline.append(segment)
            segment = []
        elif token in (';', '&&', '||', '&', '(', ')'):
            pipeline.append(segment)
            groups.append(pipeline)
            pipeline, segment = [], []
        else:
            segment.append(token)
    for pipeline in groups:
        for i, words in enumerate(pipeline):
            if not words:
                continue
            exe = Path(words[0]).name
            args = words[1:]
            if exe in ('bash', 'sh', 'zsh') and '-c' in args:
                j = args.index('-c')
                if j + 1 < len(args) and uncapped_tree(args[j + 1], cwd):
                    return True
            if exe not in ('rg', 'grep', 'find', 'ls', 'cat', 'du'):
                continue
            cap = exe in ('rg', 'grep') and any(a in ('-c', '--count', '-l', '--files-with-matches',
                            '--files-without-match', '-L', '-q', '--quiet') or
                      re.fullmatch(r'-m[1-9][0-9]*', a) or
                      re.fullmatch(r'--max-count=[1-9][0-9]*', a) for a in args)
            if exe in ('rg', 'grep'):
                cap = cap or any(a in ('-m', '--max-count') and j + 1 < len(args) and
                                 args[j + 1].isdigit() and int(args[j + 1]) > 0
                                 for j, a in enumerate(args))
            # Only an actual downstream consumer caps this producer, never an echo/quoted pipe.
            cap = cap or any(_output_cap(consumer) for consumer in pipeline[i + 1:])
            if cap:
                continue
            directories = any((Path(cwd) / a).is_dir() for a in args if not a.startswith('-'))
            recursive = any(a.startswith('--recursive') or
                            (a.startswith('-') and not a.startswith('--') and 'r' in a.lower()) for a in args)
            positional, explicit_pattern, skip = [], False, False
            valued = {'-e', '--regexp', '-f', '--file', '-g', '--glob', '--iglob',
                      '-t', '--type', '-T', '--type-not', '--ignore-file', '-m', '--max-count',
                      '-A', '-B', '-C', '--after-context', '--before-context', '--context'}
            for arg in args:
                if skip:
                    skip = False
                elif arg in valued:
                    skip = True
                    explicit_pattern |= arg in ('-e', '--regexp', '-f', '--file')
                elif not arg.startswith('-'):
                    positional.append(arg)
                elif arg.startswith(('--regexp=', '--file=', '-e', '-f')):
                    explicit_pattern = True
            paths = positional if explicit_pattern or '--files' in args else positional[1:]
            rg_tree = not paths or any((Path(cwd) / a).is_dir() or any(mark in a for mark in '*?[') for a in paths)
            if (exe == 'find' or exe == 'rg' and rg_tree or exe == 'grep' and recursive or
                    exe == 'ls' and any(a == '--recursive' or a.startswith('-') and 'R' in a for a in args) or exe == 'du' and (directories or not positional) or
                    exe == 'cat' and (directories or any(any(mark in a for mark in '*?[') for a in args))):
                return True
    return False


def gate_reason(payload, root):
    name = tool_name(payload.get('tool_name', ''))
    data = payload.get('tool_input') or {}
    if name == 'workflow':
        return 'Workflow can start many agents'
    if name == 'read' and not data.get('limit'):
        path = Path(payload.get('cwd') or root) / str(data.get('file_path', ''))
        try:
            if path.is_file() and path.stat().st_size > 2 * 1024 * 1024:
                return 'Read above 2 MB requires a limit'
        except OSError:
            pass
    if name in ('bash', 'ctx_execute'):
        command = data.get('command') or data.get('code') or ''
        if uncapped_tree(str(command), payload.get('cwd') or root):
            return 'Tree command needs an output cap'
    return ''


def _gate_time(entry):
    return entry[0] if isinstance(entry, list) else entry


def _gate_session(entry):
    return entry[1] if isinstance(entry, list) else None


def _gate_limit(value, default):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


def gate_event(guard, mode, payload):
    """Serialize project-wide reservations, including calls awaiting approval.

    Unconfirmed spawns expire after two minutes. Agent heartbeats/starts keep a
    live lease for 30 minutes; explicit stops and synchronous results release it.
    Hooks do not exist everywhere yet, so leases bound stale reservations.
    """
    now = guard.clock()
    name = tool_name(payload.get('tool_name', ''))
    if not payload.get('agent_id') and name not in ('agent', 'webfetch', 'websearch'):
        return gate_reason(payload, guard.root) if mode == 'pre' else ''
    identity = str(payload.get('tool_use_id') or uuid.uuid4())
    session = str(payload.get('session_id', ''))
    key = identity
    reason = ''
    with guard._transaction() as s:
        g = s.setdefault('gates', {'agents': {}, 'spawns': [], 'web': [], 'seen': {}})
        g['agents'] = {k: v for k, v in g['agents'].items() if v['until'] > now}
        # Spawns and web calls are [time, session]; a bare time from an older state file counts for no session.
        g['spawns'] = [t for t in g['spawns'] if _gate_time(t) > now - 600]
        g['web'] = [t for t in g['web'] if _gate_time(t) > now - 60]
        g['seen'] = {k: v for k, v in g['seen'].items() if v > now - 600}
        limits = guard.config.get('gates') if isinstance(guard.config.get('gates'), dict) else {}
        limits = {k: _gate_limit(limits.get(k), v) for k, v in DEFAULTS['gates'].items()}
        agent = payload.get('agent_id')
        if agent:
            if mode == 'agentstart':
                if payload.get('tool_use_id'):
                    g['agents'].pop(key, None)
                else:
                    # No tool_use_id in the payload: release this session's oldest spawn reservation instead,
                    # or one agent counts twice until the reservation expires.
                    held = sorted((v['until'], k) for k, v in g['agents'].items()
                                  if v.get('session') == session and not k.startswith('agent:'))
                    if held:
                        g['agents'].pop(held[0][1], None)
            ak = 'agent:' + session + ':' + str(agent)
            if mode == 'agentstop':
                g['agents'].pop(ak, None)
            else:
                g['agents'][ak] = {'until': now + 1800}
        requests = g.setdefault('requests', {})
        g['requests'] = requests = {k: v for k, v in requests.items() if v['at'] > now - 600}
        if mode == 'pre':
            if key in requests:
                return requests[key]['reason']
            observed = key in g['seen']
            if name == 'agent':
                prefix = 'agent:' + session + ':'
                live = sum(1 for k, v in g['agents'].items()
                           if k != key and (k.startswith(prefix) or v.get('session') == session))
                spawns = sum(1 for t in g['spawns'] if _gate_session(t) == session) - int(observed)
                if live >= limits['live_agents']:
                    reason = 'More than %d live agents in this session requires approval' % limits['live_agents']
                elif spawns >= limits['spawns_10min']:
                    reason = ('More than %d agent spawns within 10 minutes in this session requires approval'
                              % limits['spawns_10min'])
                if not observed:
                    g['spawns'].append([now, session])
                    g['agents'][key] = {'until': now + 120, 'session': session}
            elif name in ('webfetch', 'websearch'):
                calls = sum(1 for t in g['web'] if _gate_session(t) == session) - int(observed)
                if calls >= limits['web_60s']:
                    reason = ('More than %d web calls within 60 seconds in this session requires approval'
                              % limits['web_60s'])
                if not observed:
                    g['web'].append([now, session])
            g['seen'][key] = now
            reason = reason or gate_reason(payload, guard.root)
            requests[key] = {'at': now, 'reason': reason}
        elif mode == 'tool' and name == 'agent':
            g['agents'].pop(key, None)
            response = payload.get('tool_response') or {}
            if isinstance(response, dict):
                aid = response.get('agentId') or response.get('agent_id')
                if aid and (payload.get('tool_input') or {}).get('run_in_background'):
                    g['agents']['agent:' + session + ':' + str(aid)] = {'until': now + 1800}
    return reason or (gate_reason(payload, guard.root) if mode == 'pre' else '')


_default = None


def _guard():
    global _default
    if _default is None:
        _default = Guard()
    return _default


def scan():
    return _guard().scan()


def record(event, source='claude', job=None):
    return _guard().record(event, source, job)


def register_rollout(job, path):
    return _guard().register_rollout(job, path)


def check(source):
    return _guard().check(source)


def tripped():
    return _guard().tripped()


def week_high():
    return _guard().week_high()


def gemini_week_high():
    return _guard().gemini_week_high()


def trip(reason, numbers, source):
    return _guard().trip(reason, numbers, source)


def resume(by):
    return _guard().resume(by)


def selftest(tmp):
    """Synthetic fixtures only. Every group prints exactly one PASS/FAIL line."""
    import multiprocessing
    import shutil

    parent = Path(tmp)
    parent.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix='spend-selftest-', dir=parent))
    # The live Gemini week reading (~/*/.claude/harness/state/gemini/plan.tsv) must not reach the fixtures: at 91%
    # it turned every 'ok' expectation into 'warn' (found while releasing 1.0.339).
    # gemini_refresh would also run the real `agy -p /usage` and write its answer to that path: stub it out.
    os.environ['HARNESS_GEMINI_PLAN_CACHE'] = str(workspace / 'no-gemini-plan.tsv')
    globals()['_run_gemini_usage'] = lambda *a, **k: ''
    failures = 0
    now = [time.time()]
    checks = [0]
    metrics = {}

    def expect(value, message='assertion failed'):
        checks[0] += 1
        if not value:
            raise AssertionError(message)

    def fixture(name, **cfg):
        now[0] = time.time()
        root = workspace / name
        logs = root / 'transcripts'
        logs.mkdir(parents=True)
        return Guard(root, transcripts=logs, config={'usage_cache': None, **cfg}, clock=lambda: now[0])

    def claude(identity, value=100, **usage):
        return {'type': 'assistant', 'timestamp': now[0],
                'message': {'id': identity, 'usage': {'input_tokens': value, **usage}}}

    def codex(value, cached=0, output=0):
        return {'timestamp': now[0], 'type': 'event_msg', 'payload': {'type': 'token_count',
                'info': {'total_token_usage': {'input_tokens': value,
                         'cached_input_tokens': cached, 'output_tokens': output}}}}

    def append(path, *events):
        with open(path, 'a') as out:
            for event in events:
                out.write(json.dumps(event) + '\n')

    def total(g, source='claude', window='120'):
        return g.check('selftest')['numbers'].get(source + '_' + window)

    def ledger(g):
        return json.loads((g.directory / 'accounting.json').read_text())

    def accounting():
        g = fixture('accounting')
        path = g.transcripts / 'main.jsonl'
        e = claude('a', 100, cache_creation_input_tokens=80, cache_read_input_tokens=1000, output_tokens=10)
        append(path, e, e)
        expect(total(g) == 350)
        append(path, claude('a', 100, output_tokens=20))
        expect(total(g) == 400, 'updated messages must preserve unchanged usage fields')
        append(path, e)
        expect(total(g) == 400, 'stale updates must not decrease totals')
        restart = Guard(g.root, transcripts=g.transcripts, config={'usage_cache': None}, clock=lambda: now[0])
        expect(total(restart) == 400)
        sub = g.transcripts / 'session/subagents'
        sub.mkdir(parents=True)
        append(sub / 'agent-x.jsonl', claude('sub', 50))
        now[0] += 11
        expect(total(restart) == 450)
        foreign = g.root / 'other-project'
        foreign.mkdir()
        append(foreign / 'foreign.jsonl', claude('foreign', 500))
        expect(total(restart) == 450)
        config_path = g.root / '.claude/harness/config.json'
        config_path.write_text(json.dumps({'spend': {'claude': {'120': [1, 2]},
                                                    'usage_cache': None}}))
        configured = Guard(g.root, transcripts=g.transcripts, clock=lambda: now[0])
        expect(configured.config['claude']['120'] == [1, 2])
        expect(configured.config['claude']['600'] == [3500000, 6000000])
        config_path.write_text('{bad')
        expect(Guard(g.root).config['job_input'] == 15000000)
        config_path.write_text('{"spend": null}')
        expect(Guard(g.root).config['job_turns'] == 150)
        gitdir = g.root / '.git/worktrees/branch'
        gitdir.mkdir(parents=True)
        (gitdir / 'commondir').write_text('../..')
        worktree = g.root / 'wt'
        worktree.mkdir()
        (worktree / '.git').write_text('gitdir: ' + str(gitdir))
        previous_env = {k: os.environ.get(k) for k in ('HARNESS_SPEND_ROOT', 'CLAUDE_CONFIG_DIR')}
        try:
            os.environ['HARNESS_SPEND_ROOT'] = str(worktree)
            os.environ['CLAUDE_CONFIG_DIR'] = str(g.root / 'claude-config')
            resolved = Guard()
            expect(resolved.root == g.root)
            expect(resolved.transcripts.parent == g.root / 'claude-config/projects')
        finally:
            for key, value in previous_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def partial_rotation():
        g = fixture('partial')
        p = g.transcripts / 'main.jsonl'
        raw = json.dumps(claude('partial', 123)).encode()
        p.write_bytes(raw[:30])
        expect(total(g) == 0)
        with open(p, 'ab') as out:
            out.write(raw[30:] + b'\n{bad json}\n')
        expect(total(g) == 123)
        # Replace inode, replay old IDs, and append new IDs.
        p.rename(p.with_suffix('.old'))
        append(p, claude('partial', 123), claude('new', 77))
        expect(total(g) == 200)
        p.write_text(json.dumps(claude('last', 25)) + '\n')
        expect(total(g) == 225)
        expect(total(g) == 225)
        # Same-inode truncate/regrow beyond old offset must be detected by anchor.
        p.write_text(json.dumps(claude('regrown', 10)) + '\n' + ' ' * 600 + '\n')
        expect(total(g) == 235)

    def codex_accounting():
        g = fixture('codex')
        p = g.root / 'rollout.jsonl'
        append(p, codex(1000, 800, 10), codex(1000, 800, 10), codex(1500, 1200, 20))
        # Not registered, so cannot be discovered or counted.
        expect(total(g, 'codex') == 0)
        g.register_rollout('job', p)
        expect(total(g, 'codex') == 520)
        expect(ledger(g)['jobs']['job']['turns'] == 2)
        p2 = g.root / 'resumed.jsonl'
        append(p2, codex(1500, 1200, 20), codex(2000, 1600, 30))
        g.register_rollout('job', p2)
        expect(total(g, 'codex') == 710)
        expect(ledger(g)['jobs']['job']['input'] == 2000)
        p.write_text(json.dumps(codex(1000, 800, 10)) + '\n')
        expect(total(g, 'codex') == 710, 'replayed cumulative snapshots must not count')
        restart = Guard(g.root, transcripts=g.transcripts, config={'usage_cache': None}, clock=lambda: now[0])
        expect(total(restart, 'codex') == 710)

    def boundaries():
        # Exercise equality and either side of every aggregate threshold.
        for source in ('claude', 'codex'):
            for window, (warn, trip_at) in DEFAULTS[source].items():
                for level, expected in ((warn, 'warn'), (trip_at, 'trip')):
                    if level is None:
                        continue
                    for delta in (-1, 0, 1):
                        g = fixture('boundary-' + source + window + expected + str(delta))
                        # Isolate this window to avoid shorter-window limits masking it.
                        g.config[source] = {window: [warn, trip_at]}
                        with g._transaction() as s:
                            g._add(s, source, now[0], level + delta)
                        result = g.check('selftest')
                        want = expected if delta >= 0 else ('warn' if warn is not None and level == trip_at else 'ok')
                        expect(result['status'] == want, (source, window, level, delta, result))
                        expect(g.tripped() == (want == 'trip'))

    def expiry():
        g = fixture('expiry')
        g.record(claude('expiry', 999))
        now[0] += 119.5
        expect(total(g) == 999)
        now[0] += .5
        expect(total(g) == 0)
        expect(total(g, window='600') == 999)
        now[0] += 480
        expect(total(g, window='600') == 0)
        expect(total(g, window='3600') == 999)
        now[0] += 3000
        expect(total(g, window='3600') == 0)
        expect(not ledger(g)['buckets'])
        expect(not ledger(g)['messages'])

    def job_backstops():
        for kind in ('input', 'turns'):
            g = fixture('job-' + kind)
            g.config['codex'] = {}
            if kind == 'input':
                g.record(codex(15000000), 'codex', 'j')
                expect(g.check('selftest')['status'] == 'ok')
                g.record(codex(15000001), 'codex', 'j')
            else:
                for i in range(1, 151):
                    g.record(codex(i), 'codex', 'j')
                expect(g.check('selftest')['status'] == 'ok')
                g.record(codex(151), 'codex', 'j')
            expect(g.check('selftest')['status'] == 'trip')
            expect('job j' in json.loads(g.latch.read_text())['reason'])

    def notices():
        g = fixture('notices')
        g.record({'result_bytes': 200000})
        expect(g.check('selftest')['status'] == 'ok')
        g.record({'result_bytes': 200001})
        expect(g.check('selftest')['status'] == 'warn')
        expect(not g.tripped())
        now[0] += 120
        expect(g.check('selftest')['status'] == 'ok')
        g.record({'limit_text': 'usage limit reached'}, 'codex')
        expect(g.check('selftest')['status'] == 'warn')

    def quota():
        g = fixture('quota')
        p = g.root / 'quota_cache.json'
        g.config['usage_cache'] = str(p)
        expect(g.check('selftest')['status'] == 'ok')
        p.write_text('{bad')
        expect(g.check('selftest')['status'] == 'ok')
        p.write_text(json.dumps({'session_pct': 10, 'week_all_pct': 90, 'ts': now[0]}))
        expect(g.check('selftest')['status'] == 'ok')
        now[0] += 1
        p.write_text(json.dumps({'session_pct': 34, 'week_all_pct': 90, 'ts': now[0]}))
        expect(g.check('selftest')['status'] == 'ok')
        now[0] += 1
        p.write_text(json.dumps({'session_pct': 35, 'week_all_pct': 90, 'ts': now[0]}))
        before = p.read_bytes()
        expect('session allowance' in g.check('selftest')['reason'])
        expect(p.read_bytes() == before, 'quota cache must remain read only')
        now[0] += 3601
        expect(g.check('selftest')['status'] == 'ok', 'stale quota cannot warn')
        p.write_text(json.dumps({'session_pct': 35, 'week_all_pct': 91, 'ts': now[0]}))
        expect('cached week allowance above threshold (91%)' in g.check('selftest')['reason'])
        p.write_text(json.dumps({'session_pct': 35, 'session_reset': 'new', 'week_all_pct': 0, 'ts': now[0]}))
        expect(g.check('selftest')['status'] == 'ok')
        p.write_text('[]')
        expect(g.check('selftest')['status'] == 'ok')

    def latch_failures():
        g = fixture('latch')
        g.trip('first', {'n': 1}, 'selftest')
        g.trip('second', {'n': 2}, 'other')
        expect(json.loads(g.latch.read_text())['reason'] == 'first')
        g.latch.write_text('{broken')
        expect(g.tripped())
        (g.directory / 'accounting.json').write_text('{broken')
        expect(g.check('selftest')['status'] == 'trip')
        g.config['enabled'] = False
        expect(g.check('selftest')['status'] == 'trip')
        g.latch.unlink()
        expect(g.check('selftest')['status'] == 'ok')
        g.config['enabled'] = True
        # A corrupt ledger is moved aside and replaced, so the guard measures again (it used to stay off).
        expect('unavailable' not in g.check('selftest')['reason'])
        expect(any(p.name.startswith('accounting.json.corrupt-') for p in g.directory.iterdir()))
        g.trip('with broken accounting', {}, 'selftest')
        expect(g.tripped())
        g.resume('owner')
        expect(not g.tripped())
        expect(g.check('selftest')['status'] == 'ok')

    def resume_baseline():
        g = fixture('resume')
        g.config['claude'] = {'120': [100, 200]}
        p = g.transcripts / 'main.jsonl'
        append(p, claude('old', 200))
        expect(g.check('selftest')['status'] == 'trip')
        g.record(codex(1000), 'codex', 'j')
        g.resume('owner')
        expect(not g.tripped())
        expect(g.check('selftest')['status'] == 'ok')
        history = [json.loads(v) for v in (g.directory / 'history.jsonl').read_text().splitlines()]
        expect(history[0]['by'] == 'owner' and history[0]['latch']['reason'])
        # Replaying old IDs or old cumulative rollouts cannot reintroduce spend.
        append(p, claude('old', 200))
        expect(total(g) == 0)
        now[0] += 1
        append(p, claude('fresh', 99))
        expect(total(g) == 99)
        g.record(codex(1100), 'codex', 'j')
        expect(total(g, 'codex') == 100)
        expect(ledger(g)['jobs']['j']['input'] == 100)

    def concurrency():
        g = fixture('concurrency')
        def worker(index):
            child = Guard(g.root, transcripts=g.transcripts, config={'usage_cache': None}, clock=lambda: now[0])
            for i in range(10):
                child.record(claude('concurrent-' + str(index) + '-' + str(i), 1))
            child.trip('worker-' + str(index), {'worker': index}, 'selftest')
        ctx = multiprocessing.get_context('fork')
        workers = [ctx.Process(target=worker, args=(i,)) for i in range(6)]
        for process in workers:
            process.start()
        for process in workers:
            process.join(15)
            if process.is_alive():
                process.terminate()
                process.join()
            expect(process.exitcode == 0)
        expect(g.tripped())
        expect(json.loads(g.latch.read_text())['source'] == 'selftest')
        s = ledger(g)
        expect(sum(v.get('claude', 0) for b in s['buckets'].values() for v in b.values()) == 60)
        expect(len(s['messages']) == 60)

    def initial_tails():
        g = fixture('initial-tails')
        # Sparse old files cost no backfill and do not hide the live files.
        for i in range(177):
            p = g.transcripts / ('old-%03d.jsonl' % i)
            with open(p, 'wb') as out:
                out.truncate(12 * MAX_READ)
            os.utime(p, (now[0] - HORIZON - 1, now[0] - HORIZON - 1))
        # Several live tails exceed the former 4 MB shared budget. Each tail
        # starts inside a long line, which must be discarded through newline.
        for i in range(3):
            p = g.transcripts / ('live-%d.jsonl' % i)
            with open(p, 'wb') as out:
                out.write(b'x' * (10 * MAX_READ) + b'\n')
            append(p, claude('live-tail-' + str(i), 123))
        from unittest.mock import patch
        original_open = open
        opened = []
        def tracking_open(path, *args, **kwargs):
            if Path(path).parent == g.transcripts:
                opened.append(Path(path).name)
            return original_open(path, *args, **kwargs)
        with patch('builtins.open', tracking_open):
            expect(total(g) == 369, 'all live tails must be counted on the first call')
        expect(len(opened) == 3, 'old transcripts must not be opened')
        cursors = ledger(g)['files']
        expect(len(cursors) == 180)
        expect(all(c['offset'] == 12 * MAX_READ for p, c in cursors.items() if '/old-' in p))
        expect((g.directory / 'accounting.json').stat().st_size < 100000)

    def cursor_storage():
        g = fixture('cursor-storage')
        p = g.transcripts / 'main.jsonl'
        first = json.dumps(claude('cursor-first', 5)).encode() + b'\n'
        raw = json.dumps(claude('cursor-second', 7)).encode()
        p.write_bytes(first + raw[:40])
        expect(total(g) == 5)
        cursor = ledger(g)['files'][str(p)]
        expect(cursor['offset'] == len(first))
        expect('pending' not in cursor)
        with open(p, 'ab') as out:
            out.write(raw[40:] + b'\n')
        expect(total(g) == 12)
        with open(p, 'ab') as out:
            out.write(b'x' * (2 * MAX_READ))
        expect(total(g) == 12)
        expect(ledger(g)['files'][str(p)]['offset'] == len(first) + len(raw) + 1)
        expect((g.directory / 'accounting.json').stat().st_size < 10000)
        with open(p, 'ab') as out:
            out.write(json.dumps(claude('overlong-fragment', 1000)).encode() + b'\n')
        append(p, claude('after-overlong', 9))
        expect(total(g) == 21, 'a long-line fragment cannot count as its own event')
        expect(ledger(g)['files'][str(p)]['offset'] == p.stat().st_size)
        # A first tail consisting entirely of an incomplete long line also
        # cannot turn its newly appended suffix into a standalone event.
        q = g.transcripts / 'long-tail.jsonl'
        q.write_bytes(b'x' * (10 * MAX_READ))
        now[0] += 11
        expect(total(g) == 21)
        with open(q, 'ab') as out:
            out.write(json.dumps(claude('tail-fragment', 1000)).encode() + b'\n')
        append(q, claude('after-tail', 11))
        expect(total(g) == 21, 'oversized append may exhaust the incremental budget')
        expect(total(g) == 32, 'unchanged backlog must remain eligible on the next call')
        # Upgrade an old pending-hex cursor without losing its partial event.
        old = g.transcripts / 'legacy.jsonl'
        raw = json.dumps(claude('legacy', 13)).encode()
        old.write_bytes(raw[:30])
        st = old.stat()
        with g._transaction() as state:
            state['files'][str(old)] = {'inode': [st.st_dev, st.st_ino],
                                       'offset': 30, 'pending': raw[:30].hex(), 'anchor': raw[:30].hex()}
        with open(old, 'ab') as out:
            out.write(raw[30:] + b'\n')
        now[0] += 11
        expect(total(g) == 45)
        expect('pending' not in ledger(g)['files'][str(old)])

    def metadata_and_sync():
        from unittest.mock import patch
        g = fixture('metadata-sync')
        p = g.transcripts / 'main.jsonl'
        append(p, claude('mtime-a', 10))
        expect(total(g) == 10)
        original_open = open
        opened = []
        def tracking_open(path, *args, **kwargs):
            if Path(path) == p:
                opened.append(str(path))
            return original_open(path, *args, **kwargs)
        with patch('builtins.open', tracking_open), patch('os.fsync') as sync:
            expect(total(g) == 10)
            expect(not opened, 'unchanged transcripts must not be opened')
            expect(sync.call_count == 0, 'accounting writes must not fsync')
        old = p.stat()
        # Same size with a different mtime still requires reading the file.
        raw = p.read_bytes().replace(b'mtime-a', b'mtime-b')
        p.write_bytes(raw)
        os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns + 1000000000))
        with patch('builtins.open', tracking_open):
            expect(total(g) == 20)
            expect(len(opened) == 1)
        with patch('os.fsync', wraps=os.fsync) as sync:
            g.trip('sync test', {}, 'selftest')
            expect(sync.call_count >= 2, 'latch data and directory must fsync')
        with patch('os.fsync', wraps=os.fsync) as sync:
            g.resume('owner')
            expect(sync.call_count >= 2, 'history and latch removal must fsync')
        expect(not g.tripped())

    def default_transcripts():
        from unittest.mock import patch
        g = fixture('default-transcripts')
        with patch.dict(os.environ):
            os.environ.pop('CLAUDE_CONFIG_DIR', None)
            resolved = Guard(g.root, config={'usage_cache': None})
            slug = re.sub(r'[^a-zA-Z0-9-]', '-', str(g.root.resolve()))
            expect(resolved.transcripts == Path.home() / '.claude/projects' / slug)
            os.environ['CLAUDE_CONFIG_DIR'] = str(g.root / 'override')
            resolved = Guard(g.root, config={'usage_cache': None})
            expect(resolved.transcripts == g.root / 'override/projects' / slug)

    def bounded_warm():
        g = fixture('bounded')
        p = g.transcripts / 'main.jsonl'
        # A malformed huge line is skipped with a bounded incomplete-line buffer.
        p.write_bytes(b'x' * (6 * MAX_READ) + b'\n' + json.dumps(claude('after-huge', 1)).encode() + b'\n')
        for _ in range(9):
            g.scan()
            expect(all('pending' not in c for c in ledger(g)['files'].values()))
        expect(total(g) == 1)
        append(p, *(claude('warm-' + str(i), 1) for i in range(1000)))
        expect(total(g) == 1001)
        for i in range(199):
            append(g.transcripts / ('agent-%03d.jsonl' % i), claude('agent-' + str(i), 1))
        now[0] += 11
        expect(total(g) == 1200)
        expect(len(ledger(g)['files']) == 200)
        timings = []
        for _ in range(10):
            start = time.perf_counter()
            expect(total(g) == 1200)
            timings.append(time.perf_counter() - start)
        # Gate on the median only: a slow single call is host load or IO (UE build, rsync over 9P); a real regression
        # such as a full rescan is slow on every call.
        timings.sort()
        expect(timings[len(timings) // 2] < .020, 'warm scan/check median over 20 ms: ' + str(timings))
        metrics['warm_ms'] = timings[len(timings) // 2] * 1000
        expect(not list(g.directory.glob('.accounting.json*')), 'atomic temp files leaked')

    def waste_report():
        # owner 2026-11-30, 1.0.250 audit item 1: the week's failed, discarded, fallback and harness-bug tokens
        g = fixture('waste')
        route_dir = g.root / '.claude/harness/state/route'
        (route_dir / 'runs/r1').mkdir(parents=True)

        def attempt(run, sid, n, status, reason, fresh, cached=0, out=0, ts=None):
            return {'event': 'attempt', 'run': run, 'ts': now[0] if ts is None else ts, 'slice': sid,
                    'attempt': n, 'status': status, 'route_reason': reason,
                    'tokens': {'fresh': fresh, 'cached': cached, 'out': out}}
        append(route_dir / 'route_log.jsonl',
               attempt('r1', 's1', 1, 'retry', 'table', 100, cached=1000, out=10),    # failed: 100+10+100
               attempt('r1', 's1', 2, 'pass', 'opus_once', 50, out=5),                # discarded below: 55
               attempt('r1', 's2', 1, 'pass', 'table', 7000),                         # passing table: not waste
               attempt('r1', 's3', 1, 'pass', 'quota', 40, out=2),                    # fallback: 42
               attempt('r1', 's4', 1, 'pass', 'sonnet_once', 9000),                   # routing rule: not waste
               attempt('r1', 's5', 1, 'retry', 'quota', 300),                         # failed wins over fallback
               attempt('r1', 's6', 1, 'retry', 'table', 5000, ts=now[0] - 8 * 86400), # older than the week
               {'event': 'run_end', 'run': 'r1', 'ts': now[0]})
        append(route_dir / 'runs/r1/refusals.jsonl', {'kind': 'judge_fail', 'slice': 's1', 'attempt': 1},
               {'kind': 'discard', 'slice': 's1', 'attempt': '2'})
        bug = {'type': 'assistant', 'timestamp': now[0], 'message': {'id': 'b1', 'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': './hx harness-bug "x" --detail y'}}],
            'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 20, 'cache_read_input_tokens': 1000,
                      'output_tokens': 5}}}
        # only the filing turn counts: the filing call (135) and the call after its tool result (5) = 140; the
        # drafting call before it, the work after the next user prompt and the call older than the week do not
        prompt = {'type': 'user', 'timestamp': now[0], 'message': {'role': 'user', 'content': 'go on'}}
        result = {'type': 'user', 'timestamp': now[0], 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 't', 'content': 'filed'}]}}
        meta = dict(prompt, isMeta=True)
        append(g.transcripts / 'bug.jsonl', prompt, claude('d0', 700), bug, bug, result, meta,
               claude('b2', 3, output_tokens=2), prompt, claude('t1', 900),
               dict(claude('b-old', 999), timestamp=now[0] - 8 * 86400))
        listing = dict(bug, message=dict(bug['message'], id='l1', content=[{'type': 'tool_use', 'name': 'Bash',
                       'input': {'command': './hx harness-bug list'}}]))
        append(g.transcripts / 'listing.jsonl', listing)          # listing tickets is not filing a bug
        append(g.transcripts / 'plain.jsonl', claude('p1', 500))
        got = waste(g)
        expect(got == {'failed': 510, 'discarded': 55, 'fallback': 42, 'harness_bug': 140}, got)
        line = waste_line(g)
        expect('failed 510, discarded 55, fallback 42, harness-bug filing 140' in line and 'no cap' in line, line)
        # a filing call older than the week counts nothing
        old_bug = dict(bug, timestamp=now[0] - 8 * 86400, message=dict(bug['message'], id='ob'))
        append(g.transcripts / 'old.jsonl', prompt, old_bug)
        expect(waste(g)['harness_bug'] == 140, waste(g))
        expect(not (g.directory / 'tripped.json').exists())
        empty = fixture('waste-empty')
        expect(waste(empty) == {'failed': 0, 'discarded': 0, 'fallback': 0, 'harness_bug': 0})

    groups = [('Claude cached/updated/deduplicated/restart/project scope', accounting),
              ('weekly waste line: failed, discarded, fallback, harness-bug', waste_report),
              ('partial JSON/truncation/rotation', partial_rotation),
              ('Codex cumulative/cached/resumed/registered only', codex_accounting),
              ('all aggregate threshold boundaries', boundaries),
              ('exact window expiry and bounded retention', expiry),
              ('per-job raw input and turn backstops', job_backstops),
              ('single result and recorded limit warnings', notices),
              ('quota boundary/expiry/missing/malformed/read only', quota),
              ('durable latch/failure precedence/fail open', latch_failures),
              ('resume baseline and audit', resume_baseline),
              ('concurrent updates and first-trip wins', concurrency),
              ('initial live tails and old-file skip', initial_tails),
              ('complete-line cursors without stored partial bytes', cursor_storage),
              ('metadata-only warm scans and selective fsync', metadata_and_sync),
              ('generic transcript default and environment override', default_transcripts),
              ('bounded scan and 200-file warm calls below 20 ms', bounded_warm)]
    try:
        for label, test in groups:
            checks[0] = 0
            try:
                test()
                print('PASS ' + label + ' (%d checks)' % checks[0] +
                      ('; median %.2f ms' % metrics['warm_ms'] if test is bounded_warm else ''))
            except Exception as error:
                failures += 1
                print('FAIL ' + label + ' (%d checks): %s' % (checks[0], error))
    finally:
        shutil.rmtree(workspace)
    return int(bool(failures))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    test = commands.add_parser('selftest')
    test.add_argument('--tmp', required=True, type=Path)
    watcher = commands.add_parser('watch')
    watcher.add_argument('--lock-fd', type=int)
    watcher.add_argument('--bell-fd', type=int)
    args = parser.parse_args()
    raise SystemExit(selftest(args.tmp) if args.command == 'selftest' else watch(lock_fd=args.lock_fd, bell_fd=args.bell_fd))
