#!/usr/bin/env python3
"""Multi-model routing core (stage 1): the fixed tables, provider health, the chain walk, the attempt
protocol and the free-bucket limiter. No network and no CLI calls: a client, a shell and a diff function
are injected. Spec: .claude/harness/ROUTING.md. Tests: python3 route.py --self-test"""
import fnmatch
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import contract_gate  # noqa: E402
import provider_week  # noqa: E402
import route_diag  # noqa: E402

PAID = ('anthropic', 'openai', 'gemini')
FREE = 'gemini_free'
PROBE_AFTER = 1800  # seconds: a PAID provider's quota mark is probed again after this long
BUILTIN_MODELS = {
    'fable': ('anthropic', 'claude-fable-5-2'), 'opus': ('anthropic', 'claude-opus-5-5'),
    'sonnet': ('anthropic', 'claude-sonnet-5-5'), 'haiku': ('anthropic', 'claude-haiku-5-5'),
    'astra': ('openai', 'gpt-6.2-astra'), 'sol': ('openai', 'gpt-6.2-sol'), 'luna': ('openai', 'gpt-6-luna'),
    'hydrogen': ('gemini', 'gemini-4-hydrogen'), 'neon': ('gemini', 'gemini-4-neon'),
    'carbon': ('gemini', 'gemini-4-carbon'), 'flash_lite': (FREE, 'gemini-3.5-flash-lite'),
}
# Machine-wide model pins: newer ids of the same family adopted over BUILTIN_MODELS, and reverts of those that failed.
# {"adopted": {route: {"id", "from", "at"}}, "reverted": {route: {"id", "reason", "at"}}, "new": {id: at},
#  "pitched": {id: at}}; other keys are kept as read.
PINS_FILE = os.path.expanduser(os.environ.get('HARNESS_MODEL_PINS_FILE') or '~/.claude/harness-model-pins.json')
MODEL_PROVIDER_PREFIXES = ('claude', 'gpt', 'gemini')
MODEL_NOT_FOUND_RE = re.compile(r'not found|does not exist|unknown|not supported|invalid|no such')


def read_pins():
    """The parsed pin file (route.PINS_FILE, read now); {} when it is missing, unreadable, not JSON or not a dict."""
    try:
        with open(PINS_FILE, encoding='utf-8') as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_pins(data):
    """Write the pin file atomically: a temp file in the same directory (existing mode kept), then os.replace."""
    path = PINS_FILE
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.' + os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write('\n')
        if os.path.exists(path):
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _model_version(model_id):
    """(provider prefix, family, version tuple) of an id such as 'claude-opus-5-5' or 'gpt-6.2-astra', else None."""
    parts = str(model_id).lower().split('-')
    if len(parts) < 2 or parts[0] not in MODEL_PROVIDER_PREFIXES:
        return None
    family, version = [], []
    for part in parts[1:]:
        if re.fullmatch(r'\d+(?:\.\d+)*', part):
            version.extend(int(n) for n in part.split('.'))
        elif part:
            family.append(part)
    if not family or not version:
        return None
    return parts[0], '-'.join(family), tuple(version)


def effective_models(builtin, pins):
    """A copy of builtin with each valid adopted pin applied: same route, "from" equal to the built-in id, same
    provider prefix and family, strictly higher version. Anything else is ignored."""
    out = dict(builtin)
    adopted = pins.get('adopted') if isinstance(pins, dict) else None
    if not isinstance(adopted, dict):
        return out
    for name, entry in adopted.items():
        try:
            if name not in builtin or not isinstance(entry, dict):
                continue
            spec = builtin[name]
            new_id, old_id = entry.get('id'), spec[1]
            if not isinstance(new_id, str) or entry.get('from') != old_id:
                continue
            new, old = _model_version(new_id), _model_version(old_id)
            if new is None or old is None or new[:2] != old[:2] or not new[2] > old[2]:
                continue
            out[name] = tuple(spec[:1]) + (new_id,) + tuple(spec[2:])
        except Exception:
            continue
    return out


def revert_pin(name, reason, now=None):
    """Drop adopted[name] and record reverted[name] = {"id", "reason", "at"} in the pin file. Never raises;
    True when a pin was reverted."""
    try:
        pins = read_pins()
        adopted = pins.get('adopted')
        if not isinstance(adopted, dict) or name not in adopted:
            return False
        entry = adopted.pop(name)
        reverted = pins.get('reverted')
        if not isinstance(reverted, dict):
            reverted = pins['reverted'] = {}
        at = (now or datetime.now()).strftime('%Y-%m-%d %H:%M')
        reverted[name] = {'id': entry.get('id') if isinstance(entry, dict) else entry, 'reason': reason, 'at': at}
        write_pins(pins)
        return True
    except Exception:
        return False


MODELS = effective_models(BUILTIN_MODELS, read_pins())


def is_model_not_found(text):
    """True when the error text, case-insensitively, names a model together with not found / does not exist /
    unknown / not supported / invalid / no such."""
    low = str(text or '').lower()
    return 'model' in low and bool(MODEL_NOT_FOUND_RE.search(low))


def call_client(client, provider, name, effort, payload):
    """The one place a provider call runs. A model-not-found failure of an adopted pin (effective id differs from
    BUILTIN_MODELS) reverts that pin; the ProviderError is raised as it came."""
    try:
        return client(provider, MODELS[name][1], effort, payload)
    except ProviderError as err:
        try:
            if err.kind not in ('rate', 'quota', 'model_quota') and name in BUILTIN_MODELS \
                    and MODELS[name][1] != BUILTIN_MODELS[name][1] and is_model_not_found(err.text):
                revert_pin(name, str(err.text or '')[:200])
        except Exception:
            pass
        raise
FABLE_CAP = 0.15
FREE_RPM, FREE_RPD, FREE_TPM = 10, 500, 250_000
WALK = {'anthropic': ('openai', 'gemini'), 'openai': ('anthropic', 'gemini'), 'gemini': ('anthropic', 'openai')}
CARBON = 'CARBON_SEAT'
CHEAP_ROLES = ('router', 'search', 'triage')
LANES = ('trivial', 'scoped', 'hard', 'frontier')
TAGS = ('edit', 'refactor', 'ui', 'debug', 'research', 'long_job')
# bug 20261211-005206: a planner contract said a checkout's location "is given in the request" but the
# worker only gets the contract, so the path and commit the request named never reached it. Absolute paths, commit
# hashes and URLs of the request ride along verbatim when the contract does not already carry them.
REQUEST_REF_RE = re.compile(r'(?:https?://[^\s\'"`<>()\[\]]+'
                            r'|(?<![\w./~-])~?/[\w.@+-]+(?:/[\w.@+-]+)+/?'
                            r'|\b[0-9a-f]{12,40}\b)')
REQUEST_REFS_MAX = 40
REQUEST_REFS_RULE = ('"request_refs" are the absolute paths, commits and URLs the original request named, verbatim. '
                     'Where the contract refers to the request for a location or a commit, use these.')


def request_refs(request, contract=None):
    """Absolute paths, commit hashes and URLs in the request, in order, deduplicated, minus those the contract's
    text already holds; trailing sentence punctuation is dropped."""
    shown = json.dumps(contract, default=str) if contract is not None else ''
    out = []
    for ref in REQUEST_REF_RE.findall(str(request or '')):
        ref = ref.rstrip('.,;:')
        if ref in out or ref in shown:
            continue
        out.append(ref)
        if len(out) >= REQUEST_REFS_MAX:
            break
    return out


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
    'web_read': {'chain': [E('flash_lite', 'low'), E('haiku', 'low')],
                 'can_edit': False, 'can_spawn': False, 'role': 'web'},
}
# owner 2026-11-20 (CP177 gates b and c): the brief check and the judge-fail triage run on the free lane only.
# No paid stand-in is added: when the free lane is down, or the input looks secret, the check is skipped with a note.
FREE_ONLY = {'brief_check': [E('flash_lite', 'low')], 'fault': [E('flash_lite', 'low')],
             # token fix 1 (owner 2026-11-30, RES-36): optional pre-judge self-check of the diff (route.self_check)
             'self_check': [E('flash_lite', 'low')]}
FREE_AGENTS = ('router', 'scout_search', 'web_read') + tuple(FREE_ONLY)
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
# Bug 20261216-091941: the judge when every judge in the chain is unavailable, only with the owner's
# Fallback approval; a same-lab verdict is reported as 'same-lab: fable', never as a foreign-lab pass
LAST_RESORT_JUDGE = E('fable', 'medium')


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
        if others > 0:   # bug 1.0.265: the cap is shared by all live runs; say the total it was checked against
            message += ' (other live runs %d, shared total %d)' % (others, info.get('used', 0) + others)
        if info.get('share'):     # bug 20261202-063816: the slice's share, not the run cap, stopped it
            message += '; this slice used %d of its share %d (%d slices left to run share the rest)' % (
                info.get('slice_used', 0), info['share'], info.get('slices_left', 0))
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
        self.cap_hook = None    # set by Engine: an approved cap pause raises Engine.claude_cap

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

    def ask_cap(self, info):
        """Bug 20261202-064431: the run's Claude cap (CLAUDE_CAP, equal to the pause by default) is reached.
        The owner is asked as at the token pause instead of the run ending as budget_stop. Returns the new run cap
        (approve: --threshold N when above the tokens so far, else one more pause allowance), or None (declined).
        info: slice, attempt, used, others, cap."""
        so_far = int(info.get('used') or 0) + int(info.get('others') or 0)
        info = dict(info, tokens=so_far, threshold=int(info.get('cap') or 0), cap_stop=True,
                    phase=info.get('phase') or 'the shared Claude cap')
        self.asked.append(info)
        ans = self._ask(info) if self._ask else {'decision': 'decline', 'why': 'no way to ask the owner'}
        ans = ans if isinstance(ans, dict) else {'decision': 'decline'}
        if ans.get('decision') != 'approve':
            return None
        new = ans.get('threshold')
        cap = int(new) if isinstance(new, int) and new > so_far else so_far + self.base
        if self.cap_hook:
            self.cap_hook(cap)
        # bug 20261206-120823: an approve --threshold 900000 at the cap pause left the slice's token
        # pause at 300000, so the run paused again after the same worker call. The approved figure holds for both.
        sid = info.get('slice')
        if sid is not None and cap > self.limit(sid):
            self.limits[sid] = cap
        self._tell('approved', dict(info, new_threshold=cap))
        return cap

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


def _worker_log(text, trace=None):
    """<slice>.worker-<n>.log: the worker's answer or stop line, then its tool-call list when the runner kept one."""
    body = str(text or '')
    if trace:
        body = body.rstrip() + ('\n\n' if body.strip() else '') + str(trace)
    return body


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


def _pid_live(pid):
    if not _is_pid(pid):
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (ProcessLookupError, OSError, OverflowError):
        return False
    return True


def claude_cap_file(shared):
    """claude_cap.json beside claude_runs.json: the shared Claude cap raised by an owner approve."""
    try:
        return os.path.join(os.path.dirname(os.fspath(shared)) or '.', 'claude_cap.json') if shared else None
    except (TypeError, ValueError):
        return None


def claude_cap_raise(shared, cap, run_id=None, now=None):
    """bug 20261204-043458 (owner: keep the cap shared): an approve of one run's cap pause raises the
    shared cap for every run live now, so a parallel run does not pause again on the same total. Records the cap
    and the pids of the live runs (claude_runs.json plus this process). Never raises."""
    path = claude_cap_file(shared)
    if not path or not _is_num(cap):
        return
    now = time.time() if now is None else now
    pids = {os.getpid()}
    try:
        with open(os.fspath(shared)) as f:
            entries = json.load(f)
        if isinstance(entries, dict):
            pids |= {e.get('pid') for e in entries.values() if isinstance(e, dict) and _pid_live(e.get('pid'))}
    except (OSError, ValueError, TypeError):
        pass
    old = claude_cap_raised(shared)
    rec = {'cap': int(max(cap, old or 0)), 'ts': now, 'run': run_id, 'pids': sorted(p for p in pids if _is_pid(p))}
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    except OSError:
        pass


def claude_cap_raised(shared, since=None):
    """The shared cap an owner approve set, while a run that was live then still runs; else None. since: only a
    raise written at or after that time."""
    path = claude_cap_file(shared)
    if not path:
        return None
    try:
        with open(path) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or not _is_num(rec.get('cap')) or not _is_num(rec.get('ts')):
        return None
    if since is not None and rec['ts'] < since:
        return None
    if not any(_pid_live(p) for p in rec.get('pids') or []):
        return None
    return int(rec['cap'])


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
# per_new_file: bug 20261216-083157-ForgeGame, a slice owning 3 new C++ files was estimated at 41 lines and wrote
# 890-1012; an owned file that does not exist yet is written whole, so it counts a file's worth of lines.
EST_LINES = {'per_goal_chars': 30, 'per_extra_file': 15, 'per_line_ref': 3, 'per_new_file': 200, 'small_goal_chars': 1200,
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
        heur += EST_LINES['per_new_file'] * min(new, len(files))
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
                      lead=None, row=None):
    """lead (RES-36 size tiers): the attempt-1 writer chosen by the expected diff size, instead of the cell."""
    row = row or row_for(tag, lane)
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


def files_key(item):
    """sha1 of the slice's sorted files_owned, or None when it owns none. Bug 20261202-065503: a conductor that
    rewrites a held slice's brief changes both text keys; the same owned files still name the same slice, so an
    earlier Opus failure (opus_once) and a Sonnet ban carry over to the rewritten brief."""
    import hashlib
    files = item.get('files_owned') if isinstance(item, dict) else None
    if not isinstance(files, list):
        return None
    norm = sorted({os.path.normpath(f.strip()) for f in files if isinstance(f, str) and f.strip()})
    return hashlib.sha1('\n'.join(norm).encode('utf-8')).hexdigest() if norm else None


FILES_MATCH_S = 24 * 3600     # bug 20261202-065503: a rewritten brief is the same slice within a day


def _row_time(row):
    t = row.get('time')
    if isinstance(t, (int, float)):
        return float(t)
    try:
        return time.mktime(time.strptime(str(row.get('at')), '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None


def same_slice(row, item, keys=None, now=None):
    """True when a stored row (tried.jsonl, sonnet_failed.json) is this slice: same goal text, same first line, or
    (a rewritten brief) the same slice id with the same owned files within FILES_MATCH_S."""
    full, first, fk = keys or (sonnet_keys(item) + (files_key(item),))
    if row.get('goal_sha') == full or (first and row.get('title_sha') == first):
        return True
    if not (fk and row.get('files_sha') == fk and item.get('id') and
            item.get('id') in (row.get('slice'), row.get('slice_id'))):
        return False
    at = _row_time(row)
    return at is not None and (now or time.time()) - at <= FILES_MATCH_S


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
    """True when the state file records a Sonnet failure of this slice (same goal text, first line or owned files)."""
    if not path:
        return False
    keys = sonnet_keys(item) + (files_key(item),)
    rows = _sonnet_load(path, now or time.time())
    return any(same_slice(r, item, keys) for r in rows)


def sonnet_record(path, item, run_id, now=None):
    if not path:
        return
    now = now or time.time()
    try:
        full, first = sonnet_keys(item)
        rows = [r for r in _sonnet_load(path, now) if r.get('goal_sha') != full]
        rows.append({'goal_sha': full, 'title_sha': first, 'files_sha': files_key(item), 'slice_id': item.get('id'),
                     'run': run_id, 'time': now})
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


def _env_refusals(rundir):
    """{(slice, attempt)} of the test_env refusals in a run's refusals.jsonl; empty on any error."""
    out = set()
    try:
        with open(os.path.join(rundir, 'refusals.jsonl')) as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get('kind') == 'test_env':
                    out.add((rec.get('slice'), rec.get('attempt')))
    except (OSError, ValueError):
        pass
    return out


def tried_load(path, item, exclude_run=None, cap=TRIED_CAP):
    """Newest-first tried rows of this slice (same goal text, first line or owned files), capped; [] on any error."""
    if not path:
        return []
    keys = sonnet_keys(item) + (files_key(item),)
    rows = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get('run') != exclude_run and same_slice(r, item, keys):
                    rows.append(r)
    except OSError:
        return []
    keep = ('run', 'attempt', 'writer', 'approach', 'judge', 'reason', 'diff', 'cap_stop', 'env_fail', 'gate_code')
    # bug 20261219-121734-AnonGit: a cap-stop / decline row written before 1.0.445 has no cap_stop flag; its reason says so
    for r in rows:
        if not r.get('cap_stop') and str(r.get('reason') or '').startswith(('Claude cap stop', 'declined at the token pause')):
            r['cap_stop'] = True
    # bug 20261204-065158: a test row written before 1.0.324 has no env_fail flag; its run's
    # refusals.jsonl still says test_env for that slice and attempt, so the flag is read from there
    env_seen = {}
    for r in rows:
        if r.get('judge') == 'test' and not r.get('env_fail') and r.get('run'):
            if r['run'] not in env_seen:
                env_seen[r['run']] = _env_refusals(os.path.join(os.path.dirname(path), 'runs', str(r['run'])))
            if (r.get('slice'), r.get('attempt')) in env_seen[r['run']]:
                r['env_fail'] = True
    # bug 20261202-062559: a run that stopped on brief_defect failed because of the brief, not the writer; its
    # rows carry brief_defect so opus_once does not count them (the brief is fixed before the rerun)
    brief_runs = {r.get('run') for r in rows if r.get('brief_defect')}
    out, seen = [], False
    for r in [x for x in reversed(rows) if not x.get('brief_defect')][:cap]:   # the marker rows stay out
        row = {k: r.get(k) for k in keep if r.get(k) is not None}
        if r.get('run') in brief_runs:
            row['brief_defect'] = True
        # RES-36: the newest judge rejection rides along whole (defects, avoid, diff excerpt); older ones keep reason
        if not seen and isinstance(r.get('rejection'), dict):
            row['rejection'], seen = r['rejection'], True
        out.append(row)
    return out


BRIEF_RERUN_MAX = 2     # audit 2026-12-15: one brief started 16 times, 12 ended brief_defect
SPLIT_GROWTH, SPLIT_MIN_LINES = 3, 150   # audit 2026-12-15: actual/estimate lines median 2.7x, p90 19x


def brief_key(item, plan_lines=()):
    """sha1 of everything the worker is shown as its brief: the whole slice contract (goal, acceptance, files_owned,
    notes, ...) and the plan's invariants and non_goals, whitespace-normalized. Bug 20261216-194437-ForgeGame: the
    rerun guard keyed on the goal alone, so a fixed plan-level line the worker had refuted never counted as a change."""
    import hashlib
    norm = lambda v: ' '.join(str(v).split())    # noqa: E731
    doc = json.dumps({'contract': item if isinstance(item, dict) else str(item),
                      'plan': [norm(x) for x in plan_lines or ()]}, sort_keys=True, default=str)
    return hashlib.sha1(norm(doc).encode('utf-8')).hexdigest()


def brief_defect_runs(path, item, exclude_run=None, plan_lines=()):
    """{run: fault} of earlier runs that stopped on brief_defect with this exact brief (same brief_sha: slice contract
    and plan lines), oldest first; {} on any error. Any change to the slice or to a plan invariant or non_goal starts
    with none. Rows written before brief_sha existed (1.0.416) do not count."""
    if not path:
        return {}
    full = brief_key(item, plan_lines)
    runs = {}
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get('brief_defect') and r.get('brief_sha') == full \
                        and r.get('run') and r.get('run') != exclude_run:
                    runs[r['run']] = r.get('fault') or runs.get(r['run']) or 'brief_defect'
    except OSError:
        return {}
    return runs


_LOG_PATH = re.compile(r'(?<![\w.\\/-])((?:[A-Za-z]:)?[\\/]?(?:[\w.-]+[\\/])*[\w-]+(?:\.[\w-]+)*\.(?:py|rs|js|mjs|cjs|ts|'
                       r'tsx|jsx|go|c|h|cc|cpp|hpp|cs|java|kt|gd|rb|php|swift|lua|zig|sh|toml|json|ya?ml))(?!\w)')


def _base(path):
    return re.split(r'[\\/]', str(path))[-1]


def log_paths(log):
    """The source file paths a test log names (absolute or relative), as written."""
    return {m.group(1) for m in _LOG_PATH.finditer(str(log or ''))}


def preexisting_unowned(log, baseline_log, owned, changed, repo_path=None):
    """Acme 20261215-041431: the sorted base names of the files a failing test log names, when every one is
    outside files_owned, outside the attempt's changed files and was already named by the failing test on the
    untouched tree; else []. Base names are compared so the attempt tree's path does not matter, and a clash with an
    owned or changed name keeps the failure the writer's. T-0233: repo_path(path) False drops a path outside the repo
    (a stdlib or package traceback frame)."""
    here = repo_path or (lambda p: True)
    names = {_base(p) for p in log_paths(log) if here(p)}
    if not names:
        return []
    mine = {_base(f) for f in list(owned or []) + list(changed or [])}
    before = {_base(p) for p in log_paths(baseline_log) if here(p)}
    if names & mine or not names <= before:
        return []
    return sorted(names)


_FAIL_LINE = re.compile(r'\b(?:\w*(?:Error|Exception)\b|FAIL(?:ED)?\b|panicked\b|assert(?:ion)?\b)', re.I)


def failure_lines(log):
    """The failure lines of a test log (exceptions, FAIL/FAILED, panics, assertions), with paths cut to base names and
    line numbers dropped, so the same failure in the untouched tree and in an attempt's worktree compares equal."""
    out = set()
    for line in str(log or '').splitlines():
        if not _FAIL_LINE.search(line):
            continue
        s = re.sub(r'(?:[A-Za-z]:)?(?:[\w.~-]*[\\/])+([\w.-]+)', r'\1', line.strip())
        s = re.sub(r'(?:\bline \d+|:\d+(?::\d+)?\b)', '', s)
        out.add(' '.join(s.split())[:300])
    return out


def same_failure_as_baseline(log, baseline_log):
    """20261215-053421: True when a failing test after an attempt shows no failure line the untouched tree
    did not already show (and shows at least one): the attempt did not cause the failure and the writer is not
    charged for it."""
    after = failure_lines(log)
    return bool(after) and after <= failure_lines(baseline_log)


def failure_named(log, item):
    """True when the slice contract names a failing test or a failure message of the log (a slice meant to fix a
    test that is red today), so a failure that matches the baseline is still the writer's."""
    text = json.dumps(item or {}, ensure_ascii=False).lower()
    for line in failure_lines(log):
        keys = re.findall(r'\btest_\w+', line) + [line.rsplit(': ', 1)[-1]] if ': ' in line else \
            re.findall(r'\btest_\w+', line)
        if any(len(k.strip()) >= 8 and k.strip().lower() in text for k in keys):
            return True
    return False


def sonnet_forget(path, run_id):
    """Drop the Sonnet-failure rows a run wrote (bug 20261202-062559: the run stopped on brief_defect). Never
    raises."""
    if not path or not run_id:
        return
    try:
        rows = _sonnet_load(path, time.time())
        keep = [r for r in rows if r.get('run') != run_id]
        if len(keep) != len(rows):
            tmp = path + '.tmp'
            with open(tmp, 'w') as fh:
                json.dump(keep, fh, indent=1)
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - the record is advice; a write error never stops the slice
        pass


def tried_record(path, item, row):
    """Append one failed-attempt line; trim to TRIED_KEEP lines. Never raises."""
    if not path:
        return
    try:
        full, first = sonnet_keys(item)
        rec = dict(row, goal_sha=full, title_sha=first, files_sha=files_key(item), slice=item.get('id'),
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


_FORECAST_KEYS = {
    'anthropic': ('claude5h', 'claudewk'),
    'openai': ('codex5h', 'codexwk'),
    'gemini': ('geminipro5h', 'geminiprowk'),
}
_FORECAST_STATE_RANK = {'ok': 0, 'watch': 1, 'hard': 2}
_FORECAST_MAX_AGE = 900


def provider_forecast_rank(provider, now=None):
    """Return (state_rank, pct) for provider from forecast.json, or None when missing, stale or absent."""
    keys = _FORECAST_KEYS.get(provider)
    if not keys:
        return None
    env = os.environ.get('HARNESS_QUOTA_DIR')
    folder = env if env else os.path.join(os.path.expanduser('~'), '.claude', 'harness-quota')
    path = os.path.join(folder, 'forecast.json')
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    as_of = data.get('as_of')
    if not isinstance(as_of, (int, float)) or isinstance(as_of, bool) or not math.isfinite(as_of):
        return None
    if now is None:
        now = time.time()
    if now - as_of > _FORECAST_MAX_AGE:
        return None
    meters = data.get('meters')
    if not isinstance(meters, dict):
        return None
    ranks, pcts = [], []
    for key in keys:
        if key not in meters:
            continue
        entry = meters[key]
        if not isinstance(entry, dict):
            continue
        rank = _FORECAST_STATE_RANK.get(entry.get('state'))
        if rank is None:
            continue
        pct = entry.get('pct')
        if pct is None:
            pct = 0
        elif not isinstance(pct, (int, float)) or isinstance(pct, bool) or not math.isfinite(pct):
            continue
        ranks.append(rank)
        pcts.append(pct)
    if not ranks:
        return None
    return (max(ranks), max(pcts))


def judge_candidates(author_provider, tag=None, lane=None, off=None, tiebreak=False):
    """The judge chain without the labs that are off (off=None: the provider switch and project labs).
    No lab left: CLAUDE_JUDGE."""
    off = _off_providers() if off is None else set(off)
    chain = list(JUDGE[author_provider])
    astra_override = author_provider == 'anthropic' and (tag == 'refactor' or lane == 'frontier')
    if astra_override:
        chain[0] = E('astra', 'medium')
    chain = [c for c in _expand(chain) if c['provider'] not in off]
    if tiebreak and chain:
        ranks = {}
        for c in chain:
            p = c['provider']
            if p not in ranks:
                ranks[p] = provider_forecast_rank(p)
        if all(r is not None for r in ranks.values()):
            chain = sorted(chain, key=lambda c: ranks[c['provider']])
            if astra_override:
                front = [c for c in chain if c['model'] == 'astra' or c.get('downgrade')]
                rest = [c for c in chain if not (c['model'] == 'astra' or c.get('downgrade'))]
                chain = front + rest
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


def owns(owned_entry, path):
    """True when a files_owned entry covers path: the same path, a glob match, or (bug 20261202-122615-HausSight)
    a directory entry ending in / that path is under."""
    o, f = str(owned_entry or ''), str(path or '')
    d = o[2:] if o.startswith('./') else o
    if d.endswith('/') and d.strip('/') and f.startswith(d):
        return True
    return f == o or fnmatch.fnmatch(f, o)


def outside_owned(files, owned):
    return [f for f in files if not any(owns(o, f) for o in owned)]


STRAY_PREFIX = 'wrote outside files_owned: '


def harness_stray(paths):
    """True when every stray path is in the installed harness .claude/harness/: the attempt tree links its
    git-ignored entries there, so such a path is ours, not the writer's (20261207-161023: 1.0.359 linked
    __pycache__ and backup as symlinks, the stray check refused Opus, and opus_once held the rerun for a Fallback)."""
    paths = [p.strip() for p in paths if p and p.strip()]
    return bool(paths) and all(p.strip('/') == '.claude/harness' or p.startswith('.claude/harness/') for p in paths)


def harness_stray_row(row):
    """A tried.jsonl row of a stray refusal whose every path is in .claude/harness/ (rows from before 1.0.361)."""
    reason = row.get('reason') or ''
    return reason.startswith(STRAY_PREFIX) and harness_stray(reason[len(STRAY_PREFIX):].split(','))


_GATE_CODE = {}


def gate_code_hash():
    """md5 of the code that decides a gate refusal (route.py and contract_gate.py), cached per process."""
    if 'md5' not in _GATE_CODE:
        import hashlib
        h = hashlib.md5()
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ('route.py', 'contract_gate.py'):
            try:
                with open(os.path.join(here, name), 'rb') as f:
                    h.update(f.read())
            except OSError:
                pass
        _GATE_CODE['md5'] = h.hexdigest()[:12]
    return _GATE_CODE['md5']


def baseline_red_row(row, sid, item, runs_dir=None):
    """A tried.jsonl test-fail row whose run had the test red on the untouched tree, with every later test log of the
    slice showing only failures the baseline already showed (20261215-054417: rows written before 1.0.400
    still spent opus_once). Read from the run dir's logs (beside the row's diff, or runs_dir/<run>); False when the
    logs are gone or the contract names the failure (the slice was meant to fix it). Never raises."""
    if row.get('judge') != 'test' or not row.get('run'):
        return False
    try:
        rd = os.path.dirname(row['diff']) if row.get('diff') else os.path.join(runs_dir or '', str(row['run']))
        if not os.path.isdir(rd):
            return False
        logs = [f for f in os.listdir(rd) if '-%s-' % sid in f and re.search(r'\.test-\d+\.log$', f)]
        base = [f for f in logs if f.endswith('.test-0.log')]
        after = [f for f in logs if not f.endswith('.test-0.log')]
        if not base or not after:
            return False
        read = lambda f: open(os.path.join(rd, f), errors='replace').read()
        b = read(base[0])
        return all(same_failure_as_baseline(read(f), b) and not failure_named(read(f), item) for f in after)
    except (OSError, TypeError, ValueError):
        return False


def stale_gate_row(row):
    """A tried.jsonl row of a gate refusal (missing_test: no test or judge ran) or of an empty diff (NO_CHANGE)
    recorded by other gate code.

    20261215-051259: a false missing_test refusal, fixed in 1.0.397, was still counted as Opus failing
    the slice, so opus_once held the rerun for a Fallback. A gate row counts only while the gate code is the same;
    rows from before this rule carry no hash and count as stale.
    20261223-142344: the same for an empty diff, which may be a harness bug (an already-done slice)."""
    refused = row.get('judge') == 'gate' or row.get('reason') == NO_CHANGE
    return refused and row.get('gate_code') != gate_code_hash()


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
        too_many = contract_gate.too_many_tests(item)
        if too_many is not None:
            errors.append('slice %s: %s' % (item.get('id'), too_many))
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
        self.planner_fable_tokens = 0  # the run's own Fable planner; never counted against a later agent's cap
        self.free_log = []        # (epoch, input tokens) of free-bucket requests
        self.exhausted_at = {}    # provider -> epoch of the latest mark
        self.cleared = {}         # provider -> epoch the mark was dropped

    def mark(self, provider, until=None):
        if until is None and provider == FREE:
            until = next_la_midnight(self.now())
        self.exhausted[provider] = until
        self.exhausted_at[provider] = self.now()

    def up(self, provider):
        if provider not in self.exhausted:
            return True
        until = self.exhausted[provider]
        now = self.now()
        if until is not None and now >= until:
            del self.exhausted[provider]
            self.exhausted_at.pop(provider, None)
            self.cleared[provider] = now
            return True
        if provider in PAID and now - self.exhausted_at.get(provider, float('-inf')) >= PROBE_AFTER:
            del self.exhausted[provider]
            self.exhausted_at.pop(provider, None)
            self.cleared[provider] = now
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

    def add_tokens(self, provider, model, count, agent=None):
        self.tokens[provider] = self.tokens.get(provider, 0) + count
        if model == 'fable':
            self.fable_tokens += count
            if agent == 'planner':
                self.planner_fable_tokens += count

    def fable_share(self, agent=None):
        # Any agent but the planner is measured without the planner's own Fable tokens: a Fable planner is the table
        # choice, and counting it held a Fable worker before its first attempt (bug 20261210-151901).
        fable, total = self.fable_tokens, sum(self.tokens.values())
        if agent is not None and agent != 'planner':
            fable -= self.planner_fable_tokens
            total -= self.planner_fable_tokens
        return fable / total if total > 0 else 0.0

    def fable_ok(self, agent=None):
        return self.fable_share(agent) <= FABLE_CAP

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
                'fable_tokens': self.fable_tokens, 'planner_fable_tokens': self.planner_fable_tokens,
                'free_log': self.free_log, 'has_carbon': self.has_carbon,
                'exhausted_at': dict(self.exhausted_at), 'cleared': dict(self.cleared)}

    @classmethod
    def from_dict(cls, data, now=time.time):
        health = cls(now=now, has_carbon=data.get('has_carbon', False))
        health.exhausted = dict(data.get('exhausted', {}))
        health.models_down = set(data.get('models_down', []))
        health.models_marked = dict(data.get('models_marked', {}))
        health.tokens = dict(data.get('tokens', {}))
        health.fable_tokens = data.get('fable_tokens', 0)
        health.planner_fable_tokens = data.get('planner_fable_tokens', 0)
        health.free_log = [tuple(e) for e in data.get('free_log', [])]
        health.exhausted_at = dict(data.get('exhausted_at', {}))
        health.cleared = dict(data.get('cleared', {}))
        return health


# Test frame (RES-36, owner 2026-11-30): the judge gets the whole test output. Only a log over FRAME_MAX_CHARS keeps
# its first FRAME_HEAD_CHARS and last FRAME_TAIL_CHARS verbatim, with one marker line for the middle (no model call).
# Saved route test logs Nov 20-30 (323, each already cut to its last 200 lines): median 713 chars, p90 7.9 KB, max
# 20.5 KB; 60000 is about 3x the largest seen and about 15k tokens, under AGY_PROMPT_MAX.
FRAME_MAX_CHARS, FRAME_HEAD_CHARS, FRAME_TAIL_CHARS = 60000, 15000, 45000


# RES-36 (owner 2026-11-30): the frame's second line names the test command the harness ran, in full. Owner
# 2026-11-30 (1.0.250 audit item 13): the command reaches Sol whole; the 4000-char cut is gone. TEST_CMD_FRAME_CHARS
# is only a safety limit (1,000,000 chars, about 250k tokens) against a runaway command: past it the first part is
# kept with one plain marker. Codex reads its prompt on standard input, so no argument limit applies to Sol.
# The report keeps the whole command (slice tests.cmd), as does the .test-N.log header.
TEST_CMD_FRAME_CHARS = 1000000
_EVIDENCE_FILE = re.compile(r'[\w.\\/:~-]*?([\w-]+\.[A-Za-z][A-Za-z0-9]{0,5})(?=[:(\s,;]|$)')


# Test-frame lines that only the host can cause: a mixed Rust toolchain, a missing command, a too-old libc, or a
# build dir another process holds (bug 20261204-204547: two runs in one CMake dir, ninja 'failed
# recompaction: Permission denied' in the generate step, before any slice source compiled).
_ENV_FAULT = re.compile(r'error\[E0514\]|error\[E0460\]|compiled by an incompatible version of rustc'
                        r'|: command not found|GLIBC(?:XX)?_[\d.]+\' not found'
                        r'|failed recompaction|ninja: error: [^\n]*(?:Permission denied|Access is denied)'
                        r'|being used by another process|Text file busy|Device or resource busy'
                        r'|GPU lease never granted|CPU slot never granted')


def unowned_evidence(evidence, files):
    """True when EVIDENCE names at least one file (name.ext, path and :line allowed) and no named file has the
    basename of one of FILES (the slice's owned and changed files). Pure."""
    named = {m.group(1) for m in _EVIDENCE_FILE.finditer(str(evidence or ''))}
    named = {n for n in named if not re.fullmatch(r'\d+\.\d+', n)}
    if not named:
        return False
    own = {re.split(r'[\\/]', str(f))[-1] for f in files or [] if f}
    return not (named & own)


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
        self.worker_runs = []   # one entry per worker attempt: slice, attempt, model, why it ran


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
# bug 20261202-070751: the judge failed s4-s2 because its rejection tests posted a hard-coded envelope and
# no envelope ('the contract requires make_envelope'). A negative test sends a bad request on purpose; a defect that
# faults it for the bad request is a nit (judge prompt says so too).
NEGATIVE_TEST_RE = re.compile(
    r'\b(?:rejection|negative|invalid[- ]input|error[- ]path|failure|refusal|bad[- ]request)[- ]tests?\b'
    r'(?:(?!assert)[^;]){0,240}?\b(?:hard[- ]?coded|without|malformed|invalid|forged|hand[- ]?made|not built|'
    r'instead of|raw|bare|plain)\b(?:(?!assert)[^;.]){0,60}?\b(?:envelopes?|payloads?|signatures?|tokens?|bod(?:y|ies)|'
    r'headers?|requests?|inputs?)\b', re.I)
# rubric tweak B (fix 1 audit, 1.0.249): a contract line no diff can meet is a brief fault, reported under "brief"
BRIEF_REJECT = 'contract line cannot be met as written; fix the brief, then rerun on the same model'
# bug 20261202-075514: the judge put 'the general requirement to preserve existing status codes conflicts
# with ... The explicit 404 requirement governs those URLs' under brief; no such line was in the brief, and the judge
# had resolved the conflict itself, yet the run stopped as brief_defect
BRIEF_QUOTE_RE = re.compile(r'"([^"]{8,})"|“([^”]{8,})”|(?<![A-Za-z])\'([^\']{8,})\'(?![A-Za-z])')
BRIEF_RESOLVED_RE = re.compile(r'\b(?:governs?|govern(?:ing)?|takes? precedence|prevails?|supersedes?|'
                               r'should be read as|is resolved|resolves? (?:it|this|the conflict))\b', re.I)


def _contract_text(item):
    """Every string in the slice contract (goal, acceptance, notes, invariants), whitespace-normalized."""
    out = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
    walk(item)
    return ' '.join(' '.join(out).split()).lower()


def brief_line_dropped(line, item):
    """None when a judge 'brief' line may stop the slice; else why it is only a nit: it quotes no contract line
    verbatim (the line it names is not in the brief), or the judge says which line governs (it resolved it)."""
    if BRIEF_RESOLVED_RE.search(line):
        return 'judge resolved the conflict'
    text = _contract_text(item)
    for m in BRIEF_QUOTE_RE.finditer(line):
        quote = ' '.join((m.group(1) or m.group(2) or m.group(3)).split()).lower().rstrip('.')
        if len(quote) >= 8 and quote in text:
            return None
    return 'quoted line not in the contract'


def nonblocking_defect(rec):
    """'cut-off log', 'ceremony' or 'negative test' when a judge defect record may never fail a slice (fixes 10 and 11), else None."""
    text = ' '.join(str(rec.get(k) or '') for k in ('defect', 'where'))
    if CUT_LOG_RE.search(text):
        return 'cut-off log'
    if CEREMONY_RE.search(text):
        return 'ceremony'
    if NEGATIVE_TEST_RE.search(text):
        return 'negative test'
    return None
# rejection forwarding (RES-36): what a judge rejection hands the next attempt, size-bounded
REJECT_DEFECTS, REJECT_FIELD, REJECT_DIFF = 6, 400, 4000
REJECT_RULE = ('"rejection" is why the judge rejected an earlier attempt of this slice: each defect, where it is and '
               'what would make it pass, and a compact excerpt of the rejected diff. Fix exactly those defects; keep '
               'the parts of the rejected change the defects do not name; do not repeat what they name.')
SELF_CHECK_DIFF = 120000


def _norm_text(text):
    return ' '.join(str(text or '').strip().strip('"\'`').split()).lower()


_CONTAINS = re.compile(r'["“\']([^"”]{3,300}?)["”\'][^"“]{0,40}?\bcontain(?:s|ing)?\s+'
                       r'(?:the\s+(?:word|text|string)\s+)?["“\']([^"”\']{1,80})["”\']', re.I)


def _false_contains(problem, brief):
    """bug 20261203-010116: True when the problem says a string quoted from the brief contains a word,
    and that string, as the brief writes it, does not."""
    for m in _CONTAINS.finditer(problem):
        said, word = _norm_text(m.group(1)), _norm_text(m.group(2))
        if said and word and said in brief and word not in said:
            return True
    return False


_PATHISH = re.compile(r'[A-Za-z0-9_\-]{2,}(?:[./][A-Za-z0-9_\-]+)*\.[A-Za-z][A-Za-z0-9]{1,5}\b')


def _outside_owned(problem, owned):
    """True when the problem asks for work outside files_owned: it names files_owned (as the place the work is not),
    or it names a file path that is not one of the owned files."""
    if 'files_owned' in problem or 'not owned' in problem.lower():
        return True
    paths = [m.group(0).strip('./') for m in _PATHISH.finditer(problem)]
    paths = [p for p in paths if '/' in p or not re.fullmatch(r'\d+(\.\d+)*', p)]
    return any(p not in owned and not any(o.endswith('/' + p) for o in owned) for p in paths)


def _grep_met(problem, grep_hits):
    """bug 20261203-011227: True when the problem is about a '! git grep' acceptance line whose every
    current hit is a line the goal changes: the checker claimed a hit the repository does not have."""
    low = problem.lower()
    for g in grep_hits:
        if not all(h.get('goal_changes_it') for h in g.get('hits') or []):
            continue
        names = [str(p) for p in g.get('paths') or []]
        names += [os.path.basename(p.rstrip('/')) for p in names]
        about = _norm_text(g.get('acceptance')) in _norm_text(problem) or (
            any(str(w).lower() in low for w in g.get('patterns') or [] if str(w).strip())
            and any(n and n.lower() in low for n in names))
        if about:
            return True
    return False


# bug 20261207-000632: a self-check claim the passing slice test disproves (the code compiled and ran)
BUILD_CLAIM_RE = re.compile(r'\b(syntax|syntactic(al)?|compil(e|es|ed|ing|ation|er)|build (error|fail)\w*|'
                            r'does not (build|compile|parse)|unbalanced|unmatched|mismatched (brace|bracket|paren)\w*|'
                            r'parse error|won\'t (build|compile))\b', re.I)


def names_not_in_diff(item, diff_text):
    """Backticked names (identifier, with an underscore, 8+ chars) in the goal and acceptance lines that contain
    the word 'test', which occur in no line of diff_text; first-seen order, no duplicates. Pure: no I/O."""
    item = item if isinstance(item, dict) else {}
    acceptance = item.get('acceptance') or []
    if not isinstance(acceptance, (list, tuple)):
        acceptance = [acceptance]
    lines = []
    for text in [item.get('goal') or ''] + list(acceptance):
        lines.extend(str(text or '').splitlines())
    diff_lines = str(diff_text or '').splitlines()
    out = []
    for line in lines:
        if not re.search(r'(?<![a-z])test', line, re.I):   # test, tests, test_x, x_test; not contest, latest
            continue
        for name in re.findall(r'`([^`\n]+)`', line):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) or '_' not in name or len(name) < 8 or name in out:
                continue
            if not any(name in dl for dl in diff_lines):
                out.append(name)
    return out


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
        rec['quote'] = str(d.get('quote') or '').strip()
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
# bug 20261211-055216-VoiceCloner: an earlier slice's worker read the run test (named in request_refs), saw it
# needs a file a later slice owns, and stopped the run with BRIEF DEFECT on a correct split
DEFERRED_RULE = ('"test_deferred": this slice is one part of a split. The run test (%s) runs only after the last '
                 'slice, so it need not pass on this slice alone. Files other slices own (%s) are their work, not a gap '
                 'in this brief: do not write them and do not report BRIEF DEFECT because the run test needs them.')
DEFERRED_CLAIM = ('BRIEF DEFECT not taken: %s, which runs or is written only after this slice; this slice is judged '
                  'on its own contract. Finish the owned files.')


def deferred_claim(where, test_cmd, later_owned, quoted=None):
    """Why a BRIEF DEFECT citing WHERE ('file:line') rests on a later slice's work, or None. Bug 20261211-055216-
    VoiceCloner: s1 cited the run's test script, which reads a doc that s2 owns; the test runs after s2.
    T-0230: a QUOTED contract line that names the cited file ("bind.rs must still compile untouched")
    is this slice's own promise about it, so the claim is taken."""
    def norm(path):
        path = os.path.normpath(str(path))
        return path[2:] if path.startswith('./') else path
    rel = norm(str(where).rsplit(':', 1)[0]) if where else ''
    if not rel or (quoted and os.path.basename(rel) in str(quoted)):
        return None
    later = {norm(f) for f in later_owned or ()}
    if rel in later or any(any(c in f for c in '*?[') and fnmatch.fnmatch(rel, f) for f in later):
        return '%s is owned by a later slice' % rel
    words = {norm(w.strip('\'"')) for w in re.split(r'[\s;&|()<>=]+', str(test_cmd or '')) if w}
    if rel in words:
        return '%s is part of the run test' % rel
    return None


NO_EDIT_RETRY = ('Your previous attempt was stopped after reading for many turns with no edit. You have read enough: '
                 'make the first edit to the owned files within a few turns, then read more only where an edit needs it.')
TURN_CAP_TEXT = 'stopped: turn cap reached.'    # route_run: the start of a Claude worker's text at --max-turns


def turn_capped(text):
    """True when a Claude worker's result text says it stopped at --max-turns: at the start, or after route_run's
    'denied: N tool call(s), none a file write (...); the worker went on. ' note (VoiceCloner 20261215-060610: a
    denied Read hid the cap, the half-done diff was tested and blamed on the brief)."""
    text = str(text or '')
    return text.startswith(TURN_CAP_TEXT) or (text.startswith('denied: ')
                                             and '; the worker went on. ' + TURN_CAP_TEXT in text)
WORKER_TURNS_NOTE = 'turn cap'
TURN_CAP_RETRY = ('Your previous attempt reached the turn cap in the middle of its edit. Its edits are already in '
                  'the files of this directory when "warm_tree" is present; otherwise apply previous.diff_file first. '
                  'Do not start over and do not re-read what it read: finish the remaining edits first, then check.')
TURN_CAP_UNWRITTEN = (' Owned files it never wrote: %s. Write each of them first, in full (a new test file '
                      'included), before you change anything else.')
NO_CHANGE = 'no change: the attempt left the tree as it was (empty diff); edit the files_owned the goal names'
# Owner 2026-12-10 (TPR-Bench, arXiv 2612.01056: Sol acted on 100% of false user claims, Opus 14%; the paper's
# Appendix A premise check cut that at a cost of 5-12 points of true claims). A worker that finds a contract line
# refuted by the code ends with this line instead of building the false premise. Only a quoted contract line plus a
# file:line that exists in the slice tree counts; anything else is an ordinary attempt.
# bug 20261215-022411: the quoted line may hold backslash-escaped quotes (scene[\"a\"]); the clause runs to
# the first unescaped quote, and the escapes are undone before it is matched against the contract
# T-0232: a quoted line with bare quotes (grep -n "fn x" ...) was not matched and counted as an empty diff; the
# clause now runs to the first '" refuted by'
BRIEF_DEFECT_RE = re.compile(r'BRIEF DEFECT:\s*"((?:\\.|[^\\\n]){4,}?)"\s*refuted by\s*`?([^\s`"\':]+):(\d+)')


def _unescape_quoted(text):
    return re.sub(r'\\(["\\])', r'\1', text)


def _squash(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip().casefold()


def brief_defect_claim(text, item, line_ok=None, plan_lines=()):
    """(quoted line, 'file:line') when the worker's reply text ends the slice as a brief defect, else None.
    The quoted line must be part of the contract (goal, acceptance or another string field of the slice) or of
    plan_lines (the plan's invariants and non_goals the worker was shown);
    line_ok(rel, n) -> bool checks the cited file:line in the slice tree (None: format only, for unit tests)."""
    # bug 2026-12-10 (SalaciousHarness run 20261210-160727-2665325): a quote of a plan invariant was not matched,
    # so a valid BRIEF DEFECT fell to the empty-diff branch and held the slice for a Fallback (opus_once)
    contract = _squash(' '.join(_contract_strings(item) + [str(x) for x in plan_lines or ()]))
    for m in BRIEF_DEFECT_RE.finditer(str(text or '')):
        raw, rel, n = m.group(1).strip(), m.group(2), int(m.group(3))
        quoted = next((q for q in (_unescape_quoted(raw), raw) if len(_squash(q)) >= 4 and _squash(q) in contract),
                      None)
        if quoted is None or n < 1:
            continue
        if line_ok is not None and not line_ok(rel, n):
            continue
        return quoted, '%s:%d' % (rel, n)
    return None


# T-0231: the planner added a false claim to a slice goal, the worker refuted it and the run was
# refused over a line the caller never wrote. Such a line is voided and the same writer retries once.
PLANNER_LINE_VOID = ('The line "%s" was added by the planner, not by the caller, and %s refutes it. Do not follow '
                     'it and do not report it again: follow the code, and request_refs or the other contract lines '
                     'for what the caller asked. Any other line the caller did not write that the code refutes is void '
                     'the same way.')


def planner_line(quoted, request):
    """True when a refuted contract line is not in the caller's request (False when the request is unknown)."""
    return bool(_squash(request or '')) and _squash(quoted) not in _squash(request)


# T-0223: a slice whose work is already in the tree ended as an empty diff, was charged as a failed
# attempt and held the run. The worker may now claim it; the claim counts only with a quoted contract line, a
# file:line that exists, the run test passing (or deferred) and a judge pass. An empty diff alone never passes.
ALREADY_DONE_RE = re.compile(r'ALREADY DONE:\s*"((?:\\.|[^\\\n]){4,}?)"\s*shown by\s*`?([^\s`"\':]+):(\d+)')


def already_done_claim(text, item, line_ok=None):
    """(quoted contract line, 'file:line') when the worker's reply says the tree already meets the slice, else None."""
    contract = _squash(' '.join(_contract_strings(item)))
    for m in ALREADY_DONE_RE.finditer(str(text or '')):
        raw, rel, n = m.group(1).strip(), m.group(2), int(m.group(3))
        quoted = next((q for q in (_unescape_quoted(raw), raw) if len(_squash(q)) >= 4 and _squash(q) in contract),
                      None)
        if quoted is None or n < 1 or (line_ok is not None and not line_ok(rel, n)):
            continue
        return quoted, '%s:%d' % (rel, n)
    return None


def _contract_strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k != 'id' for s in _contract_strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _contract_strings(v)]
    return []


class FallbackHeld(Exception):
    """A worker or planner call would leave its first model; the owner has not approved fallbacks (owner 2026-11-20)."""

    def __init__(self, info):
        Exception.__init__(self, '%(from)s -> %(to)s (%(reason)s)' % info)
        self.info = info


class HarnessBug(Exception):
    """A gated agent had a tool or command denied by its CLI; never walk to another model."""

    def __init__(self, info):
        msg = '%s %s %s' % (info.get('agent', ''), info.get('model', ''),
                            'CLI call refused' if info.get('cli_refused') else 'denied')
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
                 fallback_ok=None, off=(), codex_first=None, balance=None, claude_cap=None, claude_shared=None,
                 estimate=None, sonnet_state=None, tried_state=None, on_attempt=None, picks=None,
                 pause_gate=None,
                 self_check=False):
        self.client, self.shell, self.diff, self.sleep, self.backoff = client, shell, diff, sleep, backoff
        # on_attempt(record) -> None: one call per finished worker attempt (see _emit_attempt). None: no calls.
        self.on_attempt = on_attempt
        self.on_event = None
        self.steer = None
        self.check_cmd = None
        # test_baseline(slice_id, cmd) -> (exit code, log): the test on the slice's untouched tree before attempt 1
        #; route_run sets it (route.test_baseline, default on). None: not run.
        self.test_baseline = None
        self.repo_path = None
        self.retry_budget = 6
        self.retry_left = {}
        self.lock_diff = None   # lock_diff(item, change) -> a new change or None; route_run sets it
        # cite_line(item, rel, n) -> bool: rel exists in the slice tree with at least n lines (a BRIEF DEFECT
        # citation); route_run sets it. None: the citation format alone is checked (unit tests).
        self.cite_line = None
        # tree_text(item, rels) -> {rel: text}: the slice tree's files for the judge of an ALREADY DONE claim
        self.tree_text = None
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
        # balance() -> {'first': 'neon'|'sol', 'neon_paused': bool}: weekly provider balance and Neon pause; None: table
        self.balance = balance
        # bug 1.0.208: Claude token cap for worker and planner calls (BudgetStop). None: no cap (unit tests).
        self.claude_cap = claude_cap
        self.claude_shared = claude_shared
        # bug 20261202-063816: slices of this run not yet run, the current one included (route_run sets
        # it before each run_slice); a slice may spend only its share of what is left, so its retries cannot starve
        # a sibling. _slice_calls0: the ledger index where the current slice began.
        self.slices_left = 1
        self.request = ''  # the run's original request text: request_refs() for the worker payload
        # bug 20261211-055216-VoiceCloner: the run's --test and the files owned by slices still to run, so a slice
        # whose test is deferred is told what is not its work, and a BRIEF DEFECT resting on them is not a refusal
        self.request_test = ''
        self.later_owned = []
        self._slice_calls0 = None
        self._slice_forgiven = 0    # bug 20261202-070751: tokens of attempts stopped by our own caps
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
        if pause_gate is not None:
            pause_gate.cap_hook = self._cap_approved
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

    def _row_without_off(self, row):
        """The attempt-table row without the cells of switched-off providers, padded to 3 with its last on cell.
        Returns the derived row name (registered in WORKER_TABLE) or row itself when nothing is off."""
        cells = list(WORKER_TABLE[row])
        keep = [c for c in cells if E(*c)['provider'] not in self.off]
        if not keep or len(keep) == len(cells):
            return row
        dropped = [E(*c)['model'] for c in cells if E(*c)['provider'] in self.off]
        keep += [keep[-1]] * (len(cells) - len(keep))
        derived = row + ':off_' + '_'.join(sorted({E(*c)['provider'] for c in cells} & set(self.off)))
        WORKER_TABLE[derived] = keep
        i = next(i for i, (a, b) in enumerate(zip(cells, keep)) if a != b)
        # bug 20261203-004208: 'worker neon -> sol' on the edit row (opus, neon, sol) read as "the worker
        # runs Sol" while attempt 1 is Opus by the table. The entry names the attempt it changes and the first writer.
        # 'cell' is the table cell, not the attempt: a same-model retry (turn cap, no-edit limit) takes an attempt
        # without moving to the next cell (bug 20261203-022653)
        self.ledger.subs.append({'agent': 'worker', 'from': E(*cells[i])['model'], 'to': E(*keep[i])['model'],
                                 'cell': i + 1, 'first': E(*keep[0])['model'],
                                 'reason': 'provider_off', 'dropped': dropped,
                                 'note': 'provider switched off by the owner, table choice, no Fallback prompt'})
        return derived

    # ---- one call: walk the candidates ----

    def _blocked(self, cand, tokens, secret, agent=None, replan=False, table_pick=False):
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
        # owner choice A, worker only: the table's own Fable pick for the worker is not held by the
        # Fable share cap; a Fable reached as a fallback (table_pick False) still gets fable_cap.
        if cand['model'] == 'fable' and not health.fable_ok(agent) and not (replan and agent == 'planner') \
                and not (table_pick and agent == 'worker'):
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

    def _cap_approved(self, cap):
        """An approved cap pause: this run's cap, and the shared cap of every run live now."""
        self.claude_cap = cap
        if self.claude_shared:
            claude_cap_raise(self.claude_shared, cap, getattr(self, 'run_id', None))

    def _sync_cap(self):
        """Adopt a shared cap another live run's approve raised (bug 20261204-043458)."""
        if self.claude_cap and self.claude_shared:
            raised = claude_cap_raised(self.claude_shared)
            if raised and raised > self.claude_cap:
                self.claude_cap = raised

    def _claude_budget(self, agent, cand, payload=None):
        """Raise BudgetStop when a worker or planner call on Claude would pass the Claude cap. The next call
        is estimated by the largest earlier Claude call of the same agent: one project's runs grew 342k, 395k, 433k."""
        if not self.claude_cap or agent not in GATED_AGENTS or MODELS[cand['model']][0] != 'anthropic':
            return
        self._sync_cap()
        calls = [c for c in self.ledger.calls if c.get('provider') == 'anthropic']
        used = sum(self._cap_tokens(c) for c in calls)
        nxt = max([self._cap_tokens(c) for c in calls if c.get('agent') == agent] or [0])
        others = claude_shared_used(self.claude_shared, self.run_id) if self.claude_shared else 0
        if used + others >= self.claude_cap or used + others + nxt > self.claude_cap:
            info = {'agent': agent, 'model': cand['model'], 'used': used, 'next': nxt,
                    'cap': self.claude_cap, 'others': others}
            ask = (payload or {}).get('claude_pause_info') if isinstance(payload, dict) else None
            # bug 20261202-064431: with the token pause on, the run cap asks the owner too (approve raises it)
            if self.pause_gate is None or not isinstance(ask, dict) or self.pause_gate.ask_cap(dict(
                    ask, **info, phase='before the %s call: the shared Claude cap' % agent)) is None:
                raise BudgetStop(info)
        left = self.claude_cap - used - others
        n = getattr(self, 'slices_left', 1) or 1
        start = getattr(self, '_slice_calls0', None)
        if n > 1 and start is not None and agent == 'worker':
            # bug 20261202-063816: s4-s1's two Opus attempts took 239k of the 300k cap and s4-s2 got a
            # budget_stop with 0 attempts. A slice with siblings still to run gets an equal share of what was left
            # when it began; its first call always runs (the run cap above still holds).
            mine = sum(self._cap_tokens(c) for c in self.ledger.calls[start:] if c.get('provider') == 'anthropic')
            # bug 20261202-070751: s4-s1's no-edit stop (our cap, forgiven) took 79k of its 149k share and
            # its same-model retry got a budget_stop. An attempt stopped by our own no-edit or turn cap is charged to
            # the run cap only, not to the slice share.
            mine = max(0, mine - getattr(self, '_slice_forgiven', 0))
            share = (left + mine) // n
            if mine > 0 and mine + nxt > share:
                raise BudgetStop({'agent': agent, 'model': cand['model'], 'used': used, 'next': nxt,
                                  'cap': self.claude_cap, 'others': others, 'share': share, 'slice_used': mine,
                                  'slices_left': n})
        return left

    def _record_claude_shared(self, provider):
        if self.claude_shared and provider == 'anthropic':
            total = sum(self._cap_tokens(c) for c in self.ledger.calls if c.get('provider') == 'anthropic')
            claude_shared_used(self.claude_shared, self.run_id, used=total)

    def _claude_payload(self, cand, payload):
        left = self._claude_budget(payload.get('agent'), cand, payload)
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
        self.health.add_tokens('anthropic', cand['model'], tokens, payload.get('agent'))
        err._claude_recorded = True
        self._record_claude_shared('anthropic')
        return tokens

    def _event(self, type, **fields):
        if self.on_event is not None:
            self.on_event(type, **fields)

    def _try(self, cand, payload):
        model = cand['model']
        self.retry_left.setdefault(model, self.retry_budget)
        rate_waits = (1, 6, 12)
        reruns = 0
        while True:
            call_payload = self._claude_payload(cand, payload)
            try:
                return call_client(self.client, cand['provider'], cand['model'], cand['effort'], call_payload), None
            except (BudgetStop, PauseDeclined) as stop:
                self._record_partial_claude(cand, payload, stop)
                raise
            except ProviderError as err:
                if err.kind == 'rate' and reruns < len(rate_waits) and self.retry_left[model] > 0:
                    self._record_partial_claude(cand, payload, err)
                    wait = self.backoff * rate_waits[reruns]
                    reruns += 1
                    self.retry_left[model] -= 1
                    self._event('retry', model=model, kind=err.kind, rerun=reruns, wait=wait)
                    self.sleep(wait)
                    continue
                # bug 1.0.263: a cut call that left a diff goes to the test and the judge first; a blind
                # rerun re-sent the whole context, and a third cut lost 1,583 written lines untested
                if err.kind == 'transient' and reruns < 2 and self.retry_left[model] > 0 \
                        and not err.info.get('diff_left'):
                    # bug 1.0.129: a dropped model stream is the provider's fault, not the
                    # model's: the same model runs again, never a fallback. bug 1.0.210:
                    # four EOFs in a row with no pause; now two reruns after a backoff (30 s, 60 s at backoff 5),
                    # each with its time, so an upstream outage can be told from a request-size problem.
                    reruns += 1
                    wait = self.backoff * 6 * reruns
                    partial = _claude_tokens_of(err) if cand['provider'] == 'anthropic' else 0
                    tokens = partial or (getattr(err, 'tokens_in', 0) + getattr(err, 'tokens_out', 0))
                    self.ledger.calls.append({'agent': payload.get('agent'), 'provider': cand['provider'],
                                              'model': cand['model'], 'effort': cand['effort'],
                                              'tokens': tokens,
                                              'fresh': 0, 'cached': 0, 'out': getattr(err, 'tokens_out', 0),
                                              'at': round(self.health.now()), 'stream_eof': True,
                                              'error': ('rerun on the same model (%d of 2, after %d s): %s'
                                                        % (reruns, wait, err.text))[:500]})
                    if partial > 0:
                        self.health.add_tokens('anthropic', cand['model'], partial, payload.get('agent'))
                        err._claude_recorded = True
                    self._record_claude_shared(cand['provider'])
                    self.retry_left[model] -= 1
                    self._event('retry', model=model, kind=err.kind, rerun=reruns, wait=wait)
                    self.sleep(wait)
                    continue
                self._event('error', model=model, kind=err.kind)
                if err.kind in ('rate', 'quota'):
                    self._record_partial_claude(cand, payload, err)
                    # An exhausted rate retry is a pause: the provider comes back in the run.
                    self.health.mark(cand['provider'],
                                     err.until if err.kind == 'quota' else self.health.now() + RATE_PAUSE)
                    self._quota_text = str(err.text or '')[-300:]   # bug 20261210-115016: the reset time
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
        gated = agent in GATED_AGENTS
        allowed = (set(primary or ()) or {cands[0]['model'], 'carbon' if cands[0].get('seat') == CARBON else ''}) \
            if gated and cands else set()
        for index, cand in enumerate(cands):
            if cand.get('seat') == CARBON and self.health.has_carbon:
                cand = E('carbon', 'high')
            # owner choice A, worker only: the table's own pick (gated: in the allowed set; else index 0)
            table_pick = cand['model'] in allowed if gated else index == 0
            reason = self._blocked(cand, tokens, secret, agent, replan, table_pick=table_pick)
            if reason is None and gated and self.fallback_ok is not None:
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
                                            'detail': last[0].get('denied') or last[0].get('quota_text', ''),
                                            'cap': True})
            result = None
            if reason is None:
                if agent == 'worker':
                    self._last_worker = cand
                try:
                    result, reason = self._try_free_chain(cand, payload, index < len(cands) - 1)
                except ProviderError as err:
                    if err.kind == 'no_edit':    # turns with no edit: no retry, no next candidate
                        self._record_partial_claude(cand, payload, err)   # once: a recorded error is skipped
                    raise
                if reason == 'runner':
                    raise HarnessBug({'agent': agent, 'model': cand['model'], 'detail': self._denied_text})
                if reason == 'quota':
                    cand = dict(cand, quota_text=getattr(self, '_quota_text', ''))
                if reason == 'denied':
                    cand = dict(cand, denied=getattr(self, '_denied_text', ''))
                    if agent in GATED_AGENTS and self.fallback_ok is not None:
                        raise HarnessBug({'agent': agent, 'model': cand['model'], 'detail': cand['denied']})
            if result is None:
                skipped.append((cand, reason))
                continue
            used = result.get('tokens_in', 0) + result.get('tokens_out', 0)
            cached = min(result.get('tokens_cached', 0), result.get('tokens_in', 0))
            self.health.add_tokens(cand['provider'], cand['model'], used, agent)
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

    def plan(self, request, context=None, check=None, rejected=None, test_cmd=None):
        """Returns (plan, errors). Errors left after the two retries: stop and show the user the plan.
        CHECK(plan) -> [error] adds the caller's own checks, which are re-asked like validate_plan's
        (a bug: a /tmp path in the planner's acceptance stopped the run as a brief defect).
        REJECTED: the faults of a previous plan (a failed brief check), sent with the first call so it is a replan
        (a bug: an owned file missing from files_owned).
        TEST_CMD: the caller's --test, sent as "request_test" so the planner uses it and never invents one
        (bug 20261204-085538: the key was "test_command", the planner wrote "the request's test_command" in an
        acceptance line and the contract gate read it as a test name; "request_test" never matches the gate's test-name pattern)
        (bug 20261204-075621: with no test command in sight the planner cited 'the test command
        documented in CLAUDE.md', which did not exist, and the judge stopped the run as a brief defect)."""
        cands = agent_candidates('planner')
        payload = {'request': request, 'context': context}
        if (test_cmd or '').strip():
            payload['request_test'] = test_cmd.strip()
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

    def web_read(self, question, source, text, truncated=False):
        """Read one fetched page for a question. Only question and source are secret-scanned, not the page text."""
        payload = {'question': question, 'source': source, 'page': text, 'truncated': truncated}
        secret = 'secret_text' if has_secret_text(question) or has_secret_text(source) else None
        used, result = self.call('web_read', _expand(list(AGENTS['web_read']['chain'])), payload, secret=secret)
        return {'model': used['model'], 'text': result['text']}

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

    def check_brief(self, item, invariants, non_goals, files, run_only=(), pinning=(), grep_hits=()):
        """Brief gate (b): the slice contract and the owned files' text, before any worker. Returns (problems, note).
        run_only: existing unowned files the brief names (the worker may run or read them, not edit them), as
        {'path', 'text'} like files, or bare paths. pinning: existing unowned tests that name a symbol the slice
        changes ({'path', 'test', 'symbols', 'text'}; bug 20261202-013436). grep_hits: route_run.negated_grep_hits,
        every current hit of each '! git grep' acceptance line (bug 20261203-011227)."""
        run_only = [r if isinstance(r, dict) else {'path': str(r), 'text': ''} for r in run_only]
        pinning = [dict(p) for p in pinning]
        payload = {'contract': item, 'invariants': list(invariants), 'non_goals': list(non_goals), 'files': files,
                   'run_only': run_only}
        if pinning:
            payload['pinning_tests'] = pinning
        grep_hits = [dict(g) for g in grep_hits]
        if grep_hits:
            payload['grep_hits'] = grep_hits
        data, note = self._free_only('brief_check', payload, self._secret(list(files) + run_only + pinning))
        if data is None:
            return [], 'brief check ' + note
        if data.get('ok') is True:
            return [], None
        # bug 20261203-010116: Flash-Lite read a file's CURRENT text as the goal's target and refused a
        # consistent brief. A problem must rest on text it was shown: its 'quote' must occur in the brief or the
        # files, and a claim that a quoted brief string contains a word it does not contain is dropped.
        shown = _norm_text(' '.join(contract_gate._contract_parts(item) + [str(x) for x in invariants]
                                    + [str(x) for x in non_goals]
                                    + [str(f.get('text') or '') for f in list(files) + run_only + pinning
                                       if isinstance(f, dict)]))
        brief = _norm_text(' '.join(contract_gate._contract_parts(item)))
        own = brief + ' ' + _norm_text(' '.join(str(f.get('text') or '') for f in list(files) + run_only + pinning
                                              if isinstance(f, dict)))
        owned = {str(f).strip('./') for f in item.get('files_owned') or []}
        problems = []
        for p in data.get('problems') or []:
            quoted = True
            if isinstance(p, dict):
                quote, p = str(p.get('quote') or ''), p.get('problem') or p.get('text') or ''
                quoted = bool(_norm_text(quote)) and _norm_text(quote) in shown
                # bug 20261203-022049: plan invariants are plan-wide. A problem that rests only on an
                # invariant or non_goal (its quote is in no line of this slice's brief or files) and asks for work
                # outside files_owned is another slice's work, not a defect of this brief.
                if quoted and _norm_text(quote) not in own and _outside_owned(str(p), owned):
                    continue
            p = str(p).strip()
            if not p or not quoted or _false_contains(p, brief) or _grep_met(p, grep_hits):
                continue
            problems.append(p)
        return problems, None

    def self_check(self, item, change, test_passed=None):
        """Token fix 1 (RES-36): free-lane check of the diff against each goal and acceptance line before the paid
        judge. Returns (problems, note); a down or broken free lane returns ([], note) and never stops the slice.
        test_passed names the slice's --test command when it passed on this diff: the lane is told, and a problem
        that claims a syntax, compile or build error is dropped (bug 20261207-000632: flash_lite read
        a 36-line App.cpp diff as 'syntax and logic errors' while the Windows build and its tests had passed)."""
        diff = str(change.get('text') or '')
        absent = self._absent_after(item, change)
        # bug 20261202-042645: subjects of 'every X' clauses the slice files never had (absent after the
        # change and in no removed diff line): the clause is vacuously met, e.g. a sibling sub-slice's file has them
        removed = '\n'.join(l[1:] for l in diff.splitlines() if l.startswith('-') and not l.startswith('---'))
        never = [t for t in self._absent_after(item, change, contract_gate.quantified_targets(item))
                 if not re.search(contract_gate.loose_pattern(t), removed, re.I)]
        payload = {'contract': item, 'diff': diff[:SELF_CHECK_DIFF], 'cut': len(diff) > SELF_CHECK_DIFF,
                   'names_not_in_diff': names_not_in_diff(item, diff), 'absent_after_change': absent}
        if never:
            payload['not_in_slice_files'] = never
        if test_passed:
            payload['test_passed'] = str(test_passed)
        data, note = self._free_only('self_check', payload, self._secret(
            [{'path': f, 'text': ''} for f in change.get('files') or []] + [{'path': 'diff', 'text': diff}]))
        if data is None:
            return [], 'self-check ' + note
        problems = [str(p) for p in data.get('unmet') or [] if str(p).strip()]
        if test_passed:
            problems = [p for p in problems if not BUILD_CLAIM_RE.search(p)]
        if absent or never:
            # bug 20261202-035140: a removal whose every named target is gone from the owned files is met,
            # with or without a removal hunk (the base tree may never have had it); the paid judge still reviews
            gone = list(absent) + [t for t in never if t not in absent]
            targets = contract_gate.removal_targets(item) + contract_gate.quantified_targets(item)
            present = [t for t in targets if t not in gone]

            def names(p, t):      # a plain lower-case word ('legacy') matches any case; a code token matches exactly
                if re.fullmatch(r'[a-z]+', t) or re.fullmatch(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+', t):
                    return bool(re.search(r'\b' + contract_gate.loose_pattern(t), p, re.I))
                return t in p
            problems = [p for p in problems
                        if not (any(names(p, t) for t in gone) and not any(names(p, t) for t in present))]
        problems = problems[:REJECT_DEFECTS]
        return ([] if data.get('ok') is True or not problems else problems), None

    def _absent_after(self, item, change, targets=None):
        """Targets (default: the contract's removal targets, contract_gate.removal_targets) that occur in none of
        the slice's files after the change: git grep in the worktree, tracked and untracked; a hyphenated word is
        matched loosely (contract_gate.loose_pattern). [] when there is no shell or no file."""
        targets = contract_gate.removal_targets(item) if targets is None else targets
        files = [f for f in (item.get('files_owned') or change.get('files') or [])
                 if f and not any(c in f for c in '*?[')]
        if not targets or not files or self.shell is None:
            return []
        out = []
        for t in targets:
            loose = bool(re.fullmatch(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+', t))
            cmd = 'git grep -q %s --untracked -e %s -- %s' % (
                '-i -E' if loose else '-F', shlex.quote(contract_gate.loose_pattern(t) if loose else t),
                ' '.join(shlex.quote(f) for f in files))
            try:      # bug 20261202-042645: a probe is not a test run; it writes no test-N.log
                code, _ = self.shell(cmd, quiet=True)
            except TypeError:
                code, _ = self.shell(cmd)
            if code == 1:         # 1: no match; 0: found; anything else: git error, so not proven absent
                out.append(t)
        return out

    def fault(self, item, defects, change, frame, log=None):
        """Gate (c): after a judge fail, is the brief or the model at fault? Returns ('brief'|'model'|'env', why).
        A host or build-lock error in the frame or the test LOG is 'env' with no model call: bug
        20261204-204547, the fault model said 'model', the env check ran only on a 'brief' answer, and a
        ninja lock error in the generate step was charged to Opus as test_fail (opus_once, fallback held)."""
        env_hit = _ENV_FAULT.search('%s\n%s' % (frame or '', str(log or '')[-200000:]))
        if env_hit:
            return 'env', 'toolchain or host error in the test output (%s)' % env_hit.group(0)[:120]
        # bug 20261205-034943-HausSight: the worker hit the turn cap before it wrote the slice's new test file; the
        # test exited 4 (file not found) and the fault model called it a brief_defect. An owned file the test output
        # names that the worker never wrote is the attempt's gap, not the brief's: no model call.
        unwritten = self.unwritten_owned(item, change, '%s\n%s' % (frame or '', str(log or '')[-200000:]))
        if unwritten:
            return 'model', 'the worker never wrote owned file(s) the test needs: %s' % ', '.join(unwritten)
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
        # bug 20261203-004208: the only failure was EngineTests.cu, a test the slice does not own, with
        # the GPU taken by another process; flash_lite blamed the brief and the run stopped with no retry. Evidence
        # from the test frame (not the diff) that names only files outside the slice (owned or changed) is not the
        # brief's fault: the caller reruns.
        # bug 20261203-103857-VoiceCloner: E0514 (a crate built by another rustc) was classed brief_defect. A
        # toolchain or host error in the test frame is the environment's, never the brief's.
        if evidence not in ' '.join(diff.split()) and unowned_evidence(evidence, list(item.get('files_owned') or []) + list(change.get('files') or [])):
            return 'env', ('the failure is in %s, outside the slice (environment, flaky or a side effect): %s'
                           % (evidence[:200], str(data.get('why') or '')))
        return 'brief', str(data.get('why') or 'the brief cannot be met as written') + ' (evidence: %s)' % evidence[:200]

    def unwritten_owned(self, item, change, text=None):
        """Owned files (no glob) that the change did not touch and that do not exist in the tree. With TEXT, only
        those whose path or base name it mentions. [] when there is no shell."""
        done = set(change.get('files') or [])
        names = [f for f in (item.get('files_owned') or []) if f and f not in done and not any(c in f for c in '*?[')]
        if text is not None:
            names = [f for f in names if f in text or os.path.basename(f) in text]
        if not names or self.shell is None:
            return []
        out = []
        for f in names:
            cmd = 'test -e %s' % shlex.quote(f)
            try:
                code, _ = self.shell(cmd, quiet=True)
            except TypeError:
                code, _ = self.shell(cmd)
            if code == 1:
                out.append(f)
        return out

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

    def judge(self, author_provider, item, lane, diff_text, frame, diff_ref=None, invariants=(), non_goals=(),
              owner_steer=None, diagnostics=None, already_done=None):
        """Returns (verdict, defects, judge model). The author's lab is never called. Nits go to self.last_nits.
        DIFF_REF (owner 2026-11-29, token efficiency): the change dict with the saved diff's 'path' and 'sha1'; the
        judge then gets the path and hash and reads the diff itself, never the text inline."""
        self.last_nits, self.last_judge_lab, self.last_judge_vague, self.last_defect_recs = [], None, False, []
        self.last_judge_brief, self.last_judge_error = [], None
        self.last_judge_last_resort, self.last_judge_held = False, None
        payload = {'contract': item, 'diff': diff_text, 'test_frame': frame}
        ref = diff_file(diff_ref)
        if ref:
            payload = {'contract': item, 'diff_file': ref, 'test_frame': frame}
        if owner_steer is not None:
            payload['owner_steer'] = owner_steer
        if diagnostics is not None:
            payload['diagnostics'] = diagnostics
        if already_done is not None:
            payload['already_done'] = already_done
        # The plan's invariants and non_goals the worker was given: a slice is judged
        # against them too, never against the contract alone.
        if invariants:
            payload['invariants'] = [str(x) for x in invariants]
        if non_goals:
            payload['non_goals'] = [str(x) for x in non_goals]
        cands = judge_candidates(author_provider, item.get('tag'), lane, self.off, tiebreak=True)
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
        except (NoModel, QuotaStop, ProviderError) as exc:
            # Empryo s3 2026-12-10: a slice was marked done with judge null and no word of why; the reason now goes
            # to the attempt record, the slice result and the merge note
            self.last_judge_error = ('%s: %s' % (type(exc).__name__, exc))[:300]
            got = None if isinstance(exc, QuotaStop) else self._last_resort_judge(author_provider, cands, payload)
            if got is None:
                return 'unverified', [], None
            used, result = got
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
        # bug 20261202-075514: a brief line stops the run, so it must quote a line the contract has and
        # must not be a conflict the judge resolved itself ('the explicit 404 requirement governs'); else a nit
        kept_brief = []
        for b in brief:
            why = brief_line_dropped(b, item)
            if why:
                self.last_nits.append('brief line dropped (%s): %s' % (why, b))
            else:
                kept_brief.append(b)
        brief = kept_brief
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
        kept_recs, wrong_recs = contract_gate.split_defects(recs, item)
        plan_lines = list(payload.get('invariants') or []) + list(payload.get('non_goals') or [])
        if plan_lines:   # a defect that quotes a plan invariant or non_goal counts like one that quotes the contract
            back = [r for r in wrong_recs
                    if contract_gate.quote_in_contract(r.get('quote') if isinstance(r, dict) else '',
                                                       {'goal': '', 'acceptance': plan_lines})]
            if back:
                kept_ids = {id(r) for r in kept_recs + back}
                kept_recs = [r for r in recs if id(r) in kept_ids]
                wrong_recs = [r for r in wrong_recs if id(r) not in kept_ids]
        text_by_id = {id(rec): text for text, rec in zip(defects, recs)}
        kept_defects = [text_by_id[id(rec)] for rec in kept_recs]
        wrong_defects = [text_by_id[id(rec)] for rec in wrong_recs]
        for text in wrong_defects:
            self.last_nits.append('judge wrong (quote not in contract): ' + text)
        defects, recs = kept_defects, kept_recs
        if brief:
            return self._brief_fail(brief, defects, recs, used['model'])
        if not defects and wrong_defects:
            self.last_judge_vague = True
            return 'unverified', ['judge wrong: ' + wrong_defects[0]], used['model']
        if not defects:
            return 'pass', [], used['model']
        self.last_defect_recs = recs
        return 'fail', defects, used['model']

    def _last_resort_judge(self, author_provider, cands, payload):
        """Bug 20261216-091941 (owner: 'allow fabel as the last resort judge when the other two are down,
        but the owner has to explicity approve the fallback'): when every judge in the chain is unavailable, Fable
        judges, but only while the owner's Fallback approval is open (AskUserQuestion header 'Fallback' or the owner's
        allow-fallback; never the model). Without it the review stays unverified and last_judge_held says what to ask.
        Returns (candidate, result) or None."""
        cand = LAST_RESORT_JUDGE
        if any(c.get('model') == cand['model'] for c in cands) or cand['provider'] in (self.off or ()):
            return None
        if self.fallback_ok is None or self.fallback_ok() is not True:
            self.last_judge_held = {'agent': 'judge', 'from': ','.join(c['model'] for c in cands), 'to': cand['model'],
                                    'effort': cand['effort'], 'reason': 'judges_unavailable'}
            return None
        try:
            used, result = self.call('judge', [cand], payload)
        except (NoModel, QuotaStop, ProviderError) as exc:
            self.last_judge_error = ('%s; last-resort fable: %s: %s'
                                     % (self.last_judge_error, type(exc).__name__, exc))[:400]
            return None
        self.last_judge_last_resort = True
        if used.get('provider') == author_provider:
            self.last_judge_lab = 'same'
        return used, result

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
                      'status': result.get('status') if result is not None else 'retry',
                      'self_check': st.get('self_check')}   # 'off', 'pass', 'fail', 'skipped: <note>' (None: not reached)
            if st.get('judge_error'):
                record['judge_error'] = st['judge_error']
            if st.get('judge_last_resort'):
                record['judge_last_resort'] = True
            if 'partial_diff' in st:     # an in-call cap stop kept the diff it left (never tested, judged or applied)
                record['partial_diff'] = st['partial_diff']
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

    def _diagnostic_log(self):
        code, log = self.shell(self.check_cmd)
        # The live shell switches from the project root to the worker's tree during the slice.
        runner = getattr(self.shell, '__self__', None)
        root = getattr(runner, 'current', None) or getattr(runner, 'root', None) or os.getcwd()
        return code, '\n'.join(route_diag.normalize(line, root) for line in log.splitlines())

    def run_slice(self, item, lane, invariants=(), non_goals=(), test_cmd=None, split_done=False, test_deferred=False):
        subs0 = len(self.ledger.subs)
        self._slice_calls0 = len(self.ledger.calls)
        self._slice_forgiven = 0
        sid, previous, models, stray_hits = item['id'], None, [], 0
        out = {'slice_id': sid, 'status': 'failed', 'attempts': 0, 'review': None, 'author': None, 'defects': []}
        owner_steer, baseline = [], None

        def check_after(attempt):
            if baseline is None or self.check_cmd is None:
                return None
            _, after = self._diagnostic_log()
            diagnostics = route_diag.delta(baseline, after, None)
            out['diagnostics'] = diagnostics
            self._event('diag', slice=sid, attempt=attempt, new_count=diagnostics['new_count'],
                        fixed_count=diagnostics['fixed_count'])
            return diagnostics

        def run_test(attempt):
            code, log = self.shell(test_cmd)
            self._event('test', slice=sid, attempt=attempt, exit_code=code)
            return code, log

        base_row = row_for(item.get('tag'), lane)
        row = base_row
        # read once per slice: a cache refresh mid-slice must not change the attempt-1 model (review 1.0.207)
        codex_first = bool(self.codex_first and 'openai' not in self.off and self.codex_first())
        bal = self.balance() if self.balance else None
        neon_paused = False
        if isinstance(bal, dict):
            neon_paused = bool(bal.get('neon_paused'))
            want_sol = (base_row == 'refactor' and bal.get('first') == 'sol'
                        and 'openai' not in self.off and self.health.up('openai'))
            if neon_paused or want_sol:
                cells = provider_week.balanced_cells(
                    WORKER_TABLE[base_row], first='sol' if want_sol else 'neon', neon_paused=neon_paused)
                if cells != list(WORKER_TABLE[base_row]):
                    derived = base_row + (':neon_paused' if neon_paused else ':sol_first')
                    if WORKER_TABLE.get(derived) != cells:
                        WORKER_TABLE[derived] = cells
                    row = derived
                    changed = next(((a[0], b[0]) for a, b in zip(WORKER_TABLE[base_row], cells) if a[0] != b[0]),
                                   ('neon', 'sol'))
                    self.ledger.subs.append({
                        'agent': 'worker', 'from': changed[0], 'to': changed[1],
                        'reason': 'gemini_week_pause' if neon_paused else 'week_balance',
                        'note': 'table choice, no Fallback prompt',
                    })
        # bug 20261202-030907: with Gemini off (./hx provider off gemini) the debug row ran Opus twice and never
        # Sol: the off Neon cell was skipped per call and its stand-in (Opus, WALK) took the attempt. A provider the
        # owner switched off leaves the row: the next cell of the table writes, a table choice with no Fallback prompt.
        row = self._row_without_off(row)
        # estimate_over_cap: one estimate per slice; over the remaining Claude cap with OpenAI on and up, the table
        # starts on Sol (a table choice, not a fallback: no Fallback prompt). OpenAI off or down: the table as written.
        est, over, reroute = None, False, False
        if self.estimate is not None:
            est = self.estimate(item)
        if est and self.claude_cap and table_cell(row, 1)['provider'] == 'anthropic':
            self._sync_cap()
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
        no_edit_retry = {'used': False}
        forgiven_seen = []      # the retry notes whose stopped attempt left the slice share (kept alive: no id reuse)
        turn_cap_retry = {'used': False}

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
                   estimate_basis=size['basis'], size_tier=tier, routed_row=base_row, attempt_lines=[])
        if (opus_first or any(table_cell(row, a, codex_first)['model'] == 'sonnet' for a in (1, 2, 3))) \
                and not reroute and sonnet_failed_before(self.sonnet_state, item):
            ban_sonnet('Sonnet failed this slice in an earlier run', record=False)
        before = [r.get('writer') for r in earlier
                  if r.get('writer') in ('opus', 'sonnet') and not r.get('brief_defect') and not r.get('cap_stop')
                  and not r.get('env_fail') and not harness_stray_row(r) and not stale_gate_row(r)
                  and not baseline_red_row(r, sid, item, self.tried_state and os.path.join(
                      os.path.dirname(self.tried_state), 'runs'))]
        if opus_first and lead['model'] == 'sonnet' and ban['on'] and 'sonnet' not in before:
            before.append('sonnet')
        shift = 1 if opus_first and before else 0
        if shift:
            opus['out'], opus['from'] = True, before[0]
            opus['detail'] = '%s failed this slice in an earlier run' % before[0].capitalize()

        def tried(attempt, writer, reason, change=None, result=None, judge=None, rejection=None, cap_stop=False,
                  env_fail=False):
            files = list((change or {}).get('files') or [])
            ref = diff_file(change) if change else None
            row = {'run': run, 'attempt': attempt, 'writer': writer, 'approach': _approach(result, files),
                   'judge': judge, 'reason': reason, 'diff': (ref or {}).get('path') if isinstance(ref, dict) else ref}
            if rejection:    # RES-36: a later run of this slice gets the judge's reasons, not only 300 chars
                row['rejection'] = rejection
            if cap_stop:     # bug 20261202-063816: our cap stopped it; opus_once of a later run skips it
                row['cap_stop'] = True
            if env_fail:     # bug 20261204-063853: an environment failure is not the writer's; opus_once skips it
                row['env_fail'] = True
            if judge == 'gate' or reason == NO_CHANGE:   # 20261215-051259: a later fix makes this row stale
                row['gate_code'] = gate_code_hash()
            if change and change.get('text') is not None:     # RES-36: the real size feeds a later estimate
                row['actual_lines'] = count_diff_lines(change.get('text'))
            tried_record(self.tried_state, item, row)

        brief_item = item   # the contract as planned: a voided planner line must not change its brief_sha
        def brief_stop(attempt, fault=None):
            # bug 20261202-062559: a brief_defect stop marks this run in tried.jsonl and drops its Sonnet ban,
            # so a rerun with the fixed brief starts on the first writer (no opus_once Fallback hold)
            mark = {'run': run, 'attempt': attempt, 'writer': None, 'reason': 'brief_defect', 'brief_defect': True}
            if fault:       # audit 2026-12-15: a rerun of the same brief text is refused naming these
                mark['fault'] = ' '.join(str(fault).split())[:300]
            mark['brief_sha'] = brief_key(brief_item, list(invariants) + list(non_goals))   # bug 20261216-194437-ForgeGame
            tried_record(self.tried_state, item, mark)
            sonnet_forget(self.sonnet_state, self.run_id)

        # audit 2026-12-15 (owner: fix it): the same brief text was rerun after brief_defect stops up to 16 times.
        # After BRIEF_RERUN_MAX such runs the brief is refused before any worker call; any text change resets it.
        stops = brief_defect_runs(self.tried_state, item, exclude_run=run,
                                  plan_lines=list(invariants) + list(non_goals))
        if len(stops) >= BRIEF_RERUN_MAX:
            listed = '; '.join('%s: %s' % (r, f) for r, f in list(stops.items())[-3:])
            why = ('this exact brief already stopped on brief_defect in %d earlier runs (%s); rerunning it unchanged '
                   'spends a worker on the same fault' % (len(stops), listed))
            out['defects'] = [why]
            self.refuse('brief_defect', sid, 0, 'brief rerun unchanged after %d brief_defect stops' % len(stops),
                        'slice %s brief' % sid, 'rewrite the brief (the slice contract or the plan invariant or '
                        'non_goal it refuted) so it answers those faults, then rerun', by='harness')
            return dict(out, status='brief_defect', fault=why, models=models)

        # Acme 20261215-041431: a test that already fails on the untouched tree in files the slice does not own
        # was retried three times. The test runs once before attempt 1: a command that cannot run or finish stops
        # here, and a later failure that only names files it already named, outside files_owned, stops with no retry.
        base = None
        if test_cmd and self.test_baseline is not None and 'gpu run' not in test_cmd:
            b_code, b_log = self.test_baseline(sid, test_cmd)
            self._event('test', slice=sid, attempt=0, exit_code=b_code)
            b_last = (str(b_log).strip().splitlines() or [''])[-1][:300]
            own_named = any(os.path.basename(f) in str(b_log) for f in item.get('files_owned') or [])
            if b_code == 124 or (b_code in (126, 127) and not own_named):
                what = ('timed out' if b_code == 124 else 'not found' if b_code == 127 else 'not executable')
                why = ('the --test command %s on the untouched tree, before any change (exit %d): %s'
                       % (what, b_code, b_last))
                out['defects'] = [why]
                out['tests'] = {'cmd': test_cmd, 'status': 'not_run', 'exit': b_code, 'baseline': True}
                self.refuse('brief_defect', sid, 0, why, 'test command: ' + test_cmd,
                            'fix the command, the PATH or the timeout so it runs on the current tree, then rerun',
                            by='harness')
                brief_stop(0, why)
                return dict(out, status='brief_defect', fault=why, models=models)
            if b_code != 0:
                base = {'exit': b_code, 'log': str(b_log)}
                out['test_baseline'] = {'exit': b_code, 'tail': '\n'.join(str(b_log).strip().splitlines()[-15:])[-1500:]}

        def ran(attempt, model, cell, same):
            # bug 20261203-022653: attempt 2 was a turn-cap continuation of Opus while the report said
            # 'worker attempt 2 neon -> sol'; each worker attempt now says which model ran it and why
            stop = (previous or {}).get('no_edit_retry') or {}
            why = ('same-model retry: attempt %d stopped at the %s' % (attempt - 1, 'turn cap'
                   if stop.get('turns') == WORKER_TURNS_NOTE else 'no-edit limit')) if same else 'table cell %d' % cell
            self.ledger.worker_runs.append({'slice': sid, 'attempt': attempt, 'model': model, 'why': why})

        for attempt in (1, 2, 3):
            if attempt + shift > 3:
                break
            gate_closed = not reroute and self.fallback_ok is not None and self.fallback_ok() is False
            if base_row == 'long_job' and attempt == 2 and not split_done:
                return dict(out, status='needs_split', models=models)
            # audit 2026-12-15: a failed attempt far larger than the estimate is retried whole at the same size; it
            # is split first (actual > SPLIT_GROWTH x estimate and > SPLIT_MIN_LINES lines)
            # bug 20261216-100500: one big failed attempt (567 lines, 4 of 5 new tests passing) is often
            # nearly done; it is retried with the failure fed back. A split is asked only after two failed attempts
            # in a row both far over the estimate (the smaller of the two must clear the bar).
            sizes = [a.get('actual_lines') or 0 for a in (out.get('attempt_lines') or [])[-2:]]
            grown = min(sizes) if len(sizes) == 2 else 0
            # bug 20261216-083157-ForgeGame: a low-confidence heuristic (p90 off by 19x) never ends a run after one
            # failed attempt; only a medium or high estimate (plan size, earlier attempt, a sure goal) asks for a split
            if attempt >= 2 and not split_done and not (previous or {}).get('no_edit_retry') and size['lines'] \
                    and size.get('confidence') in ('medium', 'high') and grown > SPLIT_MIN_LINES and grown > SPLIT_GROWTH * size['lines']:
                why = ('attempts %d and %d each wrote %d+ lines against an estimate of %d and failed; split the slice '
                       'into smaller slices with disjoint files' % (attempt - 2, attempt - 1, grown, size['lines']))
                out['split_reason'] = why
                self.refuse('needs_split', sid, attempt - 1, why, 'slice %s' % sid,
                            'split it (or narrow files_owned) and rerun each part', by='harness')
                return dict(out, status='needs_split', models=models)
            payload = {'contract': item, 'invariants': list(invariants), 'non_goals': list(non_goals)}
            refs = request_refs(self.request, [item, list(invariants)])
            if refs:
                payload['request_refs'], payload['request_refs_rule'] = refs, REQUEST_REFS_RULE
            if test_deferred and not test_cmd and (self.request_test or self.later_owned):
                payload['test_deferred'] = DEFERRED_RULE % (self.request_test or 'the request test',
                                                            ', '.join(self.later_owned) or 'none')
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
            if out.get('test_baseline'):
                payload['test_baseline'] = out['test_baseline']
            # RES-36 opus_once: after an Opus failure the next cell is the table choice (primary), Opus never again
            one = 2 if opus_first and opus['out'] else 1
            first = table_cell(row, one, codex_first, reroute, ban['on'], lead)
            primary = {first['model'], 'carbon' if first.get('seat') == CARBON else ''}
            cell_n = min(3, (1 if gate_closed else attempt) + shift)
            retry_same = bool(previous and previous.get('no_edit_retry'))
            if retry_same:          # the no-edit retry runs the same cell as the stopped attempt
                cell_n = min(3, (1 if gate_closed else attempt - 1) + shift)
                payload['no_edit_off'] = True
                if not any(n is previous['no_edit_retry'] for n in forgiven_seen):   # each forgiven stop once
                    forgiven_seen.append(previous['no_edit_retry'])
                    stopped = next((c for c in reversed(self.ledger.calls[self._slice_calls0 or 0:])
                                    if c.get('provider') == 'anthropic' and c.get('agent') == 'worker'), None)
                    self._slice_forgiven += self._cap_tokens(stopped) if stopped else 0
            if opus_first and opus['out'] and cell_n == 1:
                cell_n = 2
            cands = worker_candidates(item.get('tag'), lane, cell_n, codex_first=codex_first, skip_claude=reroute,
                                      no_sonnet=ban['on'], lead=lead, row=row)
            if opus_first and opus['out']:      # lead_once: neither Opus nor Sonnet writes this slice again
                cands = [c for c in cands if c['model'] not in ('opus', 'sonnet')]
            # bug 20261210-140132: Neon writes paused (Gemini week) left the row, but Neon stayed a stand-in of
            # the cell (Fable's WALK), so a fable_cap offered a Fallback to Neon that could not run. A paused Neon
            # leaves the chain; Opus stands in when the chain has no other Claude model and Opus may still write.
            if neon_paused and any(c['model'] == 'neon' for c in cands):
                have = {c['model'] for c in cands}
                sub = None if (reroute or (opus_first and opus['out']) or 'anthropic' in self.off
                               or have & {'opus', 'sonnet'}) else 'opus'
                kept = []
                for c in cands:
                    if c['model'] != 'neon':
                        kept.append(c)
                    elif sub:
                        kept.append(E(sub, c['effort']))
                        sub = None
                cands = kept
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
                if pick_row != base_row:
                    self._drop_pick('worker', step_name, wp, 'row_mismatch',
                                    slice=sid, attempt=attempt, pick_row=pick_row, row=base_row)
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
            if not pick_cand and not retry_same and gate_closed and attempt > 1 and previous \
                    and previous.get('defects') == [NO_CHANGE] \
                    and first['provider'] not in self.off:
                nxt = table_cell(row, min(3, attempt + shift), codex_first, no_sonnet=ban['on'])
                if nxt['model'] not in primary and nxt['provider'] not in self.off:
                    return dict(out, status='needs_fallback_approval', models=models,
                                fallback={'agent': 'worker', 'from': first['model'], 'to': nxt['model'],
                                          'effort': nxt['effort'], 'reason': 'no_change'})
            # owner 2026-11-30 (item 7): Opus (or Sonnet) failed and the next cell is Neon: a fallback, never silent
            if opus_first and opus['out'] and not opus['logged'] and not pick_cand:
                detail = opus.get('detail') or '%s failed this slice in this run' % (opus['from'] or 'opus').capitalize()
                # bug 2026-12-10 (SalaciousHarness run 20261210-161600-2704396): with Gemini and Codex off the table
                # cell fell back to Opus, so the hold offered a Fallback to Opus; the owner approved it and the rerun
                # dropped Opus (opus_once) and ended 'no worker model left'. No runnable worker: say so, no Fallback ask
                if not [c for c in cands if c['provider'] not in self.off]:
                    msg = ('no worker model left: %s, so %s never writes this slice again, and every other worker '
                           'model is off (%s); to pass: turn a provider on, or the owner decides split or replan'
                           % (detail, (opus['from'] or 'opus').capitalize(), ', '.join(sorted(self.off)) or 'none'))
                    out['defects'] = out['defects'] + [msg]
                    return dict(out, status='failed', action='split_or_replan', models=models)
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
            pick_model = (st['writer'] or {}).get('model')
            alts = []
            for cand in cands[1:]:
                m = cand.get('model')
                if m and m != pick_model and m not in alts:
                    alts.append(m)
            pick_reason = ('pick' if pick_cand is not None
                           else 'same-model retry' if retry_same
                           else self._route_reason(sid, subs0))
            if pick_reason == 'table':
                pick_reason = 'table cell %d' % cell_n
            self._last_attempt_pick = {'slice': sid, 'attempt': attempt, 'pick': pick_model,
                                       'alternatives': alts, 'reason': pick_reason}
            self._event('attempt', slice=sid, attempt=attempt, model=pick_model)
            if self.steer is not None:
                entries = self.steer(sid)
                if entries:
                    owner_steer.extend(entries)
                    self._event('steer', slice=sid, attempt=attempt, count=len(entries))
            if self.steer is not None or owner_steer:
                payload['owner_steer'] = list(owner_steer)
            if baseline is None and self.check_cmd is not None:
                code, baseline = self._diagnostic_log()
                if code in (126, 127):
                    self.check_cmd = None
                    baseline = None
                    out.setdefault('notes', []).append(
                        'diagnostics disabled for this run: check command exited %d' % code)
            failed = None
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
                    keep('%s.worker-%d.log' % (sid, attempt), _worker_log((result or {}).get('text'),
                                                                          (result or {}).get('trace')))
            except FallbackHeld as held:
                st['writer'] = self._last_worker or st['writer']
                return self._emit_attempt(st, dict(out, status='needs_fallback_approval', fallback=held.info,
                                                   models=models))
            except PauseDeclined as stop:      # item 15: declined while the worker call was frozen
                st['writer'] = self._last_worker or st['writer']
                writer = (st['writer'] or {}).get('model')
                tried(attempt, writer, 'declined at the token pause: %s' % stop, None, cap_stop=True)   # bug 20261219-083929: an owner decline is no model failure
                return self._emit_attempt(st, dict(out, status='declined', pause=stop.info, models=models + [writer]))
            except BudgetStop as stop:
                st['writer'] = self._last_worker or st['writer']
                kept = None
                if stop.info.get('in_call'):     # an in-call cap stop: keep the diff it left (never tested, judged or applied)
                    try:
                        kept = self.diff(item)
                    except Exception:
                        kept = None
                    if not (isinstance(kept, dict) and kept.get('files')):
                        kept = None
                # RES-36: the next run starts on the next cell. A slice-share stop (bug 20261202-063816)
                # comes before any call of this attempt: the earlier attempt has its own row, so none is added.
                if (st['writer'] or {}).get('model') == 'opus' and not stop.info.get('share'):
                    tried(attempt, 'opus', 'Claude cap stop: %s' % stop, kept, cap_stop=True)   # bug 20261219-120511-AnonGit: our cap stop is no model failure
                if over and est:   # over cap with OpenAI off or down: the table ran as written
                    stop.info['estimate'] = est
                budget = stop.info
                if not self.claude_shared:
                    budget = dict(budget)
                    budget.pop('others', None)
                if kept is not None:
                    check_after(attempt)
                    import hashlib
                    text = str(kept.get('text') or '')
                    budget['partial_diff'] = st['partial_diff'] = {
                        'path': (diff_file(kept) or {}).get('path'), 'files': kept['files'],
                        'sha1': hashlib.sha1(text.encode('utf-8')).hexdigest(), 'lines': count_diff_lines(text)}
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
                if err.kind == 'no_edit':
                    # route_run stopped the worker after its turns with no edit: an empty diff, recorded as NO_CHANGE
                    model = getattr(err, 'model', None) or '?'
                    if keep:    # bug 1.0.272: the log names the tool calls of the stopped turns
                        keep('%s.worker-%d.log' % (sid, attempt), _worker_log(
                            'stopped: no edit after %s turns' % err.info.get('turns'), err.info.get('trace')))
                    if not getattr(err, '_claude_recorded', False):
                        split = err.info.get('split') if isinstance(err.info.get('split'), dict) else {}
                        self.ledger.calls.append({'agent': 'worker', 'provider': getattr(err, 'provider', None),
                                                  'model': model, 'effort': None,
                                                  'tokens': _claude_tokens_of(err) or (
                                                      getattr(err, 'tokens_in', 0) + getattr(err, 'tokens_out', 0)),
                                                  'fresh': split.get('fresh', 0), 'cached': split.get('cached', 0),
                                                  'out': split.get('out', getattr(err, 'tokens_out', 0)),
                                                  'error': str(err)[:500]})
                        self._record_claude_shared(getattr(err, 'provider', None))
                    models.append(model)
                    ran(attempt, model, cell_n, retry_same)
                    out.update(attempts=attempt, author=model)
                    self.ledger.attempts[sid] = attempt
                    previous = {'diff_summary': '', 'test_frame': None, 'defects': []}
                    out['defects'] = previous['defects'] = [NO_CHANGE]
                    st['defects'] = out['defects']
                    out.setdefault('notes', []).append('stopped after %s turns with no edit (limit %s: route.no_edit_turns scaled to the slice files)'
                                                       % (err.info.get('turns'), err.info.get('limit')))
                    # bug 20261202-042645: Opus spent 15 turns reading the API a 636-line port needs, was
                    # stopped by our turn limit and charged opus_once. The first such stop of a Claude model is our
                    # limit, not its failure: one retry on the same model with no no-edit limit (WORKER_MAX_TURNS
                    # still caps it); a second stop counts as a failure.
                    if model in ('opus', 'sonnet') and not no_edit_retry['used']:
                        no_edit_retry['used'] = True
                        previous['no_edit_retry'] = {'model': model, 'turns': err.info.get('turns'),
                                                     'note': NO_EDIT_RETRY}
                        out['notes'].append('no-edit stop of %s not counted as a failure: one retry on %s with no '
                                            'no-edit limit' % (model, model))
                        forgiven = True
                    else:
                        sonnet_failed(model, 'no edit')
                        forgiven = False
                    last = self._last_worker if (self._last_worker or {}).get('model') == model else None
                    st['writer'] = last or next((c for c in cands if c['model'] == model),
                                                {'model': model, 'effort': getattr(err, 'effort', None)})
                    tried(attempt, model, NO_CHANGE, None, None, cap_stop=forgiven)
                    self._emit_attempt(st)
                    continue
                # bug 1.0.84: a worker timeout stopped the whole run with no slice;
                # it is a failed attempt, and the next attempt row runs another model
                model = getattr(err, 'model', None) or '?'
                if keep:
                    keep('%s.worker-%d.log' % (sid, attempt), _worker_log(
                        getattr(err, 'text', '') or getattr(err, 'kind', ''), err.info.get('trace')))
                salvage = self.diff(item) if err.kind == 'transient' and err.info.get('diff_left') else None
                if salvage and salvage.get('files') and (salvage.get('text') or '').strip():
                    # bug 1.0.263 (2026-12-01, DEMO s4): Neon wrote 1,583 lines in 25 minutes, then agy ended with a
                    # network error; the diff was dropped untested and the run asked for an Opus fallback. A provider
                    # cut is not a model failure: the change it left is tested and judged like any other.
                    if not getattr(err, '_claude_recorded', False):
                        self.ledger.calls.append({'agent': 'worker', 'provider': getattr(err, 'provider', None),
                                                  'model': model, 'effort': None,
                                                  'tokens': getattr(err, 'tokens_in', 0) + getattr(err, 'tokens_out', 0),
                                                  'fresh': 0, 'cached': 0, 'out': getattr(err, 'tokens_out', 0),
                                                  'error': ('provider error after writing; the diff is tested and '
                                                            'judged: %s' % err)[:500]})
                        self._record_claude_shared(getattr(err, 'provider', None))
                    last = self._last_worker if (self._last_worker or {}).get('model') == model else None
                    used = dict(last or next((c for c in cands if c['model'] == model),
                                             {'model': model, 'provider': getattr(err, 'provider', None),
                                              'effort': getattr(err, 'effort', None)}))
                    used.setdefault('provider', getattr(err, 'provider', None))
                    result = {'text': 'the call ended with a provider error after writing: %s'
                                      % str(err.text or err.kind)[:300]}
                    st['writer'] = used
                    out.setdefault('notes', []).append(
                        'worker %s ended with a provider error but left %d changed file(s); tested and judged, not '
                        'dropped' % (model, len(salvage['files'])))
                else:
                    failed = err
            if failed is not None:
                err = failed
                self.worker_failed.add(model)
                opus_failed(model)
                models.append(model)
                ran(attempt, model, cell_n, retry_same)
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
                check_after(attempt)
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
            ran(attempt, used['model'], cell_n, retry_same)
            out.update(attempts=attempt, author=used['model'])
            self.ledger.attempts[sid] = attempt
            change = self.diff(item)   # the harness computes the diff; the model's file list is not trusted
            diagnostics = check_after(attempt)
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
                    tried(attempt, used['model'], 'declined at the token pause (%d tokens)' % spent, change, result,
                          cap_stop=True)    # bug 20261219-083929: an owner decline is no model failure
                    return self._emit_attempt(st, dict(out, status='declined', pause=no, models=models))
            out['attempt_lines'] = list(out.get('attempt_lines') or []) + [
                {'attempt': attempt, 'model': used['model'], 'actual_lines': st['actual_lines']}]
            out['actual_lines'] = st['actual_lines']
            previous = {'diff_summary': ', '.join(change['files']), 'test_frame': None, 'defects': []}
            if diff_file(change):    # owner 2026-11-29: the retry worker reads the previous diff itself
                previous['diff_file'] = diff_file(change)
            cite = self.cite_line
            claim = brief_defect_claim((result or {}).get('text'), item,
                                       (lambda rel, n: cite(item, rel, n)) if cite else None,
                                       plan_lines=list(invariants or ()) + list(non_goals or ()))
            late = deferred_claim(claim[1], self.request_test, self.later_owned, claim[0]) if claim and test_deferred \
                and not test_cmd else None
            if late:
                # bug 20261211-055216-VoiceCloner: the claim rests on work after this slice; the attempt goes on to
                # the usual checks and the judge, and a retry is told why the claim was not taken
                out.setdefault('notes', []).append(DEFERRED_CLAIM % late)
                previous['defects'] = [DEFERRED_CLAIM % late]
                claim = None
            if claim and 'planner_lines_void' not in item and planner_line(claim[0], self.request):
                note = PLANNER_LINE_VOID % claim
                item = dict(item, planner_lines_void=[note])   # worker and judge both read the contract
                previous['no_edit_retry'] = {'model': used['model'], 'turns': 'planner line refuted', 'note': note}
                out['defects'] = previous['defects'] = [note]
                st['defects'] = out['defects']
                out.setdefault('notes', []).append('planner-added line refuted (%s): voided, one retry on %s'
                                                   % (claim[1], used['model']))
                tried(attempt, used['model'], 'planner line refuted', change, result, cap_stop=True)
                self._emit_attempt(st)
                continue
            if claim:
                # owner 2026-12-10: the worker found a contract line the code refutes; no other model is tried
                # on a false premise. The owner is told the line and the citation (refusal flow).
                quoted, where = claim
                why = 'worker %s: contract line refuted by the code: "%s" (%s)' % (used['model'], quoted, where)
                out['defects'] = st['defects'] = [why]
                tried(attempt, used['model'], why, change, result)
                self.refuse('brief_defect', sid, attempt, 'contract line refuted by the code: "%s"' % quoted, where,
                            'fix or drop that contract line (or say why the code is wrong and must change) and rerun',
                            by=used['model'])
                brief_stop(attempt, why)
                return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
            stray = outside_owned(change['files'], item.get('files_owned', []))
            if stray:
                stray_hits += 1
                files = ', '.join(stray)
                previous['defects'] = ['wrote outside files_owned: ' + files]
                out['defects'] = previous['defects']
                st['defects'] = previous['defects']
                ours = harness_stray(stray)     # 20261207-161023: harness links, not the writer's
                if not ours:
                    sonnet_failed(used['model'], 'wrote outside files_owned')
                tried(attempt, used['model'], previous['defects'][0], change, result, env_fail=ours)
                self.refuse('stray', sid, attempt, 'wrote outside files_owned', files,
                            'change only files_owned (%s), or add these files to files_owned'
                            % ', '.join(item.get('files_owned') or []), by=used['model'])
                if stray_hits >= 2:
                    fault = 'wrote outside files_owned twice: %s; add them to files_owned or narrow the brief' % files
                    self.refuse('brief_defect', sid, attempt, 'wrote outside files_owned twice', files,
                                'add them to files_owned or narrow the brief', by='harness')
                    brief_stop(attempt, fault)
                    return self._emit_attempt(st, dict(out, status='brief_defect', fault=fault, models=models))
                self._emit_attempt(st)
                continue
            if not change['files']:
                done = None if late else already_done_claim(
                    (result or {}).get('text'), item,
                    (lambda rel, n: cite(item, rel, n)) if cite else None)
                if done and (test_cmd or test_deferred):
                    quoted, where = done
                    frame = None
                    passed = True
                    if test_cmd:
                        code, log = run_test(attempt)
                        verdict = self.triage(code, log, test_cmd)
                        frame = verdict.get('frame')
                        passed = verdict['status'] == 'pass'
                        out['tests'] = {'cmd': test_cmd, 'status': verdict['status'], 'exit': code}
                        st['test'], st['test_cmd'], st['test_exit'] = verdict['status'], test_cmd, code
                    else:
                        out['tests'] = {'cmd': None, 'status': 'deferred'}
                        st['test'] = 'deferred'
                    if passed:
                        rels = list(item.get('files_owned') or []) + [where.rsplit(':', 1)[0]]
                        claim_data = {'line': quoted, 'at': where,
                                      'files': self.tree_text(item, rels) if self.tree_text else {}}
                        review, defects, judge_model = self.judge(used['provider'], item, lane, '', frame,
                                                                  invariants=invariants, non_goals=non_goals,
                                                                  already_done=claim_data)
                        self._event('judge', slice=sid, attempt=attempt, model=judge_model, verdict=review)
                        st.update(verdict=review, judge_model=judge_model, defects=list(defects))
                        self.ledger.verdicts.append({'slice': sid, 'attempt': attempt, 'verdict': review,
                                                     'judge': judge_model, 'defects': list(defects)})
                        if review == 'pass':
                            out.pop('defects', None)
                            out.setdefault('notes', []).append('already done, no edit: "%s" shown by %s' % done)
                            out.update(review=review, defects=[], judge=judge_model, goal=item.get('goal'),
                                       files=[], already_done=where)
                            return self._emit_attempt(st, dict(out, status='done', models=models))
                        out.setdefault('notes', []).append(
                            'ALREADY DONE claim not taken: judge %s: %s' % (review, ' | '.join(map(str, defects))))
                    else:
                        out.setdefault('notes', []).append('ALREADY DONE claim not taken: the test did not pass')
                # bug 1.0.74: an empty diff was tested, judged and blamed three times;
                # nothing changed, so no test, judge or fault call can say more than this
                out['defects'] = previous['defects'] = [NO_CHANGE] + ([DEFERRED_CLAIM % late] if late else [])
                st['defects'] = out['defects']
                sonnet_failed(used['model'], 'empty diff')
                tried(attempt, used['model'], NO_CHANGE, change, result)
                self._emit_attempt(st)
                continue
            if used['model'] in ('opus', 'sonnet') and not turn_cap_retry['used'] \
                    and turn_capped((result or {}).get('text')):
                # bug 20261202-063816: Opus was mid-port of a 636-line test file at turn 25
                # (WORKER_MAX_TURNS, owner: stays 25); the half-done diff was judged, failed and charged to opus_once.
                # The first turn-cap stop with a diff is our cap, not the model's failure: no test or judge, one
                # retry on the same model in the warm tree, which keeps this diff for it to finish.
                turn_cap_retry['used'] = True
                # bug 20261205-034943-HausSight: the continuation finished photos.py again and never wrote the new
                # test file; it is told which owned files have no edit yet, to write first
                unwritten = self.unwritten_owned(item, change)
                previous['no_edit_retry'] = {'model': used['model'], 'turns': WORKER_TURNS_NOTE,
                                             'note': TURN_CAP_RETRY + (TURN_CAP_UNWRITTEN % ', '.join(unwritten)
                                                                       if unwritten else '')}
                out['defects'] = previous['defects'] = ['stopped at the turn cap mid-edit; not tested or judged']
                st['defects'] = out['defects']
                out.setdefault('notes', []).append('turn-cap stop of %s with a diff not counted as a failure: one '
                                                   'retry on %s continues it' % (used['model'], used['model']))
                tried(attempt, used['model'], 'turn cap stop (continued)', change, result, cap_stop=True)
                self._emit_attempt(st)
                continue
            frame = TEST_DEFERRED if test_deferred and not test_cmd else None
            if test_cmd:
                code, log = run_test(attempt)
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
                    brief_stop(attempt, out['defects'][0])
                    return self._emit_attempt(st, dict(
                        out, status='brief_defect', models=models,
                        fault='the --test command could not run (exit %d: %s); fix the command or the PATH '
                              '(e.g. a full path such as ~/.cargo/bin/cargo) and rerun' % (code, last)))
                old = preexisting_unowned(log, base['log'], item.get('files_owned'), change['files'], self.repo_path) \
                    if base and code != 0 else []
                if old:
                    files = ', '.join(old)
                    why = ('the test already fails on the untouched tree (exit %d) in files outside files_owned: %s; '
                           'no writer of this slice can fix them' % (base['exit'], files))
                    err = next((s.strip() for s in reversed(log.splitlines()) if re.match(r'\s*[\w.]*(Error|Exception):', s)), '')
                    if err:
                        why += ' (error: %s)' % err[:200]
                    out['tests'] = {'cmd': test_cmd, 'status': 'fail', 'exit': code, 'preexisting': old}
                    st['test'], st['test_cmd'], st['test_exit'] = 'fail', test_cmd, code
                    out['defects'] = st['defects'] = [why]
                    tried(attempt, used['model'], why, change, result, judge='test', env_fail=True)
                    self.refuse('brief_defect', sid, attempt, why, '%s: %s' % (test_cmd, files),
                                'fix those files first (or add them to files_owned, or narrow --test), then rerun; '
                                'the diff of this attempt is kept for review', by='harness')
                    brief_stop(attempt, why)
                    return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
                if base and code != 0 and same_failure_as_baseline(log, base['log']) and not failure_named(log, item) \
                        and not self.unwritten_owned(item, change):
                    # VoiceCloner 20261215-060610: a new owned file the attempt never wrote (the test it runs) keeps
                    # the failure the writer's: the attempt is incomplete, not blocked by the tree
                    # 20261215-053421: red before any change and red the same way after the attempt: the
                    # failure is not the writer's (opus_once and the Sonnet ban are not spent); the owner decides
                    head = sorted(failure_lines(log))[0][:200]
                    why = ('the test already failed this way on the untouched tree (exit %d), before any change, and '
                           'the attempt left that failure as it was: %s' % (base['exit'], head))
                    out['tests'] = {'cmd': test_cmd, 'status': 'fail', 'exit': code, 'same_as_baseline': True}
                    st['test'], st['test_cmd'], st['test_exit'] = 'fail', test_cmd, code
                    out['defects'] = st['defects'] = [why]
                    tried(attempt, used['model'], why, change, result, judge='test', env_fail=True)
                    self.refuse('brief_defect', sid, attempt, why, '%s: %s' % (test_cmd, head),
                                'make the test pass on the current tree first (or narrow --test); if this slice is '
                                'meant to fix that failure, name it in the contract, then rerun; the diff of this '
                                'attempt is kept for review', by='harness')
                    brief_stop(attempt, why)
                    return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
                verdict = self.triage(code, log, test_cmd)
                if verdict['status'] == 'flaky':
                    code, log = run_test(attempt)
                    verdict = self.triage(code, log, test_cmd)
                fault_kind = fault_why = None
                if verdict['status'] != 'pass':
                    fault_kind, fault_why = self.fault(item, ['tests: ' + verdict['status']], change,
                                                       verdict.get('frame'), log=log)
                    if fault_kind == 'env':
                        # bug 20261203-004208: a failure outside the slice is rerun once, never
                        # blamed on the brief; a second failure holds the run for the owner
                        code, log = run_test(attempt)
                        verdict = self.triage(code, log, test_cmd)
                frame = previous['test_frame'] = verdict.get('frame')
                out['tests'] = {'cmd': test_cmd, 'status': verdict['status'], 'exit': code}   # RES-36: full cmd
                st['test'] = verdict['status']
                st['test_cmd'], st['test_exit'] = test_cmd, code
                if verdict['status'] != 'pass':
                    out['defects'] = ['tests: ' + verdict['status']]
                    st['defects'] = out['defects']
                    kind, why = fault_kind, fault_why
                    if kind != 'env':   # bug 20261204-063853: an env failure bans no model
                        sonnet_failed(used['model'], 'tests ' + verdict['status'])
                    head = (str(frame or '').strip().splitlines() or [last])[0][:200]
                    self.refuse('test_fail', sid, attempt, 'tests: ' + verdict['status'],
                                '%s: %s' % (test_cmd, head), 'make `%s` exit 0' % test_cmd, by='test')
                    tried(attempt, used['model'], 'tests %s: %s' % (verdict['status'], head), change, result,
                          judge='test', env_fail=kind == 'env')
                    if kind == 'env':
                        out['defects'] = st['defects'] = ['tests: fail outside the slice twice: ' + why[:300]]
                        self.refuse('test_env', sid, attempt, out['defects'][0], '%s: %s' % (test_cmd, head),
                                    'free the environment (GPU, ports, another process) and rerun, or check the '
                                    'failing test by hand and apply the diff', by='fault')
                        return self._emit_attempt(st, dict(out, fault=why, models=models))
                    if kind == 'brief':
                        self.refuse('brief_defect', sid, attempt, why, 'slice %s brief' % sid,
                                    'fix the brief as the fault says, then rerun on the same model', by='fault')
                        brief_stop(attempt, why)
                        return self._emit_attempt(st, dict(out, status='brief_defect', fault=why, models=models))
                    self._emit_attempt(st)
                    continue
                # bug 20261203-053111-VoiceCloner: a worker with no shell adds a crate but cannot write its
                # Cargo.lock entry; the passing test regenerated the lock in the tree, so the judge and the patch
                # take the diff again when the test changed only lockfiles beside the worker's change
                relocked = self.lock_diff(item, change) if self.lock_diff else None
                if relocked:
                    change = relocked
            def _test_exists(name):
                if self.shell is None:
                    return False
                pat = '(^|[[:space:]])(def|function|fn|func)[[:space:]]+%s([^A-Za-z0-9_]|$)' % name
                code, _ = self.shell("git grep -q -E '%s'" % pat)
                if code == 0:
                    return True
                # bug 20261218-122824-DeviceHostLab: a C-style definition 'static int NAME(void){', no ';' after it
                pat = '[A-Za-z0-9_*&>][[:space:]*&]+%s[[:space:]]*[(][^;]*$' % name
                code, _ = self.shell("git grep -q -E '%s' -- '*.c' '*.h' '*.cc' '*.cpp' '*.hpp' '*.cxx' "
                                     "'*.java' '*.cs' '*.m' '*.mm'" % pat)
                if code == 0:
                    return True
                # bug 20261219-112125-AnonGit: a shell definition 'NAME() {' or 'NAME () {' in a bash test file
                pat = '^[[:space:]]*%s[[:space:]]*[(][[:space:]]*[)]' % name
                code, _ = self.shell("git grep -q -E '%s' -- '*.sh' '*.bash' '*.zsh' '*.ksh'" % pat)
                if code == 0:
                    return True
                # bug CP722: a JS registration "check('NAME', ...)"; the pattern holds no single quote
                pat = '^[[:space:]]*(await[[:space:]]+)?(check|test|it)[[:space:]]*[(][[:space:]]*.%s.[[:space:]]*,' % name
                code, _ = self.shell("git grep -q -E '%s' -- '*.js' '*.mjs' '*.cjs' '*.jsx' '*.ts' '*.tsx'" % pat)
                if code == 0:
                    return True
                if name not in contract_gate.unittest_modules(item):
                    return False
                # bug 20261215-050056: a test module name (python3 -m unittest test_cache)
                code, out = self.shell("git ls-files -- '%s.*' '*/%s.*'" % (name, name))
                return code == 0 and bool(str(out or '').strip())

            missing = contract_gate.missing_tests(item, change['text'], _test_exists)
            if missing:
                owned_test = next((f for f in (item.get('files_owned') or [])
                                   if re.search(r'(^|[/\\._-])tests?([/\\._-]|$)', f, re.I)), None)
                target = owned_test or change['files'][0]
                out['defects'] = previous['defects'] = ['missing test: ' + n for n in missing]
                st['defects'] = out['defects']
                st['verdict'] = 'missing_test'
                opus_failed(used['model'])
                tried(attempt, used['model'], 'missing test: ' + ' | '.join(missing), change, result, judge='gate')
                self.refuse('missing_test', sid, attempt,
                            'contract-named test %s is not in the diff' % missing[0],
                            '%s: %s' % (target, missing[0]),
                            'define the test function %s in that file, then self-check and the judge run' % missing[0],
                            by='gate')
                self._emit_attempt(st)
                continue
            if self.self_check_on:
                # token fix 1 (RES-36): the free lane checks every goal and acceptance line before the paid judge;
                # an unmet line is a failed attempt with that reason (no judge call, no Sonnet ban); a down lane skips
                unmet, note = self.self_check(item, change,
                                              test_passed=st.get('test_cmd') if st.get('test') == 'pass' else None)
                st['self_check'] = 'fail' if unmet else 'pass'
                if note:
                    out.setdefault('notes', []).append(note)
                    st['self_check'] = 'skipped: ' + note.split('skipped: ', 1)[-1]   # free lane down or broken
                if unmet:
                    out['defects'] = previous['defects'] = ['self-check: ' + u for u in unmet]
                    st['defects'] = out['defects']
                    st['verdict'] = 'self_check_fail'
                    opus_failed(used['model'])
                    tried(attempt, used['model'], 'self-check: ' + ' | '.join(unmet), change, result,
                          judge='self_check')
                    self.refuse('self_check', sid, attempt, unmet[0], ', '.join(change['files']),
                                'meet the contract line, then the paid judge runs', by='self_check')
                    self._emit_attempt(st)
                    continue
            else:
                st['self_check'] = 'off'
            review, defects, judge_model = self.judge(used['provider'], item, lane, change['text'], frame,
                                                      diff_ref=change, invariants=invariants,
                                                      non_goals=non_goals, owner_steer=payload.get('owner_steer'),
                                                      diagnostics=diagnostics)
            self._event('judge', slice=sid, attempt=attempt, model=judge_model, verdict=review)
            st.update(verdict=review, judge_model=judge_model,
                      judge_lab=getattr(self, 'last_judge_lab', None) or None, defects=list(defects))
            self.ledger.verdicts.append({'slice': sid, 'attempt': attempt, 'verdict': review, 'judge': judge_model,
                                         'defects': list(defects)})
            if getattr(self, 'last_judge_lab', None):
                self.ledger.verdicts[-1]['judge_lab'] = out['judge_lab'] = self.last_judge_lab
            if getattr(self, 'last_judge_error', None):
                self.ledger.verdicts[-1]['judge_error'] = st['judge_error'] = out['judge_error'] = self.last_judge_error
            if getattr(self, 'last_judge_last_resort', False):
                self.ledger.verdicts[-1]['judge_last_resort'] = st['judge_last_resort'] = out['judge_last_resort'] = True
            if getattr(self, 'last_judge_held', None):
                st['judge_held'] = out['judge_held'] = dict(self.last_judge_held)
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
                out['defects'] = defects or [JUDGE_VAGUE]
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
                brief_stop(attempt, why)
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
        runs = self.ledger.worker_runs
        subs = [dict(s, wrote=any(r['model'] == s.get('to') for r in runs))
                if s.get('reason') == 'provider_off' and s.get('agent') == 'worker' else s for s in self.ledger.subs]
        return {'calls': calls, 'substitutions': subs, 'worker_runs': list(runs),
                'tokens_by_provider': dict(health.tokens),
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
