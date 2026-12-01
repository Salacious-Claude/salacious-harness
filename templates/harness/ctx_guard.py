#!/usr/bin/env python3
"""Checkpoint / compact / resume guard (installed by the setup-harness skill; settings in config.json). Self-contained, standard library only.

  ctx_guard.py status      print context size, ceiling and unsaved work for the newest transcript
  ctx_guard.py prompt      UserPromptSubmit hook: from the soft line up, put the zone rule in context
  ctx_guard.py tool        PostToolUse hook: say so once when a turn crosses into a higher zone
  ctx_guard.py stop        Stop hook: from the soft line up with work newer than the RESUME, block once
                           so the session writes a checkpoint and tells the user to /compact

Zones (fractions of the window; the ceiling is a target, not a wall):
  below SOFT          ok
  SOFT .. CEILING     do not start a new task; finish the current one, or compact early if between tasks
  CEILING .. HARD     finish the current task only if it is nearly done, then checkpoint
  HARD and above      checkpoint now, whatever is in progress
  ctx_guard.py precompact  PreCompact hook: a manual /compact is refused (exit 2) while work is newer than
                           the RESUME; an automatic or idle compaction first appends a record line itself
  ctx_guard.py compact     (./hx compact) queue a self-compaction: when this turn ends, the Stop hook types
                           /compact into this session's tmux pane (refused while work is newer than the RESUME).
                           With --codex-wait the continue prompt after it waits for the Codex limit reset.
  ctx_guard.py start       SessionStart hook: put the last checkpoint block in context

Hook modes read the hook payload from stdin and never raise: any error means "pass".
"""
import glob
import fcntl
from contextlib import contextmanager
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _config():
    try:
        return json.load(open(os.path.join(ROOT, '.claude', 'harness', 'config.json')))
    except Exception:
        return {}


CONFIG = _config()
RESUME_REL = CONFIG.get('resume', 'docs/RESUME.md')
RESUME = os.path.join(ROOT, RESUME_REL)


def _number(name, default, cast):
    """A bad HARNESS_CTX_* value or config entry must not crash every hook: fall back to the default."""
    for value in (os.environ.get(name), default):
        try:
            return cast(value)
        except (TypeError, ValueError):
            pass
    return cast(0)


WINDOW = _number('HARNESS_CTX_WINDOW', CONFIG.get('window', 200_000), int) or 200_000      # model context window in tokens
CEILING = _number('HARNESS_CTX_CEILING', CONFIG.get('ceiling', 0.6), float) or 0.6       # compact at this fraction of it
SOFT = _number('HARNESS_CTX_SOFT', CEILING * 0.8, float)     # stop starting new tasks here
HARD = _number('HARNESS_CTX_HARD', CEILING * 4 / 3, float)  # overrun allowed to finish a task
TAIL_BYTES = 4_000_000

# Only work counts as unsaved; reads and writes to the record itself do not.
RECORD_HINTS = (os.path.basename(RESUME_REL), '/memory/', 'MEMORY.md', 'ctx_guard')
READ_TOOLS = {'Read', 'Grep', 'Glob', 'ToolSearch', 'ListAgents', 'Monitor', 'AskUserQuestion',
              'WebFetch', 'WebSearch', 'Skill'}
WRITE_RE = re.compile(r'(\bsed -i\b|\btee\b|\bcp\b|\bmv\b|\brm\b|\bmkdir\b'
                      r'|\bgit (commit|add|push|merge|checkout|switch|cherry-pick|reset|rebase)\b'
                      r'|\.sh\b|python3 -(?=\s|$)'
                      + ''.join('|' + x for x in CONFIG.get('write_commands', [])) + ')')


# Not writes: fd dups (2>&1, >&2), redirects to /dev/null, and the harness's own read-only ./hx commands
# (./hx compact used to count as work when piped through 2>&1, and the Stop hook then dropped it).
NOT_WRITE_RE = re.compile(r'(\d*>&\d+|&?\d*>>?\s*/dev/null\b'
                          r'|(^|[;&|(]\s*)(\S*/)?hx\s+(status|compact|verify)\b[^;&|]*)')


# A ">" inside quotes is text (python3 -c "print(1>0)"), unless the quoted string is a shell command.
QUOTED_RE = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*["]""", re.S)
SHELL_STRING_RE = re.compile(r'\b(ba|z|da)?sh\s+(-\w+\s+)*-\w*c\b|\beval\b')


def bash_writes(cmd):
    cmd = NOT_WRITE_RE.sub(' ', cmd)
    if WRITE_RE.search(cmd):
        return True
    return '>' in (cmd if SHELL_STRING_RE.search(cmd) else QUOTED_RE.sub(' ', cmd))


def is_work(c):
    name = c.get('name', '')
    if name in READ_TOOLS:
        return False
    inp = c.get('input') or {}
    if any(h in json.dumps(inp) for h in RECORD_HINTS):
        return False
    if name == 'Bash':
        return bash_writes(inp.get('command', ''))
    return True


def tail_lines(path):
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read().decode('utf-8', 'ignore')
    lines = data.split('\n')
    return lines[1:] if size > TAIL_BYTES else lines


def transcript_model(transcript):
    """The main session's live model: the newest main-thread assistant message's model ('' when unknown).
    Claude Code has no hook on /model, so this is how a switch inside a session is seen."""
    try:
        for line in reversed(tail_lines(transcript)):
            if '"type":"assistant"' not in line or '"model"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get('isSidechain'):
                continue
            m = (d.get('message') or {}).get('model') or ''
            if isinstance(m, str) and m and not m.startswith('<'):    # skip '<synthetic>'
                return m
    except Exception:
        pass
    return ''



EFFORT_SET = re.compile(r'local-command-stdout>Set effort level to ([a-z]{1,12})\b')


def effort_on_config_change(p, wait=3.0, step=0.25):
    """ConfigChange hook (1.0.83; owner: '/effort ... event driven rather than to probe'). /effort saves the user
    settings, which fires ConfigChange, and then logs 'Set effort level to X' in the transcript. Wait in a
    detached child for that line so the hook answers at once, then refresh the session record's effort."""
    if p.get('source') not in (None, 'user_settings') or not p.get('transcript_path') or p.get('agent_id'):
        return
    # 1.0.86 (owner 2026-11-21: '/effort high ... did not change the chip'): the reply line is not always
    # written (it came folded into the next prompt), so the saved effortLevel is read first
    sid = p.get('session_id', '')
    old = read_session_record(os.path.join(STATE, 'sessions', sid + '.json')) if re.fullmatch(
        r'[A-Za-z0-9_-]{1,80}', str(sid)) else {}
    level = settings_effort_level(p.get('file_path'), model=old.get('model') or '')
    if level:
        if level != old.get('settings_effort'):
            write_session_record(p, effort=level, settings_effort=level)
        return
    try:
        start = os.path.getsize(p['transcript_path'])
    except OSError:
        return
    if os.fork():
        return
    try:
        os.setsid()
        end = time.time() + wait
        while time.time() < end:
            try:
                with open(p['transcript_path'], 'rb') as f:
                    f.seek(start)
                    if b'Set effort level to' in f.read():
                        break
            except OSError:
                break
            time.sleep(step)
        write_session_record(p, refresh=True)
    finally:
        os._exit(0)


EFFORT_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')


def settings_effort_level(path=None, model=''):
    """effortLevel of the user settings ConfigChange named (default: the config dir's settings.json), or ''.
    1.0.89: /effort saves it per model, under modelSettings.<model id>.effortLevel; the top-level key is the
    fallback for a model without an entry."""
    if not path or os.path.basename(path) != 'settings.json':
        path = os.path.join(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude'), 'settings.json')
    try:
        d = json.load(open(path))
    except Exception:
        return ''
    per_model = d.get('modelSettings') if isinstance(d.get('modelSettings'), dict) else {}
    model = re.sub(r'\[.*\]$', '', str(model or ''))           # 'claude-opus-5-5[1m]' -> 'claude-opus-5-5'
    entry = per_model.get(model) if model else None
    level = entry.get('effortLevel') if isinstance(entry, dict) and entry.get('effortLevel') else d.get('effortLevel')
    return level if level in EFFORT_LEVELS else ''


def effort_from_prompt(p):
    """UserPromptSubmit. 1.0.88 (owner 2026-11-21: 'still didnt work'): ConfigChange does not fire for /effort's
    own save; its reply reaches the next prompt, and the saved effortLevel is checked against the last one seen."""
    said = EFFORT_SET.search(p.get('prompt') or '')
    sid = str(p.get('session_id', ''))
    old = read_session_record(os.path.join(STATE, 'sessions', sid + '.json')) if re.fullmatch(
        r'[A-Za-z0-9_-]{1,80}', sid) else {}
    level = settings_effort_level(model=old.get('model') or '')
    said = said.group(1) if said else ''
    if not said:
        # 1.0.90 (owner 2026-11-21: 'It still doesnt fucking work'): the reply is its own user line in the
        # transcript, written just before this prompt, not part of the prompt text
        said = transcript_effort_reply(p.get('transcript_path'), old.get('effort_pin') or 0)
    if said in EFFORT_LEVELS and said != old.get('effort'):
        write_session_record(p, effort=said, settings_effort=level or None)
    elif level and level != old.get('settings_effort') and level != old.get('effort'):
        write_session_record(p, effort=level, settings_effort=level)     # first sight sets it too
    elif level and level != old.get('settings_effort'):
        write_session_record(p, settings_effort=level)


def transcript_effort_reply(transcript, pin=0, tail=512 * 1024):
    """Level of the last '/effort' reply line in the transcript's tail past byte offset pin, or ''."""
    try:
        size = os.path.getsize(transcript)
        with open(transcript, 'rb') as f:
            f.seek(max(pin, size - tail, 0))
            data = f.read().decode('utf-8', 'replace')
    except (OSError, TypeError, ValueError):
        return ''
    found = ''
    for line in data.splitlines():
        if not EFFORT_SET.search(line):
            continue
        try:    # 1.0.91: only the reply's own user line; the text quoted in a tool call or result does not count
            entry = json.loads(line)
            content = entry['message']['content']
        except (ValueError, KeyError, TypeError):
            continue
        if entry.get('type') == 'user' and isinstance(content, str) and content.startswith('<'):
            said = EFFORT_SET.match(content, 1)
            if said:
                found = said.group(1)
    return found


def transcript_effort_after(transcript, offset):
    """The last effort the transcript states past byte offset (the /effort reply or a stamped entry), or ''."""
    found = ''
    try:
        with open(transcript, 'rb') as f:
            f.seek(offset)
            data = f.read(4 * 1024 * 1024).decode('utf-8', 'replace')
    except (OSError, ValueError):
        return ''
    for line in data.splitlines():
        if '"isSidechain":true' in line:
            continue
        said = EFFORT_SET.search(line)
        if said and '"subtype":"local_command"' in line:
            found = said.group(1)
            continue
        if '"effort":"' in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get('effort') in EFFORT_LEVELS:
                found = d['effort']
    return found


def transcript_effort(transcript):
    """The main session's live effort ('low' .. 'max'): Claude Code stamps each main-thread entry with
    "effort" (also after /effort). '' when unknown. Owner 2026-11-21: the main chip showed no effort."""
    try:
        for line in reversed(tail_lines(transcript)):
            said = EFFORT_SET.search(line)
            if said and '"subtype":"local_command"' in line and '"isSidechain":true' not in line:
                return said.group(1)       # /effort's own reply, written before the next stamped entry
            if '"effort":"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            e = d.get('effort')
            if not d.get('isSidechain') and isinstance(e, str) and re.fullmatch(r'[a-z]{1,12}', e):
                return e
    except Exception:
        pass
    return ''

ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
MODEL_ACK = 'model_switch_ack'     # in STATE: the switch the owner already sent a prompt past


def model_id(display):
    """'Fable 5.2' -> 'claude-fable-5-2' (Claude Code's /model display name to a model id stem)."""
    s = re.sub(r'\s*[\[(].*$', '', display.strip()).lower()
    return 'claude-' + re.sub(r'[\s.]+', '-', s) if s else ''


def model_switch(transcript):
    """-> (old_model_id, new_display_name, signature) when a /model switch came after the newest main-thread
    assistant message, else None. Claude Code has no /model hook; the switch is a user record whose content is
    '<local-command-stdout>Set model to `X` ...'."""
    try:
        new = sig = None
        for line in reversed(tail_lines(transcript)):
            if '"type":"assistant"' in line and '"model"' in line:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get('isSidechain'):
                    continue
                old = (d.get('message') or {}).get('model') or ''
                if not isinstance(old, str) or not old or old.startswith('<'):    # '<synthetic>'
                    continue
                if not new:
                    return None          # a real reply came after any switch: nothing pending
                return (old, new, sig) if not old.startswith(model_id(new)) else None
            if new is None and 'Set model to' in line and 'local-command-stdout' in line:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                c = (d.get('message') or {}).get('content')
                c = c if isinstance(c, str) else ''
                m = re.search(r'Set model to `([^`]+)`', ANSI.sub('', c))
                if m:
                    new, sig = m.group(1), d.get('uuid') or d.get('timestamp') or m.group(1)
    except Exception:
        pass
    return None


def model_switch_block(transcript, ctx, state=None):
    """The reason to block this prompt once (a /model switch would re-write ctx tokens of cache), else ''.
    The second send of a prompt after the same switch passes. Any state error lets the prompt through."""
    mg = CONFIG.get('model_guard') or {}
    if mg.get('enabled', True) is False or not ctx or ctx < int(mg.get('min_tokens', 40000)):
        return ''
    sw = model_switch(transcript)
    if not sw:
        return ''
    old, new, sig = sw
    path = os.path.join(state or STATE, MODEL_ACK)
    try:
        if open(path).read().strip() == str(sig):
            return ''
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(str(sig))
    except OSError:
        return ''         # cannot remember the ack: never block twice
    alias = (old.split('-') + ['', ''])[1] or old
    return ('MODEL SWITCH GUARD: /model moved this session from %s to %s with %dk tokens of context. The prompt '
            'cache belongs to one model, so the next turn re-writes all %dk tokens at 1.25x the input price '
            '(a cache read costs 0.1x: about 12x more for that turn), and the new model\'s allowance pays it.\n'
            'Choose one:\n'
            '  /model %s   switch back while the old cache is still warm (it lasts about an hour)\n'
            '  ./hx compact first (ask the session), then switch: a smaller context is cheaper to re-write\n'
            '  send your prompt again to accept the switch (this guard asks only once per switch)'
            % (old, new, ctx // 1000, ctx // 1000, alias))


def call_label(c):
    inp = c.get('input') or {}
    what = inp.get('file_path') or inp.get('command') or inp.get('description') or ''
    return '%s %s' % (c.get('name', ''), ' '.join(str(what).split())[:70])


def inspect(transcript, calls=None):
    """-> (context_tokens, unsaved_work_calls); with a list, the unsaved calls' labels go into it, newest first."""
    saved_at = os.path.getmtime(RESUME) if os.path.exists(RESUME) else 0
    ctx, unsaved, counting = None, 0, True
    for line in reversed(tail_lines(transcript)):
        if '"compact_boundary"' in line:
            if ctx is None:
                ctx = 0          # nothing measured since the compaction yet
            break
        if '"type":"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get('isSidechain'):
            continue
        msg = d.get('message') or {}
        u = msg.get('usage')
        if ctx is None and u:
            ctx = (u.get('input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
                   + u.get('cache_read_input_tokens', 0))
        if not counting:
            if ctx is not None:
                break
            continue
        content = msg.get('content')
        if not (isinstance(content, list) and any(
                isinstance(c, dict) and c.get('type') == 'tool_use' and is_work(c) for c in content)):
            continue
        try:
            t = datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
        except Exception:
            continue
        if t <= saved_at:
            counting = False
            continue
        unsaved += 1
        if calls is not None:
            calls += [call_label(c) for c in content if isinstance(c, dict) and c.get('type') == 'tool_use' and is_work(c)]
    return ctx or 0, unsaved


# Claude Code's own idle compaction ("Compacted while idle, before the prompt cache expired"): it fires at
# 90% of the 1-hour cache lifetime after the last request, when the context is at least
# max(60k, CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS or 150k), unless "idleCompaction": false in settings.
CACHE_MIN = 60
IDLE_FIRE_MIN = 54
IDLE_FLAG_MIN = int(CONFIG.get('idle_flag_min', 45))
# Below this size an early compaction for a long Codex wait saves nothing (the window is already small).
LONG_WAIT_MIN_TOKENS = int((CONFIG.get('codex') or {}).get('long_wait_min_tokens', 40000))


def idle_min_tokens():
    v = os.environ.get('CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS')
    paths = [os.path.join(os.environ.get('CLAUDE_PROJECT_DIR') or os.getcwd(), '.claude', 'settings.json'),
             os.path.join(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude'), 'settings.json')]
    for p in paths:                         # project settings win over user settings
        if v:
            break
        try:
            v = (json.load(open(p)).get('env') or {}).get('CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS')
        except Exception:
            v = None
    try:
        return max(60_000, int(v))
    except Exception:
        return 150_000


def idle_minutes(transcript):
    """Minutes since the last user or assistant entry of the main session."""
    for line in reversed(tail_lines(transcript)):
        if '"timestamp"' not in line or not ('"type":"assistant"' in line or '"type":"user"' in line):
            continue
        try:
            d = json.loads(line)
            if d.get('isSidechain'):
                continue
            t = datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
            import time
            return (time.time() - t) / 60
        except Exception:
            continue
    return 0.0


def idle_flag(ctx, idle, unsaved):
    thr = idle_min_tokens()
    if ctx < thr:
        return 'ok (below the idle-compaction floor %dk)' % (thr // 1000)
    stale = ', record stale: the PreCompact guard will append a record line first' if unsaved else ''
    if idle >= CACHE_MIN:
        return 'cache COLD (idle %dm): idle compaction did not fire; the next turn re-reads the window' % idle
    if idle >= IDLE_FLAG_MIN:
        return 'COMPACT DUE (idle %dm; Claude Code compacts by itself at ~%dm%s)' % (idle, IDLE_FIRE_MIN, stale)
    return 'armed (idle %dm; compacts by itself at ~%dm idle%s)' % (idle, IDLE_FIRE_MIN, stale)


STATE = os.environ.get('HARNESS_STATE_DIR') or os.path.join(ROOT, '.claude', 'harness', 'state')
# "busy <epoch>" from UserPromptSubmit and PostToolUse, "idle <epoch>" from an unblocked Stop and from
# SessionStart: the helpers that type into the pane wait on this, not on what the screen shows.
TURN_STATE = os.path.join(STATE, 'turn_state')
# A helper that gave up leaves its reason here; the next prompt hook tells the session, then removes it.
GAVE_UP = os.path.join(STATE, 'compact_gaveup')
COMPACT_REQ = os.path.join(STATE, 'compact_request')
COMPACT_CONTINUE = os.path.join(STATE, 'compact_continue')
DEFERRED = os.path.join(STATE, 'continue_deferred')   # pid, epoch: a continue prompt waits for a Codex reset
PENDING = os.path.join(STATE, 'compact_pending')     # "<pid> <pane> <epoch> <what>" while a helper waits
COMPACT_DONE = os.path.join(STATE, 'compact_done')    # epoch of the last SessionStart after a compaction
CONTINUE_SENT = os.path.join(STATE, 'continue_sent')  # epoch of the last continue prompt typed
COMPACT_QUEUED = os.path.join(STATE, 'compact_queued')  # epoch the Stop hook last started a /compact helper
OVER_SEEN = os.path.join(STATE, 'over_ceiling_seen')  # last CP header the over-ceiling stop block was given for
IDLE_WATCH = os.path.join(STATE, 'idle_watch')        # "<pid> <epoch>": the one live idle watchdog of this project
IDLE_COMPACT = os.path.join(STATE, 'idle_compact')    # "<epoch>": the watchdog typed /compact; PreCompact never refuses it


def pending_file(what):
    """One PENDING file per helper kind ('/compact', 'continue prompt', ...). Bug 1.0.69 (owner 2026-11-21: "woah
    you just skipped a compact..."): one shared file was removed by whichever helper ended first, so a newer
    /compact helper could not find and stop an older one, /compact ran twice and a false continue prompt followed."""
    return PENDING + '.' + (re.sub(r'[^a-z]+', '_', what.lower()).strip('_') or 'helper')


def open_text(path):
    try:
        return open(path).read().strip()
    except OSError:
        return ''


def read_epoch(path):
    try:
        return float(open(path).read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def write_epoch(path):
    try:
        os.makedirs(STATE, exist_ok=True)
        open(path, 'w').write('%.3f\n' % __import__('time').time())
    except OSError:
        pass
PARKED = os.path.join(STATE, 'parked')               # "<wake epoch or 0>": ./hx park, no work until then
NOTES_SAID = os.path.join(STATE, 'notes_said.json')  # {key: [signature, epoch]}: notes already shown, cleared at SessionStart


def said(key, sig, ttl=None):
    """True when this note (key, signature) was already shown, within ttl seconds if given; else records
    it as shown and returns False. Any read or write error returns False, so the note is shown."""
    try:
        try:
            seen = json.load(open(NOTES_SAID))
        except (OSError, ValueError):
            seen = {}
        if not isinstance(seen, dict):
            seen = {}
        now = time.time()
        old = seen.get(key)
        if isinstance(old, list) and len(old) == 2 and old[0] == sig and (ttl is None or now - old[1] < ttl):
            return True
        seen[key] = [sig, now]
        os.makedirs(os.path.dirname(NOTES_SAID), exist_ok=True)
        tmp = '%s.%d' % (NOTES_SAID, os.getpid())
        with open(tmp, 'w') as f:
            json.dump(seen, f)
        os.replace(tmp, NOTES_SAID)
        return False
    except Exception:
        return False


def pending_note():
    """'' or one line saying a typing helper is still waiting (only while its process lives)."""
    try:
        pid, at = open(DEFERRED).read().split()
        os.kill(int(pid), 0)
        return ('continue prompt deferred to %s (%s; pid %s): the session stays idle until then, '
                'unless the owner or a background task wakes it' % (
                    datetime.fromtimestamp(int(at)).strftime('%H:%M'),
                    'park' if os.path.exists(PARKED) else 'Codex limit', pid))
    except Exception:
        pass
    for f in sorted(glob.glob(PENDING + '.*')):
        try:
            pid, pane, ts, what = open(f).read().split(None, 3)
            os.kill(int(pid), 0)
            break
        except Exception:
            continue
    else:
        return ''
    return ('self-compaction helper (pid %s) is still waiting to type %s into pane %s (since %s); it types '
            'when a turn ends with an empty input line' % (pid, what.strip(), pane,
                                                           datetime.fromtimestamp(int(ts)).strftime('%H:%M:%S')))
CONTINUE_PROMPT = ('Self-compaction finished. Continue from the injected checkpoint: '
                   'carry out its Next step now; do not wait for the owner.')


def set_turn(state):
    try:
        os.makedirs(STATE, exist_ok=True)
        open(TURN_STATE, 'w').write('%s %d\n' % (state, int(__import__('time').time())))
    except OSError:
        pass


def current_boot_id():
    """Stripped contents of /proc/sys/kernel/random/boot_id, or '' on any error."""
    try:
        with open('/proc/sys/kernel/random/boot_id') as f:
            return f.read().strip()
    except Exception:
        return ''


def record_pane_trusted(record):
    """True when current_boot_id() is unreadable, else only when record carries the matching boot_id."""
    if not isinstance(record, dict):
        return True
    cur_boot = current_boot_id()
    if not cur_boot:
        return True
    rec_boot = record.get('boot_id') or ''
    if not rec_boot:
        return False
    return rec_boot == cur_boot


def read_session_record(path):
    """Read a session record JSON file, treating an untrusted boot_id as having no pane."""
    try:
        with open(path) as f:
            record = json.load(f)
        if not isinstance(record, dict):
            return {}
    except Exception:
        return {}
    if not record_pane_trusted(record):
        record['pane'] = ''
        record['tmux_socket'] = ''
    return record


def write_session_record(p, state=None, ctx=None, refresh=False, effort=None, settings_effort=None):
    """Best-effort per-session telemetry; never interfere with a hook."""
    tmp = None
    try:
        sid = p.get('session_id', '')
        if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', sid):
            return
        directory = os.path.join(STATE, 'sessions')
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, sid + '.json')
        record = read_session_record(path)
        record.update(v=1, session_id=sid, pane=os.environ.get('TMUX_PANE', ''),
                      tmux_socket=os.environ.get('TMUX', '').split(',')[0],
                      boot_id=current_boot_id(), project=ROOT,
                      time=int(time.time()))
        record.setdefault('tokens', None)
        record.setdefault('zone', '')
        record.setdefault('model', '')
        record.setdefault('busy', 'idle')
        if not p.get('agent_id'):
            event = p.get('hook_event_name')
            if event == 'PreToolUse':
                record['tool'] = p.get('tool_name') or None
            elif event in ('PostToolUse', 'PostToolUseFailure', 'Stop') or state == 'idle':
                record['tool'] = None
        tp = p.get('transcript_path')
        if isinstance(tp, str) and os.path.isabs(tp) and tp.endswith('.jsonl') and not p.get('agent_id'):
            # 1.0.91: the console reads a /effort reply from here between prompts (no hook fires for /effort)
            record['transcript'] = tp
        if p.get('model'):
            model = p['model']
            record['model'] = (model.get('id') or model.get('display_name') or '') if isinstance(model, dict) else str(model)
        elif ctx is not None and p.get('transcript_path') and not p.get('agent_id'):
            live = transcript_model(p['transcript_path'])    # catches a /model switch (no hook fires for it)
            if live:
                record['model'] = live
        if effort:
            # 1.0.86 (owner 2026-11-21: '/effort high ... did not change the chip'): the settings file is the
            # event's own record; the transcript is read only past this point from now on
            record['effort'] = effort
            try:
                record['effort_pin'] = os.path.getsize(p.get('transcript_path') or '')
            except OSError:
                record.pop('effort_pin', None)
        elif (ctx is not None or refresh) and p.get('transcript_path') and not p.get('agent_id'):
            pin = record.get('effort_pin')
            effort = (transcript_effort_after(p['transcript_path'], pin) if isinstance(pin, int)
                      else transcript_effort(p['transcript_path']))
            if effort:
                record['effort'] = effort
        if settings_effort:
            record['settings_effort'] = settings_effort
        if ctx is not None:
            record.update(tokens=int(ctx), zone=ZONE_NAME[zone(ctx)])
        if state is not None and not p.get('agent_id'):
            record['busy'] = state
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', dir=directory, prefix='.', delete=False) as f:
            tmp = f.name
            json.dump(record, f)
        os.replace(tmp, path)
        tmp = None
        for entry in os.scandir(directory):
            try:
                if entry.name.endswith('.json') and entry.stat().st_mtime < time.time() - 7 * 86400:
                    os.unlink(entry.path)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def session_record_self_test():
    import tempfile
    global STATE
    old = STATE
    try:
        with tempfile.TemporaryDirectory() as STATE:
            payload = dict(session_id='test-1', model='test-model')
            write_session_record(payload, 'busy', 142000)
            path = os.path.join(STATE, 'sessions', 'test-1.json')
            read = lambda: json.load(open(path))
            assert read()['tokens'] == 142000 and read()['busy'] == 'busy'
            write_session_record(dict(session_id='test-1', agent_id='child'), 'idle')
            assert read()['busy'] == 'busy' and read()['model'] == 'test-model'
            write_session_record(dict(session_id='test-1'), 'compacting')
            assert read()['tokens'] == 142000 and read()['busy'] == 'compacting'
            write_session_record(dict(session_id='../invalid'), 'busy')
            assert os.listdir(os.path.dirname(path)) == ['test-1.json']
            os.utime(path, (1, 1))
            write_session_record(dict(session_id='test-2'), 'idle')
            assert not os.path.exists(path)
    finally:
        STATE = old
    print('ctx_guard session record self-test: PASS (write, merge, subagent, invalid id, prune)')


def turn_idle():
    """True when the last hook to run said the turn is over (Stop or SessionStart, not a prompt or tool)."""
    try:
        return open(TURN_STATE).read().split()[0] == 'idle'
    except Exception:
        return False


SGR_RE = re.compile(r'\x1b\[([0-9;]*)m')
ESC_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)')


def _styled(raw):
    """(char, dim, inverse) for each visible character of one screen line from `tmux capture-pane -e`."""
    out, dim, inv, i = [], False, False, 0
    while i < len(raw):
        m = SGR_RE.match(raw, i)
        if m:
            codes = [int(c) if c else 0 for c in m.group(1).split(';')] or [0]
            j = 0
            while j < len(codes):
                c = codes[j]
                if c in (38, 48, 58):                    # extended colour: skip its arguments
                    j += 3 if j + 1 < len(codes) and codes[j + 1] == 5 else 5
                    continue
                if c == 0:
                    dim = inv = False
                elif c == 2:
                    dim = True
                elif c == 22:
                    dim = False
                elif c == 7:
                    inv = True
                elif c == 27:
                    inv = False
                j += 1
            i = m.end()
            continue
        m = ESC_RE.match(raw, i)
        if m:
            i = m.end()
            continue
        out.append((raw[i], dim, inv))
        i += 1
    return out


MENU_RE = re.compile(r'^[ \u2502]*\u276f\s*\d+\.\s')


def input_draft(screen):
    """(state, text) for the input line of a Claude Code screen: state True (empty) / False (a draft) /
    None (cannot tell); text is what was read as the draft. With colours (capture-pane -e), dim text is
    Claude Code's placeholder or prompt suggestion, drawn as inverse first character + dim rest
    (TextInput placeholder: invert(r[0]) + dim(r.slice(1))), and is not a draft; 1.0.18 read it as one.
    Without colours only an empty line or a 'Try "' placeholder counts as empty."""
    raws = [l for l in screen.split('\n') if ESC_RE.sub('', SGR_RE.sub('', l)).strip()][-12:]
    plain = [ESC_RE.sub('', SGR_RE.sub('', l)) for l in raws]
    idx = [i for i, l in enumerate(plain) if l.lstrip(' \u2502').startswith(('\u276f', '>'))]
    if not idx:
        return None, ''
    k = idx[-1]
    if MENU_RE.match(plain[k]) and any('to confirm' in l or 'Esc to cancel' in l for l in plain[k + 1:]):
        return None, 'a selection menu is open'          # "❯ 1. Exit and stop tasks" is not a draft (bug 1.0.45)
    if raws[k] == plain[k]:                              # no colour information
        rest = plain[k].lstrip(' \u2502')[1:].strip(' \u2502\u00a0')
        return rest == '' or rest.startswith('Try "'), rest
    cells = _styled(raws[k])
    n = 0
    while n < len(cells) and cells[n][0] in ' \u2502':
        n += 1
    cells = [(' ' if c[0] == '\u00a0' else c[0], c[1], c[2]) for c in cells[n + 1:] if c[0] != '\u2502']
    has_dim = any(d for ch, d, _ in cells if ch != ' ')
    draft = ''.join(ch for ch, d, v in cells if not d and not (v and has_dim)).strip()
    return draft == '', draft


def input_empty(screen):
    """True / False / None (cannot tell) for whether the input line of a Claude Code screen holds a draft.
    Only the draft is read from the screen; whether a turn is running comes from TURN_STATE."""
    return input_draft(screen)[0]


def pane_screen(pane):
    import subprocess
    return subprocess.run(['tmux', 'capture-pane', '-p', '-e', '-t', pane], capture_output=True, text=True,
                          timeout=5).stdout


def clog(text):
    """One line in state/compact.log; every self-compaction step and exit writes one."""
    try:
        os.makedirs(STATE, exist_ok=True)
        open(os.path.join(STATE, 'compact.log'), 'a').write(
            '%s %s\n' % (datetime.now().isoformat(timespec='seconds'), text))
    except OSError:
        pass


def pane_real(pane):
    """True only for a live tmux pane id (%<digits> that tmux knows): a test or made-up pane never
    reaches tmux (./hx verify once put a give-up banner on the owner's screen). HARNESS_NO_TMUX=1: never."""
    import subprocess
    if os.environ.get('HARNESS_NO_TMUX') or not re.match(r'^%\d+$', pane or ''):
        return False
    try:
        return subprocess.run(['tmux', 'display', '-p', '-t', pane, '#{pane_id}'], capture_output=True,
                              text=True, timeout=5).stdout.strip() == pane
    except Exception:
        return False


def give_up(pane, what, why):
    """Say it loudly: in compact.log, on the owner's tmux status line, and to the session on its next prompt."""
    import subprocess
    msg = 'harness: %s not typed into pane %s (%s)' % (what, pane, why)
    stamp = datetime.now().isoformat(timespec='seconds')
    clog('gave up: ' + msg)
    try:
        open(GAVE_UP, 'a').write('%s %s\n' % (stamp, msg))
    except OSError:
        pass
    if not pane_real(pane):
        return
    try:
        subprocess.run(['tmux', 'display-message', '-t', pane, '-d', '15000', msg + '; type it yourself'],
                       timeout=5)
    except Exception:
        pass


@contextmanager
def helper_writing(timeout=10.0):
    """Cooperate with console writers, but never let one prevent compaction."""
    lock = None
    acquired = False
    try:
        directory = os.path.join(STATE, 'aug_input')
        os.makedirs(directory, exist_ok=True)
        lock = open(os.path.join(directory, 'input_lease.lock'), 'a')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    clog('input lease timeout: helper typing anyway')
                    break
                time.sleep(0.01)
    except OSError as exc:
        clog('input lease unavailable: helper typing anyway: %s' % exc)
    try:
        yield
    finally:
        if lock is not None:
            try:
                if acquired:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                lock.close()


def _typo_keys(pane, *keys, literal=False):
    """tmux send-keys into the pane; -l (literal text) only when literal is True."""
    cmd = ['tmux', 'send-keys', '-t', pane] + (['-l'] if literal else []) + list(keys)
    with helper_writing():
        subprocess.run(cmd, timeout=5)


def _typo_sleep(s):
    time.sleep(s)


def send_typo(pane, wait=30):
    """/typo: type /rewind, pick the last user message and '1. Restore conversation' through Claude Code's
    own rewind picker. Every step waits for the screen it expects; on a surprise it presses Escape and
    gives up loudly. Returns 0 when rewound, 1 otherwise."""
    what = 'typo rewind'
    picker_head = 'Restore the code and/or conversation'
    menu_head = 'Restore to the point before you sent this message'
    current_re = re.compile(r'^\s*❯\s*\(current\)', re.M)
    first_re = re.compile(r'^\s*❯\s*1\.\s*Restore conversation', re.M)

    def plain(raw):
        return ESC_RE.sub('', SGR_RE.sub('', raw))

    def wait_for(pred, secs):
        end = time.time() + secs
        while True:
            raw = pane_screen(pane)
            if pred(raw, plain(raw)):
                return raw
            if time.time() >= end:
                return None
            _typo_sleep(0.25)

    def idle_now():
        try:
            return open(TURN_STATE).read().startswith('idle')
        except FileNotFoundError:
            return True
        except OSError:
            return False

    if not pane_real(pane):
        give_up(pane, what, 'no such pane')
        return 1
    if wait_for(lambda raw, txt: idle_now() and input_empty(raw) is True, wait) is None:
        give_up(pane, what, 'the turn did not end')
        return 1
    _typo_keys(pane, '/rewind', literal=True)
    _typo_keys(pane, 'Enter')
    raw = wait_for(lambda raw, txt: picker_head in txt and current_re.search(txt) is not None, 8)
    if raw is None:
        _typo_keys(pane, 'Escape')
        give_up(pane, what, 'rewind picker did not open')
        return 1
    lines = plain(raw).split('\n')
    head = max(i for i, l in enumerate(lines) if picker_head in l)
    cur = max(i for i, l in enumerate(lines) if current_re.match(l))
    between = [l.strip(' │ \t') for l in lines[head + 1:cur]]
    msgs = [l for l in between if l and l != 'No code changes' and not l.startswith('Code changes')
            and l[0] not in '+-']
    if not msgs:
        _typo_keys(pane, 'Escape')
        give_up(pane, what, 'no message to rewind')
        return 1
    _typo_keys(pane, 'Up')
    _typo_sleep(0.25)
    _typo_keys(pane, 'Enter')
    if wait_for(lambda raw, txt: menu_head in txt and first_re.search(txt) is not None, 8) is None:
        _typo_keys(pane, 'Escape')
        give_up(pane, what, 'restore menu did not open')
        return 1
    _typo_keys(pane, 'Enter')
    if wait_for(lambda raw, txt: picker_head not in txt and menu_head not in txt, 8) is None:
        give_up(pane, what, 'restore did not finish')
        return 1
    clog('typo: rewound pane %s' % pane)
    return 0


def type_when_idle(pane, text, what, wait=None, confirm=False, stale=None):
    """Wait for turn_state idle and an empty input line, then type text and Enter. False after give_up; None
    when stale() named a reason not to type any more (logged, no give_up). While it waits, its PENDING file
    names it, so `status` and the prompt hook can say a helper is still waiting (on 2026-11-18 a waiting helper
    was taken for a dead one: the owner's draft held it back)."""
    import subprocess
    import time
    wait = int(os.environ.get('HARNESS_HELPER_WAIT', wait or 180))
    why = 'the turn never ended'
    end = time.time() + wait
    clog('waiting to type %s into %s (pid %d, up to %d s)' % (what, pane, os.getpid(), wait))
    stop_older_helper(what)
    mine = pending_file(what)
    try:
        os.makedirs(STATE, exist_ok=True)
        open(mine, 'w').write('%d %s %d %s\n' % (os.getpid(), pane, int(time.time()), what))
    except OSError:
        pass
    try:
        return _type_loop(pane, text, what, end, wait, why, confirm, stale)
    finally:
        try:
            if open(mine).read().split()[0] == str(os.getpid()):   # a newer helper owns it otherwise
                os.remove(mine)
        except (OSError, IndexError):
            pass


def stop_older_helper(what):
    """A newer helper for the same text supersedes an older one still waiting: stop it, so /compact is never
    typed twice once the older one stops being held back."""
    import signal
    try:
        f = open(pending_file(what)).read().split(None, 3)
        pid = int(f[0])
        if pid != os.getpid() and f[3].strip() == what:
            os.kill(pid, signal.SIGTERM)
            clog('older %s helper (pid %d) stopped: superseded' % (what, pid))
    except (OSError, ValueError, IndexError):
        pass


def _type_loop(pane, text, what, end, wait, why, confirm=False, stale=None):
    """A running turn or a draft on the input line means someone is at work and the line frees up when they
    finish: the deadline then moves on, up to HARNESS_HELPER_MAX (6 h). Bug 1.0.25: the helper gave up after
    180 s on the owner's draft and typed nothing (owner: "why didnt you idle compact?")."""
    import subprocess
    import time
    if not pane_real(pane):
        give_up(pane, what, 'not a live tmux pane')
        return False
    cap = time.time() + int(os.environ.get('HARNESS_HELPER_MAX', 21600))
    stale_after = int(os.environ.get('HARNESS_DRAFT_STALE', 1800))
    seen = None                           # (draft text, first seen) for the draft-unchanged timeout
    tries = 0                             # confirmed prompts: typings Claude Code dropped
    held = [None]

    def hold(reason):
        # Owner 2026-11-20 "why did you stall after the compaction?": a continue prompt sat 18 s to 6 min with
        # nothing in compact.log to say why. Each change of the reason that holds the helper is logged once.
        if reason != held[0]:
            held[0] = reason
            clog('%s held: %s' % (what, reason))
        return reason
    while time.time() < min(end, cap):
        time.sleep(2)
        try:
            if not turn_idle():
                why = hold('the turn never ended')
                end = time.time() + wait
                continue
            e, draft = input_draft(pane_screen(pane))
            if e is None:
                why = hold('the input line could not be found on the screen (%s)' % draft)
                continue
            if not e:
                # The same "draft" for HARNESS_DRAFT_STALE s (30 min) gives up: after a Claude Code update an
                # empty line drawn differently reads as a draft and would hold the helper 6 h (1.0.26).
                seen, stale = draft_stale(seen, draft, time.time(), stale_after)
                if stale:
                    why = ('the same draft stayed on the input line for %d s (read: %r); if the line is empty, '
                           'a Claude Code update draws it differently' % (stale_after, draft[:60]))
                    break
                why = hold('the input line holds a draft (read: %r)' % draft[:60])
                end = time.time() + wait
                continue
            seen = None
            try:
                import spend_guard
                paused = spend_guard.tripped()
            except Exception:
                paused = False
            if paused:
                clog('spend pause cancelled ' + what)
                return False
            if not turn_idle():           # a prompt may have arrived while the screen was read
                continue
            dropped = stale() if stale else None
            if dropped:
                clog('%s dropped, not typed: %s' % (what, dropped))
                return None
            since = time.time()
            with helper_writing():
                subprocess.run(['tmux', 'send-keys', '-t', pane, '-l', text], timeout=5)
                time.sleep(0.5)  # paste settling is part of this single typing transaction
                subprocess.run(['tmux', 'send-keys', '-t', pane, 'Enter'], timeout=5)
            clog('sent %s to %s' % (what, pane))
            if not confirm or prompt_taken(pane, text, what, since):
                return True
            tries += 1
            if tries >= 3:
                why = 'Claude Code dropped the %s %d times' % (what, tries)
                break
            end = time.time() + wait
        except Exception as ex:
            why = 'error %s' % ex
    give_up(pane, what, why if why.startswith('the same draft') else
            why + (' within %d s' % wait if time.time() < cap else
                   ' for %d s' % int(os.environ.get('HARNESS_HELPER_MAX', 21600))))
    return False


def turn_written_since(since):
    """True when a hook rewrote TURN_STATE after since (the prompt hook does when a prompt is taken)."""
    try:
        return os.path.getmtime(TURN_STATE) > since
    except OSError:
        return False


def prompt_taken(pane, text, what, since, wait=None):
    """Bug 1.0.33 (owner 2026-11-19: "find and fix the bug as to why you stalled"): a prompt typed in the
    last seconds of a compaction, or just after it, is dropped by Claude Code without a trace (4 of 18
    continue prompts on 2026-11-19; typed 5 s or more before the compaction ends it is queued and taken).
    The prompt hook rewrites TURN_STATE when a prompt is taken, a queued one when the compaction ends, so a
    write after `since` confirms it. Without one, our text still on the input line gets Enter again; an
    empty line means it was dropped, and the caller types it again (up to 3 times)."""
    import subprocess
    import time
    wait = int(os.environ.get('HARNESS_CONFIRM_WAIT', wait or 60))
    for attempt in (1, 2):
        end = time.time() + wait
        while not turn_written_since(since):
            if time.time() >= end:
                break
            time.sleep(1)
        else:
            return True
        e, draft = input_draft(pane_screen(pane))
        if e is False and text[:24] in draft and attempt == 1:
            clog('%s still on the input line of %s after %d s: pressing Enter again' % (what, pane, wait))
            _typo_keys(pane, 'Enter')
            continue
        break
    clog('%s not taken by %s within %d s (input line read: %r); typing it again' % (what, pane, wait, draft[:60]))
    return False


def draft_stale(seen, draft, now, limit):
    """-> (seen, stale): seen is (draft, first seen); stale once the same draft text lasted limit s."""
    if not seen or seen[0] != draft:
        return (draft, now), False
    return seen, now - seen[1] >= limit


SCREEN_VERSION = os.path.join(STATE, 'claude_version')   # Claude Code version the screen read was checked on
SCREEN_WARN = os.path.join(STATE, 'screen_warning')      # shown once by the prompt hook


def claude_version():
    import subprocess
    try:
        return subprocess.run(['claude', '--version'], capture_output=True, text=True,
                              timeout=15).stdout.strip().split('\n')[0]
    except Exception:
        return ''


def screen_verdict(screen):
    """'' when a fresh Claude Code screen reads as an empty input line, else the warning text."""
    e, draft = input_draft(screen)
    if e is None:
        return 'the input line could not be found on the screen'
    if not e:
        return 'a fresh, idle screen reads as a draft (read: %r)' % draft[:60]
    return ''


def screen_check(pane, version):
    """Detached, started by SessionStart when `claude --version` changed: the self-compaction helpers read
    the input line from the screen, and an update can draw it differently (owner: "Could
    Claude Updating break our harness?"). Within 120 s of an idle turn the line must read as empty."""
    import time
    end, why = time.time() + int(os.environ.get('HARNESS_SCREEN_WAIT', 120)), 'the turn never ended'
    time.sleep(5)
    while time.time() < end:
        if turn_idle():
            why = screen_verdict(pane_screen(pane))
            if not why:
                open(SCREEN_VERSION, 'w').write(version + '\n')
                clog('screen check passed for Claude Code %s' % version)
                return 0
        time.sleep(3)
    msg = ('Claude Code %s: %s. Self-compaction may not type /compact; run ./hx verify and check '
           'input_draft() in ctx_guard.py against the screen' % (version, why))
    open(SCREEN_WARN, 'w').write(msg + '\n')
    clog('screen check failed: ' + msg)
    return 1


def start_screen_check():
    """SessionStart: start screen_check when the Claude Code version differs from the last checked one."""
    import subprocess
    pane = os.environ.get('TMUX_PANE', '')
    if not pane:
        return
    v = claude_version()
    try:
        old = open(SCREEN_VERSION).read().strip()
    except OSError:
        old = ''
    if not v or v == old:
        return
    os.makedirs(STATE, exist_ok=True)
    subprocess.Popen([sys.executable, os.path.abspath(__file__), 'screencheck', pane, v],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def send_compact(pane, wait='', restart=''):
    """Detached helper, started by the Stop hook: type /compact once the turn is over, then check that the
    compaction really ran (owner 2026-11-19: "add a check to every compact to make sure that its actually
    compacting"). Started = the PreCompact hook wrote TURN_STATE (confirm=True); finished = SessionStart
    wrote it idle again within HARNESS_COMPACT_DONE_WAIT s (600). Neither -> /compact is typed again, 3 tries.
    A compaction that started (TURN_STATE rewritten after the typing) but is slow is waited for, up to
    HARNESS_HELPER_MAX: a second /compact would run after it ends and race the continue prompt.
    restart (JSON from tool_updates.claude_restart): Claude Code installed a newer version than the one running,
    so no continue prompt; once the compaction is confirmed the session restarts on it and resumes (send_restart),
    and the restart prompt has it go on from the checkpoint (owner 2026-11-19, "Auto at checkpoint")."""
    import time
    if wait.startswith('park'):
        return send_park(pane, wait)
    started = time.time()

    def stale():
        # Bug 1.0.69: a helper held back by a busy turn typed /compact after another compaction had already
        # run, so the session compacted twice and got two continue prompts.
        done = read_epoch(COMPACT_DONE)
        if done > started:
            return 'a compaction finished at %s, after this helper started' % (
                datetime.fromtimestamp(done).strftime('%H:%M:%S'))
        return None
    for attempt in (1, 2, 3):
        typed_at = time.time()
        r = type_when_idle(pane, '/compact', '/compact', confirm=True, stale=stale)
        if r is None:
            return 0
        if not r:
            return 1
        # After the compaction the SessionStart hook reads this and has the session carry on.
        if not restart:
            open(COMPACT_CONTINUE, 'w').write(('%s %d %s' % (pane, int(time.time()), wait)).strip() + '\n')
        end = time.time() + int(os.environ.get('HARNESS_COMPACT_DONE_WAIT', 600))
        while True:                       # checked at least once, even with a 0 s wait
            if turn_idle():
                clog('compaction of %s confirmed finished' % pane)
                if restart:
                    r = json.loads(restart)
                    clog('Claude Code %s installed, %s running: restarting %s on it' % (
                        r['version'], r.get('running', '?'), pane))
                    return send_restart(pane, r['pid'], r['command'], r['version'], auto=True)
                return 0
            if time.time() >= end:
                if not turn_written_since(typed_at):
                    break
                if time.time() >= typed_at + int(os.environ.get('HARNESS_HELPER_MAX', 21600)):
                    give_up(pane, '/compact', 'the compaction started but did not finish')
                    return 1
            time.sleep(2)
        clog('compaction of %s did not finish within %d s (try %d): typing /compact again'
             % (pane, int(os.environ.get('HARNESS_COMPACT_DONE_WAIT', 600)), attempt))
    give_up(pane, '/compact', 'the compaction never finished in 3 tries')
    return 1


IDLE_WATCH_LIFE = 3 * 3600                # a watcher never outlives this many seconds
IDLE_COMPACT_FRESH = 15 * 60              # PreCompact honours an idle_compact marker this young
SHELL_NAMES = ('bash', 'zsh', 'sh', 'fish', 'dash', 'ksh', 'tcsh')


def idle_compact_fresh():
    """True when the idle watchdog typed /compact less than 15 minutes ago (its STATE/idle_compact marker)."""
    ep = read_epoch(IDLE_COMPACT)
    return ep > 0 and 0 <= time.time() - ep < IDLE_COMPACT_FRESH


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _idle_watch_owner():
    """Pid in STATE/idle_watch ('<pid> <epoch>'), 0 when there is none."""
    try:
        return int(open(IDLE_WATCH).read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0


def _is_idle_watch_pid(pid):
    """True only when pid is still a ctx_guard.py idlewatch process: a recycled pid is never signalled."""
    try:
        args = open('/proc/%d/cmdline' % pid, 'rb').read().split(b'\0')
    except (OSError, ValueError):
        return False
    return b'idlewatch' in args and any(a.endswith(b'ctx_guard.py') for a in args)


def _claim_idle_watch(started):
    """One watcher per project: stop the older one (SIGTERM, only if it is still an idlewatch), then record
    this one in STATE/idle_watch."""
    import signal
    old = _idle_watch_owner()
    if old and old != os.getpid() and _is_idle_watch_pid(old):
        try:
            os.kill(old, signal.SIGTERM)
            clog('older idle watchdog (pid %d) stopped: superseded' % old)
        except OSError:
            pass
    try:
        os.makedirs(os.path.dirname(IDLE_WATCH), exist_ok=True)
        open(IDLE_WATCH, 'w').write('%d %d\n' % (os.getpid(), int(started)))
    except OSError:
        pass


def pane_runs_claude(pane):
    """Watcher side of 'the pane runs Claude': the pane exists and is not back at a shell prompt. (The
    pane_runs_me ancestry walk cannot work here: this process was detached from the hook that started it.)"""
    if not pane_real(pane):
        return False
    try:
        cmd = subprocess.run(['tmux', 'display', '-p', '-t', pane, '#{pane_current_command}'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return True
    return cmd not in SHELL_NAMES


def idle_restart_safe(pane, transcript, own_restart=False):
    """Fail closed: unreadable transcripts or unfinished session work must never cause /exit."""
    try:
        import spend_guard
        import tool_updates
        if (not turn_idle() or os.path.exists(PARKED) or _helper_waiting(STATE, own_restart=own_restart)
                or tool_updates.codex_job_running()
                or wait_note(STATE) or spend_guard.tripped() or agents_live()
                or input_empty(pane_screen(pane)) is not True):
            return False
        pending, tasks = set(), set()
        with open(transcript, encoding='utf-8') as f:
            for line in f:
                r = json.loads(line)
                content = (r.get('message') or {}).get('content', [])
                for b in content if isinstance(content, list) else []:
                    if b.get('type') == 'tool_use' and b.get('name') in ('Agent', 'Task', 'Bash'):
                        pending.add(b['id'])
                    elif b.get('type') == 'tool_result':
                        pending.discard(b['tool_use_id'])
                result = r.get('toolUseResult')
                if isinstance(result, dict):
                    tid = result.get('backgroundTaskId') or result.get('taskId')
                    if tid:
                        tasks.add(str(tid))
                text = content if isinstance(content, str) else json.dumps(content)
                if '<status>' in text:
                    tasks.difference_update(re.findall(r'<task-id>([A-Za-z0-9_-]+)</task-id>', text))
        return not pending and not tasks and turn_idle()
    except Exception:
        return False


def idle_update_restart(pane, transcript):
    """Reuse the compaction update check; claim each installed version once in this conversation."""
    if not CONFIG.get('idle_restart', True) or not CONFIG.get('updates', {}).get('claude_restart', True):
        return False
    sid = os.environ.get('HARNESS_IDLE_SESSION', '')
    pid = os.environ.get('HARNESS_IDLE_CLAUDE_PID', '')
    if not sid or not pid.isdigit():
        return False
    try:
        import tool_updates
        # Cheap version check first: the safety check parses the whole transcript.
        pending = tool_updates.claude_restart(sid, pid=int(pid))
        if not pending:
            return False
        r = json.loads(pending)
        if not idle_restart_safe(pane, transcript):
            return False
        key = re.sub(r'[^A-Za-z0-9_.-]', '_', sid + '.' + r['version'])
        os.makedirs(STATE, exist_ok=True)
        try:
            fd = os.open(os.path.join(STATE, 'idle_restart.' + key), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        clog('Claude Code %s installed, %s running: restarting %s on it after idle' % (
            r['version'], r.get('running', '?'), pane))
        os.environ['HARNESS_IDLE_TRANSCRIPT'] = transcript
        send_restart(pane, r['pid'], r['command'], r['version'], auto='idle')
        return True
    except Exception as ex:
        clog('idle restart check failed: %s: %s' % (type(ex).__name__, ex))
        return False


def idle_watch(pane, transcript, wait=time.sleep, now=time.time):
    """Detached helper, started by the Stop hook: when the session has been idle for idle_watch_min minutes
    (50) whatever the context size, type /compact (Claude Code's own idle compaction only runs above a token
    floor). Any new transcript activity just pushes the deadline. Exits quietly, typing nothing, when the
    session is parked, the pane no longer runs Claude, a newer watcher replaced this one, the turn is not
    idle, nothing is new since the last compaction, or 3 hours have passed. No continue prompt follows: the
    session was idle, nobody waits for one (COMPACT_CONTINUE is never written)."""
    start = now()
    try:
        thr = float(CONFIG.get('idle_watch_min', 50))
    except (TypeError, ValueError):
        thr = 50.0
    try:
        restart_thr = max(0, float(CONFIG.get('idle_restart_min', 5)))
    except (TypeError, ValueError):
        restart_thr = 5.0
    me = os.getpid()
    _claim_idle_watch(start)
    clog('idle watchdog started for %s (pid %d, compacts at %dm idle)' % (pane, me, thr))

    def quit(why):
        clog('idle watchdog exit, typed nothing: ' + why)
        return 0
    while True:
        if now() - start > IDLE_WATCH_LIFE:
            return quit('3 hours passed')
        owner = _idle_watch_owner()
        if owner and owner != me:
            return quit('a newer idle watchdog (pid %d) took over' % owner)
        if os.path.exists(PARKED):
            return quit('the session is parked')
        if not pane_runs_claude(pane):
            return quit('pane %s no longer runs Claude' % pane)
        idle = idle_minutes(transcript)
        if idle >= restart_thr and idle_update_restart(pane, transcript):
            return 0
        if idle < thr:
            wait(max(1, min(60, (min(thr, restart_thr) - idle) * 60 if idle < restart_thr else 60)))
            continue
        if not turn_idle():
            return quit('the turn is not idle')
        if read_epoch(COMPACT_DONE) > now() - idle * 60:
            return quit('a compaction is newer than the last activity: nothing new to compact')
        break
    try:
        ctx = inspect(transcript)[0]
    except Exception:
        ctx = 0
    try:
        os.makedirs(os.path.dirname(IDLE_COMPACT), exist_ok=True)
        open(IDLE_COMPACT, 'w').write('%d\n' % now())
    except OSError as ex:
        return quit('could not write the idle_compact marker: %s' % ex)
    reasons = []

    def stale():
        why = None
        if read_epoch(COMPACT_DONE) > start:
            why = 'a compaction finished after this watcher started'
        elif os.path.exists(PARKED):
            why = 'the session is parked'
        elif _idle_watch_owner() not in (0, me):
            why = 'a newer idle watchdog took over'
        elif idle_minutes(transcript) < thr:
            why = 'the session is active again'
        if why:
            reasons.append(why)
        return why
    r = type_when_idle(pane, '/compact', 'idlecompact', confirm=True, stale=stale)
    if r is False or (r is None and reasons):
        try:
            os.remove(IDLE_COMPACT)
        except OSError:
            pass
        clog('idle watchdog did not type /compact: ' + (reasons[-1] if reasons else 'the typing helper gave up'))
        return 1 if r is False else 0
    clog('idle watchdog typed /compact at %dm, %dk' % (idle, ctx // 1000))
    return 0


def parse_when(text):
    """'YYYY-MM-DD HH:MM' (local) or an epoch -> a future epoch; None when it is neither or in the past."""
    import time
    text = (text or '').strip()
    try:
        t = int(text) if text.isdigit() else int(datetime.strptime(text, '%Y-%m-%d %H:%M').timestamp())
    except ValueError:
        return None
    return t if t > time.time() else None


def park_until():
    """-> (parked, until epoch or 0) from PARKED."""
    try:
        return True, int((open(PARKED).read().split() or ['0'])[0])
    except (OSError, ValueError):
        return False, 0


USAGE_METER = os.path.expanduser('~/.claude/skills/usage2/meter.py')
ROOM_PCT = 90           # below this on both the 5-hour and the week meter, an allowance park has room again


def live_usage(meter=None):
    """-> (session %, week %) from the usage meter's quick line, or None when there is no meter or no reading."""
    import subprocess
    meter = meter or os.environ.get('HARNESS_USAGE_METER') or USAGE_METER
    if not os.path.isfile(meter):
        return None
    try:
        out = subprocess.run([sys.executable, meter, 'quick'], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    sess, week = re.search(r'\bsess (\d+)%', out), re.search(r'\bweek (\d+)%', out)
    return (int(sess.group(1)), int(week.group(1))) if sess and week else None


def park_note(usage=live_usage):
    """'' or the line every SessionStart and prompt carries while the session is parked. 2026-11-20:
    a park for "week 99%" kept quoting that figure from the RESUME a day after the week had reset (live: 20%),
    so the note carries the park date and the live meter reading."""
    parked, until = park_until()
    if not parked:
        return ''
    when = 'until ' + (datetime.fromtimestamp(until).strftime('%Y-%m-%d %H:%M') if until else 'released')
    try:
        since = ', since ' + datetime.fromtimestamp(os.path.getmtime(PARKED)).strftime('%m-%d %H:%M')
    except OSError:
        since = ''
    live = usage() if usage else None
    if live:
        meter = ' Live: 5h %d%%, week %d%%, not the RESUME figure.' % live
        if max(live) < ROOM_PCT:
            meter += ' Room again: offer ./hx unpark.'
    else:
        meter = ' A RESUME usage % dates from the park.'
    return ('PARKED %s%s. No work, tools or agents: answer the owner in one line. Only on the owner\'s word: '
            './hx unpark, then resume from the checkpoint.%s' % (when, since, meter))


def read_ticket(path):
    """A harness-bug ticket (docs/inbox/<id>.md) -> dict: id, title, header keys, detail. {} when unreadable."""
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().split('\n')
        first = lines[0].strip() if lines else ''
        t = {'id': os.path.basename(path)[:-3] if path.endswith('.md') else os.path.basename(path),
             'title': first[2:].strip() if first.startswith('#') and first[1:2] == ' ' else first.lstrip('#').strip()}
        i = 1
        while i < len(lines) and lines[i].strip():
            key, sep, value = lines[i].partition(':')
            if sep and key.strip():
                t[key.strip()] = value.strip()
            i += 1
        t['detail'] = '\n'.join(lines[i + 1:]).strip()
        return t
    except Exception:
        return {}


def is_home(root=ROOT):
    """True in the harness's own repo: install.py plus templates/harness."""
    try:
        return os.path.isfile(os.path.join(root, 'install.py')) and os.path.isdir(os.path.join(root, 'templates', 'harness'))
    except Exception:
        return False


def inbox_note(root=None):
    """'' or the line telling the harness repo's session which harness-bug tickets are open.
    HARNESS_INBOX_ROOT points it elsewhere: ./hx verify's hook checks use an empty one."""
    root = root or os.environ.get('HARNESS_INBOX_ROOT') or ROOT
    try:
        if not is_home(root):
            return ''
        found = []
        for path in glob.glob(os.path.join(root, 'docs', 'inbox', '*.md')):
            t = read_ticket(path)
            if t and t.get('status') == 'open':
                found.append((t['id'], t.get('title', '')))
        if not found:
            return ''
        found.sort()
        n = len(found)
        listed = '; '.join('%s "%s"' % (i, title) for i, title in found[:5])
        more = ' +%d more' % (n - 5) if n > 5 else ''
        return ('HARNESS INBOX: %d open harness bug(s) from projects: %s%s. Fix each in templates/, release it '
                '(raise VERSION in install.py), then ./hx harness-bug close <id> --note "...".' % (n, listed, more))
    except Exception:
        return ''


def wait_note(state=STATE):
    """'' or the line a project session carries while its harness bug is open (or fixed, awaiting ./hx update)."""
    try:
        with open(os.path.join(state, 'harness_wait'), encoding='utf-8') as f:
            lines = f.read().split('\n')
        path = lines[0].strip()
        if not path:
            return ''
        t = read_ticket(path)
        base = os.path.basename(path)
        title = t.get('title') or (base[:-3] if base.endswith('.md') else base)
        if t.get('status') == 'fixed':
            return ('HARNESS FIX RELEASED: %s in %s. Run ./hx update, then ./hx verify, then ./hx harness-bug '
                    'status --clear, then carry on from the checkpoint.' % (title, t.get('fixed_in', '')))
        return ('WAITING FOR HARNESS FIX: %s (%s). The bug was forwarded to the harness repo. Do no task work: '
                'answer the owner in one line; the fix arrives as a prompt.' % (title, path))
    except Exception:
        return ''


# A trailing 2>&1 and one `| tail/head [-n] N` are allowed: the token rules ask for them, and refusing
# `./hx unpark 2>&1 | tail -3` left /unpark unable to unpark (owner 2026-11-22).
_PARKED_OK = re.compile(r'^\s*(?:cd\s+\S+\s*&&\s*)?(?:[\w./-]*/)?hx\s+(?:unpark|park|status|update|verify)(?:\s[^;&|`$()<>\n]*?)?'
                        r'(?:\s*2>&1)?(?:\s*\|\s*(?:tail|head)(?:\s+-n)?(?:\s+-?\d+)?)?\s*$')
# 1.0.244 (a project ticket): a leading `cd <dir>;` is accepted like `cd <dir> &&`.
_PARKED_CD = re.compile(r'^\s*cd\s+[^\s;&|`$()<>]+\s*(?:&&|;)\s*')
_PARKED_UNPARK = re.compile(r'^\s*(?:[\w./-]*/)?hx\s+unpark(?:\s|$)')


def _parked_ok(cmd):
    """True when every part of cmd, split on ';' and '&&', is an allowed ./hx call. Owner 2026-11-24: the update
    prompt tells a parked session to run ./hx update and ./hx verify (a project chained them with ';'), and the
    park guard refused both."""
    rest = _PARKED_CD.sub('', cmd, count=1)
    parts = re.split(r'\s*(?:;|&&)\s*', rest.strip())
    # 1.0.217 (a project ticket): /unpark ran `./hx unpark 2>&1 | tail -5; grep ... RESUME.md` and the guard
    # refused it, so the owner had to unpark by hand. When ./hx unpark comes first, what follows runs after
    # the park is lifted, so a chain of plain read commands after it is allowed (no write: `; rm x` is refused).
    if parts and _PARKED_UNPARK.match(parts[0]) and _frozen_bash_ok(rest.strip()):
        return True
    return all(part and _PARKED_OK.match(part) for part in parts)


def _parked_resume_append(cmd, cwd=None):
    """True only for one simple `echo` or `printf` command appending via `>>` to the configured RESUME path."""
    if not cmd or any(tok in cmd for tok in ('\n', '\r', ';', '&&', '||', '|', '`', '$(')):
        return False
    in_sq = in_dq = esc = False
    redir = []
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            esc = False
            i += 1
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == '\\':
                esc = True
            elif ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == '\\':
            esc = True
            i += 1
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch in ('<', '&'):
            return False
        if ch == '>':
            if i + 1 < n and cmd[i + 1] == '>' and (i + 2 >= n or cmd[i + 2] != '>'):
                if i > 0 and cmd[i - 1].isdigit() and (i == 1 or cmd[i - 2].isspace()):
                    return False
                redir.append(i)
                i += 2
                continue
            return False
        i += 1
    if in_sq or in_dq or esc or len(redir) != 1:
        return False
    idx = redir[0]
    try:
        lhs = shlex.split(cmd[:idx])
        rhs = shlex.split(cmd[idx + 2:])
    except ValueError:
        return False
    if not lhs or lhs[0] not in ('echo', 'printf') or len(rhs) != 1 or not rhs[0]:
        return False
    base = cwd if cwd else ROOT
    resume = os.path.join(ROOT, str(CONFIG['resume'])) if CONFIG.get('resume') else RESUME
    return os.path.realpath(os.path.join(base, rhs[0])) == os.path.realpath(resume)


def write_parked(wake_epoch=0):
    """Write the PARKED state file: '0' for an untimed park, otherwise the wake epoch."""
    os.makedirs(os.path.dirname(PARKED) or STATE, exist_ok=True)
    with open(PARKED, 'w') as f:
        f.write('%d\n' % int(wake_epoch or 0))


def parked_block(p):
    """'' or why a tool call is refused while the session is parked. Owner 2026-11-20: two projects did
    work while parked because nothing enforced the PARKED note; only ./hx unpark (status, park) gets through
    until then, plus ./hx update and verify. A timed park whose wake time has come no longer blocks: the continue prompt is due."""
    import time
    parked, until = park_until()
    if not parked or (until and time.time() >= until):
        return ''
    tool, inp = p.get('tool_name', ''), p.get('tool_input') or {}
    cmd = str(inp.get('command', ''))
    if tool == 'Bash' and (_parked_ok(cmd) or (not p.get('agent_id') and _parked_resume_append(cmd, p.get('cwd')))):
        return ''
    if tool == 'Skill' and str(inp.get('skill', '')).split(':')[-1] in ('unpark', 'park'):
        return ''
    return ('PARKED: no tools while parked. Answer the owner in one line; only on the owner\'s word '
            '("go on", /unpark) run ./hx unpark first (as its own call, or first in the chain after an optional cd), then resume '
            'from the checkpoint.')


# Harness freeze (1.0.197). Owner 2026-11-24: a project showed FROZEN yet kept editing with plain Bash and
# python, because the lock only stopped ./hx route run and ./hx codex. While the lock is set every project
# outside the harness repo may read, checkpoint and park, nothing else.
_FROZEN_TOOLS = {'Read', 'Grep', 'Glob', 'AskUserQuestion', 'TaskStop', 'ToolSearch', 'TodoWrite', 'TaskList',
                 'TaskGet', 'TaskOutput', 'mcp__plugin_context-mode_context-mode__ctx_search'}
_FROZEN_HX = re.compile(r'^hx\s+(?:park|unpark|status|update|verify|compact|harness-bug|digest|explore|updates'
                        r'|freeze\s+status|codex\s+(?:status|list|show)|route\s+(?:status|scout))(?:\s|$)')
_FROZEN_READ = {'ls', 'cat', 'head', 'tail', 'grep', 'egrep', 'wc', 'pwd', 'echo', 'stat', 'du', 'df', 'file',
                'md5sum', 'sha256sum', 'diff', 'date', 'which', 'type', 'jq', 'cut', 'tr', 'basename',
                'dirname', 'realpath', 'readlink', 'printenv', 'ps', 'true', 'cd'}
_FROZEN_GIT = {'status', 'log', 'diff', 'show', 'rev-parse', 'ls-files', 'grep', 'blame', 'describe'}
_FROZEN_SEP = {'&&', '||', ';', '|', '&'}


def _frozen_bash_ok(cmd):
    """True for an ./hx read/park command or a chain of plain read commands with no file redirect.
    Quote-aware: a `;`, `|` or `>` inside quotes is an argument, not an operator."""
    if not cmd or any(t in cmd for t in ('`', '$(', '\n')):
        return False
    cmd = re.sub(r'(?<![<>])[0-9&]?>&1|[0-9&]?>\s*/dev/null(?=[\s;|&]|$)', ' ', cmd)
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ''                   # bash keeps `a#b` one word; shlex would drop the rest
        tokens = list(lex)
    except ValueError:
        return False
    segs, cur = [], []
    for t in tokens:
        if t in _FROZEN_SEP:
            segs.append(cur)
            cur = []
        elif t and set(t) <= set('();<>|&'):
            return False                      # a redirect, subshell or other operator
        else:
            cur.append(t)
    segs.append(cur)
    hx = ('./hx', os.path.join(ROOT, 'hx'))
    for words in segs:
        if not words:
            continue
        head = words[0]
        if head in hx and _FROZEN_HX.match(' '.join(['hx'] + words[1:])):
            continue
        if head == 'git' and len(words) > 1 and words[1] in _FROZEN_GIT and not any(
                w.startswith(('--output', '-O', '--open-files-in-pager', '--ext-diff')) for w in words[2:]):
            continue
        if head == 'find' and not any(w.startswith(('-delete', '-exec', '-ok', '-fprint', '-fls')) for w in words):
            continue
        if head not in _FROZEN_READ:
            return False
    return True


def frozen_block(p):
    """'' or why a tool call is refused while the owner's harness freeze is set. The harness repo is exempt."""
    if is_home():
        return ''
    try:
        import freeze
        d = freeze.state()
    except Exception as ex:
        clog('freeze check error: %r' % ex)
        return ''
    if d is None:
        return ''
    tool, inp = p.get('tool_name', ''), p.get('tool_input') or {}
    if tool in _FROZEN_TOOLS:
        return ''
    if tool == 'Skill' and str(inp.get('skill', '')).split(':')[-1] in ('checkpoint', 'park', 'unpark'):
        return ''
    if tool in ('Edit', 'Write', 'MultiEdit'):
        resume = os.path.join(ROOT, str(CONFIG['resume'])) if CONFIG.get('resume') else RESUME
        if os.path.realpath(str(inp.get('file_path', ''))) == os.path.realpath(resume) and not p.get('agent_id'):
            return ''
    if tool == 'Bash':
        cmd = str(inp.get('command', ''))
        if _frozen_bash_ok(cmd) or (not p.get('agent_id') and _parked_resume_append(cmd, p.get('cwd'))):
            return ''
    return ('HARNESS FREEZE (%s): only reads, ./hx status|update|verify|park and the RESUME are allowed. '
            'Stop the task: checkpoint, run ./hx park as the last tool call, and wait for the owner\'s ./hx unfreeze.'
            % freeze.line(d))


def _pid_is_ctx_guard(pid):
    """True only when /proc/<pid>/cmdline can be read and contains b'ctx_guard.py'."""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        with open('/proc/%d/cmdline' % pid, 'rb') as f:
            return b'ctx_guard.py' in f.read()
    except (OSError, ValueError):
        return False


def _stop_queued_compact_helpers():
    """Stop any waiting compact or deferred continue helpers and clear their state files."""
    import signal
    stop_older_deferral()
    try:
        os.remove(DEFERRED)
    except OSError:
        pass
    for f in sorted(glob.glob(PENDING + '.*')):
        try:
            with open(f) as fh:
                pid = int(fh.read().split()[0])
            if pid != os.getpid() and _pid_is_ctx_guard(pid):
                os.kill(pid, signal.SIGTERM)
                clog('older pending helper (pid %d) stopped: superseded by park' % pid)
        except (OSError, ValueError, IndexError):
            pass
        try:
            os.remove(f)
        except OSError:
            pass


def send_park(pane, wait):
    """Detached helper for ./hx park (owner 2026-11-19: after "compact and wait for the reset" the continue
    prompt had the session pick its work up again and refill the context before the reset). Types /clear,
    not /compact: the checkpoint is current, so no summary is paid for and the new context holds only the
    injected last CP block. No continue prompt; with --until one is typed at that time + grace, unless the
    owner unparked meanwhile."""
    import time
    until = int(wait.partition(':')[2] or 0)
    write_parked(until)
    _stop_queued_compact_helpers()
    if not type_when_idle(pane, '/clear', '/clear', confirm=True):
        # No /clear was typed: without this the session stays PARKED ("do no work") with no helper left.
        if park_until() == (True, until):
            os.remove(PARKED)
        return 1
    clog('parked %s (%s)' % (pane, datetime.fromtimestamp(until).strftime('%Y-%m-%d %H:%M') if until else 'no wake time'))
    if not until:
        return 0
    grace = int(os.environ.get('HARNESS_RESET_GRACE', 60))
    try:
        open(DEFERRED, 'w').write('%d %d\n' % (os.getpid(), until + grace))
    except OSError:
        pass
    try:
        time.sleep(max(0, until + grace - time.time()))
    finally:
        try:
            if open(DEFERRED).read().split()[0] == str(os.getpid()):
                os.remove(DEFERRED)
        except (OSError, IndexError):
            pass
    if park_until() != (True, until):
        clog('park wake-up skipped: unparked or parked again meanwhile')
        return 0
    os.remove(PARKED)
    text = ('Allowance reset (%s); the park is over. Continue from the injected checkpoint: carry out its Next '
            'step now; do not wait for the owner.' % datetime.fromtimestamp(until).strftime('%Y-%m-%d %H:%M'))
    return 0 if type_when_idle(pane, text, 'continue prompt', confirm=True) else 1


def claim_restart():
    """One restart helper per project. Bug 1.0.46 (2026-11-20 22:12): a helper held 15 min by the
    background-work menu and a newer one from the next compaction both saw Claude exit and both typed the
    resume command; the second copy sat in the new session's input line, so the restart prompt never went.
    The newer helper stops the older one (checked by its command line, so a reused pid is never killed)."""
    import signal
    path = os.path.join(STATE, 'restart_pending')
    try:
        old = int(open(path).read().split()[0])
        if old != os.getpid() and b'sendrestart' in open('/proc/%d/cmdline' % old, 'rb').read():
            os.kill(old, signal.SIGTERM)
            clog('older restart helper (pid %d) stopped: superseded' % old)
    except (OSError, ValueError, IndexError):
        pass
    try:
        os.makedirs(STATE, exist_ok=True)
        open(path, 'w').write('%d\n' % os.getpid())
    except OSError:
        pass
    return path


def release_restart(path):
    try:
        if int(open(path).read().split()[0]) == os.getpid():
            os.remove(path)
    except (OSError, ValueError, IndexError):
        pass


def pane_command(pane):
    """The pane's foreground command (tmux pane_current_command), '' when tmux cannot say."""
    import subprocess
    try:
        return subprocess.run(['tmux', 'display', '-p', '-t', pane, '#{pane_current_command}'],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ''


def restart_transcript(command):
    """The transcript of the session a restart command resumes (--resume <id>), or the idle watcher's one."""
    t = os.environ.get('HARNESS_IDLE_TRANSCRIPT', '')
    if t and os.path.exists(t):
        return t
    m = re.search(r'--resume\s+([0-9A-Za-z-]+)', command or '')
    if not m:
        return ''
    slug = re.sub(r'[^A-Za-z0-9]', '-', ROOT)
    for base in glob.glob(os.path.expanduser('~/.claude*/projects/%s' % slug)):
        f = os.path.join(base, m.group(1) + '.jsonl')
        if os.path.exists(f):
            return f
    return ''


def send_restart(pane, pid, command, version='', auto=False):
    """Detached helper, started by `hx restart`: type /exit once the turn is over, wait for that Claude
    process to end, then type its own command line again with --resume <session id> into the same pane,
    and once the resumed session is idle, the restart prompt (restart_prompt)."""
    lock = claim_restart()
    try:
        return _send_restart(pane, pid, command, version, auto)
    finally:
        release_restart(lock)


def _send_restart(pane, pid, command, version='', auto=False):
    import subprocess
    import time
    # Owner 2026-11-20 : /exit typed while a background subagent ran left Claude Code on its "Background
    # work is running" menu for 30 min. So: wait until no background subagent runs (agents_live) before
    # /exit; if the menu still shows (background shells are not tracked), cancel it with Esc and try again
    # every HARNESS_RESTART_RETRY s, up to HARNESS_RESTART_BG_WAIT s. The helper never picks a menu option.
    start = time.time()
    bg_end = start + int(os.environ.get('HARNESS_RESTART_BG_WAIT', 1800))
    retry = int(os.environ.get('HARNESS_RESTART_RETRY', 60))
    said = False
    # Owner 2026-11-23 (three /exit lines in the pane): background shells and monitors are counted from
    # the transcript too, so /exit is not typed while they run; after the menu the retry delay doubles.
    transcript = restart_transcript(command)
    while True:
        n = agents_live() + (bg_tasks_live(transcript) if transcript else 0)
        if n:
            if time.time() >= bg_end:
                give_up(pane, command, '%d background subagent(s) or shell(s) still running' % n)
                return 1
            if not said:
                clog('restart: waiting for %d background subagent(s) or shell(s) to end before /exit' % n)
                said = True
            time.sleep(5)
            continue
        exit_kw = {}
        if auto == 'idle':
            exit_kw['stale'] = lambda: (None if idle_restart_safe(
                pane, os.environ.get('HARNESS_IDLE_TRANSCRIPT', ''), own_restart=True) else 'session no longer idle')
        if not type_when_idle(pane, '/exit', '/exit', **exit_kw):
            return 1
        end, gone, menu = time.time() + int(os.environ.get('HARNESS_RESTART_EXIT_WAIT', 60)), False, False
        while time.time() < end:
            try:
                os.kill(int(pid), 0)
            except (OSError, ValueError):
                gone = True
                break
            try:
                menu = 'background work is running' in pane_screen(pane).lower()
            except Exception:
                menu = False
            if menu:
                break
            time.sleep(1)
        if gone:
            break
        if not menu:
            give_up(pane, command, 'Claude Code (pid %s) still running after /exit' % pid)
            return 1
        _typo_keys(pane, 'Escape')
        if time.time() + retry >= bg_end:
            give_up(pane, command, 'background work still running (menu cancelled with Esc)')
            return 1
        clog('restart: /exit met the background-work menu; cancelled with Esc, retrying in %d s' % retry)
        time.sleep(retry)
        retry *= 2
    time.sleep(2)                        # the shell prompt comes back
    if not pane_real(pane):
        give_up(pane, command, 'not a live tmux pane')
        return 1
    fg = pane_command(pane)
    if fg in ('claude', 'node'):         # a session already runs there: the command would land in its input line
        give_up(pane, command, 'Claude Code already running in the pane (%s)' % fg)
        return 1
    started = int(time.time())
    with helper_writing():
        subprocess.run(['tmux', 'send-keys', '-t', pane, '-l', command], timeout=5)
        subprocess.run(['tmux', 'send-keys', '-t', pane, 'Enter'], timeout=5)
    clog('restart: typed %s into %s' % (command, pane))
    # The resumed session gets no prompt by itself and idled until the owner wrote (owner: "did you
    # stall after the restart?"). Wait for its SessionStart hook (turn_state written after the resume), then
    # type one prompt, so it reports the restart and carries on.
    end = time.time() + int(os.environ.get('HARNESS_RESTART_START_WAIT', 120))
    while time.time() < end:
        try:
            state, at = open(TURN_STATE).read().split()[:2]
            if int(at) >= started:
                break
        except (OSError, ValueError):
            pass
        time.sleep(2)
    else:
        give_up(pane, 'restart prompt', 'the resumed session never ran its SessionStart hook')
        return 1
    if not type_when_idle(pane, restart_prompt(version, auto), 'restart prompt', confirm=True):
        return 1
    return 0


def rename_note(p, transcript):
    """/rename NAME changed this session's title: the offer of the matching folder rename, once per change
    (rename_project.title_offer; the spend watcher types the same offer when the session sits idle)."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import rename_project
        name = rename_project.title_offer(ROOT, p.get('session_id', ''), transcript)
        return rename_project.offer_prompt(name, ROOT) if name else ''
    except Exception:
        return ''


def restart_prompt(version='', auto=False):
    """The prompt typed into a session that `hx restart`, or a self-compaction after a Claude Code update, resumed."""
    by = ('after being idle, because a Claude Code update was installed' if auto == 'idle' else
          'after a self-compaction, because a Claude Code update was installed' if auto else 'by ./hx restart')
    return ('Claude Code restarted %s%s and this conversation resumed. Confirm it in one line from '
            'the restart lines of .claude/harness/state/compact.log, then go on from the last checkpoint\'s Next '
            'step if work was in progress; otherwise end the turn.' % (by, (' (now %s)' % version) if version else ''))


def worked_since(transcript, offset, start):
    """True when the transcript holds an assistant entry, written after byte offset and after epoch start.

    Only a real turn writes an assistant entry; the compaction itself writes system, user (summary,
    command output) and attachment entries, which never count."""
    try:
        f = open(transcript, 'rb')
        f.seek(offset if offset <= os.path.getsize(transcript) else 0)
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get('type') != 'assistant':
                continue
            try:
                at = datetime.fromisoformat(str(d.get('timestamp', '')).replace('Z', '+00:00')).timestamp()
            except ValueError:
                return True                 # an assistant entry with no readable time still means work
            if at > start:
                return True
    except OSError:
        pass
    return False


def stop_older_deferral():
    """A newer self-compaction supersedes a continue prompt still waiting for a Codex reset: stop that helper."""
    import signal
    try:
        pid = int(open(DEFERRED).read().split()[0])
        if pid != os.getpid():
            os.kill(pid, signal.SIGTERM)
            clog('older deferred continue prompt (pid %d) stopped: superseded' % pid)
    except (OSError, ValueError, IndexError):
        pass


def send_continue(pane, until=0, transcript=''):
    """Detached helper, started by the SessionStart hook after a self-compaction: type the continuation
    prompt, so the session does not sit idle after compacting itself. When ./hx compact --codex-wait asked
    for it (the next step needs Codex) and the limit is still active, the prompt waits for the reset
    (until + grace s): continuing then only burns a turn on a wait (owner: "you must not
    continue if we are waiting for codex, but codex is at cap"). Without the flag it is sent at once: a
    session with other work must not sit idle for the reset (bug 1.0.21, owner 2026-11-18: "fix that
    bug", after a session that had non-Codex work left was held 94 min). The deferred prompt is never
    dropped; when an assistant entry was written after the deferral began (the owner, or a background
    task, woke it) it asks the session to check the Next step first. Bug 1.0.24: such a turn dropped it,
    so one answer to the owner during the wait left the session idle after the reset. Bug 1.0.23: the test was the transcript's mtime, and the
    compaction's own entries landing 15 s after the deferral looked like work; the session sat idle
    11:24-15:09 (owner: "why are you idle?"). A newer deferral stops the older helper, so only
    one waits."""
    import time
    until = int(until or 0)
    grace = int(os.environ.get('HARNESS_RESET_GRACE', 60))
    if until > time.time():
        start = time.time()
        try:
            offset = os.path.getsize(transcript) if transcript else 0
        except OSError:
            offset = 0
        stop_older_deferral()
        clog('continue prompt deferred to %s: Codex limit' % datetime.fromtimestamp(until + grace).strftime('%H:%M'))
        try:
            open(DEFERRED, 'w').write('%d %d\n' % (os.getpid(), until + grace))
        except OSError:
            pass
        try:
            time.sleep(max(0, until + grace - time.time()))
        finally:
            try:
                if open(DEFERRED).read().split()[0] == str(os.getpid()):   # a newer helper owns it otherwise
                    os.remove(DEFERRED)
            except (OSError, IndexError):
                pass
        # Never dropped (bug 1.0.24): a turn in between (the owner asking "are you idle now?") does not
        # mean the Codex step was done, and a dropped prompt leaves the session idle. The prompt only
        # changes its wording; type_when_idle still waits for the turn to end and for an empty input line.
        if transcript and worked_since(transcript, offset, start):
            clog('deferred continue prompt: the session worked meanwhile (an assistant turn after %s); '
                 'sending it with a check-first wording' % datetime.fromtimestamp(start).strftime('%H:%M:%S'))
            text = ('Codex limit reset (%s). The session worked since this wait began: if the checkpoint\'s '
                    'Next step (or a later one) is still open, carry it out now; if it is done, say so in one '
                    'line. Do not wait for the owner.' % datetime.fromtimestamp(until).strftime('%H:%M'))
        else:
            text = ('Codex limit reset (%s). Continue from the injected checkpoint: carry out its Next step now; '
                    'do not wait for the owner.' % datetime.fromtimestamp(until).strftime('%H:%M'))
        if type_when_idle(pane, text, 'continue prompt', confirm=True):
            write_epoch(CONTINUE_SENT)
            return 0
        return 1
    done_at = read_epoch(COMPACT_DONE) or time.time()

    def stale():
        # Bug 1.0.69: two compactions in a row started two continue helpers; the second typed "Self-compaction
        # finished" two minutes later with no compaction before it. One continue prompt per compaction.
        sent = read_epoch(CONTINUE_SENT)
        if sent >= done_at:
            return 'a continue prompt was already sent at %s, after the compaction of %s' % (
                datetime.fromtimestamp(sent).strftime('%H:%M:%S'), datetime.fromtimestamp(done_at).strftime('%H:%M:%S'))
        # Bug 1.0.136: this helper was still waiting (the turn after the compaction
        # never ended) when the session ran ./hx compact again; at that turn end it typed "Self-compaction
        # finished" before the new /compact. A /compact queued after the compaction this prompt is for owns the
        # next continue prompt.
        queued = read_epoch(COMPACT_QUEUED)
        if queued > done_at:
            return 'a new /compact was queued at %s, after the compaction of %s; its own continue prompt follows' % (
                datetime.fromtimestamp(queued).strftime('%H:%M:%S'), datetime.fromtimestamp(done_at).strftime('%H:%M:%S'))
        return None
    time.sleep(3)
    r = type_when_idle(pane, CONFIG.get('compact_continue_prompt', CONTINUE_PROMPT), 'continue prompt',
                       confirm=True, stale=stale)
    if r:
        write_epoch(CONTINUE_SENT)
    return 1 if r is False else 0


def start_continue(source, transcript=''):
    """SessionStart: after a compaction that ./hx compact asked for, start send_continue (once)."""
    import subprocess
    import time
    if source == 'compact':
        write_epoch(COMPACT_DONE)      # a /compact helper started before this drops its typing (bug 1.0.69)
    try:
        pane, ts, *wait = open(COMPACT_CONTINUE).read().split()
        os.remove(COMPACT_CONTINUE)
    except Exception:
        return
    # Only for the compaction it was written for: a stale marker (failed /compact) is dropped.
    if source != 'compact' or time.time() - int(ts) > 900 or not CONFIG.get('compact_continue_prompt', CONTINUE_PROMPT):
        return
    until = continue_until(wait[0] if wait else '')
    subprocess.Popen([sys.executable, os.path.abspath(__file__), 'sendcontinue', pane, str(until), transcript],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def last_cp():
    """-> (header, block text) of the last '## CP' block in the RESUME."""
    try:
        text = open(RESUME, errors='ignore').read()
    except Exception:
        return '', ''
    i = text.rfind('\n## CP')
    if i < 0:
        return '', ''
    block = text[i + 1:].strip()
    return block.split('\n', 1)[0], block


def brief(block, cap=2600):
    """Header line plus the newest lines of a block, within cap characters.

    A long block is cut from the top: the newest lines are the current state."""
    if len(block) <= cap:
        return block
    head, _, rest = block.partition('\n')
    kept, size = [], 0
    for line in reversed(rest.split('\n')):
        if size + len(line) + 1 > cap and kept:
            break
        kept.append(line[:cap])
        size += len(line) + 1
    return head + '\n[older lines left out: grep ' + RESUME_REL + ']\n' + '\n'.join(reversed(kept))


def newest_transcript():
    slug = re.sub(r'[^A-Za-z0-9]', '-', ROOT)
    files = []
    for base in glob.glob(os.path.expanduser('~/.claude*/projects/%s' % slug)):
        files += glob.glob(os.path.join(base, '*.jsonl'))
    return max(files, key=os.path.getmtime) if files else None


def describe(ctx):
    return '%dk tokens = %.1f%% of the window (soft %dk, ceiling %dk, hard %dk)' % (
        ctx // 1000, 100.0 * ctx / WINDOW, WINDOW * SOFT // 1000, WINDOW * CEILING // 1000,
        WINDOW * HARD // 1000)


def continue_until(wait):
    """-> the epoch the continue prompt after a self-compaction waits for: the Codex reset when the
    compaction was asked with --codex-wait ('codex') and a task still waits on the limit, else 0 (now)."""
    return codex_wait()[0] if wait == 'codex' else 0


def codex_wait():
    """-> (limit until epoch, waiting task ids) while a Codex limit is active and a queued or
    limit-stopped task waits on it, else (0, []). Read straight from queue.json (no lock, no subprocess)."""
    cfg = CONFIG.get('codex') or {}
    if cfg.get('enabled') is False:
        return 0, []
    state = os.environ.get('HARNESS_CODEX_STATE') or os.path.join(ROOT, '.claude', 'harness', 'state', 'codex')
    try:
        d = json.load(open(os.path.join(state, 'queue.json')))
    except (OSError, ValueError):
        return 0, []
    import time
    until = int((d.get('limit') or {}).get('until', 0))
    waiting = sorted(t.get('id', '?') for t in (d.get('tasks') or {}).values()
                     if t.get('state') in ('LIMIT_REACHED', 'READY'))
    return (until, waiting) if until > time.time() and waiting else (0, [])


CODEX_WAIT_CHOICE = ('run ./hx compact --codex-wait last if Codex is next (continue waits for the reset), '
                     'else plain ./hx compact.')
# Bug 1.0.71: outside tmux ./hx compact cannot type /compact.
CODEX_WAIT_NO_TMUX = 'write "checkpoint current, safe to /compact" (not in tmux: ./hx compact cannot compact here).'


def codex_wait_choice():
    return CODEX_WAIT_CHOICE if os.environ.get('TMUX_PANE') else CODEX_WAIT_NO_TMUX


def codex_long_wait():
    """The LONG CODEX WAIT line from codex_delegate.py when the active Codex limit resets more than
    codex.long_wait_min (60) minutes from now and a queued or limit-stopped task waits on it, else ''.
    Read straight from queue.json (no lock, no subprocess): the hooks run on every prompt."""
    cfg = CONFIG.get('codex') or {}
    if cfg.get('enabled') is False:
        return '', None
    state = os.environ.get('HARNESS_CODEX_STATE') or os.path.join(ROOT, '.claude', 'harness', 'state', 'codex')
    try:
        d = json.load(open(os.path.join(state, 'queue.json')))
    except (OSError, ValueError):
        return '', None
    import time
    lim = d.get('limit') or {}
    left = int(lim.get('until', 0) - time.time())
    bound = int(cfg.get('long_wait_min', 60)) * 60
    waiting = sorted(t.get('id', '?') for t in (d.get('tasks') or {}).values()
                     if t.get('state') in ('LIMIT_REACHED', 'READY'))
    if left <= bound or not waiting:
        return '', None
    return ("LONG CODEX WAIT: resets %s (in %d min); %s waiting. Don't wait in context: checkpoint (ids, reset, "
            "next step), then %s" % (datetime.fromtimestamp(lim['until']).strftime('%Y-%m-%d %H:%M'),
                                         left // 60, ', '.join(waiting), codex_wait_choice()), lim.get('at'))


def zone(ctx):
    f = ctx / WINDOW
    return 3 if f >= HARD else 2 if f >= CEILING else 1 if f >= SOFT else 0


ZONE_NAME = ['ok', 'NEAR CEILING', 'OVER CEILING', 'HARD CAP']
ZONE_RULE = [
    '',
    'Carry on the current task; before a new one, checkpoint to the RESUME file, then {compact}.',
    'Start nothing new; finish only a nearly done task; checkpoint to the RESUME file, then {compact}.',
    'Stop safely; checkpoint to the RESUME file (open work in Next), then {compact}.',
]


def compact_step():
    """How this session compacts after a checkpoint. Bug 1.0.71: outside tmux
    ./hx compact cannot type /compact, so the notes must not demand it there."""
    if os.environ.get('TMUX_PANE'):
        return 'run ./hx compact as the last tool call'
    return ('write "checkpoint current, safe to /compact" for the owner (not in tmux: ./hx compact cannot '
            'compact this session)')


def zone_note(ctx):
    z = zone(ctx)
    return 'CONTEXT %s: %s. %s' % (ZONE_NAME[z], describe(ctx), ZONE_RULE[z].format(compact=compact_step()))


def mode_note(only_ended=False):
    """The model mode's line (`hx mode`), from the driver. With only_ended: nothing unless its time has just run out."""
    try:
        import subprocess
        import time
        base = os.path.join(ROOT, '.claude', 'harness')
        state = os.environ.get('HARNESS_MODE_STATE') or os.path.join(base, 'state', 'mode.json')
        if not os.path.exists(state):
            return ''
        if only_ended:
            until = json.load(open(state)).get('until') or 0
            if not until or time.time() < until:
                return ''
        return subprocess.run([sys.executable, os.path.join(base, 'harness.py'), 'mode', 'notice'],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ''


def agents_live(mode='', p=None, state=STATE, now=None):
    """Background subagents still running, kept by SubagentStart/SubagentStop in state/agents_live
    ({agent_id: start epoch}; an entry older than 3 hours counts as lost). Returns the live count."""
    import time
    now = now or time.time()
    path = os.path.join(state, 'agents_live')
    try:
        live = json.load(open(path))
    except Exception:
        live = {}
    live = {k: v for k, v in live.items() if now - float(v) < 3 * 3600}
    aid = str((p or {}).get('agent_id') or '')
    if aid and mode in ('agentstart', 'agentstop'):
        if mode == 'agentstart':
            live[aid] = now
        else:
            live.pop(aid, None)
        try:
            os.makedirs(state, exist_ok=True)
            with open(path, 'w') as f:
                json.dump(live, f)
        except OSError:
            pass
    return len(live)


def bg_tasks_live(transcript, now=None, tail=8 << 20):
    """Background shells and monitors of this session still running, from its transcript tail: a start is a
    tool result with backgroundTaskId (Bash) or taskId (Monitor, with timeoutMs); an end is a
    <task-notification> carrying that <task-id> and a <status>, or a TaskStop call naming it. A Bash task
    older than 6 hours, or a monitor past its timeout, counts as lost. Owner 2026-11-21: "there is an alert
    for a project but its not waiting for input" (a project ended its turn with 1 shell and 1 monitor still running;
    their notification wakes the session, not the owner)."""
    import time
    now = now or time.time()
    if not transcript:
        return 0
    try:
        with open(transcript, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail))
            data = f.read()
    except OSError:
        return 0
    started, ended = {}, set()
    for line in data.split(b'\n'):
        if not (b'askId' in line or b'<task-id>' in line or b'TaskStop' in line):
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        tur = r.get('toolUseResult')
        if isinstance(tur, dict) and (tur.get('backgroundTaskId') or tur.get('taskId')):
            tid = str(tur.get('backgroundTaskId') or tur.get('taskId'))
            try:
                t0 = datetime.fromisoformat(str(r.get('timestamp', '')).replace('Z', '+00:00')).timestamp()
            except ValueError:
                t0 = now
            ms = tur.get('timeoutMs')
            life = 6 * 3600 if tur.get('persistent') or not isinstance(ms, (int, float)) else ms / 1000.0 + 60
            started[tid] = t0 + life
        content = (r.get('message') or {}).get('content') if isinstance(r.get('message'), dict) else None
        text = content if isinstance(content, str) else json.dumps(content) if content else ''
        for tid in re.findall(r'<task-id>([A-Za-z0-9_-]+)</task-id>', text):
            if '<status>' in text:
                ended.add(tid)
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('name') == 'TaskStop':
                    inp = b.get('input') or {}
                    ended.add(str(inp.get('task_id') or inp.get('shell_id') or ''))
    return sum(1 for tid, until in started.items() if tid not in ended and now < until)


def _helper_waiting(state, own_restart=False):
    """True while a typing helper (compaction, restart, deferred continue prompt) is due to act in this pane."""
    if os.path.exists(os.path.join(state, 'compact_request')):
        return True
    # 1.0.69: helpers write one compact_pending.<kind> file each (pending_file); the bare name is read too
    # for a helper started by an older version.
    names = ['compact_pending', 'continue_deferred', 'restart_pending'] + [
        os.path.basename(f) for f in glob.glob(os.path.join(state, 'compact_pending.*'))]
    for name in names:
        try:
            pid = int(open(os.path.join(state, name)).read().split()[0])
            if own_restart and pid == os.getpid():
                continue
            os.kill(pid, 0)
            return True
        except Exception:
            pass
    return False


def attention_value(mode, p, state=STATE):
    """What the pane's @needs_input flag becomes: 'permission', 'waiting', None (clear) or '' (leave it).
    Owner 2026-11-20 (console ALERTS: "These alerts are wrong, there is no input waiting"): a turn end is
    not a wait for the owner while a helper is about to type (compaction, restart), while the session is
    parked or waits for a harness fix, or while background subagents still run; and any sign of work
    (a tool, a subagent, a compaction, a new session) clears the flag, not only a typed prompt, since a
    turn woken by a task notification sends no UserPromptSubmit."""
    if mode == 'notify':
        kind = p.get('notification_type') or ''
        if kind == 'permission_prompt' or 'permission' in (p.get('message') or '').lower():
            return 'permission'
        if kind == 'elicitation_dialog':
            return 'waiting'
    elif mode == 'pre' and p.get('tool_name') == 'AskUserQuestion':
        return 'waiting'                       # the question dialog opens now; PostToolUse clears it
    elif mode != 'stop':
        return None if mode in ('prompt', 'tool', 'pre', 'agentstart', 'agentstop', 'start', 'precompact') else ''
    if _helper_waiting(state) or os.path.exists(os.path.join(state, 'parked')) or agents_live(state=state):
        return None
    if mode == 'stop' and bg_tasks_live(p.get('transcript_path')):
        return None
    if wait_note(state):
        return None
    # bug 1.0.79 (owner: "about the 10th time"): every turn end raised
    # 'waiting', and each earlier fix only added one more exception. A finished turn is idle, not a wait
    # for the owner: only a reply that ends by asking the owner something raises the flag.
    return 'waiting' if mode == 'stop' and asks_owner(p) else None


QUESTION_END = re.compile(r'\?[\s*_`"\')\]]*$')


def last_reply(transcript, tail=1 << 20):
    """The text of the last assistant entry in the transcript that has text ('' when none)."""
    try:
        with open(transcript, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            lines = f.read().decode('utf-8', 'replace').splitlines()
    except (OSError, TypeError):
        return ''
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get('type') == 'user' and isinstance((r.get('message') or {}).get('content'), str):
            return ''                          # the owner typed after the last reply
        if r.get('type') != 'assistant':
            continue
        c = (r.get('message') or {}).get('content')
        text = c if isinstance(c, str) else '\n'.join(b.get('text', '') for b in c or []
                                                       if isinstance(b, dict) and b.get('type') == 'text')
        if text.strip():
            return text
    return ''


def asks_owner(p):
    """True when the reply that ended the turn asks the owner a question (its last line ends with '?')."""
    text = p.get('last_assistant_message')
    if not isinstance(text, str) or not text.strip():
        text = last_reply(p.get('transcript_path'))
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    return bool(lines) and bool(QUESTION_END.search(lines[-1].strip()))


def pane_runs_me(pane, pid=None, parent=None):
    """True when the tmux pane's own process is an ancestor of this process (the hook runs under the
    Claude in that pane). No /proc to walk: True, as before this check."""
    import subprocess
    try:
        root = int(subprocess.run(['tmux', 'display', '-p', '-t', pane, '#{pane_pid}'], capture_output=True,
                                  text=True, timeout=2).stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if parent is None:
        if not os.path.isdir('/proc/self'):
            return True

        def parent(n):
            with open('/proc/%d/stat' % n) as f:
                return int(f.read().rsplit(')', 1)[1].split()[1])
    n = pid or os.getpid()
    for _ in range(64):
        if n == root:
            return True
        if n <= 1:
            return False
        try:
            n = parent(n)
        except (OSError, ValueError, IndexError):
            return False
    return False


def mark_attention(mode, p):
    """Flag this tmux pane while Claude waits for the owner (tmux pane option @needs_input), so the
    console can badge its tab and raise an alert (see attention_value)."""
    if mode in ('agentstart', 'agentstop'):
        agents_live(mode, p)
    pane = os.environ.get('TMUX_PANE', '')
    if not pane or (p.get('agent_id') and mode not in ('agentstart', 'agentstop')):
        return
    value = attention_value(mode, p)
    if value == '':
        return
    # bug 1.0.75 (owner: "alert for a project for input when there is none"): a hook whose process does not run
    # inside the pane its TMUX_PANE names (an inherited or stale variable) flagged a project's worker feed tab.
    # A flag is only set on the pane this hook's Claude really runs in; a test run never sets one.
    if value and (os.environ.get('HARNESS_NO_TMUX') or not pane_runs_me(pane)):
        return
    args = ['tmux', 'set-option', '-p', '-t', pane] + (['@needs_input', '%s %d' % (value, time.time())] if value
                                                       else ['-u', '@needs_input'])
    try:
        subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if mode == 'selftest-sessions':
        session_record_self_test()
        return 0
    if mode == 'status':
        t = newest_transcript()
        if not t:
            print('no transcript found')
            return 0
        ctx, unsaved = inspect(t)
        print('context: ' + describe(ctx))
        print('unsaved work calls since RESUME: %d' % unsaved)
        print('last checkpoint: ' + (last_cp()[0] or 'none'))
        print('verdict: ' + ZONE_NAME[zone(ctx)])
        print('idle compaction: ' + idle_flag(ctx, idle_minutes(t), unsaved) + (
            ' ; harness idle watchdog compacts at ~%sm whatever the size' % CONFIG.get('idle_watch_min', 50)
            if CONFIG.get('idle_watch', True) else ''))
        if os.path.exists(COMPACT_REQ):
            print('self-compaction queued for pane ' + open(COMPACT_REQ).read().strip())
        if pending_note():
            print(pending_note())
        return 0
    if mode == 'compact':
        pane = os.environ.get('TMUX_PANE', '')
        if '--park' in sys.argv[2:]:
            live = agents_live()
            if live >= 1:
                print('park: %d agent(s) still running; wait for them (or stop them), put their results in the checkpoint, then park again' % live)
                return 1
            until = 0
            if '--until' in sys.argv[2:]:
                until = parse_when(sys.argv[sys.argv.index('--until') + 1] if sys.argv.index('--until') + 1 < len(sys.argv) else '')
                if until is None:
                    print('park: --until takes "YYYY-MM-DD HH:MM" (local time, in the future) or an epoch')
                    return 1
            t = newest_transcript()
            ctx, unsaved = inspect(t) if t else (0, 0)
            if unsaved:
                print('compact: refused, %d work call(s) are newer than %s; append a CP block or amendment line '
                      'first, then run ./hx compact again as the last tool call' % (unsaved, RESUME_REL))
                return 1
            if not pane:
                _stop_queued_compact_helpers()
                write_parked(until)
                print('park: saved; not inside tmux, so type /clear yourself (checkpoint current, safe to /clear)')
                return 0
            _stop_queued_compact_helpers()
            write_parked(until)
            os.makedirs(STATE, exist_ok=True)
            wait = 'park:%d' % until
            open(COMPACT_REQ, 'w').write('%s %s\n' % (pane, wait))
            print('park: queued; when this turn ends the Stop hook types /clear into pane %s (no summary, no '
                  'continue prompt)%s. End the turn now (no more tool calls).' % (
                      pane, '; a continue prompt follows at %s' % datetime.fromtimestamp(until).strftime('%Y-%m-%d %H:%M')
                      if until else '; the session stays idle until the owner types'))
            return 0
        t = newest_transcript()
        if not pane:
            print('compact: not inside tmux, so the session cannot type /compact itself; ask the user to type it')
            return 1
        ctx, unsaved = inspect(t) if t else (0, 0)
        if unsaved:
            print('compact: refused, %d work call(s) are newer than %s; append a CP block or amendment line '
                  'first, then run ./hx compact again as the last tool call' % (unsaved, RESUME_REL))
            return 1
        os.makedirs(STATE, exist_ok=True)
        wait = 'codex' if '--codex-wait' in sys.argv[2:] else ''
        open(COMPACT_REQ, 'w').write(('%s %s' % (pane, wait)).strip() + '\n')
        print('compact: queued; when this turn ends the Stop hook types /compact into pane %s%s. '
              'End the turn now (no more tool calls).' % (
                  pane, '; the continue prompt after it waits for the Codex reset' if wait else ''))
        return 0
    if mode == 'unpark':
        parked, _ = park_until()
        for f in (PARKED, DEFERRED):
            try:
                os.remove(f)
            except OSError:
                pass
        stop_older_deferral()
        print('unpark: %s' % ('park ended; carry on from the checkpoint' if parked else 'the session was not parked'))
        return 0
    if mode == 'parkwhen':                    # ./hx verify: parkwhen <text> -> epoch or 'bad'
        w = parse_when(sys.argv[2] if len(sys.argv) > 2 else '')
        print('bad' if w is None else w)
        return 0
    if mode == 'parknote':                    # ./hx verify: the PARKED line or 'none'
        print(park_note() or 'none')
        return 0
    if mode == 'inboxnote':                   # ./hx verify: the HARNESS INBOX line or 'none'
        print(inbox_note() or 'none')
        return 0
    if mode == 'waitnote':                    # ./hx verify: the harness-wait line or 'none'
        print(wait_note() or 'none')
        return 0
    if mode == 'nudge':                       # nudge <pane> <textfile>: type the file's text once the pane is idle
        pane = sys.argv[2] if len(sys.argv) > 2 else ''
        path = sys.argv[3] if len(sys.argv) > 3 else ''
        try:
            with open(path) as f:
                text = f.read()
        except (OSError, ValueError):
            print('nudge: usage: nudge <pane> <textfile>; cannot read the text file %r' % path, file=sys.stderr)
            return 1
        try:
            os.remove(path)
        except OSError:
            pass
        type_when_idle(pane, text, 'harness bug nudge')
        return 0
    if mode == 'screenverdict':          # self-test: screen text on stdin -> ok / the warning
        print(screen_verdict(sys.stdin.read()) or 'ok')
        return 0
    if mode == 'draftstale':             # self-test: draftstale <limit>; prints stale/fresh for a fixed sequence
        s, out = None, []
        for draft, t in (('x', 0), ('x', 5), ('y', 6), ('y', 6 + int(sys.argv[2]))):
            s, st = draft_stale(s, draft, t, int(sys.argv[2]))
            out.append('stale' if st else 'fresh')
        print(' '.join(out))
        return 0
    if mode == 'screencheck':            # detached: screencheck <pane> <version>
        try:
            rc = screen_check(sys.argv[2], sys.argv[3])
        except BaseException as ex:
            clog('screencheck crashed: %s: %s' % (type(ex).__name__, ex))
            rc = 1
        return rc
    if mode == 'workedsince':            # self-test: workedsince <transcript> <offset> <epoch>
        print('worked' if worked_since(sys.argv[2], int(sys.argv[3]), float(sys.argv[4])) else 'idle')
        return 0
    if mode in ('sendcompact', 'sendcontinue', 'sendrestart', 'sendtypo'):
        # Detached helpers: every exit, an exception included, leaves a line in compact.log.
        try:
            if mode == 'sendtypo':
                rc = send_typo(sys.argv[2])
            elif mode == 'sendrestart':
                rc = send_restart(*sys.argv[2:6])
            else:
                rc = send_compact(sys.argv[2], *sys.argv[3:5]) if mode == 'sendcompact' else send_continue(*sys.argv[2:5])
            clog('%s exit %d' % (mode, rc))
            return rc
        except BaseException as ex:
            clog('%s crashed: %s: %s' % (mode, type(ex).__name__, ex))
            try:
                open(GAVE_UP, 'a').write('%s harness: %s crashed (%s: %s)\n' % (
                    datetime.now().isoformat(timespec='seconds'), mode, type(ex).__name__, ex))
            except OSError:
                pass
            return 1
    if mode == 'idlewatch':                    # detached by the Stop hook: idlewatch <pane> <transcript>
        try:
            return idle_watch(sys.argv[2] if len(sys.argv) > 2 else '', sys.argv[3] if len(sys.argv) > 3 else '')
        except BaseException as ex:
            clog('idlewatch crashed: %s: %s' % (type(ex).__name__, ex))
            return 1
    if mode == 'codexwait':                    # ./hx verify: the Codex reset a continue prompt waits for, or 'none'
        print(continue_until(sys.argv[2] if len(sys.argv) > 2 else '') or 'none')
        return 0
    if mode == 'longwait':                     # ./hx verify: the LONG CODEX WAIT line or 'none'
        print(codex_long_wait()[0] or 'none')
        return 0
    if mode == 'iswork':                       # ./hx verify: a Bash command on stdin -> yes / no
        print('yes' if bash_writes(sys.stdin.read()) else 'no')
        return 0
    if mode == 'inputcheck':                   # ./hx verify: screen text on stdin -> yes / no / unknown
        e = input_empty(sys.stdin.read())
        print({True: 'yes', False: 'no', None: 'unknown'}[e])
        return 0
    if mode == 'permission':                   # PermissionRequest hook: stdout is only the decision JSON, or nothing
        try:
            if os.environ.get('HX_NO_POPUP') == '1' or CONFIG.get('perm_popup') is False:
                return 0
            p = json.load(sys.stdin)
            import perm_popup, perm_popup_ask
            out = perm_popup.handle(p, perm_popup_ask.ask)
            if out:
                print(out)
        except Exception:
            pass
        return 0
    if mode == 'config':
        try:
            effort_on_config_change(json.load(sys.stdin))
        except Exception:
            pass
        return 0
    try:
        p = json.load(sys.stdin)
        mark_attention(mode, p)
        if mode in ('pre', 'tool', 'stop'):
            p['hook_event_name'] = {'pre': 'PreToolUse', 'tool': 'PostToolUse', 'stop': 'Stop'}[mode]
        if mode == 'pre':
            write_session_record(p)
        if mode == 'notify':
            return 0
        if mode == 'pre':
            why = parked_block(p) or frozen_block(p)
            if why:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'permissionDecision': 'deny', 'permissionDecisionReason': why}}))
                return 0
            # Standing owner rules as hard refusals (1.0.61; bug: every project spawned Opus `worker` agents
            # instead of ./hx route run, and nothing stopped it). A broken rule module must not block tools.
            try:
                import tool_rules
                rule, why = tool_rules.check(p, ROOT, CONFIG)
            except Exception as ex:
                clog('tool rules error: %r' % ex)
                rule = ''
            if rule:
                clog('tool rule %s refused %s' % (rule, p.get('tool_name', '')))
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'permissionDecision': 'deny', 'permissionDecisionReason': why}}))
                return 0
        transcript = p.get('transcript_path', '')
        spend_note = ''
        guard = result = None
        if mode in ('pre', 'tool', 'stop', 'start', 'agentstart', 'agentstop'):
            try:
                import spend_guard
                guard = spend_guard._guard()
                if mode in ('start', 'stop'):
                    # The watcher exits after 30 idle minutes; the next turn end restarts it.
                    spend_guard.start_watcher(guard)
                if mode == 'pre' and spend_guard.owner_resume_command(p):
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny', 'permissionDecisionReason':
                        'Only the owner releases spend: stop and wait; the owner types ! ./hx spend resume'}}))
                    return 0
                if mode == 'pre' and spend_guard.owner_only_command(p):
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny', 'permissionDecisionReason':
                        'Only the owner approves model fallbacks: stop and ask; the owner types '
                        '! ./hx route allow-fallback'}}))
                    return 0
                if mode == 'pre' and spend_guard.pick_forged(p):
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny', 'permissionDecisionReason':
                        'Only the owner sets a route pick: it is set in the console Route view'}}))
                    return 0
                if mode == 'pre' and spend_guard.fallback_prompt_forged(p):
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny', 'permissionDecisionReason':
                        'A Fallback question must reach the owner unanswered: send it without answers'}}))
                    return 0
                if mode == 'tool':
                    minutes = spend_guard.fallback_answer_minutes(p)
                    if minutes:
                        # The owner's click on a Fallback question approves fallbacks (owner 2026-11-20).
                        import route_run
                        route_run.allow_fallback(os.path.join(STATE, 'route', 'fallback_approval.json'), minutes)
                        clog('fallback approved by the owner for %d min' % minutes)
                result = spend_guard.check('claude:' + mode)
                paused = spend_guard.tripped() or result['status'] == 'trip'
            except Exception as ex:
                # A broken spend guard must not disable the context guard below.
                clog('spend guard error: %r' % ex)
                paused, result = False, None
                if mode in ('pre', 'agentstart', 'agentstop'):
                    return 0
        if result is not None:
            if paused:
                pause = 'SPEND PAUSED: ' + result['reason'] + '. Owner: run ./hx spend resume to resume.'
                if mode == 'pre':
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny', 'permissionDecisionReason': pause}}))
                elif mode == 'stop':
                    set_turn('idle')
                    write_session_record(p, 'idle')
                    for pending in (COMPACT_REQ, COMPACT_CONTINUE, DEFERRED):
                        try:
                            os.remove(pending)
                        except OSError:
                            pass
                    print(json.dumps({'systemMessage': pause}))
                else:
                    if mode == 'tool':
                        write_session_record(p, 'busy')     # PostToolUse clears the running tool even while paused
                    print(json.dumps({'systemMessage': pause}))
                return 0
            if result['status'] == 'warn':
                spend_note = 'SPEND WARNING: ' + result['reason']
            try:
                reason = spend_guard.gate_event(guard, mode, p)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                # Broken rate state must not suppress the existing context guard.
                reason = spend_guard.gate_reason(p, guard.root) if mode == 'pre' else ''
            if mode == 'pre':
                if reason:
                    # Owner 2026-11-19: "Dont ask for the bash again". A shell output-cap miss is the
                    # model's to fix, so it is denied with the reason instead of prompting the owner.
                    shell = spend_guard.tool_name(p.get('tool_name', '')) in ('bash', 'ctx_execute')
                    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny' if shell else 'ask',
                        'permissionDecisionReason': reason + (': add | head, | tail or a count and run again' if shell else '')}}))
                return 0
            if mode in ('agentstart', 'agentstop'):
                return 0
        if mode == 'start':
            try:
                os.remove(NOTES_SAID)              # a new session: every note may show again
            except OSError:
                pass
            set_turn('idle')
            write_session_record(p, 'idle', inspect(transcript)[0])
            # Remember the session running in the project's tmux session, so `hx start` can resume it.
            try:
                import subprocess
                want = CONFIG.get('tmux_session', '')
                if want and os.environ.get('TMUX') and p.get('session_id') and subprocess.run(
                        ['tmux', 'display', '-p', '#S'], capture_output=True, text=True, timeout=3).stdout.strip() == want:
                    state = STATE  # under ./hx verify its own HARNESS_STATE_DIR, never the live file
                    os.makedirs(state, exist_ok=True)
                    open(os.path.join(state, 'session'), 'w').write(p['session_id'] + '\n')
                    # The account the session lives in: `hx start` from a fresh shell (console restore) has no
                    # CLAUDE_CONFIG_DIR, so `claude --resume` looked in ~/.claude: "No conversation found" (owner 2026-11-22).
                    open(os.path.join(state, 'session_config_dir'), 'w').write(
                        os.environ.get('CLAUDE_CONFIG_DIR', '') + '\n')
                    # Reopen closed feed tabs (CP205): `hx tabs` adds only the missing windows. Detached, no
                    # tokens; never under ./hx verify fixtures; config tabs_at_start false switches it off.
                    hx = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'harness.py')
                    if (CONFIG.get('tabs_at_start', True) is not False and not os.environ.get('HARNESS_STATE_DIR')
                            and os.path.exists(hx)):
                        subprocess.Popen([sys.executable, hx, 'tabs', '--missing'], cwd=ROOT, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except Exception:
                pass
            try:
                start_continue(p.get('source', ''), transcript)
            except Exception:
                pass
            try:
                start_screen_check()
            except Exception:
                pass
            # Codex CLI and Gemini CLI updates (tool_updates.py): detached, no tokens, never while one runs.
            try:
                import subprocess
                tu = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tool_updates.py')
                # Not under ./hx verify fixtures (their own HARNESS_STATE_DIR): a self-test must not update a real CLI.
                if os.path.exists(tu) and CONFIG.get('updates', {}).get('apply', True) and not os.environ.get('HARNESS_STATE_DIR'):
                    subprocess.Popen([sys.executable, tu, 'auto'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            except Exception:
                pass
            head, block = last_cp()
            parts = []
            if block:
                parts.append('RESUME (last checkpoint of ' + RESUME_REL + '; continue from it, '
                             'do not re-read the whole file):\n' + brief(block))
            # Tell the session whether Codex can take work (one line; nothing when it is switched off).
            try:
                import subprocess
                tool = os.path.join(ROOT, '.claude', 'harness', 'codex_delegate.py')
                if (CONFIG.get('codex') or {}).get('enabled') is not False and os.path.exists(tool):
                    pm = p.get('model') or ''
                    if isinstance(pm, dict):              # the main session's model, as the hook was given it
                        pm = pm.get('id') or pm.get('display_name') or ''
                    pm = pm or transcript_model(transcript)
                    line = subprocess.run([sys.executable, tool, 'notice', '--model', str(pm)],
                                          capture_output=True, text=True,
                                          timeout=25).stdout.strip()
                    if line:
                        parts.append(line)
            except Exception:
                pass
            m = mode_note()
            if m:
                parts.append(m)
            if park_note():
                parts.append(park_note())
            ib = inbox_note()
            if ib:
                parts.append(ib)
            wn = wait_note()
            if wn:
                parts.append(wn)
            lw, lw_at = codex_long_wait()          # the notice line above already said it: not again at the first prompt
            if lw:
                said('longwait', str(lw_at))
            try:   # drawers that failed to save: flush them once this session can write
                import subprocess
                tool = os.path.join(ROOT, '.claude', 'harness', 'mempalace_lease.py')
                if os.path.exists(tool):
                    line = subprocess.run([sys.executable, tool, 'pending'], capture_output=True, text=True,
                                          timeout=10, env=dict(os.environ, CLAUDE_PROJECT_DIR=ROOT)).stdout.strip()
                    if line:
                        parts.append(line)
            except Exception:
                pass
            r = rename_note(p, transcript)
            if r:
                parts.append(r)
            if parts:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart',
                                                         'additionalContext': '\n'.join(parts)}}))
            return 0
        # A turn started by a task notification has no prompt hook, so tool calls also mark it busy;
        # a subagent's tool calls (payload has agent_id) say nothing about the main turn.
        if mode == 'prompt' and (p.get('prompt') or '').strip() == '/typo':
            # /typo: the prompt is erased and no turn starts (no set_turn('busy')); Claude Code's own /rewind
            # does the rewinding, typed into the pane by a detached helper once the turn is idle.
            pane = os.environ.get('TMUX_PANE', '')
            if pane_real(pane) and not os.environ.get('HARNESS_STATE_DIR'):
                try:
                    subprocess.Popen([sys.executable, os.path.abspath(__file__), 'sendtypo', pane],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                    reason = 'Rewinding to before your last message: the harness types /rewind for you. Wait a moment.'
                except Exception as ex:
                    clog('typo: could not start the helper for %s: %s' % (pane, ex))
                    reason = 'Could not start the rewind helper; press Esc twice to open the rewind picker yourself.'
            else:
                reason = 'No tmux pane to type into: press Esc twice to open the rewind picker.'
            print(json.dumps({'decision': 'block', 'reason': reason}))
            return 0
        ctx, unsaved = inspect(transcript)
        if mode == 'prompt':
            why = model_switch_block(transcript, ctx)
            if why:          # the prompt is erased and no turn starts, so the turn state stays as it was
                print(json.dumps({'decision': 'block', 'reason': why}))
                return 0
        if mode == 'prompt' and not p.get('agent_id'):
            effort_from_prompt(p)
        if mode == 'prompt' or (mode == 'tool' and not p.get('agent_id')):
            set_turn('busy')
            record_state = 'busy'
        else:
            record_state = None
        if mode not in ('pre', 'stop', 'start'):
            write_session_record(p, record_state, ctx=ctx)
        z = zone(ctx)
        if mode == 'prompt':
            notes = [zone_note(ctx)] if z else []
            try:
                gave = open(GAVE_UP).read().strip()
                os.remove(GAVE_UP)
                notes.append('SELF-COMPACTION HELPER GAVE UP (it typed nothing): ' + gave.replace('\n', '; ') +
                             '. If a compaction was due, checkpoint and run ./hx compact again.')
            except OSError:
                pass
            try:
                warn = open(SCREEN_WARN).read().strip()
                os.remove(SCREEN_WARN)
                notes.append('HARNESS SCREEN CHECK FAILED after a Claude Code update: ' + warn + '. Tell the owner.')
            except OSError:
                pass
            pn = pending_note()
            if pn:
                pid = re.search(r'pid (\d+)', pn)
                if not said('pending', pid.group(1) if pid else pn):
                    notes.append('NOTE: ' + pn + '.')
            lw, lw_at = codex_long_wait()
            if park_note():
                notes.append(park_note())
            elif lw and ctx >= LONG_WAIT_MIN_TOKENS and not os.path.exists(COMPACT_REQ) and not said('longwait', str(lw_at)):
                notes.append(lw)
            ib = inbox_note()
            if ib:
                notes.append(ib)
            wn = wait_note()
            if wn:
                notes.append(wn)
            m = mode_note(only_ended=True)
            if m:
                notes.append(m)
            r = rename_note(p, transcript)
            if r:
                notes.append(r)
            if notes:
                print(json.dumps({'hookSpecificOutput': {
                    'hookEventName': 'UserPromptSubmit', 'additionalContext': '\n'.join(notes)}}))
            return 0
        if mode == 'tool':
            # Say it once per zone per session, and forget when a compaction brings the size down.
            import tempfile
            state = os.path.join(tempfile.gettempdir(), 'harness_ctx_zone_%s' % re.sub(r'\W', '', p.get('session_id', 'x')))
            try:
                seen = int(open(state).read())
            except Exception:
                seen = 0
            if z != seen:
                open(state, 'w').write(str(z))
            if spend_note and said('spend', spend_note[len('SPEND WARNING: '):], 1800):
                spend_note = ''
            notes = ([zone_note(ctx)] if z > seen else []) + ([spend_note] if spend_note else [])
            if notes:
                print(json.dumps({'hookSpecificOutput': {
                    'hookEventName': 'PostToolUse', 'additionalContext': '\n'.join(notes)}}))
            return 0
        if mode == 'stop':
            record_state = None
            try:
                # Background tasks survive a compaction, and the helper waits for turn_state idle, so they do
                # not hold it back (they used to, silently, and the session ran on past the ceiling).
                # The idle watchdog (time-based idle compaction): one detached watcher per project, started
                # at every turn end that is not handling a /compact request. Never raises into the hook.
                if CONFIG.get('idle_watch', True) and os.environ.get('TMUX_PANE') and not os.path.exists(COMPACT_REQ):
                    watch_pane = os.environ['TMUX_PANE']
                    try:
                        import subprocess
                        if pane_real(watch_pane) and pane_runs_me(watch_pane):
                            import tool_updates
                            watch_env = dict(os.environ, HARNESS_IDLE_SESSION=p.get('session_id', ''),
                                             HARNESS_IDLE_CLAUDE_PID=str(tool_updates.claude_pid()))
                            subprocess.Popen([sys.executable, os.path.abspath(__file__), 'idlewatch', watch_pane,
                                              transcript], env=watch_env,
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, start_new_session=True)
                    except Exception as ex:
                        clog('stop hook could not start the idle watchdog for %s: %s' % (watch_pane, ex))
                if os.path.exists(COMPACT_REQ):
                    import subprocess
                    pane, *wait = (open(COMPACT_REQ).read().split() or [''])
                    os.remove(COMPACT_REQ)
                    if pane and unsaved == 0:
                        write_epoch(COMPACT_QUEUED)   # before idle: a waiting continue helper must drop (1.0.136)
                        set_turn('idle')
                        record_state = 'idle'
                        # A newer Claude Code installed than the one running: restart on it after this compaction.
                        # Not with a Codex wait: that continue prompt waits for the reset; the next compaction restarts.
                        restart = ''
                        if not wait and CONFIG.get('updates', {}).get('claude_restart', True):
                            try:
                                sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                                import tool_updates
                                restart = tool_updates.claude_restart(p.get('session_id', ''))
                            except Exception as ex:
                                clog('stop hook: Claude Code update check failed: %s: %s' % (type(ex).__name__, ex))
                        try:
                            subprocess.Popen([sys.executable, os.path.abspath(__file__), 'sendcompact', pane]
                                             + (['', restart] if restart else wait),
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, start_new_session=True)
                            clog('stop hook started the /compact helper for %s' % pane)
                        except Exception as ex:
                            clog('stop hook could not start the /compact helper for %s: %s' % (pane, ex))
                            open(GAVE_UP, 'a').write('%s harness: /compact helper not started (%s)\n' % (
                                datetime.now().isoformat(timespec='seconds'), ex))
                        return 0
                    # Never drop a request silently: say why in the log, on the next prompt, and here.
                    calls = []
                    inspect(transcript, calls)
                    why = ('%d work call(s) newer than %s (newest: %s)' % (unsaved, RESUME_REL, '; '.join(calls[:3]))
                           if pane else 'the request named no tmux pane')
                    clog('stop hook dropped the /compact request for %s: %s' % (pane or '?', why))
                    try:
                        open(GAVE_UP, 'a').write('%s harness: /compact request dropped (%s)\n' % (
                            datetime.now().isoformat(timespec='seconds'), why))
                    except OSError:
                        pass
                    if pane and not p.get('stop_hook_active'):
                        print(json.dumps({'decision': 'block', 'reason':
                              'SELF-COMPACTION NOT STARTED: %s. Append a CP block or amendment line to %s, then run '
                              './hx compact again as the last tool call and end the turn.' % (why, RESUME_REL)}))
                        return 0
                # A Codex limit that resets more than an hour away: compact early instead of waiting in context
                # (once per limit, and only when the window is big enough for a compaction to save anything).
                lw, lw_at = codex_long_wait()
                if lw and ctx >= LONG_WAIT_MIN_TOKENS and not p.get('stop_hook_active'):
                    seen_file = os.path.join(STATE, 'longwait_seen')
                    try:
                        seen = open(seen_file).read().strip()
                    except OSError:
                        seen = ''
                    if seen != str(lw_at):
                        os.makedirs(STATE, exist_ok=True)
                        open(seen_file, 'w').write(str(lw_at) + '\n')
                        print(json.dumps({'decision': 'block', 'reason': lw + ' Context is %s.' % describe(ctx)}))
                        return 0
                # Bug 1.0.69 (owner 2026-11-21: "HG is not compacting...."): over the ceiling with the checkpoint
                # current, the session wrote "safe to /compact" and ended its turn, and nothing compacted it. In
                # tmux, block that stop once per checkpoint and have it run ./hx compact.
                cp = last_cp()[0]
                if (z >= 2 and unsaved == 0 and os.environ.get('TMUX_PANE') and not p.get('stop_hook_active')
                        and cp and open_text(OVER_SEEN) != cp):
                    try:
                        os.makedirs(STATE, exist_ok=True)
                        open(OVER_SEEN, 'w').write(cp + '\n')
                    except OSError:
                        pass
                    clog('stop hook: %s with the checkpoint current and no compaction queued: asked for ./hx compact'
                         % ZONE_NAME[z])
                    print(json.dumps({'decision': 'block', 'reason':
                          'CONTEXT %s: %s, the checkpoint (%s) is current and no compaction is queued. This session '
                          'runs in tmux: run ./hx compact as the last tool call now and end the turn (do not write '
                          '"safe to /compact").' % (ZONE_NAME[z], describe(ctx), cp)}))
                    return 0
                if not z or unsaved == 0 or p.get('stop_hook_active') or p.get('background_tasks'):
                    set_turn('idle')
                    record_state = 'idle'
                    return 0
                print(json.dumps({'decision': 'block', 'reason':
                      'CONTEXT %s: %s, %d work call(s) not in the RESUME file (last: "%s"). Finish a nearly done task '
                      'first (not at hard cap); else append `## CP<n> (<date time>) <state>` to it (changes, unverified, '
                      'next), then %s and stop.' % (ZONE_NAME[z], describe(ctx), unsaved, last_cp()[0], compact_step())}))
                return 0
            finally:
                write_session_record(p, record_state, ctx=ctx)
        if mode == 'precompact':
            # Bug 1.0.34 (owner 2026-11-19: "I think you stalled"): /compact typed at the end of a turn can
            # be dropped like a prompt; this write is how send_compact sees that the compaction started.
            # Only when the compaction goes ahead: a refused manual /compact (exit 2 below) runs no Stop hook,
            # so a "busy" written here would stay and a waiting helper would wait on it for hours.
            # A fresh STATE/idle_compact marker: the idle watchdog typed this /compact, so it is treated like an
            # automatic compaction (never refused, the guard writes the record line), and the marker is used up.
            watchdog = idle_compact_fresh()
            if unsaved == 0 or p.get('trigger') == 'auto' or watchdog:
                set_turn('busy')
                write_session_record(p, 'compacting', ctx)
            if unsaved == 0:
                if watchdog:
                    _remove_quiet(IDLE_COMPACT)
                return 0
            if p.get('trigger') == 'auto' or watchdog:
                # Automatic or idle compaction: nobody is there to checkpoint, so write the record line here.
                calls = []
                inspect(transcript, calls)
                seen = []
                for c in calls:
                    if c not in seen:
                        seen.append(c)
                with open(RESUME, 'a') as f:
                    if watchdog:
                        f.write('- %s idle compaction at %dk (guard-written, idle watchdog): %d work call(s) after "%s"; newest: %s\n' % (
                            datetime.now().strftime('%Y-%m-%d %H:%M'), ctx // 1000, unsaved, last_cp()[0][:60],
                            '; '.join(seen[:8])))
                    else:
                        f.write('- %s auto-compaction at %dk (guard-written): %d work call(s) after "%s"; newest: %s\n' % (
                            datetime.now().strftime('%Y-%m-%d %H:%M'), ctx // 1000, unsaved, last_cp()[0][:60],
                            '; '.join(seen[:8])))
                if watchdog:
                    _remove_quiet(IDLE_COMPACT)
                return 0
            sys.stderr.write('CHECKPOINT GUARD: %d work call(s) are newer than the RESUME file (last: "%s"). '
                             'Type /checkpoint first, then /compact again.\n' % (unsaved, last_cp()[0]))
            return 2
    except Exception:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
