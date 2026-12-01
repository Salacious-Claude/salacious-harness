#!/usr/bin/env python3
"""Multi-model routing core (stage 1): the fixed tables, provider health, the chain walk, the attempt
protocol and the free-bucket limiter. No network and no CLI calls: a client, a shell and a diff function
are injected. Spec: .claude/harness/ROUTING.md. Tests: python3 route.py --self-test"""
import fnmatch
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PAID = ('anthropic', 'openai', 'gemini')
FREE = 'gemini_free'
MODELS = {
    'fable': ('anthropic', 'claude-fable-5-2'), 'opus': ('anthropic', 'claude-opus-5-5'),
    'sonnet': ('anthropic', 'claude-sonnet-5-5'), 'haiku': ('anthropic', 'claude-haiku-5-5'),
    'astra': ('openai', 'gpt-6.2-astra'), 'sol': ('openai', 'gpt-6.2-sol'), 'luna': ('openai', 'gpt-6-luna'),
    'hydrogen': ('gemini', 'gemini-4-hydrogen'), 'neon': ('gemini', 'gemini-4-neon'),
    'carbon': ('gemini', 'gemini-4-carbon'), 'flash_lite': (FREE, 'gemini-3.5-flash-lite'),
}
FABLE_CAP = 0.15
FREE_RPM, FREE_RPD, FREE_TPM = 10, 500, 250_000
WALK = {'anthropic': ('openai', 'gemini'), 'openai': ('anthropic', 'gemini'), 'gemini': ('anthropic', 'openai')}
CARBON = 'CARBON_SEAT'
CHEAP_ROLES = ('router', 'search', 'triage')
LANES = ('trivial', 'scoped', 'hard', 'frontier')
TAGS = ('edit', 'refactor', 'ui', 'debug', 'research', 'long_job')
HYPOTHESIS = 'State a different hypothesis in one paragraph before editing. Do not repeat the previous patch.'


def diff_file(change):
    """{'path', 'sha1', 'files', 'bytes'} of a saved diff, or None when the change has no saved file (tests, no run dir).
    Owner 2026-11-29: workers and reviewers get diffs by path and hash, not pasted inline."""
    if not isinstance(change, dict) or not change.get('path') or not change.get('sha1'):
        return None
    return {'path': change['path'], 'sha1': change['sha1'], 'files': list(change.get('files') or []),
            'bytes': len(str(change.get('text') or '').encode())}

ROUTER_DEFAULT = {'lane': 'hard', 'tag': 'edit', 'needs_plan': True, 'why': 'router default'}
LA = ZoneInfo('America/Los_Angeles')


def E(model, effort, seat=None, **extra):
    entry = {'provider': MODELS[model][0], 'model': model, 'effort': effort}
    if seat:
        entry['seat'] = seat
    entry.update(extra)
    return entry


AGENTS = {
    'router': {'chain': [E('flash_lite', 'low'), E('haiku', 'low'), E('hydrogen', 'low'), E('luna', 'low')],
               'can_edit': False, 'can_spawn': False, 'role': 'router'},
    'planner': {'chain': [E('fable', 'medium'), E('astra', 'high'), E('neon', 'high', CARBON)],
                'can_edit': False, 'can_spawn': True, 'role': 'planner'},
    'conductor': {'chain': [E('opus', 'medium'), E('sol', 'medium'), E('neon', 'high')],
                  'can_edit': True, 'can_spawn': True, 'role': 'conductor'},
    'scout_search': {'chain': [E('flash_lite', 'low'), E('haiku', 'low'), E('luna', 'low')],
                     'can_edit': False, 'can_spawn': False, 'role': 'search'},
    'scout_map': {'chain': [E('sonnet', 'medium'), E('neon', 'high'), E('sol', 'medium')],
                  'can_edit': False, 'can_spawn': False, 'role': 'map'},
    'triage': {'chain': [E('haiku', 'low'), E('hydrogen', 'low'), E('luna', 'low')],
               'can_edit': False, 'can_spawn': False, 'role': 'triage'},
}
# owner 2026-11-20 (CP177 gates b and c): the brief check and the judge-fail triage run on the free lane only.
# No paid stand-in is added: when the free lane is down, or the input looks secret, the check is skipped with a note.
FREE_ONLY = {'brief_check': [E('flash_lite', 'low')], 'fault': [E('flash_lite', 'low')],
             # token fix 1 (owner 2026-11-30, RES-36): optional pre-judge self-check of the diff (route.self_check)
             'self_check': [E('flash_lite', 'low')]}
FREE_AGENTS = ('router', 'scout_search') + tuple(FREE_ONLY)
BRIEF_FILE_CHARS, BRIEF_FILES = 4000, 8
# Preferred model by quality attempt 1, 2, 3.
WORKER_TABLE = {
    # owner 2026-11-20: "use Neon instead of Opus for the workers" (Opus cells -> Neon; Opus stays a late fallback)
    # owner 2026-11-29: "Sonnet gets one attempt at a slice. If that attempt fails review, do not retry Sonnet —
    # hand the slice to Opus 5.5 as the writer." Until 1.0.246 the edit row was sonnet, opus, sol; once Sonnet failed
    # a slice it is banned for that slice (this run and later runs, SONNET_STATE) and Opus writes (run_slice, no
    # Fallback ask). Since RES-36 no cell names Sonnet, but the edit row's small size tier (below) makes Sonnet high
    # the first writer; after its one attempt the slice goes to Neon (lead_once), not Opus.
    # owner 2026-11-30 (RES-36, final tiering): the edit row's first writer is chosen by the expected diff size
    # before the attempt (estimate_diff_lines, SIZE_TIERS below): under SONNET_MAX_LINES Sonnet high, up to
    # OPUS_HIGH_MIN_LINES Opus 5.5 medium (also when the estimate is unknown or low confidence), above it Opus high.
    # The table cell below is the default (mid tier). After any failure of that first writer the next attempt is
    # Neon, never Opus or Sonnet again (lead_once in run_slice), then Sol. Data: from Nov 23 Sol passed 31 of 136
    # Sonnet attempts (23%), 14 of the 19 under 30 lines (74%). Opus 5.5 medium as a writer is unmeasured.
    'edit': [('opus', 'medium'), ('neon', 'high'), ('sol', 'high')],
    'refactor': [('neon', 'high'), ('sol', 'high'), ('fable', 'medium')],
    'ui': [('neon', 'high'), ('sol', 'high'), ('opus', 'high')],
    'debug': [('neon', 'high', CARBON), ('sol', 'high'), ('opus', 'high')],
    'research': [('neon', 'medium'), ('sol', 'medium'), ('fable', 'medium')],
    'long_job': [('fable', 'medium'), ('fable', 'high'), ('astra', 'high')],
}
# Keyed by the author's lab, which is never in its own chain.
JUDGE = {
    'anthropic': [E('sol', 'medium'), E('neon', 'high')],
    'openai': [E('opus', 'medium'), E('neon', 'high')],
    'gemini': [E('opus', 'medium'), E('sol', 'medium')],
}
# 1.0.214: the judge when no other lab is on (a public install runs on Claude only); its verdict carries
# judge_lab 'same', so the output says the review was not cross-lab
CLAUDE_JUDGE = E('opus', 'high')


class ProviderError(Exception):
    """kind: 'rate' (short blip), 'quota' (provider exhausted), 'model_quota' (one model's bucket),
    'denied' (the CLI refused a tool and answered nothing), 'transient' (a dropped model stream: the same model runs
    once more), 'other'."""

    def __init__(self, kind, text='', until=None, info=None, claude_tokens=0):
        super().__init__('%s %s' % (kind, text))
        self.kind = kind
        self.text = text
        self.until = until   # epoch of the reset when the provider named it
        self.info = dict(info) if isinstance(info, dict) else {}
        if claude_tokens:
            self.info['claude_tokens'] = claude_tokens


class QuotaStop(Exception):
    """Every paid provider is exhausted. Carries the session report."""

    def __init__(self, report):
        super().__init__('all paid providers are exhausted')
        self.report = report


class BudgetStop(Exception):
    """bug 1.0.208 (2026-11-24, owner: "make sure that this never happends again"): two runs burnt 1.6M Claude
    tokens on one slice. A worker or planner call on Claude stops the run when recorded Claude usage plus the
    largest earlier Claude call of the same agent would pass the cap. info: agent, model, used, next, cap, others."""

    def __init__(self, info):
        message = 'Claude token cap: %(used)d used, next %(agent)s call about %(next)d, cap %(cap)d' % info
        others = info.get('others', 0)
        if others > 0:
            message += ' (other runs %d)' % others
        super().__init__(message)
        self.info = info


class PauseDeclined(Exception):
    """RES-36 item 15: the owner declined to go on after an attempt passed the token pause (or gave no answer)."""

    def __init__(self, info):
        super().__init__('token pause declined: %s tokens, pause at %s' % (info.get('tokens'), info.get('threshold')))
        self.info = info


# RES-36 item 15 (owner 2026-11-30): an attempt that passes ATTEMPT_TOKEN_PAUSE tokens (cap units: cache reads at
# 0.1, as CLAUDE_CAP) pauses the run and asks the owner instead of going on silently; ATTEMPT_TOKEN_WARN of it gives
# a warning line. Config route.attempt_token_pause / route.attempt_token_warn, env HX_ATTEMPT_TOKEN_PAUSE (0: off).
# CLAUDE_CAP stays the hard per-run Claude ceiling (owner 1.0.208): the pause comes first only when it is lower.
ATTEMPT_TOKEN_PAUSE = 300000
ATTEMPT_TOKEN_WARN = 0.8


class PauseGate:
    """Per-slice token pause. ask(info) -> {'decision': 'approve'|'decline', 'threshold': optional new limit};
    note(kind, info) gets 'warn' and 'approved'. An approval raises the slice's limit for the rest of the run
    (default: the tokens so far plus one more ATTEMPT_TOKEN_PAUSE)."""

    def __init__(self, threshold=ATTEMPT_TOKEN_PAUSE, warn=ATTEMPT_TOKEN_WARN, ask=None, note=None):
        self.base, self.warn, self._ask, self._note = int(threshold), float(warn), ask, note
        self.limits, self.warned, self.asked = {}, set(), []

    def limit(self, sid):
        return self.limits.get(sid, self.base)

    def check(self, info):
        """None to go on, else the declined info. info: slice, attempt, tokens, and what the run was doing."""
        sid, tokens = info.get('slice'), int(info.get('tokens') or 0)
        thr = self.limit(sid)
        key = (sid, info.get('attempt'), thr)
        if tokens < thr:
            if tokens >= self.warn * thr and key not in self.warned:
                self.warned.add(key)
                self._tell('warn', dict(info, threshold=thr))
            return None
        info = dict(info, threshold=thr)
        self.asked.append(info)
        ans = self._ask(info) if self._ask else {'decision': 'decline', 'why': 'no way to ask the owner'}
        ans = ans if isinstance(ans, dict) else {'decision': 'decline'}
        if ans.get('decision') != 'approve':
            return dict(info, decision='decline', why=ans.get('why') or 'declined')
        new = ans.get('threshold')
        self.limits[sid] = int(new) if isinstance(new, int) and new > tokens else tokens + self.base
        self._tell('approved', dict(info, new_threshold=self.limits[sid]))
        return None

    def _tell(self, kind, info):
        try:
            if self._note:
                self._note(kind, info)
        except Exception:   # noqa: BLE001 - a note never stops the run
            pass


CLAUDE_CAP = 300000     # Claude tokens per route run (fresh + cache creation + output in full, cache reads at 0.1); config route.claude_cap


class NoModel(Exception):
    """No entry of a chain can run now (the planner with Fable over its cap and only Anthropic up, a judge)."""


def classify_error(text):
    low = text.lower()
    if re.search(r'insufficient_quota|quota|usage limit|billing', low):
        return 'quota'
    if re.search(r'\b429\b|rate.?limit|too many requests', low):
        return 'rate'
    return 'other'


def next_la_midnight(ts, days=1):
    day = datetime.fromtimestamp(ts, LA).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day + timedelta(days=days)).timestamp()


# Gemini free-key daily requests per model (owner 2026-11-19); config gemini.daily_limits overrides.
GEMINI_RPD = {'gemini-3.5-flash-lite': FREE_RPD, 'gemini-3.8-flash': 20}


def gemini_log(path, model, limited=False, now=None, requests=1):
    """Record one Gemini free-key request ([epoch, model, limited]) made outside the router (hx explore).
    Google reports no remaining quota, so this count is the only usage source (owner 2026-11-20)."""
    import fcntl
    now = time.time() if now is None else now
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = json.load(open(path))
        except (OSError, ValueError):
            entries = []
        entries = [e for e in entries if isinstance(e, list) and len(e) == 3 and e[0] > now - 2 * 86400]
        entries += [[now, model, bool(limited)] for _ in range(max(1, int(requests or 1)))]
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(entries, f)
        os.replace(tmp, path)


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_pid(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _claude_tokens_of(err):
    info = getattr(err, 'info', None)
    raw = info.get('claude_tokens') if isinstance(info, dict) else None
    if raw is None:
        raw = getattr(err, 'claude_tokens', None)
    if _is_num(raw) and raw > 0:
        return int(raw)
    return 0


def claude_shared_used(path, run_id, used=None, now=None):
    """Record this run's Claude usage and return usage from other live runs."""
    import fcntl
    try:
        path = os.fspath(path)
    except (OSError, TypeError, ValueError):
        return 0
    now = time.time() if now is None else now
    if used is None and not os.path.exists(path):
        return 0
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(path + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with open(path) as f:
                    entries = json.load(f)
            except (OSError, ValueError):
                entries = {}
            live = {}
            if isinstance(entries, dict):
                for key, entry in entries.items():
                    if not isinstance(entry, dict):
                        continue
                    pid, ts, spent = entry.get('pid'), entry.get('ts'), entry.get('used')
                    if not (_is_pid(pid) and _is_num(ts) and _is_num(spent)):
                        continue
                    if ts < now - 6 * 3600:
                        continue
                    try:
                        os.kill(pid, 0)
                    except PermissionError:
                        pass  # The process exists but belongs to another user.
                    except (ProcessLookupError, OSError, OverflowError, TypeError, ValueError):
                        continue
                    live[key] = entry
            if used is not None:
                live[run_id] = {'pid': os.getpid(), 'used': used, 'ts': now}
                tmp = path + '.tmp'
                with open(tmp, 'w') as f:
                    json.dump(live, f)
                os.replace(tmp, path)
            return sum(entry['used'] for key, entry in live.items() if key != run_id)
    except OSError:
        return 0


def claude_shared_drop(path, run_id):
    """Remove run_id from the shared Claude usage file without touching other runs. Never raises."""
    if not path:
        return
    try:
        import fcntl
        path = os.fspath(path)
        if not os.path.exists(path):
            return
        with open(path + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with open(path) as f:
                    entries = json.load(f)
            except (OSError, ValueError):
                return
            if not isinstance(entries, dict) or run_id not in entries:
                return
            remaining = {key: entry for key, entry in entries.items() if key != run_id}
            tmp = path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(remaining, f)
            os.replace(tmp, path)
    except Exception:   # cleanup must never mask the run outcome  # noqa: BLE001
        return


def gemini_usage(state, now=None, limits=None):
    """Today's Gemini free-key requests per model: hx explore's log plus the router's free bucket (Flash-Lite).
    {'reset': LA midnight epoch, 'models': [{'model', 'used', 'limit', 'limited'}]}; limited = a 429 today."""
    now = time.time() if now is None else now
    start = next_la_midnight(now, days=0)
    limits = dict(GEMINI_RPD, **(limits or {}))
    used, limited = {m: 0 for m in limits}, {m: False for m in limits}

    def load(path):
        try:
            return json.load(open(path))
        except (OSError, ValueError):
            return None
    for e in load(os.path.join(state, 'gemini', 'usage.json')) or []:
        if isinstance(e, list) and len(e) == 3 and e[0] >= start:
            used[e[1]] = used.get(e[1], 0) + 1
            limited[e[1]] = limited.get(e[1], False) or bool(e[2])
    lite = MODELS['flash_lite'][1]
    for e in (load(os.path.join(state, 'route', 'health.json')) or {}).get('free_log') or []:
        if isinstance(e, list) and e and e[0] >= start:
            used[lite] = used.get(lite, 0) + 1
    return {'reset': next_la_midnight(now),
            'models': [dict(model=m, used=used[m], limit=limits.get(m), limited=limited[m]) for m in used]}


_SECRET = re.compile(r'(^|[^a-z0-9])(env|keys?|apikeys?|pem)([^a-z0-9]|$)|token|credential|secret')


def is_secret_path(path):
    return bool(_SECRET.search(path.lower()))


# A secret value in a file whose path looks ordinary: key blocks, vendor key shapes, bearer tokens, and a
# key/secret/token/password name set to a long value that holds a digit (a plain identifier does not count).
_SECRET_TEXT = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----'
    r'|\bAKIA[0-9A-Z]{16}\b'
    r'|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{20,}'
    r'|\bgh[pousr]_[A-Za-z0-9]{30,}'
    r'|\bAIza[0-9A-Za-z_-]{35}'
    r'|\bxox[abprs]-[A-Za-z0-9-]{10,}'
    r'|\b[Bb]earer\s+[A-Za-z0-9._~+/-]{20,}'
    r'|(?i:api[_-]?key|secret|token|passw(?:or)?d|credential)[A-Za-z_]*["\']?\s*[:=]\s*["\']?'
    r'(?=[A-Za-z0-9+/_-]*\d)[A-Za-z0-9+/_-]{16,}')


def has_secret_text(text):
    return bool(_SECRET_TEXT.search(text))


EXCERPTS_ONLY = 'Excerpts only: paths, symbols and quoted lines. No opinions, no advice.'
_OPINION = re.compile(r"\b(i think|i recommend|i suggest|i would|i'd|you should|you could|should be|recommend|"
                      r"consider|better to|in my opinion|it would be)\b", re.I)


def opines(text):
    return bool(_OPINION.search(text or ''))


def stand_in(provider, effort, role):
    """The model that stands in for a lab a chain or table cell does not name. None: no stand-in exists."""
    cheap = effort == 'low' or role in CHEAP_ROLES
    if provider == 'gemini':
        return E('hydrogen', 'low') if cheap else E('neon', effort)
    if provider == 'anthropic':
        if cheap:
            return E('haiku', 'low')
        if role == 'planner':
            return None
        return E('opus', 'high' if effort == 'high' else 'medium')
    if cheap:
        return E('luna', 'low')
    if role == 'planner':
        return E('astra', 'high')
    return E('sol', 'high' if effort == 'high' else 'medium')


def _expand(cands):
    """Drop empty stand-ins; after every Astra seat add its Sol downgrade (used only when Astra's bucket is empty)."""
    out = []
    for cand in cands:
        if cand is None:
            continue
        out.append(cand)
        if cand['model'] == 'astra':
            out.append(E('sol', cand['effort'], downgrade=True))
    return out


def agent_candidates(agent, health=None):
    spec = AGENTS[agent]
    chain = list(spec['chain'])
    have = {c['provider'] for c in chain}
    chain += [stand_in(lab, chain[0]['effort'], spec['role']) for lab in PAID if lab not in have]
    return _expand(chain)


def row_for(tag, lane):
    if tag in ('ui', 'bulk'):
        return 'ui'
    if tag in ('debug', 'research', 'long_job', 'refactor'):
        return tag
    return 'refactor' if lane in ('hard', 'frontier') else 'edit'


# No-LLM token estimate of one slice (owner 2026-11-29): one slice of 186 KB files and a 4000-char contract
# burnt about 338k Claude tokens over six turns. Turns per tag; an unknown tag counts 6.
EST_BASE = 8000
EST_TURNS = {'edit': 6, 'refactor': 8, 'ui': 6, 'debug': 8, 'research': 6, 'long_job': 10}
# token fix 2 (RES-36): a slice whose first cell is not Claude and whose raw estimate is at least this gets a size note
# (in the result and the worker payload: read ranges, smallest edit; consider a split). A flag, never a cap: 14 of
# the 32 Neon attempts over 300k tokens passed review (Nov 20-30).
SIZE_NOTE_RAW = 400000
# owner 2026-11-30 (RES-36, final tiering): the first writer of an edit-row slice by its expected diff size
# (added + deleted lines, diff headers not counted: count_diff_lines). Boundaries: 29 -> Sonnet, 30 -> Opus medium,
# 100 -> Opus medium, 101 -> Opus high. An unknown or low-confidence estimate is the mid tier, never Sonnet.
SONNET_MAX_LINES = 30          # expected lines < 30: Sonnet high
OPUS_HIGH_MIN_LINES = 100      # expected lines > 100: Opus high; 30..100: Opus medium
SIZE_TIERS = {'small': ('sonnet', 'high'), 'mid': ('opus', 'medium'), 'large': ('opus', 'high')}
# estimate_diff_lines (no model call): the heuristic is goal chars / per_goal_chars + per_extra_file for each owned
# file after the first + per_line_ref for each 'line N' or ':N' reference in the goal. Small (< 30) is trusted only
# with medium confidence: a small-edit word (replace, delete, reword, rename, comment, one row, ...), no big-change
# word (new file, implement, tests first, wire, rewrite, ...), goal <= small_goal_chars, at most small_files owned
# files, all existing. Backtest on 316 saved first attempts with a non-empty diff (Nov 20-30): every slice it called
# small was under 30 lines (18 of 18), it found 18 of the 52 that were (the rest go to Opus medium).
EST_LINES = {'per_goal_chars': 30, 'per_extra_file': 15, 'per_line_ref': 3, 'small_goal_chars': 1200,
             'small_files': 2, 'sure_goal_chars': 200}
PLAN_SIZE_KEYS = ('expected_diff_lines', 'expected_lines', 'diff_lines')
_SMALL_WORDS = re.compile(r'\b(replace|delete|remove|reword|rename|typo|comment|one row|single line|wording|bump|'
                          r'raise VERSION|correct)\b', re.I)
_BIG_WORDS = re.compile(r'\b(new (file|module|class|test file|executable)|create (the )?(new )?file|tests? first|'
                        r'add (failing |the )?tests|implement|refactor|wire|rewrite|port|kernel|pipeline|'
                        r'end-to-end)\b', re.I)
_LINE_REFS = re.compile(r'\blines? \d+|:\d+(-\d+)?\b')


def _pause_previous(previous, defects=None):
    """What the pause record keeps of the previous attempt: defects, diff file and test frame (cut)."""
    if not previous:
        return None
    return {'defects': list(previous.get('defects') or defects or [])[:6], 'diff_file': previous.get('diff_file'),
            'test_frame': str(previous.get('test_frame') or '')[:2000] or None}


def count_diff_lines(text):
    """Added plus deleted lines of a unified diff; the +++/--- file headers do not count."""
    return sum(1 for ln in str(text or '').splitlines() if ln[:1] in '+-' and not ln.startswith(('+++', '---')))


def estimate_diff_lines(item, ctx=None):
    """{'lines': int or None, 'confidence': 'high'|'medium'|'low'|'unknown', 'basis': [signals]} of a slice before
    its first attempt, from the contract and earlier attempts only; deterministic, no model call.
    ctx: {'prior_lines': actual lines of earlier attempts of the slice, 'new_files': owned files that do not exist}.
    A plan size sketch (PLAN_SIZE_KEYS) or an earlier attempt's real size gives high confidence; the larger value
    of the sketch, the earlier sizes and the heuristic is the estimate."""
    ctx = ctx if isinstance(ctx, dict) else {}
    item = item if isinstance(item, dict) else {}
    goal = str(item.get('goal') or '')
    files = item.get('files_owned') or []
    heur, basis, conf = None, [], 'unknown'
    if goal.strip() and files:
        refs = len(_LINE_REFS.findall(goal))
        heur = (len(goal) // EST_LINES['per_goal_chars'] + EST_LINES['per_extra_file'] * (len(files) - 1)
                + EST_LINES['per_line_ref'] * refs)
        basis = ['goal_chars:%d' % len(goal), 'files_owned:%d' % len(files), 'line_refs:%d' % refs]
        small, big = _SMALL_WORDS.search(goal), _BIG_WORDS.search(goal)
        new = int(ctx.get('new_files') or 0)
        basis += ['small_word:' + small.group(0).lower()] if small else []
        basis += ['big_word:' + big.group(0).lower()] if big else []
        basis += ['new_files:%d' % new] if new else []
        if heur < SONNET_MAX_LINES:
            conf = 'medium' if (small and not big and not new and len(goal) <= EST_LINES['small_goal_chars']
                                and len(files) <= EST_LINES['small_files']) else 'low'
        else:
            conf = 'medium' if len(goal) >= EST_LINES['sure_goal_chars'] else 'low'
    else:
        basis = ['no goal or no files_owned']
    sure = []
    for key in PLAN_SIZE_KEYS:
        v = item.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            sure.append(v)
            basis.append('plan:%s=%d' % (key, v))
            break
    prior = [n for n in ctx.get('prior_lines') or [] if isinstance(n, int) and not isinstance(n, bool) and n > 0]
    if prior:
        sure.append(max(prior))
        basis.append('prior_attempts:%d max %d' % (len(prior), max(prior)))
    if sure:
        return {'lines': max(sure + ([heur] if heur is not None else [])), 'confidence': 'high', 'basis': basis}
    return {'lines': heur, 'confidence': conf, 'basis': basis}


def size_tier(est):
    """'small' (< SONNET_MAX_LINES), 'mid' (30..OPUS_HIGH_MIN_LINES, and every unknown or low-confidence
    estimate) or 'large' (> OPUS_HIGH_MIN_LINES)."""
    lines = (est or {}).get('lines')
    if (est or {}).get('confidence') not in ('medium', 'high') or not isinstance(lines, int):
        return 'mid'
    if lines < SONNET_MAX_LINES:
        return 'small'
    return 'large' if lines > OPUS_HIGH_MIN_LINES else 'mid'


def estimate_accuracy(reports):
    """Estimate vs first-attempt actual diff lines over report.json dicts (old reports without the fields are
    counted in 'skipped'). Returns rows, mean absolute error, within-2x rate, the Sonnet gate's precision (share of
    slices put in the small tier that changed < SONNET_MAX_LINES lines) and recall (share of < 30-line slices put
    in the small tier), the tier confusion and the bias (mean estimate - actual)."""
    rows, skipped = [], 0
    for rep in reports or []:
        slices = rep.get('slices') if isinstance(rep, dict) else None
        for s in slices if isinstance(slices, list) else []:
            if not isinstance(s, dict):
                continue
            first = next((a for a in s.get('attempt_lines') or [] if isinstance(a, dict) and a.get('attempt') == 1
                          and isinstance(a.get('actual_lines'), int)), None)
            if 'estimate_lines' not in s or first is None:
                skipped += 1
                continue
            rows.append({'run': rep.get('run'), 'slice': s.get('slice_id') or s.get('id'),
                         'estimate': s.get('estimate_lines'), 'confidence': s.get('estimate_confidence'),
                         'tier': s.get('size_tier') or size_tier({'lines': s.get('estimate_lines'),
                                                                  'confidence': s.get('estimate_confidence')}),
                         'model': first.get('model'), 'actual': first['actual_lines']})

    def actual_tier(n):
        return 'small' if n < SONNET_MAX_LINES else 'large' if n > OPUS_HIGH_MIN_LINES else 'mid'
    num = [r for r in rows if isinstance(r['estimate'], int)]
    errs = [abs(r['estimate'] - r['actual']) for r in num]
    within = [r for r in num if r['estimate'] > 0 and 0.5 <= r['actual'] / r['estimate'] <= 2]
    small = [r for r in rows if r['tier'] == 'small']
    act_small = [r for r in rows if r['actual'] < SONNET_MAX_LINES]
    confusion = {}
    for r in rows:
        key = '%s->%s' % (r['tier'], actual_tier(r['actual']))
        confusion[key] = confusion.get(key, 0) + 1
    bias = [r['estimate'] - r['actual'] for r in num]
    return {'rows': rows, 'n': len(rows), 'skipped': skipped,
            'mae': round(sum(errs) / len(errs), 1) if errs else None,
            'within_2x': (len(within), len(num)),
            'precision': (sum(r['actual'] < SONNET_MAX_LINES for r in small), len(small)),
            'recall': (sum(r['tier'] == 'small' for r in act_small), len(act_small)),
            'confusion': confusion,
            'bias_mean': round(sum(bias) / len(bias), 1) if bias else None,
            'over': sum(b > 0 for b in bias), 'under': sum(b < 0 for b in bias)}


def accuracy_text(acc):
    """The estimate_accuracy result as plain lines for ./hx route estimates."""
    ratio = lambda p: '%d/%d' % p + (' (%d%%)' % round(100 * p[0] / p[1]) if p[1] else '')
    lines = ['%-28s %-6s %8s %-6s %-7s %6s' % ('run/slice', 'tier', 'estimate', 'conf', 'model', 'actual')]
    for r in acc['rows']:
        lines.append('%-28s %-6s %8s %-6s %-7s %6d' % ('%s/%s' % (r['run'], r['slice']), r['tier'], r['estimate'],
                                                       r['confidence'], r['model'], r['actual']))
    lines += ['slices %d (skipped, no estimate or no first diff: %d)' % (acc['n'], acc['skipped']),
              'mean absolute error %s lines; within 2x %s' % (acc['mae'], ratio(acc['within_2x'])),
              'Sonnet gate (< %d lines): precision %s, recall %s' % (SONNET_MAX_LINES, ratio(acc['precision']),
                                                                     ratio(acc['recall'])),
              'tier estimate->actual: ' + ', '.join('%s %d' % kv for kv in sorted(acc['confusion'].items())),
              'bias: mean estimate - actual %s lines; over %d, under %d' % (acc['bias_mean'], acc['over'],
                                                                           acc['under'])]
    return '\n'.join(lines)
SIZE_RULE = ('"size_note": this slice owns large files. Read only the line ranges you need (grep -n, then sed -n), '
             'and keep each reply short.')


def estimate_tokens(contract_chars, file_bytes, tag):
    """Pure estimate in cap units. raw: every turn re-reads the context in full. weighted: cache reads count 0.1
    (as Engine._cap_tokens), so the first turn counts in full and each later turn at 0.1."""
    turns = EST_TURNS.get(tag, 6)
    per_turn = EST_BASE + contract_chars // 4 + file_bytes // 4
    return {'raw': per_turn * turns, 'weighted': int(per_turn * (1 + 0.1 * (turns - 1))), 'turns': turns}


def table_cell(row, attempt, codex_first=False, skip_claude=False, no_sonnet=False, lead=None):
    """The attempt-table model. bug 1.0.207: three Sonnet attempts burnt 1.6M Claude tokens at 92%
    week while Codex was on; with codex_first a Claude cell gives way to Sol, the table choice, not a fallback.
    skip_claude (estimate_over_cap): Sol at the attempt-1 effort, then the row's non-Claude cells, padded with Sol.
    no_sonnet (owner 2026-11-29, Sonnet failed this slice): every Sonnet cell becomes Opus high."""
    cell = lead if lead and attempt == 1 else _table_cell(row, attempt, codex_first, skip_claude)
    return E('opus', 'high') if no_sonnet and cell['model'] == 'sonnet' else cell


def _table_cell(row, attempt, codex_first=False, skip_claude=False):
    cells = [E(*c) for c in WORKER_TABLE[row]]
    if skip_claude:
        sol = E('sol', cells[0]['effort'])
        cells = [sol] + [c for c in cells[1:] if c['provider'] != 'anthropic']
        cells += [sol] * (3 - len(cells))
        return cells[attempt - 1]
    if codex_first:   # the first Claude cell trades places with the first OpenAI cell after it (none: Sol)
        a = next((i for i, c in enumerate(cells) if c['provider'] == 'anthropic'), None)
        o = next((i for i, c in enumerate(cells) if c['provider'] == 'openai'), None)
        if a is not None and o is None:
            cells[a] = E('sol', cells[a]['effort'])
        elif a is not None and a < o:
            cells[a], cells[o] = E(cells[o]['model'], cells[a]['effort']), E(cells[a]['model'], cells[o]['effort'])
    return cells[attempt - 1]


def worker_candidates(tag, lane, attempt, health=None, codex_first=False, skip_claude=False, no_sonnet=False,
                      lead=None):
    """lead (RES-36 size tiers): the attempt-1 writer chosen by the expected diff size, instead of the cell."""
    row = row_for(tag, lane)
    pref = table_cell(row, attempt, codex_first, skip_claude, no_sonnet, lead)
    effort = 'high' if row == 'long_job' else pref['effort']
    cands = _expand([pref] + [stand_in(lab, effort, 'worker') for lab in WALK[pref['provider']]])
    if skip_claude:   # estimate_over_cap: no Claude stand-in
        cands = [c for c in cands if c['provider'] != 'anthropic']
    if no_sonnet:     # owner 2026-11-29: Sonnet failed this slice, it is never a candidate again
        cands = [c for c in cands if c['model'] != 'sonnet']
    return cands


# owner 2026-11-29: a Sonnet failure on a slice is kept across runs, so a new ./hx route run of the same slice
# starts on Opus. Keys: sha1 of the normalized goal text and sha1 of its first non-empty line.
SONNET_KEEP, SONNET_DAYS = 200, 14


def _slice_text(item):
    text = item.get('goal') or item.get('contract') or ''
    return text if isinstance(text, str) else json.dumps(text, sort_keys=True, default=str)


def sonnet_keys(item):
    import hashlib
    text = _slice_text(item)
    norm = ' '.join(text.lower().split())
    first = next((ln for ln in text.splitlines() if ln.strip()), '')
    sha = lambda s: hashlib.sha1(s.encode('utf-8')).hexdigest()   # noqa: E731
    return sha(norm), sha(' '.join(first.lower().split()))


def _sonnet_load(path, now):
    try:
        with open(path) as fh:
            rows = json.load(fh)
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    except Exception:  # noqa: BLE001 - a corrupt or missing file never raises
        rows = []
    cutoff = now - SONNET_DAYS * 86400
    return [r for r in rows if isinstance(r.get('time'), (int, float)) and r['time'] >= cutoff]


def sonnet_failed_before(path, item, now=None):
    """True when the state file records a Sonnet failure of this slice (same goal text or same first line)."""
    if not path:
        return False
    full, first = sonnet_keys(item)
    rows = _sonnet_load(path, now or time.time())
    return any(r.get('goal_sha') == full or (first and r.get('title_sha') == first) for r in rows)


def sonnet_record(path, item, run_id, now=None):
    if not path:
        return
    now = now or time.time()
    try:
        full, first = sonnet_keys(item)
        rows = [r for r in _sonnet_load(path, now) if r.get('goal_sha') != full]
        rows.append({'goal_sha': full, 'title_sha': first, 'slice_id': item.get('id'), 'run': run_id,
                     'time': now})
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(rows[-SONNET_KEEP:], fh, indent=1)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the record is advice; a write error never stops the slice
        pass


# owner 2026-11-29 (cross-run memory, docs/STANDING.md): tried.jsonl, one line per failed attempt {run, slice,
# attempt, writer, approach, judge, reason, diff (a path, never the diff text)}, keyed like sonnet_failed.json
# (sonnet_keys). A new run of the same slice gets the newest TRIED_CAP lines of earlier runs in the worker payload
# as "tried" with TRIED_RULE. The file keeps the newest TRIED_KEEP lines.
TRIED_CAP, TRIED_KEEP = 6, 1000
TRIED_RULE = ('"tried" lists approaches earlier runs took for this slice and why each failed (newest first). '
              'Do not repeat these approaches; read a listed diff path yourself only when you need it. A row with '
              '"rejection" carries that judge\'s defects (where, to_pass) and a compact excerpt of the rejected diff: '
              'fix exactly those defects.')


def tried_load(path, item, exclude_run=None, cap=TRIED_CAP):
    """Newest-first tried rows of this slice (same goal text or same first line), capped; [] on any error."""
    if not path:
        return []
    full, first = sonnet_keys(item)
    rows = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get('run') != exclude_run and \
                        (r.get('goal_sha') == full or (first and r.get('title_sha') == first)):
                    rows.append(r)
    except OSError:
        return []
    keep = ('run', 'attempt', 'writer', 'approach', 'judge', 'reason', 'diff')
    out, seen = [], False
    for r in list(reversed(rows))[:cap]:
        row = {k: r.get(k) for k in keep if r.get(k) is not None}
        # RES-36: the newest judge rejection rides along whole (defects, avoid, diff excerpt); older ones keep reason
        if not seen and isinstance(r.get('rejection'), dict):
            row['rejection'], seen = r['rejection'], True
        out.append(row)
    return out


def tried_record(path, item, row):
    """Append one failed-attempt line; trim to TRIED_KEEP lines. Never raises."""
    if not path:
        return
    try:
        full, first = sonnet_keys(item)
        rec = dict(row, goal_sha=full, title_sha=first, slice=item.get('id'),
                   at=time.strftime('%Y-%m-%d %H:%M:%S'))
        for k in ('approach', 'reason'):
            rec[k] = ' '.join(str(rec.get(k) or '').split())[:300]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, 'a') as fh:
            fh.write(json.dumps(rec) + '\n')
        with open(path) as fh:
            lines = fh.readlines()
        if len(lines) > TRIED_KEEP:
            tmp = path + '.tmp'
            with open(tmp, 'w') as fh:
                fh.writelines(lines[-TRIED_KEEP:])
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the record is advice; a write error never stops the slice
        pass


def _approach(result, files):
    """One line: the files the attempt changed and the first line of the worker's own summary."""
    text = str((result or {}).get('text') or '')
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), '')
    return ('files: %s; %s' % (', '.join(files) or 'none', line[:200])).rstrip('; ')


def _off_providers():
    try:
        import providers
        return set(providers.off_providers())
    except Exception:  # noqa: BLE001 - a broken switch turns nothing off
        return set()


def judge_candidates(author_provider, tag=None, lane=None, off=None):
    """The judge chain without the labs that are off (off=None: the provider switch and project labs).
    No lab left: CLAUDE_JUDGE."""
    off = _off_providers() if off is None else set(off)
    chain = list(JUDGE[author_provider])
    if author_provider == 'anthropic' and (tag == 'refactor' or lane == 'frontier'):
        chain[0] = E('astra', 'medium')
    chain = [c for c in _expand(chain) if c['provider'] not in off]
    return chain or _expand([CLAUDE_JUDGE])


PICK_MINUTES = 60
PICK_EFFORTS = ('low', 'medium', 'high')
PICK_PLANNER_MODELS = ('fable', 'sol', 'neon')


def _pick_worker_models():
    seen, out = set(), []
    for cells in WORKER_TABLE.values():
        for cell in cells:
            model = cell[0]
            if model not in seen and model in MODELS and MODELS[model][0] != FREE:
                seen.add(model)
                out.append(model)
    return out


def _pick_judge_models():
    seen, out = set(), []
    for chain in list(JUDGE.values()) + [[CLAUDE_JUDGE]]:
        for cand in chain:
            model = cand['model']
            if model not in seen and model in MODELS and MODELS[model][0] != FREE:
                seen.add(model)
                out.append(model)
    return out


def _pick_entry(entry):
    if not isinstance(entry, dict):
        return None
    model, effort = entry.get('model'), entry.get('effort')
    if model not in MODELS or MODELS[model][0] == FREE or effort not in PICK_EFFORTS:
        return None
    return E(model, effort)


def pick_options(row=None):
    """Single source of truth for per-run pick option sets and on-table defaults."""
    rows = list(WORKER_TABLE)
    sel = row if row in WORKER_TABLE else (rows[0] if row is None else None)
    efforts = list(PICK_EFFORTS)
    p0 = AGENTS['planner']['chain'][0]
    planner = {
        'models': list(PICK_PLANNER_MODELS),
        'efforts': efforts,
        'table': {'model': 'fable', 'effort': p0['effort']},
    }
    by_row = {
        r: {str(i): {'model': c[0], 'effort': c[1]} for i, c in enumerate(cells, 1)}
        for r, cells in WORKER_TABLE.items()
    }
    worker = {
        'row': sel,
        'models': _pick_worker_models(),
        'efforts': efforts,
        'attempts': by_row[sel] if sel else {},
        'by_row': by_row,
    }
    judge_by_lab = {}
    for lab in JUDGE:
        j0 = judge_candidates(lab, off=())[0]
        judge_by_lab[lab] = {'model': j0['model'], 'effort': j0['effort']}
    judge_table = dict(judge_by_lab[MODELS[WORKER_TABLE[sel][0][0]][0]]) if sel else None
    judge = {
        'models': _pick_judge_models(),
        'efforts': efforts,
        'table': judge_table,
        'by_lab': judge_by_lab,
    }
    return {
        'rows': rows,
        'row': sel,
        'efforts': efforts,
        'pick_minutes': PICK_MINUTES,
        'planner': planner,
        'worker': worker,
        'judge': judge,
    }


def pick_check(pick, now=None):
    """Validate and normalize a per-run pick payload. Returns (normalized_or_None, errors, classes).
    Strict on-table rule: model equals the step's table model and only effort may differ.
    Any off-table step requires typed == 'fallback' (exact, lowercase after strip)."""
    errors, classes = [], {}
    if not isinstance(pick, dict):
        return None, ['pick must be an object'], classes
    v = pick.get('v')
    if isinstance(v, bool) or v != 1:
        errors.append('unsupported pick version')
    at = pick.get('at')
    now_ts = time.time() if now is None else now
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at) or at < 0:
        errors.append('missing or invalid timestamp')
    elif now_ts - at > PICK_MINUTES * 60:
        errors.append('expired')
    raw_typed = pick.get('typed', '')
    if raw_typed is None:
        raw_typed = ''
    if not isinstance(raw_typed, str):
        errors.append('typed must be a string')
        typed_ok = False
    else:
        typed_ok = raw_typed.strip() == 'fallback'
    row = pick.get('row')
    valid_row = None
    if row is not None:
        if not isinstance(row, str) or row not in WORKER_TABLE:
            errors.append('unknown row: %r' % (row,))
        else:
            valid_row = row
    steps = pick.get('steps')
    if not isinstance(steps, dict):
        errors.append('steps must be an object')
        return None, errors, classes
    for key in steps:
        if key not in ('planner', 'worker', 'judge'):
            errors.append('unsupported step: %s' % key)

    def check_step(label, spec, allowed_models):
        if not isinstance(spec, dict):
            errors.append('%s must be an object' % label)
            return None
        model, effort = spec.get('model'), spec.get('effort')
        ok = True
        if not isinstance(model, str) or model not in allowed_models or model not in MODELS or MODELS[model][0] == FREE:
            errors.append('%s model %r is not allowed' % (label, model))
            ok = False
        if not isinstance(effort, str) or effort not in PICK_EFFORTS:
            errors.append('%s effort %r is not allowed' % (label, effort))
            ok = False
        return E(model, effort) if ok else None

    planner_e = None
    if steps.get('planner') is not None:
        planner_e = check_step('planner', steps['planner'], PICK_PLANNER_MODELS)
        if planner_e is not None:
            classes['planner'] = 'on_table' if planner_e['model'] == 'fable' else 'off_table'

    worker_norm = {}
    if steps.get('worker') is not None:
        w_raw = steps['worker']
        if not isinstance(w_raw, dict):
            errors.append('worker must be an object')
        else:
            worker_models = set(_pick_worker_models())
            items = [(k, s) for k, s in w_raw.items() if s is not None]
            if items and valid_row is None:
                errors.append('worker pick requires a valid row')
            for k, spec in items:
                if isinstance(k, bool) or not isinstance(k, (int, str)) or str(k) not in ('1', '2', '3'):
                    errors.append('worker attempt %r must be 1, 2, or 3' % (k,))
                    continue
                attempt = int(k)
                w_e = check_step('worker.%d' % attempt, spec, worker_models)
                if w_e is not None:
                    worker_norm[attempt] = w_e
                    if valid_row is not None:
                        tbl_model = WORKER_TABLE[valid_row][attempt - 1][0]
                        classes['worker.%d' % attempt] = 'on_table' if w_e['model'] == tbl_model else 'off_table'
                    else:
                        classes['worker.%d' % attempt] = 'off_table'

    judge_e = None
    if steps.get('judge') is not None:
        judge_e = check_step('judge', steps['judge'], set(_pick_judge_models()))
        if judge_e is not None:
            if valid_row is not None:
                author_lab = MODELS[WORKER_TABLE[valid_row][0][0]][0]
                tbl_judge = judge_candidates(author_lab, off=())[0]['model']
                classes['judge'] = 'on_table' if judge_e['model'] == tbl_judge else 'off_table'
            else:
                classes['judge'] = 'off_table'

    if planner_e is None and not worker_norm and judge_e is None and not errors:
        errors.append('pick has no steps')
    if any(cls == 'off_table' for cls in classes.values()) and not typed_ok:
        errors.append('off-table pick requires typed="fallback"')
    if errors:
        return None, errors, classes
    return {'row': valid_row, 'planner': planner_e, 'worker': worker_norm, 'judge': judge_e, 'typed': typed_ok}, [], classes


def outside_owned(files, owned):
    return [f for f in files if not any(f == o or fnmatch.fnmatch(f, o) for o in owned)]


def validate_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get('slices'), list) or not plan['slices']:
        return ['plan is not a JSON object with slices']
    errors, owner = [], {}
    if len(plan['slices']) > 8:
        errors.append('more than 8 slices (%d)' % len(plan['slices']))
    if not all(isinstance(item, dict) for item in plan['slices']):
        return errors + ['a slice is not a JSON object']
    ids = [item.get('id') for item in plan['slices']]
    for sid in sorted({i for i in ids if isinstance(i, str) and ids.count(i) > 1}):
        errors.append('duplicate slice id %s' % sid)
    for item in plan['slices']:
        if not isinstance(item.get('id'), str) or not item['id']:
            errors.append('a slice has no id')
        if not item.get('acceptance'):
            errors.append('slice %s: empty acceptance list' % item.get('id'))
        deps = item.get('depends_on') or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            errors.append('slice %s: depends_on is not a list of slice ids' % item.get('id'))
        else:
            errors.extend('slice %s depends on unknown slice %s' % (item.get('id'), d) for d in deps if d not in ids)
        files = item.get('files_owned') or []
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            errors.append('slice %s: files_owned is not a list of paths' % item.get('id'))
            continue
        for path in files:
            if path in owner:
                errors.append('slices %s and %s share file %s' % (owner[path], item.get('id'), path))
            owner[path] = item.get('id')
    return errors


def ready_slices(plan, done, running, cap=4, skip=()):
    """Slices that may start now: deps done, files disjoint from running work, at most cap workers in total.
    Ids in skip (slices that already failed) are left out and do not count toward the cap."""
    busy = {f for r in running for f in r.get('files_owned', [])}
    active = {r['id'] for r in running}
    out = []
    for item in plan['slices']:
        if len(out) + len(running) >= cap:
            break
        files = set(item.get('files_owned', []))
        if item['id'] in skip:
            continue
        if item['id'] in done or item['id'] in active or not set(item.get('depends_on', [])) <= set(done):
            continue
        if files & busy:
            continue
        out.append(item)
        busy |= files
    return out


def _json(text):
    for chunk in (text, text[text.find('{'):text.rfind('}') + 1]):
        try:
            return json.loads(chunk)
        except (ValueError, TypeError):
            pass
    return None


def parse_router(text):
    data = _json(text)
    if not isinstance(data, dict) or data.get('lane') not in LANES or data.get('tag') not in TAGS:
        return None
    return {'lane': data['lane'], 'tag': data['tag'],
            'needs_plan': data['lane'] != 'trivial' or bool(data.get('needs_plan')), 'why': str(data.get('why', ''))}


class Health:
    """Provider up/exhausted flags, the two model buckets (Fable cap, Astra), and the free-bucket limiter."""

    def __init__(self, now=time.time, has_carbon=False):
        self.now = now
        self.has_carbon = has_carbon
        self.exhausted = {}       # provider -> reset epoch, or None when the reset time is unknown
        self.models_down = set()  # model buckets that are empty (astra); the provider stays up
        self.models_marked = {}   # model -> epoch of the first mark; a later save never renews it
        self.tokens = {}          # provider -> tokens this session
        self.fable_tokens = 0
        self.free_log = []        # (epoch, input tokens) of free-bucket requests

    def mark(self, provider, until=None):
        if until is None and provider == FREE:
            until = next_la_midnight(self.now())
        self.exhausted[provider] = until

    def up(self, provider):
        if provider not in self.exhausted:
            return True
        until = self.exhausted[provider]
        if until is not None and self.now() >= until:
            del self.exhausted[provider]
            return True
        return False

    def paid_up(self):
        return [p for p in PAID if self.up(p)]

    def set_model(self, model, available):
        if available:
            self.models_down.discard(model)
            self.models_marked.pop(model, None)
        else:
            self.models_down.add(model)
            self.models_marked.setdefault(model, self.now())

    def add_tokens(self, provider, model, count):
        self.tokens[provider] = self.tokens.get(provider, 0) + count
        if model == 'fable':
            self.fable_tokens += count

    def fable_share(self):
        total = sum(self.tokens.values())
        return self.fable_tokens / total if total else 0.0

    def fable_ok(self):
        return self.fable_share() <= FABLE_CAP

    def free_requests_today(self):
        start = next_la_midnight(self.now(), days=0)
        self.free_log = [e for e in self.free_log if e[0] >= start]
        return len(self.free_log)

    def free_gate(self, input_tokens):
        """None when a free-bucket request may go now, else the reason it may not."""
        if self.free_requests_today() >= FREE_RPD:
            self.mark(FREE)
            return 'free_daily_cap'
        recent = [e for e in self.free_log if e[0] > self.now() - 60]
        if len(recent) >= FREE_RPM or sum(e[1] for e in recent) + input_tokens > FREE_TPM:
            return 'free_minute_limit'
        return None

    def to_dict(self):
        return {'exhausted': self.exhausted, 'models_down': sorted(self.models_down),
                'models_marked': dict(self.models_marked), 'tokens': self.tokens,
                'fable_tokens': self.fable_tokens, 'free_log': self.free_log, 'has_carbon': self.has_carbon}

    @classmethod
    def from_dict(cls, data, now=time.time):
        health = cls(now=now, has_carbon=data.get('has_carbon', False))
        health.exhausted = dict(data.get('exhausted', {}))
        health.models_down = set(data.get('models_down', []))
        health.models_marked = dict(data.get('models_marked', {}))
        health.tokens = dict(data.get('tokens', {}))
        health.fable_tokens = data.get('fable_tokens', 0)
        health.free_log = [tuple(e) for e in data.get('free_log', [])]
        return health


# Test frame (RES-36, owner 2026-11-30): the judge gets the whole test output. Only a log over FRAME_MAX_CHARS keeps
# its first FRAME_HEAD_CHARS and last FRAME_TAIL_CHARS verbatim, with one marker line for the middle (no model call).
# Saved route test logs Nov 20-30 (323, each already cut to its last 200 lines): median 713 chars, p90 7.9 KB, max
# 20.5 KB (oni ci-unit-tests.sh); 60000 is about 3x the largest seen and about 15k tokens, under AGY_PROMPT_MAX.
FRAME_MAX_CHARS, FRAME_HEAD_CHARS, FRAME_TAIL_CHARS = 60000, 15000, 45000


# RES-36 (owner 2026-11-30): the frame's second line names the test command the harness ran, in full. Owner
# 2026-11-30 (1.0.250 audit item 13): the command reaches Sol whole; the 4000-char cut is gone. TEST_CMD_FRAME_CHARS
# is only a safety limit (1,000,000 chars, about 250k tokens) against a runaway command: past it the first part is
# kept with one plain marker. Codex reads its prompt on standard input, so no argument limit applies to Sol.
# The report keeps the whole command (slice tests.cmd), as does the .test-N.log header.
TEST_CMD_FRAME_CHARS = 1000000


def frame_command(cmd, limit=TEST_CMD_FRAME_CHARS):
    """The command line of a test frame: 'command: <cmd>' (one line, newlines shown as \\n), whole up to the safety
    limit, then cut with one plain marker."""
    cmd = str(cmd).replace('\n', '\\n')
    if len(cmd) > limit:
        cmd = cmd[:limit] + ' [... %d more chars of the command omitted ...]' % (len(cmd) - limit)
    return 'command: ' + cmd


def judge_frame(log, limit=FRAME_MAX_CHARS, head=FRAME_HEAD_CHARS, tail=FRAME_TAIL_CHARS):
    """The whole log when it fits in limit characters; else its head and tail verbatim and one marker line for the
    middle that says only how many lines and characters were omitted (owner 2026-11-30, 1.0.250 audit item 9: the
    marker does not summarize the middle; no error, fail or warn counts)."""
    log = str(log or '')
    if len(log) <= limit:
        return log
    mid = log[head:len(log) - tail]
    lines = mid.splitlines()
    marker = '\n[... %d lines / %d chars omitted from the middle ...]\n' % (len(lines), len(mid))
    return log[:head] + marker + log[len(log) - tail:]


class Ledger:
    def __init__(self):
        self.calls, self.subs, self.verdicts, self.attempts = [], [], [], {}


RATE_PAUSE = 300        # seconds a provider is skipped after two rate errors in a row
UNVERIFIED = 'not verified: no test ran and no judge from another lab gave a verdict'
# owner 2026-11-30 (refusal notice): a judge fail must name, per defect, what is wrong, where (file:line or a test)
# and what would make it pass; one re-ask on the same judge, then a vague fail leaves the attempt unverified
JUDGE_VAGUE = 'not verified: judge vague (a fail without defect, where (file:line or test) and to_pass)'
JUDGE_SPECIFIC = ('Your fail was vague. Every defect must be an object {"defect": what is wrong, "where": the file:line '
                  'or the test it concerns, "to_pass": what change would make it pass}. Answer again in the same JSON.')
WHERE_RE = re.compile(r'[\w./-]+:\d+|test', re.I)
# fix 3 (owner 2026-11-30, 1.0.249): a judge rejection never stops the slice. The next attempt goes to the next
# model in the chain with the judge's reasons attached (previous['rejection'], REJECT_RULE). The 1.0.248
# route.judge_retries stop is removed. The size tier picks the first attempt only.
# fixes 10 and 11 (owner 2026-11-30, 1.0.249): defects that may never block. A cut-off, elided or incomplete test
# log is not a fail reason. A ceremony line (how the worker reports or replies) is not checked against the diff.
# The judge prompt says both; judge() also moves such a defect to the nits, so a judge that ignores the prompt
# cannot fail a slice on it.
CUT_LOG_RE = re.compile(r'\b(?:the |test |this )(?:test )?(?:frame|log|output)\b[^.;]{0,80}?\b(?:truncat\w*|cut[ -]off|'
                        r'is cut|was cut|elided|omitted|incomplete|ends (?:during|before|mid\w*|without)|'
                        r'does not (?:show|include|contain) (?:the |a )?(?:test )?(?:result|summary))'
                        r'|reports exit 0 and ends', re.I)
CEREMONY_RE = re.compile(r'\b(?:report|list|name|return)\w*\b[^.;]{0,60}?\b(?:with (?:their |its )?line numbers|'
                         r'in \d+ lines or fewer)|\bin \d+ lines or fewer\b|\bno report\b|\bsubmitted material\b|'
                         r'\breport the changed function', re.I)
# rubric tweak B (fix 1 audit, 1.0.249): a contract line no diff can meet is a brief fault, reported under "brief"
BRIEF_REJECT = 'contract line cannot be met as written; fix the brief, then rerun on the same model'


def nonblocking_defect(rec):
    """'cut-off log' or 'ceremony' when a judge defect record may never fail a slice (fixes 10 and 11), else None."""
    text = ' '.join(str(rec.get(k) or '') for k in ('defect', 'where'))
    if CUT_LOG_RE.search(text):
        return 'cut-off log'
    if CEREMONY_RE.search(text):
        return 'ceremony'
    return None
# rejection forwarding (RES-36): what a judge rejection hands the next attempt, size-bounded
REJECT_DEFECTS, REJECT_FIELD, REJECT_DIFF = 6, 400, 4000
REJECT_RULE = ('"rejection" is why the judge rejected an earlier attempt of this slice: each defect, where it is and '
               'what would make it pass, and a compact excerpt of the rejected diff. Fix exactly those defects; keep '
               'the parts of the rejected change the defects do not name; do not repeat what they name.')
SELF_CHECK_DIFF = 8000


def judge_defects(data):
    """(defect strings, records) of a judge fail, or None when the fail is vague: no defect, or a defect without
    defect, where (file:line or a test) and to_pass."""
    raw = [d for d in data.get('defects') or [] if (d if isinstance(d, dict) else str(d).strip())]
    recs = []
    for d in raw:
        if not isinstance(d, dict):
            return None
        rec = {k: str(d.get(k) or '').strip() for k in ('defect', 'where', 'to_pass')}
        if not all(rec.values()) or not WHERE_RE.search(rec['where']):
            return None
        recs.append(rec)
    if not recs:
        return None
    return ['%(where)s: %(defect)s (to pass: %(to_pass)s)' % r for r in recs], recs


def compact_diff(text, limit=REJECT_DIFF):
    """The file, hunk and changed lines of a unified diff (no context lines), cut to limit characters."""
    keep = [ln for ln in str(text or '').splitlines()
            if ln.startswith(('diff --git', '@@', '+', '-')) and not ln.startswith(('+++', '---'))]
    out = '\n'.join(keep)
    return out if len(out) <= limit else out[:limit] + '\n... (cut; the full diff is at diff_file)'


def rejection_summary(judge, recs, defects, diff_text, attempt=None, diff_limit=REJECT_DIFF):
    """Size-bounded record of one judge rejection: the judge, up to REJECT_DEFECTS defects (where, defect, to_pass;
    each field cut to REJECT_FIELD chars), one 'avoid' line and a compact excerpt of the rejected diff."""
    cut = lambda v: ' '.join(str(v or '').split())[:REJECT_FIELD]   # noqa: E731
    rows = [{'where': cut(r.get('where')), 'defect': cut(r.get('defect')), 'to_pass': cut(r.get('to_pass'))}
            for r in (recs or [])[:REJECT_DEFECTS] if isinstance(r, dict)]
    if not rows:
        rows = [{'where': '', 'defect': cut(d), 'to_pass': ''} for d in (defects or [])[:REJECT_DEFECTS]]
    out = {'judge': judge, 'defects': rows,
           'avoid': cut('the rejected change as it stands: ' + '; '.join(r['defect'] for r in rows)),
           'diff_excerpt': compact_diff(diff_text, diff_limit)}
    if attempt is not None:
        out['attempt'] = attempt
    return out
# bug 1.0.84: an earlier slice of a router split has no test (1.0.81 runs the run's
# test after the last slice); the judge saw test_frame null and failed it three times as unverified
TEST_DEFERRED = ('test deferred: no test ran for this slice; the run test runs after the last slice of this '
                 'split, once every slice\'s files are in place. Judge the diff against the contract alone.')
NO_CHANGE = 'no change: the attempt left the tree as it was (empty diff); edit the files_owned the goal names'


class FallbackHeld(Exception):
    """A worker or planner call would leave its first model; the owner has not approved fallbacks (owner 2026-11-20)."""

    def __init__(self, info):
        Exception.__init__(self, '%(from)s -> %(to)s (%(reason)s)' % info)
        self.info = info


class HarnessBug(Exception):
    """A gated agent had a tool or command denied by its CLI; never walk to another model."""

    def __init__(self, info):
        msg = '%s %s denied' % (info.get('agent', ''), info.get('model', ''))
        if info.get('detail'):
            msg += ': ' + str(info['detail'])
        Exception.__init__(self, msg.strip())
        self.info = info


# Agents whose fallback to another model needs the owner's approval (owner 2026-11-20, after a Neon slice
# fell through to Opus high for every attempt).
GATED_AGENTS = ('worker', 'planner')


class Engine:
    """Walks chains and the attempt table against injected dependencies.
    client(provider, model_id, effort, payload) -> {'text', 'tokens_in', 'tokens_out'}, or raises ProviderError.
    shell(cmd) -> (exit code, log). diff(slice) -> {'files': [...], 'text': unified diff}."""

    def __init__(self, client, health=None, shell=None, diff=None, sleep=time.sleep, backoff=5, private=(),
                 fallback_ok=None, off=(), codex_first=None, claude_cap=None, claude_shared=None, estimate=None,
                 sonnet_state=None, tried_state=None, on_attempt=None, picks=None,
                 pause_gate=None,
                 self_check=False):
        self.client, self.shell, self.diff, self.sleep, self.backoff = client, shell, diff, sleep, backoff
        # on_attempt(record) -> None: one call per finished worker attempt (see _emit_attempt). None: no calls.
        self.on_attempt = on_attempt
        self._sub_owner = {}    # index in ledger.subs -> slice id that run_slice added it for
        self._last_worker = None
        # owner 2026-11-29: JSON file of slices Sonnet failed (sonnet_record); None: kept for this run only
        self.sonnet_state = sonnet_state
        # owner 2026-11-29: tried.jsonl path (tried_record / tried_load); None: no cross-run memory
        self.tried_state = tried_state
        # estimate(slice_item) -> {'raw', 'weighted', 'turns'} (see estimate_tokens) or None: the no-LLM estimate
        # of one slice. None: the table as written. The Engine reads no files; the caller's callable does.
        self.estimate = estimate
        # fallback_ok() -> bool: the owner approved fallbacks for now. None: no gate (unit tests of the walk).
        self.fallback_ok = fallback_ok
        # 1.0.206 (owner 2026-11-24): providers the owner turned off by hand (./hx provider off codex|gemini) are
        # skipped with reason 'off'; the owner's switch is the fallback approval, so 'off' never holds a Fallback ask
        self.off = set(off)
        # bug 1.0.207: codex_first() -> bool: the Claude week allowance is above the spend guard line,
        # so a Claude cell of the attempt table gives way to Sol. None: the table as written (unit tests of the walk).
        self.codex_first = codex_first
        # bug 1.0.208: Claude token cap for worker and planner calls (BudgetStop). None: no cap (unit tests).
        self.claude_cap = claude_cap
        self.claude_shared = claude_shared
        self.run_id = '%d-%d' % (os.getpid(), int(time.time() * 1000))
        self.health = health or Health()
        self.private = list(private)
        self.ledger = Ledger()
        # bug 1.0.95: a worker timeout was retried on the same model three times (90 min,
        # 0 tokens); a worker model that failed once is skipped for the rest of this run
        self.worker_failed = set()
        # owner 2026-11-29: directory of per-slice worker notes files kept for the whole run (notes_file);
        # None: no notes file. The caller sets it, keeps it outside every worktree and removes it at run end.
        self.notes_dir = None
        # owner 2026-11-29/30 (refusal notice): every refusal is one record {kind, slice, attempt, defect, where,
        # to_pass}; refusal_log (a jsonl path the caller sets) gets one line each, and a REFUSAL line is printed live
        self.refusals, self.refusal_log, self.last_judge_vague = [], None, False
        self.picks = picks
        self.pick_log = {'applied': [], 'dropped': []}
        self.pause_gate = pause_gate      # RES-36 item 15: PauseGate or None (no token pause)
        # token fix 1 (RES-36): the free pre-judge self-check of the diff runs only when this is True
        self.self_check_on = bool(self_check)

    def _apply_pick(self, agent, step, cand, **extra):
        rec = {'step': step, 'agent': agent, 'model': cand['model'], 'effort': cand['effort']}
        rec.update(extra)
        self.pick_log['applied'].append(rec)

    def _drop_pick(self, agent, step, cand, detail, **extra):
        self.ledger.subs.append({'agent': agent, 'reason': 'pick_dropped', 'detail': detail,
                                 'model': cand['model'], 'effort': cand['effort']})
        rec = {'step': step, 'agent': agent, 'model': cand['model'], 'effort': cand['effort'], 'reason': detail}
        rec.update(extra)
        self.pick_log['dropped'].append(rec)

    def _record_pick_skip(self, agent, step, cand, subs_before, **extra):
        why = next((s.get('reason') for s in self.ledger.subs[subs_before:] if s.get('from') == cand['model']),
                   'skipped')
        rec = {'step': step, 'agent': agent, 'model': cand['model'], 'effort': cand['effort'], 'reason': why}
        rec.update(extra)
        self.pick_log['dropped'].append(rec)

    def refuse(self, kind, sid, attempt, defect, where, to_pass, by=None):
        rec = {'kind': kind, 'slice': sid, 'attempt': attempt, 'defect': str(defect)[:600],
               'where': str(where)[:300], 'to_pass': str(to_pass)[:600], 'by': by,
               'at': time.strftime('%Y-%m-%d %H:%M:%S')}
        self.refusals.append(rec)
        sys.stderr.write('route: REFUSAL %s slice %s attempt %s: %s | where: %s | to pass: %s\n'
                         % (kind, sid, attempt, rec['defect'], rec['where'], rec['to_pass']))
        if self.refusal_log:
            try:
                with open(self.refusal_log, 'a') as fh:
                    fh.write(json.dumps(rec) + '\n')
            except OSError:
                pass
        return rec

    def notes_file(self, sid):
        """Path of slice sid's notes file under notes_dir, created empty if missing, or None."""
        if not self.notes_dir or not sid:
            return None
        path = os.path.join(self.notes_dir, re.sub(r'[^\w.-]', '_', str(sid)), 'notes.md')
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, 'a').close()
        except OSError:
            return None
        return path

    # ---- one call: walk the candidates ----

    def _blocked(self, cand, tokens, secret, agent=None, replan=False):
        health = self.health
        if cand['provider'] in self.off:
            return 'off'
        if agent == 'worker' and cand['model'] in self.worker_failed:
            return cand['model'] + '_failed'
        if cand['provider'] == FREE:
            if secret:
                return secret
            return health.free_gate(tokens) if health.up(FREE) else 'quota'
        if not health.up(cand['provider']):
            return 'quota'
        # A replan after our own check rejected the plan reruns on the same model (owner rule: the fault is ours);
        # the planner's own first plan is all the run has spent, so its share is 100% (bug 1.0.171
        # 2026-11-24: a replan stopped as needs_fallback_approval fable_cap and no model ran).
        if cand['model'] == 'fable' and not health.fable_ok() and not (replan and agent == 'planner'):
            return 'fable_cap'
        if cand['model'] in health.models_down:
            return cand['model'] + '_unavailable'
        if cand.get('_pick') and self.claude_cap and agent in GATED_AGENTS and cand['provider'] == 'anthropic':
            try:
                self._claude_budget(agent, cand)
            except BudgetStop:
                return 'claude_cap'
        return None

    @staticmethod
    def _cap_tokens(call):
        """A ledger call's tokens as they count toward the Claude cap: cache reads at 0.1 (owner 2026-11-29)."""
        return int(round((call.get('tokens') or 0) - 0.9 * (call.get('cached') or 0)))

    def _claude_budget(self, agent, cand):
        """Raise BudgetStop when a worker or planner call on Claude would pass the Claude cap. The next call
        is estimated by the largest earlier Claude call of the same agent: one project's runs grew 342k, 395k, 433k."""
        if not self.claude_cap or agent not in GATED_AGENTS or MODELS[cand['model']][0] != 'anthropic':
            return
        calls = [c for c in self.ledger.calls if c.get('provider') == 'anthropic']
        used = sum(self._cap_tokens(c) for c in calls)
        nxt = max([self._cap_tokens(c) for c in calls if c.get('agent') == agent] or [0])
        others = claude_shared_used(self.claude_shared, self.run_id) if self.claude_shared else 0
        if used + others >= self.claude_cap or used + others + nxt > self.claude_cap:
            raise BudgetStop({'agent': agent, 'model': cand['model'], 'used': used, 'next': nxt,
                              'cap': self.claude_cap, 'others': others})
        return self.claude_cap - used - others

    def _record_claude_shared(self, provider):
        if self.claude_shared and provider == 'anthropic':
            total = sum(self._cap_tokens(c) for c in self.ledger.calls if c.get('provider') == 'anthropic')
            claude_shared_used(self.claude_shared, self.run_id, used=total)

    def _claude_payload(self, cand, payload):
        left = self._claude_budget(payload.get('agent'), cand)
        if left is None:
            return payload
        base = sum(self._cap_tokens(c) for c in self.ledger.calls if c.get('provider') == 'anthropic')
        return dict(payload, claude_left=left, claude_cap=int(self.claude_cap), claude_base=base,
                    claude_shared_path=os.fspath(self.claude_shared) if self.claude_shared else None,
                    claude_run_id=self.run_id)

    def _record_partial_claude(self, cand, payload, err):
        if cand['provider'] != 'anthropic' or getattr(err, '_claude_recorded', False):
            return 0
        tokens = _claude_tokens_of(err)
        if tokens <= 0:
            return 0
        self.ledger.calls.append({'agent': payload.get('agent'), 'provider': 'anthropic',
                                  'model': cand['model'], 'effort': cand['effort'],
                                  'tokens': tokens, 'fresh': 0, 'cached': 0, 'out': 0,
                                  'error': str(err)[:500]})
        self.health.add_tokens('anthropic', cand['model'], tokens)
        err._claude_recorded = True
        self._record_claude_shared('anthropic')
        return tokens

    def _try(self, cand, payload):
        for tries in (0, 1, 2):
            call_payload = self._claude_payload(cand, payload)
            try:
                return self.client(cand['provider'], MODELS[cand['model']][1], cand['effort'], call_payload), None
            except (BudgetStop, PauseDeclined) as stop:
                self._record_partial_claude(cand, payload, stop)
                raise
            except ProviderError as err:
                if err.kind == 'rate' and tries == 0:
                    self._record_partial_claude(cand, payload, err)
                    self.sleep(self.backoff)   # one short rate limit: same model once more, no lab switch
                    continue
                if err.kind == 'transient' and tries < 2:
                    # bug 1.0.129: a dropped model stream is the provider's fault, not the
                    # model's: the same model runs again, never a fallback. bug 1.0.210:
                    # four EOFs in a row with no pause; now two reruns after a backoff (30 s, 60 s at backoff 5),
                    # each with its time, so an upstream outage can be told from a request-size problem.
                    wait = self.backoff * 6 * (tries + 1)
                    partial = _claude_tokens_of(err) if cand['provider'] == 'anthropic' else 0
                    tokens = partial or (getattr(err, 'tokens_in', 0) + getattr(err, 'tokens_out', 0))
                    self.ledger.calls.append({'agent': payload.get('agent'), 'provider': cand['provider'],
                                              'model': cand['model'], 'effort': cand['effort'],
                                              'tokens': tokens,
                                              'fresh': 0, 'cached': 0, 'out': getattr(err, 'tokens_out', 0),
                                              'at': round(self.health.now()), 'stream_eof': True,
                                              'error': ('rerun on the same model (%d of 2, after %d s): %s'
                                                        % (tries + 1, wait, err.text))[:500]})
                    if partial > 0:
                        self.health.add_tokens('anthropic', cand['model'], partial)
                        err._claude_recorded = True
                    self._record_claude_shared(cand['provider'])
                    self.sleep(wait)
                    continue
                if err.kind in ('rate', 'quota'):
                    self._record_partial_claude(cand, payload, err)
                    # A second rate error is a pause, not an empty allowance: the provider comes back in the run.
                    self.health.mark(cand['provider'],
                                     err.until if err.kind == 'quota' else self.health.now() + RATE_PAUSE)
                    return None, 'quota'
                if err.kind == 'denied':
                    self._record_partial_claude(cand, payload, err)
                    self._denied_text = str(err.text or '')[:300]   # which tool: kept in the report
                    return None, 'denied'   # a tool was refused: skip this candidate, the provider stays up
                if err.kind == 'runner':     # the call never reached the model: a harness bug, never an attempt
                    self._record_partial_claude(cand, payload, err)
                    self._denied_text = str(err.text or '')[:500]
                    return None, 'runner'
                if err.kind == 'model_quota':
                    self._record_partial_claude(cand, payload, err)
                    self.health.set_model(cand['model'], False)
                    return None, cand['model'] + '_unavailable'
                # bug 1.0.84: the report said only 'other timeout after 1800 s'
                err.provider, err.model = cand['provider'], cand['model']
                err.args = ('%s %s (%s %s)' % (err.kind, err.text, cand['provider'], cand['model']),)
                self._record_partial_claude(cand, payload, err)
                raise
        return None, 'quota'

    def _try_free_chain(self, cand, payload, more):
        """Bug CP286: the gemini CLI's 'Incomplete JSON segment at the end' (kind 'other') on the free
        router call stopped two whole route runs before any slice. A free-lane call with later candidates in its
        chain is tried once more, then skipped to the next candidate; a last candidate still raises."""
        for tries in (0, 1):
            try:
                return self._try(cand, payload)
            except ProviderError as err:
                if cand['provider'] != FREE or not more or err.kind not in ('other', 'transient'):
                    raise
                if tries:
                    self.ledger.calls.append({'agent': payload.get('agent'), 'provider': cand['provider'],
                                              'model': cand['model'], 'effort': cand['effort'], 'tokens': 0,
                                              'fresh': 0, 'cached': 0, 'out': 0,
                                              'error': ('free lane error twice, next candidate: %s'
                                                        % (err.text or err.kind))[:500]})
        return None, 'free_error'

    def call(self, agent, cands, payload, secret=None, primary=None):
        replan = bool(payload.get('rejected')) if isinstance(payload, dict) else False
        """Call the first candidate that is live. Returns (candidate with its index 'i', result).
        primary: the models a gated agent may use without the owner's approval (default: the first candidate's)."""
        if agent == 'worker':
            self._last_worker = None
        if not self.health.paid_up():
            raise QuotaStop(self.report())
        payload = dict(payload, agent=agent)
        tokens = len(json.dumps(payload, default=str)) // 4
        skipped = []
        for index, cand in enumerate(cands):
            if cand.get('seat') == CARBON and self.health.has_carbon:
                cand = E('carbon', 'high')
            reason = self._blocked(cand, tokens, secret, agent, replan)
            if reason is None and agent in GATED_AGENTS and self.fallback_ok is not None:
                allowed = set(primary or ()) or {cands[0]['model'], 'carbon' if cands[0].get('seat') == CARBON else ''}
                if cand['model'] not in allowed and self.fallback_ok() is False:
                    capped = [s for s in skipped if s[1] != 'off']   # an owner-off model between hides no cap
                    last_model = capped[-1][0]['model'] if capped else ''
                    if capped and capped[-1][1] in ('quota', 'fable_cap', last_model + '_unavailable',
                                                    last_model + '_failed'):
                        last = capped[-1]
                        if agent == 'worker':
                            self._last_worker = self._last_worker or cand
                        raise FallbackHeld({'agent': agent, 'from': last[0]['model'], 'to': cand['model'],
                                            'effort': cand['effort'], 'reason': last[1],
                                            'detail': last[0].get('denied', ''), 'cap': True})
            result = None
            if reason is None:
                if agent == 'worker':
                    self._last_worker = cand
                result, reason = self._try_free_chain(cand, payload, index < len(cands) - 1)
                if reason == 'runner':
                    raise HarnessBug({'agent': agent, 'model': cand['model'], 'detail': self._denied_text})
                if reason == 'denied':
                    cand = dict(cand, denied=getattr(self, '_denied_text', ''))
                    if agent in GATED_AGENTS and self.fallback_ok is not None:
                        raise HarnessBug({'agent': agent, 'model': cand['model'], 'detail': cand['denied']})
            if result is None:
                skipped.append((cand, reason))
                continue
            used = result.get('tokens_in', 0) + result.get('tokens_out', 0)
            cached = min(result.get('tokens_cached', 0), result.get('tokens_in', 0))
            self.health.add_tokens(cand['provider'], cand['model'], used)
            if cand['provider'] == FREE:
                self.health.free_log.append((self.health.now(), tokens))
            self.ledger.calls.append({'agent': agent, 'provider': cand['provider'], 'model': cand['model'],
                                      'effort': cand['effort'], 'tokens': used,
                                      'fresh': result.get('tokens_in', 0) - cached, 'cached': cached,
                                      'out': result.get('tokens_out', 0)})
            if isinstance(result.get('turns'), int):     # owner 2026-11-29: measure turns x context
                self.ledger.calls[-1]['turns'] = result['turns']
            self._record_claude_shared(cand['provider'])
            for old, why in skipped:
                if old.get('downgrade'):
                    continue
                if why == 'astra_unavailable' and cand.get('downgrade'):
                    why = 'astra_downgrade'
                sub = {'agent': agent, 'from': old['model'], 'to': cand['model'], 'reason': why}
                if why == 'denied' and old.get('denied'):
                    sub['detail'] = old['denied']
                self.ledger.subs.append(sub)
            used_cand = {k: v for k, v in cand.items() if k != '_pick'}
            used_cand['i'] = index
            return used_cand, result
        if not self.health.paid_up():
            raise QuotaStop(self.report())
        raise NoModel('%s: %s' % (agent, ', '.join('%s %s' % (c['model'], r) for c, r in skipped)))

    def call_agent(self, agent, payload):
        return self.call(agent, agent_candidates(agent), payload)

    # ---- agents ----

    def route(self, request, fingerprint):
        cands = agent_candidates('router')
        payload = {'request': request, 'fingerprint': fingerprint}
        secret = 'secret_text' if has_secret_text(request) else None   # a secret request never reaches the free lane
        try:
            used, result = self.call('router', cands, payload, secret=secret)
            decision = parse_router(result['text'])
            if decision is None and cands[used['i'] + 1:]:   # bad JSON: walk the chain once more
                _, result = self.call('router', cands[used['i'] + 1:], payload, secret=secret)
                decision = parse_router(result['text'])
        except NoModel:
            decision = None
        return decision or dict(ROUTER_DEFAULT)

    def plan(self, request, context=None, check=None, rejected=None):
        """Returns (plan, errors). Errors left after the two retries: stop and show the user the plan.
        CHECK(plan) -> [error] adds the caller's own checks, which are re-asked like validate_plan's
        (a bug: a /tmp path in the planner's acceptance stopped the run as a brief defect).
        REJECTED: the faults of a previous plan (a failed brief check), sent with the first call so it is a replan
        (a bug: an owned file missing from files_owned)."""
        cands = agent_candidates('planner')
        payload = {'request': request, 'context': context}
        if rejected:
            payload['rejected'] = list(rejected)
        primary, pick_cand = None, None
        pp = _pick_entry((self.picks or {}).get('planner')) if isinstance(self.picks, dict) else None
        if pp is not None:
            base = {cands[0]['model'], 'carbon' if cands[0].get('seat') == CARBON else ''}
            primary = base | {pp['model']}
            pick_cand = dict(pp, _pick=True)
            cands = [pick_cand] + cands
        subs_before = len(self.ledger.subs)
        used, result = self.call('planner', cands, payload, primary=primary)
        if pick_cand is not None:
            if used['i'] == 0:
                self._apply_pick('planner', 'planner', pick_cand)
            else:
                self._record_pick_skip('planner', 'planner', pick_cand, subs_before)

        def errors_of(p):
            found = validate_plan(p)
            return found or (check(p) if check and isinstance(p, dict) else [])
        plan = _json(result['text'])
        errors = errors_of(plan)
        retries = [cands[used['i']:], [dict(c, effort='high') for c in cands[used['i'] + 1:]]]
        for step, rest in enumerate(retries):
            if not errors or not rest:
                break
            try:
                again, result = self.call('planner', rest, dict(payload, rejected=errors), primary=primary)
            except NoModel:
                break
            if step == 0:   # the next retry starts after the model that just answered
                retries[1] = [dict(c, effort='high') for c in rest[again['i'] + 1:]]
            plan = _json(result['text'])
            errors = errors_of(plan)
        return plan, errors

    def start(self, request, fingerprint, plan=True):
        decision = self.route(request, fingerprint)
        if not (plan and decision['needs_plan']):
            return decision, None
        made, errors = self.plan(request)
        return decision, {'plan': made, 'errors': errors}

    def scout_search(self, query, excerpts, direct=False):
        """excerpts: [{'path', 'text'}] already found with ripgrep/glob/list. direct: they answer the query."""
        lines = sum(e['text'].count('\n') + 1 for e in excerpts)
        if direct and lines < 80:
            return {'excerpts': excerpts, 'model': None, 'text': None}
        secret = None
        for item in excerpts:
            if is_secret_path(item['path']):
                secret = 'secret_path'
            elif any(fnmatch.fnmatch(item['path'], g) for g in self.private):
                secret = secret or 'private_path'
            elif has_secret_text(item['text']):
                secret = secret or 'secret_text'
        payload = {'query': query, 'excerpts': excerpts}
        used, result = self.call('scout_search', agent_candidates('scout_search'), payload, secret=secret)
        text = result['text']
        if opines(text):   # discard and re-ask once on that same model
            try:
                _, result = self.call('scout_search', [used], dict(payload, instruction=EXCERPTS_ONLY), secret=secret)
                text = None if opines(result['text']) else result['text']
            except NoModel:
                text = None
        return {'excerpts': excerpts, 'model': used['model'], 'text': text}

    def _secret(self, items):
        for item in items:
            if is_secret_path(item['path']):
                return 'secret_path'
            if any(fnmatch.fnmatch(item['path'], g) for g in self.private):
                return 'private_path'
            if has_secret_text(item.get('text') or ''):
                return 'secret_text'
        return None

    def _free_only(self, agent, payload, secret):
        """One call on the free lane only. Returns (answer dict, None) or (None, why it was skipped).
        A provider error (e.g. the CLI's 'Incomplete JSON segment') is retried once, then the check is skipped
        with a note like a down free lane: a broken optional gate never stops the run, and no paid lab stands in."""
        for tries in (0, 1):
            try:
                _, result = self.call(agent, _expand(list(FREE_ONLY[agent])), payload, secret=secret)
                break
            except NoModel as err:
                return None, 'skipped: free lane unavailable (%s)' % str(err).split(': ', 1)[-1]
            except ProviderError as err:
                if tries:
                    return None, 'skipped: free lane error twice (%s)' % str(err.text or err.kind)[:200]
        data = _json(result['text'])
        if not isinstance(data, dict):
            return None, 'skipped: the free lane gave no JSON answer'
        return data, None

    def check_brief(self, item, invariants, non_goals, files, run_only=()):
        """Brief gate (b): the slice contract and the owned files' text, before any worker. Returns (problems, note).
        run_only: existing unowned files the brief names (the worker may run or read them, not edit them)."""
        payload = {'contract': item, 'invariants': list(invariants), 'non_goals': list(non_goals), 'files': files,
                   'run_only': list(run_only)}
        data, note = self._free_only('brief_check', payload, self._secret(files))
        if data is None:
            return [], 'brief check ' + note
        problems = [str(p) for p in data.get('problems') or [] if str(p).strip()]
        return ([] if data.get('ok') is True else problems), None

    def self_check(self, item, change):
        """Token fix 1 (RES-36): free-lane check of the diff against each goal and acceptance line before the paid
        judge. Returns (problems, note); a down or broken free lane returns ([], note) and never stops the slice."""
        diff = str(change.get('text') or '')
        payload = {'contract': item, 'diff': diff[:SELF_CHECK_DIFF], 'cut': len(diff) > SELF_CHECK_DIFF}
        data, note = self._free_only('self_check', payload, self._secret(
            [{'path': f, 'text': ''} for f in change.get('files') or []] + [{'path': 'diff', 'text': diff}]))
        if data is None:
            return [], 'self-check ' + note
        problems = [str(p) for p in data.get('unmet') or [] if str(p).strip()][:REJECT_DEFECTS]
        return ([] if data.get('ok') is True else problems), None

    def fault(self, item, defects, change, frame):
        """Gate (c): after a judge fail, is the brief or the model at fault? Returns ('brief'|'model', why)."""
        diff = str(change.get('text') or '')
        payload = {'contract': item, 'defects': list(defects), 'diff': diff[:8000], 'test_frame': frame}
        data, note = self._free_only('fault', payload, self._secret(
            [{'path': f, 'text': ''} for f in change.get('files') or []] + [{'path': 'diff', 'text': diff}]))
        if data is None or data.get('fault') != 'brief':
            return 'model', (note or str((data or {}).get('why') or ''))
        # A brief verdict stops the run with no fallback, so it must quote the frame or the diff
        # (a bug: 'DINOv3ViTModel does not exist' from a log that showed only 'Ran 0 tests').
        evidence = ' '.join(str(data.get('evidence') or '').split())
        seen = ' '.join(('%s\n%s' % (frame or '', diff)).split())
        if len(evidence) < 8 or evidence not in seen:
            return 'model', 'brief fault not shown by the test frame or diff: ' + str(data.get('why') or '')
        return 'brief', str(data.get('why') or 'the brief cannot be met as written') + ' (evidence: %s)' % evidence[:200]

    def triage(self, code, log, cmd=None):
        # bug (RES-36, owner 2026-11-30): the frame was the first 2000 chars of the last 200 lines, so a long build
        # lost its test summary; now the whole output (judge_frame: head and tail kept when it is very long)
        tail = judge_frame(log)
        # The frame always names the exit code: a silent passing test once gave the judge an empty frame.
        head = 'exit %d%s\n' % (code, '' if tail.strip() else ' (no output)')
        if cmd:      # RES-36: the judge sees which command produced the output; the exit line stays first
            head += frame_command(cmd) + '\n'
        if code == 0:        # the exit code decides a pass; a model only classifies a failure
            return {'status': 'pass', 'frame': head + tail}
        data = None
        try:
            _, result = self.call_agent('triage', {'exit_code': code, 'log': tail})
            data = _json(result['text'])
        except NoModel:
            pass
        if not isinstance(data, dict) or data.get('status') not in ('pass', 'fail', 'flaky'):
            data = {'status': 'pass' if code == 0 else 'fail', 'frame': tail}
        if data['status'] == 'pass' and code != 0:
            data['status'] = 'fail'
        data['frame'] = head + str(data.get('frame') or '')
        return data

    def judge(self, author_provider, item, lane, diff_text, frame, diff_ref=None):
        """Returns (verdict, defects, judge model). The author's lab is never called. Nits go to self.last_nits.
        DIFF_REF (owner 2026-11-29, token efficiency): the change dict with the saved diff's 'path' and 'sha1'; the
        judge then gets the path and hash and reads the diff itself, never the text inline."""
        self.last_nits, self.last_judge_lab, self.last_judge_vague, self.last_defect_recs = [], None, False, []
        self.last_judge_brief = []
        payload = {'contract': item, 'diff': diff_text, 'test_frame': frame}
        ref = diff_file(diff_ref)
        if ref:
            payload = {'contract': item, 'diff_file': ref, 'test_frame': frame}
        cands = judge_candidates(author_provider, item.get('tag'), lane, self.off)
        pick_cand = None
        jp = _pick_entry((self.picks or {}).get('judge')) if isinstance(self.picks, dict) else None
        if jp is not None:
            if jp['provider'] == author_provider:
                self._drop_pick('judge', 'judge', jp, 'same_lab_judge',
                                slice=item.get('id'), author_provider=author_provider)
            else:
                pick_cand = dict(jp, _pick=True)
                cands = [pick_cand] + cands
        subs_before = len(self.ledger.subs)
        try:
            used, result = self.call('judge', cands, payload)
        except (NoModel, QuotaStop, ProviderError):
            return 'unverified', [], None
        if pick_cand is not None:
            if used['i'] == 0:
                self._apply_pick('judge', 'judge', pick_cand, slice=item.get('id'))
            else:
                self._record_pick_skip('judge', 'judge', pick_cand, subs_before, slice=item.get('id'))
        if used.get('provider') == author_provider:
            self.last_judge_lab = 'same'
        data = _json(result['text'])
        if not isinstance(data, dict) or data.get('verdict') not in ('pass', 'fail'):
            return 'unverified', [], used['model']
        # bug 1.0.207: the judge failed three correct attempts on nits (a non-breaking-space split,
        # an unasked guard edge case, a signature the contract does not pin); only a blocking defect fails a slice,
        # a fail with nits alone is a pass and the nits go to the merge note
        self.last_nits = [str(n) for n in (data.get('nits') or []) if str(n).strip()][:12]
        # rubric tweak B (fix 1 audit, 1.0.249): contract lines the judge says no diff can meet
        brief = [' '.join(str(b).split())[:400] for b in (data.get('brief') or [])
                 if isinstance(data.get('brief'), list) and str(b).strip()][:5]
        if data['verdict'] == 'pass' or (not any(str(d).strip() for d in data.get('defects') or [])
                                         and self.last_nits and not brief):
            self.last_nits += ['brief: ' + b for b in brief]
            return 'pass', [], used['model']
        if brief and not any(str(d).strip() for d in data.get('defects') or []):
            return self._brief_fail(brief, [], [], used['model'])
        # owner 2026-11-30 (refusal notice): a fail names defect, where (file:line or test) and to_pass for each
        # defect; a vague fail is re-asked once on the same judge, and a vague answer then leaves it unverified
        parsed = judge_defects(data)
        if parsed is None and brief:
            return self._brief_fail(brief, [], [], used['model'])
        if parsed is None:
            try:
                _, again = self.call('judge', [used], dict(payload, instruction=JUDGE_SPECIFIC))
                data = _json(again['text'])
            except (NoModel, QuotaStop, ProviderError):
                data = None
            if not isinstance(data, dict) or data.get('verdict') not in ('pass', 'fail'):
                data = {'verdict': 'fail'}
            if data['verdict'] == 'pass':
                return 'pass', [], used['model']
            parsed = judge_defects(data)
            if parsed is None:
                self.last_judge_vague = True
                return 'unverified', [JUDGE_VAGUE], used['model']
        # fixes 10 and 11 (1.0.249): a cut-off log or a ceremony line never blocks; such a defect becomes a nit
        defects, recs = [], []
        for text, rec in zip(*parsed):
            why = nonblocking_defect(rec)
            if why:
                self.last_nits.append('not blocking (%s): %s' % (why, text))
            else:
                defects.append(text)
                recs.append(rec)
        if brief:
            return self._brief_fail(brief, defects, recs, used['model'])
        if not defects:
            return 'pass', [], used['model']
        self.last_defect_recs = recs
        return 'fail', defects, used['model']

    def _brief_fail(self, brief, defects, recs, model):
        """Rubric tweak B: a judge fail that names contract lines no diff can meet. run_slice stops the slice as
        brief_defect (the conductor fixes the brief and reruns on the same model); no other model is tried."""
        self.last_judge_brief = list(brief)
        brecs = [{'defect': b, 'where': 'slice contract (brief)', 'to_pass': BRIEF_REJECT} for b in brief]
        self.last_defect_recs = list(recs) + brecs
        return 'fail', list(defects) + ['brief: ' + b for b in brief], model

    # ---- one slice through the attempt table ----

    def _default_writer(self, cands):
        if not cands:
            return None
        cand = cands[0]
        return E('carbon', 'high') if cand.get('seat') == CARBON and self.health.has_carbon else cand

    def _route_reason(self, sid, subs0):
        """The reason of the last ledger sub that belongs to slice sid, else 'table'. Subs carry no slice id, so the
        subs added since this run_slice began (index subs0) are claimed for sid; earlier claims keep their slice."""
        owner = getattr(self, '_sub_owner', None)
        if owner is None:
            owner = self._sub_owner = {}
        for i in range(subs0, len(self.ledger.subs)):
            owner.setdefault(i, sid)
        reason = 'table'
        for i, sub in enumerate(self.ledger.subs):
            if isinstance(sub, dict) and sub.get('slice', sub.get('slice_id', owner.get(i))) == sid and sub.get('reason'):
                reason = sub['reason']
        return reason

    def _emit_attempt(self, st, result=None):
        """Hand one record of a finished worker attempt to self.on_attempt; returns result unchanged.
        st: the attempt's start marks (calls, subs, time) and per-attempt writer/test/verdict/defects. Never raises."""
        if st.get('emitted'):
            return result
        st['emitted'] = True
        if self.on_attempt is None:
            return result
        try:
            sid, attempt = st['sid'], st['attempt']
            tokens = {'fresh': 0, 'cached': 0, 'out': 0}
            for call in self.ledger.calls[st['calls0']:]:
                for key in tokens:
                    tokens[key] += int(call.get(key) or 0)
            raw_defects = st.get('defects') or []
            text = ('; '.join(str(d) for d in raw_defects)
                    if isinstance(raw_defects, (list, tuple)) else str(raw_defects))[:300]
            writer = st.get('writer') or {}
            wall_s = round(time.monotonic() - st['t0'], 3)
            test = st.get('test')
            record = {'slice': sid, 'attempt': attempt,
                      'writer_model': writer.get('model'), 'writer_effort': writer.get('effort'),
                      'judge_model': st.get('judge_model'), 'judge_lab': st.get('judge_lab'),
                      'test': test, 'verdict': st.get('verdict'),
                      'defects': text, 'tokens': tokens, 'wall_s': wall_s,
                      'route_reason': self._route_reason(sid, st['subs0']),
                      'status': result.get('status') if result is not None else 'retry'}
            # docs/LEARNING.md section 1 names for the same values (event 'attempt')
            record.update(event='attempt', attempt_number=attempt, test_status=test, defect_text=text,
                          wall_seconds=wall_s)
            for key in ('estimate_lines', 'estimate_confidence', 'size_tier', 'actual_lines', 'test_cmd',
                        'test_exit'):   # RES-36
                if key in st:
                    record[key] = st[key]
            self.on_attempt(record)
        except BaseException:   # a listener error (even SystemExit/KeyboardInterrupt) never interrupts run_slice
            pass
        return result

    def run_slice(self, item, lane, invariants=(), non_goals=(), test_cmd=None, split_done=False, test_deferred=False):
        subs0 = len(self.ledger.subs)
        sid, previous, models, stray_hits = item['id'], None, [], 0
        out = {'slice_id': sid, 'status': 'failed', 'attempts': 0, 'review': None, 'author': None, 'defects': []}
        row = row_for(item.get('tag'), lane)
        # read once per slice: a cache refresh mid-slice must not change the attempt-1 model (review 1.0.207)
        codex_first = bool(self.codex_first and 'openai' not in self.off and self.codex_first())
        # estimate_over_cap: one estimate per slice; over the remaining Claude cap with OpenAI on and up, the table
        # starts on Sol (a table choice, not a fallback: no Fallback prompt). OpenAI off or down: the table as written.
        est, over, reroute = None, False, False
        if self.estimate is not None:
            est = self.estimate(item)
        if est and self.claude_cap and table_cell(row, 1)['provider'] == 'anthropic':
            calls = [c for c in self.ledger.calls if c.get('provider') == 'anthropic']
            used = sum(self._cap_tokens(c) for c in calls)
            others = claude_shared_used(self.claude_shared, self.run_id) if self.claude_shared else 0
            over = est['weighted'] > self.claude_cap - used - others
            reroute = over and 'openai' not in self.off and self.health.up('openai')
        size_note = None
        if est and not reroute and table_cell(row, 1)['provider'] != 'anthropic' \
                and est.get('raw', 0) >= SIZE_NOTE_RAW:
            size_note = out['size_note'] = {'estimate_raw': est['raw'], 'threshold': SIZE_NOTE_RAW,
                                            'advice': 'large owned files: consider splitting the slice by file'}
        if reroute:
            out.update(estimate=est, route_reason='estimate_over_cap')
            self.ledger.subs.append({'agent': 'worker', 'from': table_cell(row, 1)['model'], 'to': 'sol',
                                     'reason': 'estimate_over_cap', 'estimate': est['weighted'],
                                     'cap': self.claude_cap})
        # owner 2026-11-29: "Sonnet gets one attempt at a slice. If that attempt fails review, do not retry Sonnet —
        # hand the slice to Opus 5.5 as the writer." A table rule, not a fallback: it runs with the gate closed too,
        # Opus becomes the first (primary) model and no Fallback is asked. A ProviderError does not ban Sonnet.
        ban = {'on': False}

        def ban_sonnet(why, record=True):
            if record:
                sonnet_record(self.sonnet_state, item, self.run_id)
            if not ban['on']:
                ban['on'] = True
                self.ledger.subs.append({'agent': 'worker', 'from': 'sonnet', 'to': 'opus', 'reason': 'sonnet_once',
                                         'detail': why, 'note': 'owner rule 2026-11-29, no Fallback prompt'})

        # owner 2026-11-30 (RES-36): the first writer (Sonnet or Opus, by size tier) gets one attempt at a slice.
        # After any failure of it the slice goes to the row's next cell (Neon on the edit row); Opus and Sonnet are
        # never candidates again for it, at any effort. A slice either failed in an earlier run (tried.jsonl,
        # sonnet_failed.json) starts on that next cell. Owner 2026-11-30 (1.0.248 check item 7): that move is a
        # fallback: with the gate closed it is held for the owner's Fallback click (reason opus_once), and with the
        # gate open the substitution says the Fallback was approved.
        opus = {'out': False, 'from': None, 'logged': False}

        def opus_failed(model):
            if model in ('opus', 'sonnet'):
                opus['out'] = True
                opus['from'] = opus['from'] or model

        def opus_note():
            if self.fallback_ok is None:
                return 'owner rule 2026-11-30, no Fallback gate in this run'
            return 'owner rule 2026-11-30, Fallback approved by the owner'

        def sonnet_failed(model, why):
            opus_failed(model)
            if model == 'sonnet':
                ban_sonnet(why)

        # owner 2026-11-29 (cross-run memory): earlier runs' failed attempts of this slice, newest first
        run = getattr(self, 'tried_run', None) or self.run_id   # the run dir id when route_run sets it
        earlier = tried_load(self.tried_state, item, exclude_run=run)
        opus_first = not reroute and table_cell(row, 1, codex_first)['model'] == 'opus'
        # RES-36 size tiers: the expected diff size before the first attempt (logged for every slice; it picks the
        # first writer only on a row whose first cell is Opus)
        size = estimate_diff_lines(item, {'prior_lines': [r.get('actual_lines') for r in earlier],
                                          'new_files': (est or {}).get('new_files') if isinstance(est, dict) else 0})
        tier = size_tier(size)
        lead = E(*SIZE_TIERS[tier]) if opus_first else None
        out.update(estimate_lines=size['lines'], estimate_confidence=size['confidence'],
                   estimate_basis=size['basis'], size_tier=tier, routed_row=row, attempt_lines=[])
        if (opus_first or any(table_cell(row, a, codex_first)['model'] == 'sonnet' for a in (1, 2, 3))) \
                and not reroute and sonnet_failed_before(self.sonnet_state, item):
            ban_sonnet('Sonnet failed this slice in an earlier run', record=False)
        before = [r.get('writer') for r in earlier if r.get('writer') in ('opus', 'sonnet')]
        if opus_first and lead['model'] == 'sonnet' and ban['on'] and 'sonnet' not in before:
            before.append('sonnet')
        shift = 1 if opus_first and before else 0
        if shift:
            opus['out'], opus['from'] = True, before[0]
            opus['detail'] = '%s failed this slice in an earlier run' % before[0].capitalize()

        def tried(attempt, writer, reason, change=None, result=None, judge=None, rejection=None):
            files = list((change or {}).get('files') or [])
            ref = diff_file(change) if change else None
            row = {'run': run, 'attempt': attempt, 'writer': writer, 'approach': _approach(result, files),
                   'judge': judge, 'reason': reason, 'diff': (ref or {}).get('path') if isinstance(ref, dict) else ref}
            if rejection:    # RES-36: a later run of this slice gets the judge's reasons, not only 300 chars
                row['rejection'] = rejection
            if change and change.get('text') is not None:     # RES-36: the real size feeds a later estimate
                row['actual_lines'] = count_diff_lines(change.get('text'))
            tried_record(self.tried_state, item, row)

        for attempt in (1, 2, 3):
            if attempt + shift > 3:
                break
            gate_closed = not reroute and self.fallback_ok is not None and self.fallback_ok() is False
            if row == 'long_job' and attempt == 2 and not split_done:
                return dict(out, status='needs_split', models=models)
            payload = {'contract': item, 'invariants': list(invariants), 'non_goals': list(non_goals)}
            notes = self.notes_file(item.get('id'))
            if notes:
                payload['notes_file'] = notes
            if earlier:
                payload['tried'] = earlier
                payload['tried_rule'] = TRIED_RULE
            if previous:
                payload['previous'] = previous
                payload['instruction'] = HYPOTHESIS
                if previous.get('rejection'):
                    payload['rejection_rule'] = REJECT_RULE
            if size_note:
                payload['size_note'], payload['size_rule'] = size_note, SIZE_RULE
            # RES-36 opus_once: after an Opus failure the next cell is the table choice (primary), Opus never again
            one = 2 if opus_first and opus['out'] else 1
            first = table_cell(row, one, codex_first, reroute, ban['on'], lead)
            primary = {first['model'], 'carbon' if first.get('seat') == CARBON else ''}
            cell_n = min(3, (1 if gate_closed else attempt) + shift)
            if opus_first and opus['out'] and cell_n == 1:
                cell_n = 2
            cands = worker_candidates(item.get('tag'), lane, cell_n, codex_first=codex_first, skip_claude=reroute,
                                      no_sonnet=ban['on'], lead=lead)
            if opus_first and opus['out']:      # lead_once: neither Opus nor Sonnet writes this slice again
                cands = [c for c in cands if c['model'] not in ('opus', 'sonnet')]
            if attempt == 1 and lead and not opus['out']:
                out.update(routed_model=lead['model'], routed_effort=lead['effort'])
            if reroute:   # the route is the owner's table choice: every candidate of it is primary
                primary = {c['model'] for c in cands}
            pick_cand = None
            wp_map = self.picks.get('worker') if isinstance(self.picks, dict) else None
            wp_raw = (wp_map.get(attempt) if attempt in wp_map else wp_map.get(str(attempt))) if isinstance(wp_map, dict) else None
            wp = _pick_entry(wp_raw)
            if wp is not None:
                pick_row = self.picks.get('row')
                step_name = 'worker.%d' % attempt
                if pick_row != row:
                    self._drop_pick('worker', step_name, wp, 'row_mismatch',
                                    slice=sid, attempt=attempt, pick_row=pick_row, row=row)
                elif reroute and wp['provider'] == 'anthropic':
                    self._drop_pick('worker', step_name, wp, 'estimate_over_cap',
                                    slice=sid, attempt=attempt)
                elif wp['model'] == 'sonnet' and (ban['on'] or sonnet_failed_before(self.sonnet_state, item)):
                    self._drop_pick('worker', step_name, wp, 'sonnet_ban',
                                    slice=sid, attempt=attempt)
                else:
                    pick_cand = dict(wp, _pick=True)
                    cands = [pick_cand] + cands
                    primary = primary | {wp['model']}
            cell = 1 if gate_closed else attempt
            # bug 1.0.192: with the fallback gate closed, three empty diffs all ran on the
            # attempt-1 model; a model that changed nothing is not retried silently: hold for the attempt-table model
            if not pick_cand and gate_closed and attempt > 1 and previous and previous.get('defects') == [NO_CHANGE] \
                    and first['provider'] not in self.off:
                nxt = table_cell(row, min(3, attempt + shift), codex_first, no_sonnet=ban['on'])
                if nxt['model'] not in primary and nxt['provider'] not in self.off:
                    return dict(out, status='needs_fallback_approval', models=models,
                                fallback={'agent': 'worker', 'from': first['model'], 'to': nxt['model'],
                                          'effort': nxt['effort'], 'reason': 'no_change'})
            # owner 2026-11-30 (item 7): Opus (or Sonnet) failed and the next cell is Neon: a fallback, never silent
            if opus_first and opus['out'] and not opus['logged'] and not pick_cand:
                detail = opus.get('detail') or '%s failed this slice in this run' % (opus['from'] or 'opus').capitalize()
                if gate_closed and first['provider'] not in self.off:
                    return dict(out, status='needs_fallback_approval', models=models,
                                fallback={'agent': 'worker', 'from': opus['from'] or 'opus', 'to': first['model'],
                                          'effort': first['effort'], 'reason': 'opus_once', 'detail': detail})
                opus['logged'] = True
                self.ledger.subs.append({'agent': 'worker', 'from': opus['from'] or 'opus', 'to': first['model'],
                                         'reason': 'opus_once', 'detail': detail, 'note': opus_note()})
            keep = getattr(self, '_keep', None)
            st = {'sid': sid, 'attempt': attempt, 'calls0': len(self.ledger.calls), 'subs0': subs0,
                  't0': time.monotonic(), 'writer': self._default_writer(cands), 'defects': [],
                  'test': None, 'verdict': None, 'judge_model': None, 'judge_lab': None,
                  'estimate_lines': size['lines'], 'estimate_confidence': size['confidence'], 'size_tier': tier}
            self._last_worker = None
            subs_before = len(self.ledger.subs)
            if self.pause_gate is not None:    # item 15: the in-call watchdog (Claude stream) pauses at the limit
                payload['claude_pause_left'] = self.pause_gate.limit(sid)
                payload['claude_pause_info'] = {'slice': sid, 'attempt': attempt, 'phase': 'in the worker call',
                                                'previous': _pause_previous(previous, out.get('defects')), 'size_tier': tier}
            try:
                used, result = self.call('worker', cands, payload, primary=primary)
                if pick_cand is not None:
                    step_name = 'worker.%d' % attempt
                    if used['i'] == 0:
                        self._apply_pick('worker', step_name, pick_cand, slice=sid, attempt=attempt)
                    else:
                        self._record_pick_skip('worker', step_name, pick_cand, subs_before,
                                               slice=sid, attempt=attempt)
                st['writer'] = used
                if keep:   # bug 1.0.192: the run dir kept only empty diffs, so an empty diff could not be diagnosed
                    keep('%s.worker-%d.log' % (sid, attempt), str((result or {}).get('text') or ''))
            except FallbackHeld as held:
                st['writer'] = self._last_worker or st['writer']
                return self._emit_attempt(st, dict(out, status='needs_fallback_approval', fallback=held.info,
                                                   models=models))
            except PauseDeclined as stop:      # item 15: declined while the worker call was frozen
                st['writer'] = self._last_worker or st['writer']
                writer = (st['writer'] or {}).get('model')
                tried(attempt, writer, 'declined at the token pause: %s' % stop, None)
                return self._emit_attempt(st, dict(out, status='declined', pause=stop.info, models=models + [writer]))
            except BudgetStop as stop:
                st['writer'] = self._last_worker or st['writer']
                if (st['writer'] or {}).get('model') == 'opus':   # RES-36: the next run starts on the next cell
                    tried(attempt, 'opus', 'Claude cap stop: %s' % stop, None)
                if over and est:   # over cap with OpenAI off or down: the table ran as written
                    stop.info['estimate'] = est
                budget = stop.info
                if not self.claude_shared:
                    budget = dict(budget)
                    budget.pop('others', None)
                return self._emit_attempt(st, dict(out, status='budget_stop', budget=budget, models=models))
            except HarnessBug as bug:
                st['writer'] = self._last_worker or st['writer']
                return self._emit_attempt(st, dict(out, status='harness_bug', harness_bug=bug.info, models=models))
            except NoModel as err:     # every worker candidate failed or is down in this run
                st['writer'] = self._last_worker or st['writer']
                msg = 'no worker model left: %s' % str(err)[:300]
                out['defects'] = out['defects'] + [msg]
                st['defects'] = [msg]
                return self._emit_attempt(st, dict(out, action='split_or_replan', models=models))
            except ProviderError as err:
                # bug 1.0.84: a worker timeout stopped the whole run with no slice;
                # it is a failed attempt, and the next attempt row runs another model
                model = getattr(err, 'model', None) or '?'
                if keep:
                    keep('%s.worker-%d.log' % (sid, attempt), str(getattr(err, 'text', '') or getattr(err, 'kind', '')))
                self.worker_failed.add(model)
                opus_failed(model)
                models.append(model)
                out.update(attempts=attempt, author=model)
                self.ledger.attempts[sid] = attempt
                if not getattr(err, '_claude_recorded', False):
                    self.ledger.calls.append({'agent': 'worker', 'provider': getattr(err, 'provider', None),
                                              'model': model, 'effort': None,
                                              'tokens': getattr(err, 'tokens_in', 0) + getattr(err, 'tokens_out', 0),
                                              'fresh': 0, 'cached': 0, 'out': getattr(err, 'tokens_out', 0),
                                              'error': str(err)[:500]})
                    self._record_claude_shared(getattr(err, 'provider', None))
                change = self.diff(item)
                out['defects'] = ['worker %s failed: %s' % (model, str(err.text or err.kind)[:400])]
                st['defects'] = out['defects']
                previous = {'diff_summary': ', '.join(change['files']), 'test_frame': None,
                            'defects': list(out['defects'])}
                if diff_file(change):
                    previous['diff_file'] = diff_file(change)
                tried(attempt, model, out['defects'][0], change)
                if self._last_worker and self._last_worker.get('model') == model:
                    st['writer'] = self._last_worker
                else:
                    st['writer'] = next((c for c in cands if c['model'] == model),
                                        {'model': model, 'effort': getattr(err, 'effort', None)})
                self._emit_attempt(st)
                continue
            models.append(used['model'])
            out.update(attempts=attempt, author=used['model'])
            self.ledger.attempts[sid] = attempt
            change = self.diff(item)   # the harness computes the diff; the model's file list is not trusted
            st['actual_lines'] = count_diff_lines(change.get('text'))    # RES-36: the real size, for the estimate
            if self.pause_gate is not None:     # item 15: at the turn boundary, before the test and the judge
                spent = sum(self._cap_tokens(c) for c in self.ledger.calls[st['calls0']:] if c.get('agent') == 'worker')
                no = self.pause_gate.check({
                    'slice': sid, 'attempt': attempt, 'phase': 'after the worker call, before the test and the judge',
                    'model': used['model'], 'effort': used.get('effort'), 'tokens': spent,
                    'elapsed_s': round(time.monotonic() - st['t0'], 1), 'files': list(change['files']),
                    'actual_lines': st['actual_lines'], 'diff_file': diff_file(change),
                    'previous': _pause_previous(previous, out.get('defects')), 'size_tier': tier,
                    'estimate_lines': size['lines']})
                if no is not None:
                    tried(attempt, used['model'], 'declined at the token pause (%d tokens)' % spent, change, result)
                    return self._emit_attempt(st, dict(out, status='declined', pause=no, models=models))
            out['attempt_lines'] = list(out.get('attempt_lines') or []) + [
                {'attempt': attempt, 'model': used['model'], 'actual_lines': st['actual_lines']}]
            out['actual_lines'] = st['actual_lines']
            previous = {'diff_summary': ', '.join(change['files']), 'test_frame': None, 'defects': []}
            if diff_file(change):    # owner 2026-11-29: the retry worker reads the previous diff itself
                previous['diff_file'] = diff_file(change)
            stray = outside_owned(change['files'], item.get('files_owned', []))
            if stray:
                stray_hits += 1
                files = ', '.join(stray)
                previous['defects'] = ['wrote outside files_owned: ' + files]
                out['defects'] = previous['defects']
                st['defects'] = previous['defects']
                sonnet_failed(used['model'], 'wrote outside files_owned')
                tried(attempt, used['model'], previous['defects'][0], change, result)
                self.refuse('stray', sid, attempt, 'wrote outside files_owned', files,
                            'change only files_owned (%s), or add these files to files_owned'
                            % ', '.join(item.get('files_owned') or []), by=used['model'])
                if stray_hits >= 2:
                    fault = 'wrote outside files_owned twice: %s; add them to files_owned or narrow the brief' % files
                    self.refuse('brief_defect', sid, attempt, 'wrote outside files_owned twice', files,
                                'add them to files_owned or narrow the brief', by='harness')
                    return self._emit_attempt(st, dict(out, status='brief_defect', fault=fault, models=models))
                self._emit_attempt(st)
                continue
            if not change['files']:
                # bug 1.0.74: an empty diff was tested, judged and blamed three times;
                # nothing changed, so no test, judge or fault call can say more than this
                out['defects'] = previous['defects'] = [NO_CHANGE]
                st['defects'] = out['defects']
                sonnet_failed(used['model'], 'empty diff')
                tried(attempt, used['model'], NO_CHANGE, change, result)
                self._emit_attempt(st)
                continue
            frame = TEST_DEFERRED if test_deferred and not test_cmd else None
            if test_cmd:
                code, log = self.shell(test_cmd)
                last = (log.strip().splitlines() or [''])[-1][:300]
                # a script the worker wrote (no chmod +x, wrong path) can give 126/127 too: that one is retried
                own = any(os.path.basename(f) in log for f in change['files'])
                if code in (126, 127) and not own:
                    # a bug: 'cargo: command not found' (exit 127) ran neon three times with a
                    # triage after each; no worker can fix the test command: stop, keep the diff for review
                    out['tests'] = {'cmd': test_cmd, 'status': 'not_run'}
                    st['test'] = 'not_run'
                    out['defects'] = ['test command %s (exit %d): %s' % (
                        'not found' if code == 127 else 'not executable', code, last)]
                    st['defects'] = out['defects']
                    self.refuse('brief_defect', sid, attempt, out['defects'][0], 'test command: ' + test_cmd,
                                'fix the command or the PATH (e.g. a full path such as ~/.cargo/bin/cargo) and rerun',
                                by='harness')
                    return self._emit_attempt(st, dict(
                        out, status='brief_defect', models=models,
                        fault='the --test command could not run (exit %d: %s); fix the command or the PATH '
                              '(e.g. a full path such as ~/.cargo/bin/cargo) and rerun' % (code, last)))
                verdict = self.triage(code, log, test_cmd)
                if verdict['status'] == 'flaky':
                    code, log = self.shell(test_cmd)
                    verdict = self.triage(code, log, test_cmd)
                frame = previous['test_frame'] = verdict.get('frame')
                out['tests'] = {'cmd': test_cmd, 'status': verdict['status'], 'exit': code}   # RES-36: full cmd
                st['test'] = verdict['status']
                st['test_cmd'], st['test_exit'] = test_cmd, code
                if verdict['status'] != 'pass':
                    out['defects'] = ['tests: ' + verdict['status']]
                    st['defects'] = out['defects']
                    sonnet_failed(used['model'], 'tests ' + verdict['status'])
                    head = (str(frame or '').strip().splitlines() or [last])[0][:200]
                    self.refuse('test_fail', sid, attempt, 'tests: ' + verdict['status'],
                                '%s: %s' % (test_cmd, head), 'make `%s` exit 0' % test_cmd, by='test')
                    tried(attempt, used['model'], 'tests %s: %s' % (verdict['status'], head), change, result,
                          judge='test')
                    kind, why = self.fault(item, out['defects'], change, frame)
                    if kind == 'brief':
                        self.refuse('brief_defect', sid, attempt, why, 'slice %s brief' % sid,
                                    'fix the brief as the fault says, then rerun on the same model', by='fault')
                        return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
                    self._emit_attempt(st)
                    continue
            if self.self_check_on:
                # token fix 1 (RES-36): the free lane checks every goal and acceptance line before the paid judge;
                # an unmet line is a failed attempt with that reason (no judge call, no Sonnet ban); a down lane skips
                unmet, note = self.self_check(item, change)
                if note:
                    out.setdefault('notes', []).append(note)
                if unmet:
                    out['defects'] = previous['defects'] = ['self-check: ' + u for u in unmet]
                    st['defects'] = out['defects']
                    st['verdict'] = 'self_check_fail'
                    opus_failed(used['model'])
                    tried(attempt, used['model'], 'self-check: ' + ' | '.join(unmet), change, result,
                          judge='self_check')
                    self._emit_attempt(st)
                    continue
            review, defects, judge_model = self.judge(used['provider'], item, lane, change['text'], frame,
                                                      diff_ref=change)
            st.update(verdict=review, judge_model=judge_model,
                      judge_lab=getattr(self, 'last_judge_lab', None) or None, defects=list(defects))
            self.ledger.verdicts.append({'slice': sid, 'attempt': attempt, 'verdict': review, 'judge': judge_model,
                                         'defects': list(defects)})
            if getattr(self, 'last_judge_lab', None):
                self.ledger.verdicts[-1]['judge_lab'] = out['judge_lab'] = self.last_judge_lab
            # bug 1.0.126: the merge note said "no cross-model review" and "no test runs" for a slice
            # that an opus judge passed after a passing test; the record it reads had neither the judge nor the test
            # bug 1.0.205: a request naming "s2" and prior work "made by s1" got a note crediting s1
            # with that prior work; the record now says what this slice was for and which files it changed
            out.update(review=review, defects=defects, judge=judge_model, goal=item.get('goal'),
                       files=list(change['files']), nits=list(getattr(self, 'last_nits', None) or []))
            if not test_cmd:
                out['tests'] = {'cmd': None, 'status': 'deferred' if test_deferred else 'none'}
                st['test'] = out['tests']['status']
            if review == 'pass' or (review == 'unverified' and (test_cmd or test_deferred)):
                return self._emit_attempt(st, dict(out, status='done', models=models))
            if review == 'unverified' and self.last_judge_vague:
                # owner 2026-11-30: a vague fail never refuses an attempt; with no test it is kept for the owner
                out['defects'] = [JUDGE_VAGUE]
                st['defects'] = out['defects']
                return self._emit_attempt(st, dict(out, action='needs_test_or_judge', models=models))
            if review == 'unverified':        # no test ran either: nothing has checked this change
                out['defects'] = previous['defects'] = [UNVERIFIED]
                st['defects'] = out['defects']
                sonnet_failed(used['model'], 'unverified')
                tried(attempt, used['model'], UNVERIFIED, change, result, judge=judge_model)
                if judge_model is None:        # no judge can be reached: another attempt cannot verify it
                    return self._emit_attempt(st, dict(out, action='needs_test_or_judge', models=models))
                self._emit_attempt(st)
                continue
            previous['defects'] = defects
            # RES-36 rejection forwarding: the next attempt (this run or, via tried.jsonl, a later run) gets the
            # judge's defects, where, to_pass and a compact excerpt of the rejected diff, size-bounded
            recs = list(getattr(self, 'last_defect_recs', None) or [])
            previous['rejection'] = rejection_summary(judge_model, recs, defects, change.get('text'), attempt)
            sonnet_failed(used['model'], 'review ' + str(review))
            tried(attempt, used['model'], 'review %s: %s' % (review, ' | '.join(str(d) for d in defects)),
                  change, result, judge=judge_model,
                  rejection=rejection_summary(judge_model, recs, defects, change.get('text'), attempt, 2000))
            for rec in getattr(self, 'last_defect_recs', None) or []:
                self.refuse('judge_fail', sid, attempt, rec['defect'], rec['where'], rec['to_pass'], by=judge_model)
            if getattr(self, 'last_judge_brief', None):     # rubric tweak B: the judge named an impossible line
                kind, why = 'brief', 'judge: ' + ' | '.join(self.last_judge_brief)
            else:
                kind, why = self.fault(item, defects, change, None if frame is TEST_DEFERRED else frame)
            if kind == 'brief':        # another model cannot fix a brief: stop, the conductor fixes it and reruns
                self.refuse('brief_defect', sid, attempt, why, 'slice %s brief' % sid,
                            'fix the brief as the fault says, then rerun on the same model', by='fault')
                return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
            # fix 3 (owner 2026-11-30, 1.0.249): one judge rejection hands the slice to the next model in the chain
            # (the next attempt's table cell) with the judge's reasons in previous['rejection']; the slice never
            # stops on a judge rejection while the table has an attempt left. The slice row records each handoff
            # (judge_handoffs); ledger.subs stays for quota substitutions only.
            out['judge_rejects'] = out.get('judge_rejects', 0) + 1
            if attempt + shift < 3:
                out.setdefault('judge_handoffs', []).append({
                    'from': used['model'], 'attempt': attempt, 'judge': judge_model,
                    'detail': ' | '.join(str(d) for d in defects)[:600]})
            self._emit_attempt(st)
        return dict(out, action='split_or_replan', models=models)

    def run(self, fn, *args, **kwargs):
        """Execute fn for this run and drop this run's shared Claude entry in finally without raising."""
        try:
            return fn(*args, **kwargs)
        finally:
            if self.claude_shared:
                try:
                    claude_shared_drop(self.claude_shared, self.run_id)
                except Exception:   # cleanup must never mask the run outcome  # noqa: BLE001
                    pass

    def report(self):
        health, calls = self.health, self.ledger.calls
        split = {}
        for call in calls:      # fresh input, cache reads and output cost different amounts: keep them apart
            row = split.setdefault(call['provider'], {'fresh': 0, 'cached': 0, 'out': 0})
            for key in row:
                row[key] += call.get(key, 0)
        return {'calls': calls, 'substitutions': self.ledger.subs, 'tokens_by_provider': dict(health.tokens),
                'tokens_split': split,
                'astra_calls': sum(1 for c in calls if c['model'] == 'astra'),
                'luna_calls': sum(1 for c in calls if c['model'] == 'luna'),
                'free_requests_today': health.free_requests_today(), 'fable_share': round(health.fable_share(), 4),
                'attempts': dict(self.ledger.attempts), 'verdicts': self.ledger.verdicts,
                'exhausted': sorted(health.exhausted), 'models_down': sorted(health.models_down)}


Router = Engine


if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        here = os.path.dirname(os.path.abspath(__file__))
        sys.exit(subprocess.call([sys.executable, os.path.join(here, 'tests', 'test_route.py')]))
    print('usage: route.py --self-test')
    sys.exit(2)
