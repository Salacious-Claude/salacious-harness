#!/usr/bin/env python3
"""Heavy-command detection and CPU overload renice for the CPU queue.

heavy() and jobs_over() are pure. overload() is an event function: it is called from hooks,
throttled by a timestamp in state_path, and only lowers the priority of processes (it never
stops or ends one). The real_* readers at the end are the defaults a caller injects.
"""

import ast
import fnmatch
import json
import os
import re
import shlex
import subprocess

MAX_JOBS = 4
OVERLOAD_EVERY_S = 30
OVERLOAD_RATIO = 0.9
OVERLOAD_MIN_PCT = 50.0
OVERLOAD_MAX_TREES = 3
NICE_TARGET = 19
NICE_SKIP = 10

_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_HEREDOC = re.compile(r'(?<!<)<<(?!<)-?\s*([\'"]?)([A-Za-z_]\w*)\1')
_PY = re.compile(r'^(python[\d.]*|pypy3?)$')
_SHELLS = ('bash', 'sh', 'zsh', 'dash')
_KEYWORDS = ('do', 'then', 'else', 'elif', 'if', 'while', 'until', '!', '{', '(')
_CARGO = ('build', 'test', 'bench', 'clippy', 'check', 'run')
_SCRIPT_GLOBS = ('train*', '*_train*', 'finetune*')
_QUEUE_CMDLINE = re.compile(r'(?:^|[\s/])(?:hx|harness\.py)\s+(?:cpu|gpu)\s+run\b')
# Session hosts: a tree never climbs into one, so a shell or session is never reniced.
_HOSTS = ('init', 'systemd', 'sshd', 'login', 'sudo', 'su', 'screen', 'tmux', 'tmux: server',
          'claude', 'dockerd', 'containerd', 'containerd-shim', 'fish') + _SHELLS


def _max_jobs(config):
    try:
        return int((config or {}).get('cpu_max_jobs', MAX_JOBS))
    except (TypeError, ValueError):
        return MAX_JOBS


def _drop_heredocs(text):
    out, end = [], None
    for line in text.split('\n'):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        match = _HEREDOC.search(line)
        if match:
            end = match.group(2)
    return '\n'.join(out)


def _segments(command):
    """Split on ; && || | & and newlines, outside quotes. Redirections like 2>&1 do not split."""
    text = _drop_heredocs(str(command or ''))
    out, buf, quote, i, n = [], [], None, 0, len(text)

    def flush():
        seg = ''.join(buf).strip()
        if seg:
            out.append(seg)
        del buf[:]

    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ''
        if quote:
            buf.append(c)
            if c == '\\' and quote == '"' and nxt:
                buf.append(nxt)
                i += 1
            elif c == quote:
                quote = None
        elif c == '\\' and nxt:
            buf.append(' ' if nxt == '\n' else c + nxt)
            i += 1
        elif c in '\'"':
            quote = c
            buf.append(c)
        elif c in ';\n':
            flush()
        elif c == '|':
            flush()
            if nxt in '|&' and nxt:
                i += 1
        elif c == '&':
            prev = text[i - 1] if i else ''
            if prev in ('<', '>') or nxt == '>':
                buf.append(c)
            else:
                flush()
                if nxt == '&':
                    i += 1
        else:
            buf.append(c)
        i += 1
    flush()
    return out


def _tokens(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _base(token):
    name = os.path.basename(token).lower()
    return name[:-4] if name.endswith('.exe') else name


def _strip(tokens):
    """Drop env assignments, env, sudo, nice, nohup, setsid, timeout N, time and shell keywords."""
    t = list(tokens)
    while t:
        head = t[0]
        if len(head) > 1 and head[0] in '({' and head.lstrip('({'):
            t[0] = head.lstrip('({')
            continue
        name = os.path.basename(head)
        if _ASSIGN.match(head) or head in _KEYWORDS:
            t.pop(0)
        elif name in ('nohup', 'setsid', 'time', 'env', 'sudo'):
            t.pop(0)
            while t and t[0].startswith('-'):
                opt = t.pop(0)
                if name in ('sudo', 'env') and opt in ('-u', '-g', '-C', '-h', '-p', '-U') and t:
                    t.pop(0)
        elif name == 'nice':
            t.pop(0)
            if t and t[0] in ('-n', '--adjustment'):
                del t[:2]
            elif t and re.match(r'^-(n?-?\d+|-adjustment=.*)$', t[0]):
                t.pop(0)
        elif name == 'timeout':
            t.pop(0)
            while t and t[0].startswith('-'):
                opt = t.pop(0)
                if opt in ('-s', '-k', '--signal', '--kill-after') and t:
                    t.pop(0)
            if t:
                t.pop(0)
        else:
            break
    if t and t[-1].endswith(')') and '(' not in t[-1] and t[-1].rstrip(')'):
        t[-1] = t[-1].rstrip(')')
    return t


def _queue_kind(tokens):
    """'run' for ./hx cpu|gpu run and python .../harness.py cpu|gpu run, 'other' for
    ./hx verify and ./hx route, else None."""
    head = os.path.basename(tokens[0])
    rest = None
    if head == 'hx':
        rest = tokens[1:]
        if rest[:1] and rest[0] in ('verify', 'route'):
            return 'other'
    elif _PY.match(head):
        for i in range(1, len(tokens)):
            if not tokens[i].startswith('-'):
                if os.path.basename(tokens[i]) == 'harness.py':
                    rest = tokens[i + 1:]
                break
    if rest and len(rest) >= 2 and rest[0] in ('cpu', 'gpu') and rest[1] == 'run':
        return 'run'
    return None


def _inner(tokens):
    """The command a ./hx cpu|gpu run wrapper carries."""
    at = tokens.index('run') + 1
    rest = tokens[at:]
    return rest[rest.index('--') + 1:] if '--' in rest else rest


def _walk(command, depth=0, queued=False):
    """Yield (tokens, queued) per command: queued is True inside a queue wrapper segment."""
    for segment in _segments(command):
        tokens = _strip(_tokens(segment))
        if not tokens:
            continue
        inside = queued
        kind = _queue_kind(tokens)
        if kind:
            inside = True
            if kind == 'run':
                tokens = _strip(_inner(tokens))
            if not tokens:
                continue
        if os.path.basename(tokens[0]) in _SHELLS and depth < 3:
            script = None
            for i in range(1, len(tokens) - 1):
                if re.match(r'^-[a-zA-Z]*c$', tokens[i]):
                    script = tokens[i + 1]
                    break
            if script is not None:
                for item in _walk(script, depth + 1, inside):
                    yield item
                continue
        yield tokens, inside


def _pytest_args(tokens):
    head = _base(tokens[0])
    if head in ('pytest', 'py.test'):
        return tokens[1:]
    if _PY.match(head):
        for i in range(1, len(tokens) - 1):
            if tokens[i] == '-m':
                return tokens[i + 2:] if tokens[i + 1] == 'pytest' else None
            if not tokens[i].startswith('-'):
                return None
    return None


def _flags(tokens, pytest):
    """Explicit job-count flags as (text, value or None, kind)."""
    out = []
    for i, tok in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ''
        if tok == '--jobs':
            if nxt.isdigit():
                out.append(('--jobs %s' % nxt, int(nxt), 'jobs'))
        elif re.match(r'^--jobs=\d+$', tok):
            out.append((tok, int(tok[7:]), 'jobs'))
        elif tok == '-j':
            out.append(('-j %s' % nxt, int(nxt), 'jobs') if nxt.isdigit() else ('-j', None, 'jobs'))
        elif re.match(r'^-j\d+$', tok):
            out.append((tok, int(tok[2:]), 'jobs'))
        elif pytest and tok in ('-n', '--numprocesses'):
            if nxt.isdigit() or nxt in ('auto', 'logical'):
                out.append(('-n %s' % nxt, int(nxt) if nxt.isdigit() else None, 'xdist'))
        elif pytest:
            match = re.match(r'^(?:-n|--numprocesses=)(\d+|auto|logical)$', tok)
            if match:
                value = match.group(1)
                out.append((tok, int(value) if value.isdigit() else None, 'xdist'))
    return out


def _script(tokens):
    """Basename of the script a command runs, or None."""
    head = _base(tokens[0])
    if not (_PY.match(head) or head in _SHELLS):
        return os.path.basename(tokens[0])
    i = 1
    while i < len(tokens):
        arg = tokens[i]
        if _PY.match(head) and arg == '-m':
            return tokens[i + 1].split('.')[-1] if i + 1 < len(tokens) else None
        if arg in ('-c', '-'):
            return None
        if _PY.match(head) and arg in ('-W', '-X'):
            i += 2
            continue
        if not arg.startswith('-'):
            return os.path.basename(arg)
        i += 1
    return None


def _pattern(tokens, config):
    """Name of the heavy pattern this command matches, or None."""
    head = _base(tokens[0])
    arg1 = tokens[1] if len(tokens) > 1 else ''
    arg2 = tokens[2] if len(tokens) > 2 else ''
    pytest = _pytest_args(tokens)
    for text, value, kind in _flags(tokens, pytest is not None):
        if kind == 'xdist':
            return 'pytest xdist %s' % text
        if value is None or value >= 2:
            return 'parallel jobs %s' % text
    if head in ('torchrun', 'mpirun') or (head == 'accelerate' and arg1 == 'launch'):
        return 'multiprocessing launcher %s' % (head if head != 'accelerate' else 'accelerate launch')
    if head == 'cargo':
        sub = next((a for a in tokens[1:] if not a.startswith(('-', '+'))), '')
        if sub in _CARGO and '--release' in tokens:
            return 'cargo %s --release' % sub
    if head in ('make', 'ninja', 'msbuild'):
        return head
    if head == 'cmake' and '--build' in tokens:
        return 'cmake --build'
    if head == 'dotnet' and arg1 in ('build', 'test'):
        return 'dotnet %s' % arg1
    if head in ('npm', 'pnpm', 'yarn') and arg1 == 'run' and arg2 in ('build', 'test'):
        return '%s run %s' % (head, arg2)
    if head == 'npm' and arg1 == 'test':
        return 'npm test'
    if head.startswith('godot'):
        if any(t.startswith('--export') for t in tokens[1:]):
            return 'godot --export'
        if '--headless' in tokens and any(t in ('-s', '--script') or t.endswith('.gd') for t in tokens[1:]):
            return 'godot --headless with a script'
    if pytest is not None and not any(
            not a.startswith('-') and (a.endswith('.py') or '::' in a) for a in pytest):
        return 'pytest with no single file or node'
    script = _script(tokens)
    if script:
        for glob in _SCRIPT_GLOBS:
            if fnmatch.fnmatchcase(script, glob):
                return 'script %s (%s)' % (script, glob)
        if script == 'reference.py' and ('--multi' in tokens or '--full' in tokens):
            return 'reference.py with --multi or --full'
    extra = (config or {}).get('cpu_heavy_patterns') or []
    if isinstance(extra, str):
        extra = [extra]
    text = ' '.join(tokens)
    for regex in extra:
        try:
            if re.search(regex, text):
                return 'cpu_heavy_patterns %s' % regex
        except (re.error, TypeError):
            continue
    return None


_SPAWN = re.compile(r'^(?:subprocess\.\w+|os\.(?:system|popen|exec\w*|spawn\w*|posix_spawn\w*)|pty\.spawn|'
                    r'asyncio\.create_subprocess_\w+)$')


def _dotted(node, names):
    """'subprocess.run' for a call target, with import aliases resolved; '' for anything else."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ''
    return '.'.join([names.get(node.id, node.id)] + parts[::-1])


def commands(code, language):
    """The shell text a ctx_execute call runs. Shell code is itself. Python code is only what it hands to a
    process call: a string literal in an `if` is no command. A call with a computed argument makes every
    string literal a candidate. Anything else, or Python that does not parse, is read whole."""
    if str(language or '').lower() not in ('python', 'python3', 'py'):
        return code
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return code
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update({a.asname: a.name for a in node.names if a.asname})
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.update({a.asname or a.name: node.module + '.' + a.name for a in node.names})
    out, computed = [], False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _SPAWN.match(_dotted(node.func, names)):
            continue
        args = node.args[:1] if _dotted(node.func, names).startswith('subprocess.') else node.args
        for arg in args or [k.value for k in node.keywords if k.arg == 'args']:
            items = arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
            words = [i.value for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str)]
            if len(words) < len(items):
                computed = True
            if words:
                out.append(shlex.join(words) if isinstance(arg, (ast.List, ast.Tuple)) else words[0])
    if computed:
        out += [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return '\n'.join(out)


def heavy(command, config=None, env=None):
    """None, or the reason this shell command is a heavy CPU job outside the queue."""
    env = os.environ if env is None else env
    if env.get('HX_CPU_SLOT') or env.get('HX_GPU_LEASE'):
        return None
    for tokens, queued in _walk(command):
        if queued:
            continue
        name = _pattern(tokens, config)
        if name:
            return ('%s in `%s`. Heavy CPU job outside the queue (the CPU queue is '
                    'enforced). Rerun it as ./hx cpu run --eta T -- <command> (or ./hx gpu run for a '
                    'GPU job); keep --jobs at or under cpu_max_jobs (%d).'
                    % (name, ' '.join(tokens)[:120], _max_jobs(config)))
    return None


def jobs_over(command, config=None):
    """None, or the reason an explicit --jobs/-j/-n value exceeds cpu_max_jobs (wrapped or not)."""
    limit = _max_jobs(config)
    for tokens, _queued in _walk(command):
        for text, value, _kind in _flags(tokens, _pytest_args(tokens) is not None):
            if value is not None and value > limit:
                return ('%s in `%s` exceeds cpu_max_jobs: %d > %d. Keep --jobs at or under '
                        'cpu_max_jobs (%d).' % (text, ' '.join(tokens)[:120], value, limit, limit))
    return None


# ---- overload event ----

def _cmdline(proc):
    cmd = proc.get('cmdline') or ''
    if isinstance(cmd, (list, tuple)):
        cmd = ' '.join(str(c) for c in cmd)
    return str(cmd)


def _marked(proc):
    """True for a ./hx cpu|gpu run wrapper and for a process started inside a slot or lease."""
    env = proc.get('environ') or ''
    if isinstance(env, dict):
        if 'HX_CPU_SLOT' in env or 'HX_GPU_LEASE' in env:
            return True
    else:
        if isinstance(env, bytes):
            env = env.decode('utf-8', 'replace')
        if re.search(r'(?:^|\x00|\n)(?:HX_CPU_SLOT|HX_GPU_LEASE)=', str(env)):
            return True
    return bool(_QUEUE_CMDLINE.search(_cmdline(proc)))


def _host(proc):
    head = _cmdline(proc).split(' ')[0].lstrip('-')
    return os.path.basename(head) in _HOSTS


def _number(config, key, default):
    try:
        return float((config or {}).get(key, default))
    except (TypeError, ValueError):
        return float(default)


def _throttled(state_path, now, every):
    try:
        with open(state_path, encoding='utf-8') as fh:
            last = float(json.load(fh).get('last_check', 0))
    except (OSError, ValueError, TypeError, AttributeError):
        last = 0.0
    if 0 <= now - last < every:
        return True
    try:
        os.makedirs(os.path.dirname(str(state_path)) or '.', exist_ok=True)
        tmp = '%s.tmp' % state_path
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump({'last_check': now}, fh)
        os.replace(tmp, state_path)
    except OSError:
        pass
    return False


def overload(read_load, cpu_count, list_procs, renice, clock, state_path, config=None,
             ionice=None, self_pid=None):
    """Event check: when the 1-minute load is at or over cpu_count * cpu_overload_ratio, renice the
    busiest process trees that run outside the queue to 19 (plus ionice idle).

    list_procs() gives dicts with pid, ppid, cpu (percent), nice, cmdline and environ.
    Returns [(pid, cmdline head, cpu%)] per tree changed, [] when throttled or not overloaded.
    """
    now = float(clock())
    if _throttled(state_path, now, _number(config, 'cpu_overload_every_s', OVERLOAD_EVERY_S)):
        return []
    load = read_load()
    if isinstance(load, (list, tuple)):
        load = load[0]
    cpus = cpu_count() if callable(cpu_count) else cpu_count
    if float(load) < float(cpus or 1) * _number(config, 'cpu_overload_ratio', OVERLOAD_RATIO):
        return []
    procs = {int(p['pid']): p for p in list_procs()}
    parent = {pid: int(p.get('ppid') or 0) for pid, p in procs.items()}

    def chain(pid):
        seen = []
        while pid in procs and pid not in seen:
            seen.append(pid)
            pid = parent[pid]
        return seen

    wrapped = {pid for pid in procs if any(_marked(procs[a]) for a in chain(pid))}
    protected = set(chain(int(self_pid))) if self_pid else set()

    def fixed(pid):
        return pid <= 1 or pid in protected or _host(procs[pid])

    def root_of(pid):
        root = pid
        for up in chain(pid)[1:]:
            if fixed(up):
                break
            root = up
        return root

    trees = {}
    for pid in sorted(procs):
        if pid in wrapped or fixed(pid):
            continue
        tree = trees.setdefault(root_of(pid), {'cpu': 0.0, 'pids': []})
        tree['cpu'] += float(procs[pid].get('cpu') or 0)
        tree['pids'].append(pid)
    least = _number(config, 'cpu_overload_min_pct', OVERLOAD_MIN_PCT)
    ranked = sorted(((t['cpu'], root, t['pids']) for root, t in trees.items()
                     if t['cpu'] >= least
                     and any(int(procs[p].get('nice') or 0) < NICE_SKIP for p in t['pids'])),
                    key=lambda item: (-item[0], item[1]))
    changed = []
    for cpu, root, pids in ranked[:int(_number(config, 'cpu_overload_max_trees', OVERLOAD_MAX_TREES))]:
        done = 0
        for pid in pids:
            if int(procs[pid].get('nice') or 0) >= NICE_SKIP:
                continue
            try:
                renice(pid, NICE_TARGET)
                done += 1
            except Exception:
                continue
            if ionice is not None:
                try:
                    ionice(pid)
                except Exception:
                    pass
        if done:
            changed.append((root, _cmdline(procs[root])[:80], round(cpu, 1)))
    return changed


# ---- real readers and actions, injected by the caller ----

def real_load():
    return os.getloadavg()[0]


def real_list_procs(run=subprocess.run):
    out = run(['ps', '-eo', 'pid=,ppid=,ni=,pcpu=,args='], capture_output=True, text=True, timeout=5)
    procs = []
    for line in (out.stdout or '').splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        try:
            with open('/proc/%s/environ' % parts[0], 'rb') as fh:
                environ = fh.read()
        except OSError:
            environ = b''
        try:
            nice = int(parts[2])
        except ValueError:
            nice = 0
        try:
            cpu = float(parts[3])
        except ValueError:
            cpu = 0.0
        procs.append({'pid': int(parts[0]), 'ppid': int(parts[1]), 'nice': nice, 'cpu': cpu,
                      'cmdline': parts[4] if len(parts) > 4 else '', 'environ': environ})
    return procs


def real_renice(pid, value=NICE_TARGET):
    os.setpriority(os.PRIO_PROCESS, int(pid), int(value))


def real_ionice(pid, run=subprocess.run):
    run(['ionice', '-c', '3', '-p', str(int(pid))], capture_output=True, timeout=5)
