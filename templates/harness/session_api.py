"""Send input to tmux panes and inspect their state."""

import os
import re
import shutil
import subprocess
import time

CLAUDE_IDLE_PROMPT = r'(?m)^\s*[\u276f>]\s*$'
BLOCKING_WORDS = ('trust', 'quick safety check', 'do you want to', 'sign in', 'log in', 'login', 'yes, proceed')

_PROMPT_LINE = re.compile(r'^[\s\u2500-\u257f]*[\u276f>](.*)$')
_EMPTY_INPUT = re.compile(r'[\s\u2500-\u257f]*')
_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f]')
_PASTE_BUFFER = 'hxsession'


class SessionError(Exception):
    """A session operation failed."""


def _tmux(*args, run=None, input=None, timeout=5, encoding='utf-8') -> str:
    if run is None:
        run = subprocess.run
    command = f'tmux {args[0]}' if args else 'tmux'
    try:
        result = run(['tmux', *args], input=input, capture_output=True, text=True,
                     encoding=encoding, errors=None if encoding is None else 'replace',
                     timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SessionError(f'{command}: {exc}') from exc
    if result.returncode:
        stderr = os.fsdecode(getattr(result, 'stderr', b'') or b'').strip()
        detail = stderr or f'exit status {result.returncode}'
        raise SessionError(f'{command}: {detail}')
    return os.fsdecode(result.stdout)


def raw(*args, run=None, timeout=20):
    """Run tmux and return (returncode, stdout, stderr); an OSError gives (127, '', msg).

    A non-zero exit does not raise. subprocess.TimeoutExpired still propagates.
    """
    if run is None:
        run = subprocess.run
    try:
        result = run(['tmux', *args], capture_output=True, text=True,
                     encoding='utf-8', errors='replace', timeout=timeout)
    except OSError as exc:
        return 127, '', str(exc)
    return result.returncode, result.stdout, result.stderr


def raw_bytes(*args, input=None, timeout=5, run=None):
    """Run tmux with bytes pipes and return the completed process.

    The return code is not checked and no exception is caught: callers map errors themselves.
    """
    if run is None:
        run = subprocess.run
    return run(['tmux', *args], input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
               timeout=timeout)


def control_attach(session):
    """Start a tmux control-mode client attached to session and return its Popen."""
    return subprocess.Popen(['tmux', '-C', 'attach-session', '-t', session],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def argv(*args):
    """The tmux command line for callers that run it themselves (alert fan-outs); the only place that spells it."""
    return ['tmux', *args]


def has_tmux() -> bool:
    """Report whether a tmux binary is on PATH."""
    return shutil.which('tmux') is not None


def send(pane, text, submit=True, how='type', run=None, *, unchecked_timeout=None):
    """Type a single line or paste text, then optionally submit it.

    With unchecked_timeout, type mode passes text verbatim and ignores exit
    statuses, using that timeout for each command and inheriting its output.
    """
    if how == 'type':
        if unchecked_timeout is not None:
            runner = subprocess.run if run is None else run
            runner(['tmux', 'send-keys', '-t', pane, '-l', text],
                   check=False, timeout=unchecked_timeout)
            if submit:
                runner(['tmux', 'send-keys', '-t', pane, 'Enter'],
                       check=False, timeout=unchecked_timeout)
            return
        text = _CONTROL_CHARS.sub('', text)
        # Escape syntax the tmux command parser would consume before send-keys.
        if text.endswith(';'):
            text = text[:-1] + r'\;'
        literal = ('--', text) if text.startswith('-') else (text,)
        _tmux('send-keys', '-t', pane, '-l', *literal, run=run)
    elif how == 'paste':
        _tmux('load-buffer', '-b', _PASTE_BUFFER, '-', run=run, input=text)
        _tmux('paste-buffer', '-p', '-d', '-b', _PASTE_BUFFER, '-t', pane, run=run)
        if submit:
            time.sleep(0.15)
    else:
        raise SessionError(f'unknown send mode: {how!r}')
    if submit:
        keys(pane, 'Enter', run=run)


def keys(pane, *names, run=None):
    """Send named tmux keys to a pane."""
    _tmux('send-keys', '-t', pane, *names, run=run)


def display(pane, fmt, run=None) -> str:
    """Expand a tmux format for the specified or current pane."""
    target = () if pane is None else ('-t', pane)
    return _tmux('display', '-p', *target, fmt, run=run)


def set_option(pane, name, value=None, run=None) -> str:
    """Set or unset a pane option."""
    option = ('-u', name) if value is None else (name, value)
    return _tmux('set-option', '-p', '-t', pane, *option, run=run)


def notify(pane, msg, ms=15000, run=None) -> str:
    """Display a message for the given duration in milliseconds."""
    return _tmux('display-message', '-d', str(ms), '-t', pane, msg, run=run)


def list_panes(fmt, all_sessions=True, run=None, *, timeout=5, encoding='utf-8') -> str:
    """List panes using the supplied format. Use encoding=None for strict locale decoding."""
    scope = ('-a',) if all_sessions is True else ()
    return _tmux('list-panes', *scope, '-F', fmt, run=run, timeout=timeout, encoding=encoding)


def capture(pane, lines=35, run=None, *, join=False, escapes=False) -> str:
    """Capture a pane, optionally including scrollback and escape sequences."""
    flags = []
    if join:
        flags.append('-J')
    if escapes:
        flags.append('-e')
    start = () if lines is None else ('-S', f'-{lines}')
    return _tmux('capture-pane', '-p', *flags, '-t', pane, *start, run=run)


def idle(pane, run=None) -> bool:
    """Check that the latest prompt is empty and the screen has no dialog."""
    screen = capture(pane, run=run)
    lower_screen = screen.lower()
    if any(word in lower_screen for word in BLOCKING_WORDS):
        return False
    for line in reversed(screen.splitlines()):
        prompt = _PROMPT_LINE.match(line)
        if prompt:
            return _EMPTY_INPUT.fullmatch(prompt[1]) is not None
    return False


def panes(run=None) -> list:
    """List pane IDs, session names, and current commands."""
    # Session names cannot contain colons, and pane IDs cannot contain spaces.
    output = _tmux('list-panes', '-a', '-F', '#{pane_id} #{session_name}:#{pane_current_command}', run=run)
    rows = []
    for line in output.splitlines():
        pane, space, rest = line.partition(' ')
        session, colon, command = rest.partition(':')
        if space and colon:
            rows.append(dict(pane=pane, session=session, command=command))
    return rows
