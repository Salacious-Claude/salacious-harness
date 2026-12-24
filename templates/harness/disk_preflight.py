#!/usr/bin/env python3
"""Bulk-write pre-flight: find a bulk copy, extract or download in a command, size it and ask the
disk ledger for a claim before it runs. Pure: statvfs, the subprocess runner, the mount table and
stat are injected. Event-based only (called from the PreToolUse hook and the cpu/gpu run wrappers)."""

import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time

GIB = 1024 ** 3
DEFAULTS = {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_bulk_min_gib': 1,
            'disk_unknown_dl_gib': 150, 'disk_unknown_claim_gib': 20}
MARKER = 'disk_allow_copy.json'
ALLOW_DEFAULT_MIN = 10
ALLOW_MAX_MIN = 60
SCRIPT_MAX = 64 * 1024
DU_TIMEOUT = 10

# Cheap prefilter: a command with none of these words costs no parse and no subprocess.
_PREFILTER = re.compile(r"(?:^|[\s;&|(`'\"/=])(?:rsync|cp|mv|tar|unzip|7z[ar]?|dd|wget|curl|hf|huggingface-cli|"
                        r"bash|sh|hx)(?=$|[\s;&|)`'\"])")
_VAR = re.compile(r'\$\{(\w+)(?::-([^}]*))?\}|\$(\w+)')
_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_SEPARATORS = re.compile(r'^[;&|()]+$')
_SKIP_FS = {'tmpfs', 'ramfs', 'devtmpfs', 'proc', 'sysfs', 'nfs', 'nfs4', 'cifs', 'smb3', 'smbfs',
            'sshfs', 'fuse.sshfs', 'afs', 'ceph', 'glusterfs', 'lustre', 'davfs'}
_HX_VALUE_OPTS = ('--vram', '--eta')
_RSYNC_VALUE_OPTS = {'-e', '-f', '-T', '-B', '-M', '--rsh', '--exclude', '--include', '--files-from',
                     '--exclude-from', '--include-from', '--bwlimit', '--partial-dir', '--temp-dir',
                     '--log-file', '--chown', '--chmod', '--filter', '--link-dest', '--compare-dest',
                     '--copy-dest', '--backup-dir', '--suffix', '--max-size', '--min-size', '--timeout',
                     '--port', '--info', '--debug', '--out-format', '--password-file', '--block-size',
                     '--rsync-path', '--remote-option'}
_DD_UNITS = {'': 1, 'c': 1, 'w': 2, 'b': 512, 'k': 1024, 'kb': 1000, 'm': 1024 ** 2, 'mb': 1000 ** 2,
             'g': 1024 ** 3, 'gb': 1000 ** 3, 't': 1024 ** 4, 'tb': 1000 ** 4}


def _sha(text):
    """Same hash as disk_ledger.cmd_sha, so inner_sha matches the wrapper's own command hash."""
    return hashlib.sha256(str(text).encode('utf-8', 'replace')).hexdigest()[:16]


def _mounts():
    """[(mount point, fstype)] from /proc/self/mountinfo."""
    found = []
    try:
        with open('/proc/self/mountinfo', encoding='utf-8', errors='replace') as source:
            for line in source:
                left, _, right = line.partition(' - ')
                fields = left.split()
                if len(fields) >= 5 and right.split():
                    point = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4])
                    found.append((point, right.split()[0]))
    except OSError:
        pass
    return found


def _copy_gib(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < float('inf') else None


def _commands(text):
    """Split a shell command text into simple commands (token lists)."""
    text = re.sub(r'(?m)(?:^|(?<=\s))#.*$', '', text.replace('\\\n', ' ')).replace('\n', ' ; ')
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=';&|()')
        lexer.whitespace_split = True
        lexer.commenters = ''
        tokens = list(lexer)
    except ValueError:
        tokens = text.split()
    current = []
    for token in tokens:
        if _SEPARATORS.match(token):
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


class _Scan:
    """One assess call: the first bulk command found, with what was unwrapped on the way."""

    def __init__(self, cwd, env, stat):
        self.cwd, self.env, self.stat = cwd, env, stat
        self.script_read = False
        self.vars = {}      # NAME -> value from literal NAME=value lines seen so far (static, best effort)

    def expand(self, text):
        """Replace $NAME, ${NAME} and ${NAME:-default} with a value assigned earlier in the scanned text; a name
        with no known value stays as written. Never runs anything."""
        def sub(m):
            name = m.group(1) or m.group(3)
            if name in self.vars:
                return self.vars[name]
            return m.group(2) if m.group(2) is not None and m.group(1) else m.group(0)
        for _ in range(4):
            new = _VAR.sub(sub, text)
            if new == text:
                break
            text = new
        return text

    _SELF_DIR = re.compile(r'\$\(\s*cd\s+"?\$\(\s*dirname\s+"?(?:\$\{BASH_SOURCE(?:\[0\])?\}|\$0|\$\{0\})"?\s*\)"?\s*&&\s*pwd(?:\s+-P)?\s*\)')
    _CDPWD = re.compile(r'^\$\(\s*cd\s+(.+?)\s*&&\s*pwd(?:\s+-P)?\s*\)$')

    def static_dir(self, value):
        """The directory a `$(cd DIR && pwd)` assignment names when DIR expands to an absolute path from known
        variables (the scanned script's own directory is substituted in script()); else None. Never runs anything."""
        match = self._CDPWD.match(value.strip().replace('"', '').replace("'", ''))
        if not match:
            return None
        inner = self.expand(match[1].strip())
        if '$' in inner or '`' in inner or not inner.startswith('/'):
            return None
        return os.path.realpath(inner)

    def path(self, text):
        return os.path.realpath(os.path.join(self.cwd, os.path.expanduser(text)))

    def text(self, text, ctx):
        for tokens in _commands(text):
            yield from self.argv(tokens, ctx)

    def argv(self, tokens, ctx):
        """Yield (bulk, ctx) for each bulk command reachable from this simple command."""
        tokens = [t for t in tokens if not re.match(r'^\d*[<>]', t)]
        ctx = dict(ctx)
        while tokens:
            while tokens and _ASSIGN.match(tokens[0]):
                name, _, value = tokens.pop(0).partition('=')
                if name == 'HX_COPY_GIB':
                    ctx['copy_gib'] = value
                if '$(' not in value and '`' not in value:
                    self.vars[name] = self.expand(value)
                else:
                    known = self.static_dir(value)
                    if known:
                        self.vars[name] = known
            if not tokens:
                return
            tokens = [self.expand(t) for t in tokens]
            ctx.setdefault('inner', list(tokens))
            name = os.path.basename(tokens[0])
            rest = tokens[1:]
            if name == 'env':
                while rest and rest[0].startswith('-') and rest[0] != '--':
                    rest = rest[2:] if rest[0] in ('-u', '-C', '--unset', '--chdir') else rest[1:]
                tokens = rest[1:] if rest[:1] == ['--'] else rest
            elif name in ('nohup', 'time', 'nice'):
                while rest and rest[0].startswith('-'):
                    rest = rest[2:] if name == 'nice' and rest[0] in ('-n', '--adjustment') else rest[1:]
                tokens = rest
            elif name in ('hx', 'hg') and rest[:1] in (['cpu'], ['gpu']) and rest[1:2] == ['run']:
                rest = rest[2:]
                while rest and rest[0].startswith('-') and rest[0] != '--':
                    rest = rest[2:] if rest[0] in _HX_VALUE_OPTS else rest[1:]
                tokens = rest[1:] if rest[:1] == ['--'] else rest
                ctx['wrapped'] = True
                ctx['inner'] = list(tokens)
            elif name in ('bash', 'sh'):
                while rest and rest[0].startswith('-') and rest[0] != '--':
                    if not rest[0].startswith('--') and 'c' in rest[0]:
                        if len(rest) > 1:
                            yield from self.text(rest[1], ctx)
                        return
                    rest = rest[2:] if rest[0] in ('-o', '-O', '--rcfile', '--init-file') else rest[1:]
                rest = rest[1:] if rest[:1] == ['--'] else rest
                if rest:
                    yield from self.script(rest[0], ctx)
                return
            else:
                bulk = _bulk(name, rest, self)
                if bulk:
                    yield dict(bulk, tool=name), ctx
                elif bulk is None and (name.endswith('.sh') or (ctx.get('wrapped') and '/' in tokens[0])):
                    yield from self.script(tokens[0], ctx)
                return

    def script(self, name, ctx):
        """Read one script file of at most 64 KB (the first one only) and scan its commands."""
        if self.script_read:
            return
        path = os.path.join(self.cwd, os.path.expanduser(name))
        try:
            if not os.path.isfile(path) or os.path.getsize(path) > SCRIPT_MAX:
                return
            with open(path, 'rb') as source:
                data = source.read(SCRIPT_MAX + 1)
        except OSError:
            return
        if len(data) > SCRIPT_MAX or b'\0' in data:
            return
        self.script_read = True
        text = self._SELF_DIR.sub(lambda m: '"' + os.path.dirname(os.path.realpath(path)) + '"', data.decode('utf-8', 'replace'))
        yield from self.text(text, ctx)


def _positional(args, value_opts=()):
    """Arguments that are not options (an option in value_opts also eats the next argument)."""
    found, index = [], 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            return found + args[index + 1:]
        if arg in value_opts:
            index += 1
        elif not arg.startswith('-') or arg == '-':
            found.append(arg)
        index += 1
    return found


def _option(args, short, long_name):
    """Value of -x VALUE, -xVALUE, --name VALUE or --name=VALUE; None when absent."""
    for index, arg in enumerate(args):
        if arg in (short, long_name):
            return args[index + 1] if index + 1 < len(args) else None
        if long_name and arg.startswith(long_name + '='):
            return arg[len(long_name) + 1:]
        if short and arg.startswith(short) and not arg.startswith('--') and len(arg) > len(short):
            return arg[len(short):]
    return None


def _short_flags(args):
    return ''.join(arg[1:] for arg in args if re.match(r'^-[A-Za-z]', arg))


def _remote(arg):
    return bool(re.match(r'^[^/]+:', arg)) or '://' in arg


def _dd_number(text):
    match = re.fullmatch(r'(\d+)([A-Za-z]*)', text or '')
    unit = _DD_UNITS.get(match[2].lower().replace('ib', '')) if match else None
    return int(match[1]) * unit if unit else None


def _copy(kind, args, scan, value_opts=('-t', '--target-directory', '-S', '--suffix')):
    target = _option(args, '-t', '--target-directory')
    names = _positional(args, value_opts)
    if target is None:
        if len(names) < 2:
            return False
        target, names = names[-1], names[:-1]
    if not names:
        return False
    return dict(kind=kind, dest=target, sources=names)


def _bulk(name, args, scan):
    """A bulk command as dict(kind, dest (as written, None = cwd), sources or None, size or None);
    False when it is this tool but not a bulk write; None when it is not a bulk tool at all."""
    if name == 'rsync':
        names = _positional(args, _RSYNC_VALUE_OPTS)
        if len(names) < 2 or _remote(names[-1]):
            return False
        sources = None if any(_remote(n) for n in names[:-1]) else names[:-1]
        return dict(kind='rsync', dest=names[-1], sources=sources)
    if name == 'cp':
        flags = _short_flags(args)
        if not (set('rRa') & set(flags) or {'--recursive', '--archive'} & set(args)):
            return False
        return _copy('cp -r', args, scan)
    if name == 'mv':
        found = _copy('mv', args, scan)
        if not found:
            return False
        target, device = scan.path(found['dest']), None
        while device is None:
            try:
                device = scan.stat(target).st_dev
            except OSError:
                if os.path.dirname(target) == target:
                    return False
                target = os.path.dirname(target)  # a new name: its parent directory decides
        crossing = []
        for source in found['sources']:
            try:
                if scan.stat(scan.path(source)).st_dev != device:
                    crossing.append(source)
            except OSError:
                continue
        return dict(found, sources=crossing) if crossing else False  # same st_dev: a rename, not bulk
    if name == 'tar':
        first = args[0] if args and not args[0].startswith('-') else ''
        if 'x' not in first + _short_flags(args) and not {'--extract', '--get'} & set(args):
            return False
        archive = _option(args, None, '--file')
        for index, arg in enumerate(args):
            cluster = arg if index == 0 and first else arg[1:] if re.match(r'^-[A-Za-z]', arg) else ''
            if archive is None and cluster.endswith('f') and index + 1 < len(args):
                archive = args[index + 1]
        dest = _option(args, '-C', '--directory')
        return dict(kind='tar x', dest=dest, sources=[archive] if archive and archive != '-' else None,
                    hint=archive)
    if name == 'unzip':
        names = _positional(args, ('-d', '-x', '-P'))
        if not names or set('lptvzZ') & set(_short_flags(args)):
            return False
        return dict(kind='unzip', dest=_option(args, '-d', None), sources=names[:1], hint=names[0])
    if name in ('7z', '7za', '7zr'):
        if args[:1] not in (['x'], ['e']):
            return False
        names = _positional(args[1:])
        dest = next((a[2:] for a in args if a.startswith('-o') and len(a) > 2), None)
        return dict(kind='7z x', dest=dest, sources=names[:1] or None, hint=names[0] if names else None)
    if name == 'dd':
        fields = dict(arg.split('=', 1) for arg in args if '=' in arg)
        target = fields.get('of')
        if not target or target.startswith('/dev/'):
            return False
        size = None
        if 'count' in fields:
            count, block = _dd_number(fields['count']), _dd_number(fields.get('bs') or fields.get('obs') or '512')
            size = count * block if count is not None and block is not None else None
        source = fields.get('if')
        usable = bool(source) and not source.startswith('/dev/')
        return dict(kind='dd', dest='of=' + target, path=target, size=size,
                    sources=[source] if usable and size is None else None)
    if name == 'wget':
        target = _option(args, '-O', '--output-document')
        if target in ('-', '/dev/null') or '--spider' in args:
            return False
        if target is None:
            target = _option(args, '-P', '--directory-prefix')
        names = _positional(args, ('-O', '-P', '-o', '-a', '-i', '-t', '-T', '-w', '-U', '-e', '-Q'))
        return dict(kind='wget', dest=target, sources=None, hint=names[-1] if names else None)
    if name == 'curl':
        target, remote_name = _option(args, None, '--output'), '--remote-name' in args
        for index, arg in enumerate(args):
            if re.match(r'^-[A-Za-z]', arg):
                remote_name = remote_name or 'O' in arg[1:]
                if 'o' in arg[1:] and target is None:
                    tail = arg[arg.index('o') + 1:]
                    target = tail or (args[index + 1] if index + 1 < len(args) else None)
        if target in ('-', '/dev/null') or (target is None and not remote_name):
            return False
        directory = _option(args, None, '--output-dir')
        if directory and target and not os.path.isabs(target):
            return dict(kind='curl', dest=target, path=os.path.join(directory, target), sources=None)
        if target is None:
            urls = [a for a in args if '://' in a]
            return dict(kind='curl', dest=directory, sources=None, hint=urls[-1] if urls else None)
        return dict(kind='curl', dest=target, sources=None)
    if name in ('hf', 'huggingface-cli'):
        if args[:1] != ['download']:
            return False
        target = _option(args, None, '--local-dir') or _option(args, None, '--cache-dir')
        names = _positional(args[1:], ('--local-dir', '--cache-dir', '--revision', '--repo-type', '--token',
                                       '--include', '--exclude', '--max-workers'))
        env = scan.env
        cache = env.get('HF_HUB_CACHE') or os.path.join(
            env.get('HF_HOME') or os.path.join(env.get('HOME') or '~', '.cache', 'huggingface'), 'hub')
        return dict(kind='hf download', dest=target, path=target or cache, sources=None,
                    hint=names[0] if names else None)
    return None


def _locate(path, env, host_mount, mounts):
    """(drive, via) of a destination path, or None when its filesystem is not checked."""
    point, fstype = '', None
    for mount, kind in mounts:
        base = mount.rstrip('/')
        if (path == mount or path.startswith(base + '/')) and len(mount) >= len(point):
            point, fstype = mount, kind
    if fstype is None or fstype in _SKIP_FS:
        return None
    mnt = os.path.dirname(host_mount.rstrip('/')) if host_mount else '/mnt'
    if re.fullmatch(re.escape(mnt.rstrip('/')) + r'/[A-Za-z]', point.rstrip('/')):
        return point.rstrip('/'), 'ntfs'
    if fstype != 'ext4':
        return None
    if env.get('WSL_DISTRO_NAME'):
        return (host_mount or '/'), 'wsl'
    return '/', None


def _du(sources, cwd, run):
    """Apparent size in bytes of the sources, or None when du timed out or failed."""
    paths = []
    for source in sources:
        full = os.path.join(cwd, os.path.expanduser(source))
        paths += (glob.glob(full) or [full]) if re.search(r'[*?\[]', source) else [full]
    try:
        result = run(['du', '-s', '--apparent-size', '-B1', '--'] + paths, capture_output=True,
                     text=True, timeout=DU_TIMEOUT, cwd=cwd)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if result.returncode != 0:
        return None
    try:
        sizes = [int(line.split()[0]) for line in result.stdout.splitlines() if line.strip()]
    except (ValueError, IndexError):
        return None
    return sum(sizes) if len(sizes) >= len(paths) else None


def assess(command_or_argv, cwd, env, config, statvfs=os.statvfs, run=subprocess.run, host_mount=None, *,
           mounts=_mounts, stat=os.stat):
    """The first checked bulk write in a command text or argv: dict(kind, destination, drive, via,
    size (bytes, None when unknown), bytes (same), inner_sha, wrapped, needle, declared), or None
    when the command is not bulk or its destination filesystem is not checked."""
    env = env if env is not None else {}
    cwd = str(cwd or os.getcwd())
    is_text = isinstance(command_or_argv, str)
    text = command_or_argv if is_text else ' '.join(str(part) for part in command_or_argv)
    if not _PREFILTER.search(text):
        return None
    scan = _Scan(cwd, env, stat)
    hits = scan.text(text, {}) if is_text else scan.argv([str(part) for part in command_or_argv], {})
    table = None
    for bulk, ctx in hits:
        destination = scan.path(bulk.get('path') or bulk.get('dest') or '.')
        if table is None:
            table = list(mounts())
        place = _locate(destination, env, host_mount, table)
        if place is None:
            continue
        size = bulk.get('size')
        if size is None and bulk.get('sources'):
            size = _du(bulk['sources'], cwd, run)
        declared = _copy_gib(ctx.get('copy_gib', env.get('HX_COPY_GIB'))) if size is None else None
        if declared is not None:
            size = int(declared * GIB)
        written = bulk.get('dest') or bulk.get('hint')
        return dict(kind=bulk['kind'], destination=destination, drive=place[0], via=place[1], size=size,
                    bytes=size, inner_sha=_sha(shlex.join(ctx.get('inner') or [])),
                    wrapped=bool(ctx.get('wrapped')), needle=[part for part in (bulk['tool'], written) if part],
                    declared=declared is not None)
    return None


# ---- owner marker ---------------------------------------------------------------------------------

def allow_copy(state_dir, minutes=ALLOW_DEFAULT_MIN, now=None):
    """Owner only (`./hx disk allow-copy [--min N]`): write the single-use marker. Returns it."""
    now = time.time() if now is None else now
    minutes = max(1, min(int(ALLOW_DEFAULT_MIN if minutes is None else minutes), ALLOW_MAX_MIN))
    record = {'created_at': now, 'minutes': minutes, 'until': now + minutes * 60}
    os.makedirs(state_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.disk_allow_copy.', dir=state_dir)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(record, out)
        os.replace(tmp, os.path.join(state_dir, MARKER))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return record


def consume(state_dir, now=None):
    """Use up the owner marker. True only when a marker that has not expired was there; the file is
    removed either way, so one marker lets exactly one refused command through."""
    now = time.time() if now is None else now
    path = os.path.join(str(state_dir), MARKER)
    try:
        with open(path, encoding='utf-8') as source:
            record = json.load(source)
    except (OSError, ValueError):
        record = None
    try:
        os.unlink(path)
    except OSError:
        return False
    until = record.get('until') if isinstance(record, dict) else None
    return isinstance(until, (int, float)) and not isinstance(until, bool) and now <= until


# ---- the check ------------------------------------------------------------------------------------

def _g(value):
    return f'{value / GIB:.1f}'


def _refusal(found, size, free, claimed, warn, free_after, need, extra=''):
    amount = 'unknown size' if size is None else f'{_g(size)} GiB'
    ways = [f'free {_g(max(need, 0))} GiB on {found["drive"]}', 'write to another drive']
    if size is None:
        ways.append('declare the size with an env prefix HX_COPY_GIB=<n> (GiB) for unknown size')
    ways.append('the owner types `! ./hx disk allow-copy`')
    return (f'DISK PRE-FLIGHT: {found["kind"]} of {amount} to {found["destination"]} refused. '
            f'Drive {found["drive"]}: free {_g(free)} GiB, other live claims {_g(claimed)} GiB, '
            f'warn level {_g(warn)} GiB, free after {_g(free_after)} GiB.{extra} '
            'To pass: ' + '; or '.join(ways) + '.')


def refusal_text(found, refusal):
    """The numbers text for a ledger refusal dict (also used by the cpu/gpu run wrappers)."""
    need = refusal['size'] + refusal['warn'] + refusal['claimed'] - refusal['free']
    extra = ''
    if refusal.get('reason') == 'ext4':
        need = refusal['size'] + refusal['trip'] + refusal['ext4_claimed'] - refusal['ext4_free']
        extra = (f' WSL ext4 /: free {_g(refusal["ext4_free"])} GiB, other live WSL claims '
                 f'{_g(refusal["ext4_claimed"])} GiB, trip level {_g(refusal["trip"])} GiB.')
    return _refusal(found, refusal['size'], refusal['free'], refusal['claimed'], refusal['warn'],
                    refusal['free_after'], need, extra)


def check(payload_command, cwd, env, config, statvfs, run, host_mount, ledger, state_dir, *,
          project=None, session_id=None, tool_use_id=None, now=None, mounts=_mounts, stat=os.stat):
    """Pre-flight one command. Returns (deny_reason or None, claim or None)."""
    config = {**DEFAULTS, **(config or {})}
    found = assess(payload_command, cwd, env, config, statvfs, run, host_mount, mounts=mounts, stat=stat)
    if not found:
        return None, None
    project = str(project if project is not None else cwd)

    def claim(size, forced=False):
        return ledger.claim(found['drive'], size, project, payload_command, via=found['via'],
                            inner_sha=found['inner_sha'], wrapped=found['wrapped'], forced=forced,
                            session_id=session_id, tool_use_id=tool_use_id, needle=found['needle'])

    size = found['size']
    if size is None:
        size = int(float(config['disk_unknown_claim_gib']) * GIB)
        disk = statvfs(found['drive'])
        free = disk.f_bavail * disk.f_frsize
        claimed = ledger.claimed(found['drive'])
        floor = int(float(config['disk_unknown_dl_gib']) * GIB)
        if free - claimed < floor:
            if consume(state_dir, now):
                return None, claim(size, forced=True)
            warn = int(float(config['disk_warn_gib']) * GIB)
            return _refusal(found, None, free, claimed, warn, free - claimed - size,
                            floor + claimed - free,
                            f' An unknown size needs {_g(floor)} GiB free after claims.'), None
    result = claim(size)
    if not (result and result.get('refused')):
        return None, result
    if consume(state_dir, now):
        return None, claim(size, forced=True)
    return refusal_text(found, result), None


# ---- model-side detectors (PreToolUse) ------------------------------------------------------------

_OWNER = re.compile(r"(?:^|[\s/;&|(`])(?:hx|hg|harness\.py)\s+disk\s+(?:allow-copy|cap\s+(?:on|off))\b")
_STATE_NAME = r'(?:disk_allow_copy\.json|harness-disk)(?![\w-])'
_MUTATION = re.compile(r'\b(?:rm|mv|cp|tee|touch|truncate|ln|dd|shred|unlink|remove|rename|replace|rmtree|'
                       r'rmdir|write_text|write_bytes|install|rsync)\b|\b(?:sed|perl|awk)\s+-\S*i')


def _tool_command(payload):
    import spend_guard
    tool = spend_guard.tool_name(payload.get('tool_name', ''))
    data = payload.get('tool_input') or {}
    data = data if isinstance(data, dict) else {}
    return spend_guard, tool, data


def owner_command(payload):
    """A model invocation of `./hx disk allow-copy` or `./hx disk cap on|off` (owner-only)."""
    spend_guard, tool, data = _tool_command(payload)
    if tool not in ('bash', 'ctx_execute'):
        return False
    command = str(data.get('command') or data.get('code') or '')
    return bool(_OWNER.search(spend_guard._invocation_text(tool, command)))


def state_write_forged(payload):
    """A model write (Bash, Write, Edit) that names disk_allow_copy.json or the harness-disk dir."""
    _, tool, data = _tool_command(payload)
    cwd = str(payload.get('cwd') or '')
    custom = os.environ.get('HARNESS_DISK_DIR')
    custom = os.path.normpath(os.path.expanduser(custom)) if custom else None
    if tool in ('write', 'edit', 'multiedit', 'notebookedit'):
        path = str(data.get('file_path') or data.get('notebook_path') or '')
        path = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)).replace('\\', '/'))
        if custom and (path == custom or path.startswith(custom + '/')):
            return True
        return bool(re.search(r'(?:^|/)disk_allow_copy\.json$|(?:^|/)harness-disk(?:/|$)', path))
    if tool not in ('bash', 'ctx_execute'):
        return False
    command = re.sub(r"[\\'\",\[\]]", ' ', str(data.get('command') or data.get('code') or ''))
    target = _STATE_NAME if not custom else rf'(?:{_STATE_NAME}|{re.escape(custom)})'
    inside = bool(re.search(r'(?:^|/)harness-disk/?$', cwd) or re.search(r'\bcd\s+\S*harness-disk(?:/|\W|$)', command))
    if inside:
        target = rf'(?:{target}|(?<![\w.-])(?:claims\.json|cap\.json|config\.json|disk\.log|\.lock)(?![\w.-]))'
    for segment in re.split(r'[;&|\n]', command):
        if not re.search(target, segment):
            continue
        if (_MUTATION.search(segment) or re.search(rf'>\s*\S*{target}', segment) or
                re.search(rf'\bopen\s*\(.*{target}\S*\s+(?:mode\s*=\s*)?(?:[wax][b+t]*|r[bt]?\+[bt]?)(?=\s|\))',
                          segment)):
            return True
    return False
