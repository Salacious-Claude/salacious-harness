"""Jarvis actions: 'tell <session> to <text>' parsing, yes/no, confirmation
with expiry, and the read-only claude escalation. Standard library only.
Every external effect (subprocess, clock, date) is injected."""
import difflib
import json
import os
import re
import subprocess
import time

PERSONA = ("You are Jarvis, a calm British butler for a game developer. "
           "Answer in at most four short spoken sentences, plain text, no markdown. "
           "You may only read files; never propose edits as done.")
ALLOWED = 'Read,Grep,Glob'
DISALLOWED = 'Edit,Write,Bash,NotebookEdit'
TIMEOUT_S = 120
CONFIRM_TTL_S = 30.0

_FILLER = {'please', 'sir', 'jarvis', 'thanks', 'thank', 'you'}
_YES = {'yes', 'yeah', 'yep', 'yup', 'sure', 'confirm', 'confirmed', 'affirmative',
        'go ahead', 'do it', 'yes do it', 'go for it', 'okay', 'ok'}
_NO = {'no', 'nope', 'cancel', 'stop', 'negative', 'never mind', 'nevermind', 'dont', "don't"}

_TELL = re.compile(r"^\W*(?:jarvis\W+)?tell\s+(.+?)\s+to\s+(\S.*)$", re.I | re.S)


def _words(text):
    t = re.sub(r"[^\w' ]+", ' ', (text or '').lower())
    return [w for w in t.split() if w not in _FILLER]


def is_yes(text):
    return ' '.join(_words(text)) in _YES


def is_no(text):
    return ' '.join(_words(text)) in _NO


def _norm_name(s):
    return re.sub(r'[^a-z0-9]', '', s.lower())


def parse_tell(text, session_names):
    """'tell session to run the tests' -> ('session', 'run the tests') or None."""
    m = _TELL.match((text or '').strip())
    if not m or not session_names:
        return None
    spoken, body = _norm_name(m.group(1)), m.group(2).strip()
    if body.endswith('.') and not body.endswith('..'):  # STT sentence full stop, not part of the command
        body = body[:-1].rstrip()
    if not spoken or not body:
        return None
    by_norm = {_norm_name(n): n for n in session_names}
    if spoken in by_norm:
        return by_norm[spoken], body
    close = difflib.get_close_matches(spoken, list(by_norm), n=1, cutoff=0.75)
    return (by_norm[close[0]], body) if close else None


class Confirmation:
    def __init__(self, clock=time.monotonic, ttl=CONFIRM_TTL_S):
        self._clock, self._ttl = clock, ttl
        self._item = None
        self._at = 0.0

    def set(self, session, text):
        self._item, self._at = (session, text), self._clock()

    def pending(self):
        return self._item is not None and self._clock() - self._at <= self._ttl

    def resolve(self, utterance):
        """Returns (verdict, payload): none | expired | yes (session,text) | cancel."""
        if self._item is None:
            return 'none', None
        item, live = self._item, self.pending()
        self._item = None
        if not live:
            return 'expired', None
        return ('yes', item) if is_yes(utterance) else ('cancel', None)


def _default_spawn(argv, cwd):
    return subprocess.Popen(argv, cwd=cwd if cwd and os.path.isdir(cwd) else None,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def parse_stream(out):
    """Answer text from claude stream-json output."""
    parts, result = [], None
    for line in (out or '').splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get('type') == 'result' and isinstance(ev.get('result'), str):
            result = ev['result']
        elif ev.get('type') == 'assistant':
            for b in (ev.get('message') or {}).get('content') or []:
                if isinstance(b, dict) and b.get('type') == 'text' and b.get('text'):
                    parts.append(b['text'].strip())
    return (result if result else ' '.join(parts)).strip()


class Escalator:
    def __init__(self, spawn=None, counter_path=None, today=None, persona=PERSONA,
                 timeout=TIMEOUT_S, claude_bin='claude'):
        self._spawn = spawn or _default_spawn
        self._path = counter_path
        self._today = today or (lambda: time.strftime('%Y-%m-%d'))
        self._persona, self._timeout, self._bin = persona, timeout, claude_bin

    def _load(self):
        try:
            with open(self._path) as f:
                d = json.load(f)
            if d.get('date') == self._today():
                return int(d.get('count', 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return 0

    def count(self):
        return self._load() if self._path else 0

    def _bump(self):
        if not self._path:
            return
        tmp = self._path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump({'date': self._today(), 'count': self._load() + 1}, f)
            os.replace(tmp, self._path)
        except OSError:
            pass

    def argv(self, question):
        return [self._bin, '-p', question, '--allowedTools', ALLOWED,
                '--disallowedTools', DISALLOWED, '--output-format', 'stream-json',
                '--verbose', '--model', 'sonnet', '--append-system-prompt', self._persona]

    def ask(self, question, project_path, spend_tripped=False, cancel=None):
        """Answer text, or None when `cancel` (a threading.Event) fired and Claude was killed."""
        if spend_tripped:
            return "The spend guard is tripped, Sir. I will not call Claude."
        self._bump()
        try:
            proc = self._spawn(self.argv(question), project_path)
        except OSError:
            return "I could not start Claude, Sir."
        deadline = time.monotonic() + self._timeout
        while True:
            step = self._timeout if cancel is None else min(0.2, max(0.0, deadline - time.monotonic()))
            try:
                out, _err = proc.communicate(timeout=step)
                break
            except subprocess.TimeoutExpired:
                cancelled = cancel is not None and cancel.is_set()
                if not cancelled and cancel is not None and time.monotonic() < deadline:
                    continue
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass
                return None if cancelled else "Claude took too long, Sir. I gave up."
        text = parse_stream(out)
        return text or "Claude gave no answer, Sir."
