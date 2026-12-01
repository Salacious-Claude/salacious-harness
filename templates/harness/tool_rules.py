"""Tool-call rules for the harness PreToolUse hook (Python 3 stdlib only).

Public API: check(payload, root, config=None) -> (rule_name, reason).
Returns ('', '') when the call is allowed. An exception inside a rule means
that rule allows the call, so check() never raises.
"""
import json
import os
import re
import shlex
import subprocess

_ALLOW = ('', '')

_EDIT_TOOLS = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')
_SECRET_RE = re.compile(r'(?i)(KEY|TOKEN|SECRET|PASSWORD|PASSWD)')
_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
_REDIR_RE = re.compile(r'^(\d*)(>>|>\||>&|>|<<<|<<|<&|<)(.*)$')


# ---------------------------------------------------------------- helpers

def _tool(payload):
    name = payload.get('tool_name')
    return name if isinstance(name, str) else ''


def _ti(payload):
    ti = payload.get('tool_input')
    return ti if isinstance(ti, dict) else {}


def _command_text(payload):
    """Shell text of a Bash call, or the code of a ctx_execute call, else ''."""
    name = _tool(payload)
    ti = _ti(payload)
    if name == 'Bash':
        value = ti.get('command')
    elif name.endswith('ctx_execute'):
        value = ti.get('code')
    else:
        return ''
    return value if isinstance(value, str) else ''


_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _strip_heredocs(cmd):
    """Drop heredoc bodies: their lines are data, not commands (CP206: a RESUME note naming
    './hx console' in a cat >> RESUME <<EOF body was refused as a bare console)."""
    out, lines, i = [], cmd.split('\n'), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in _HEREDOC_RE.finditer(line):
            end = m.group(2)
            while i < len(lines) and lines[i].strip() != end:
                i += 1
            i += 1                      # the terminator line
    return '\n'.join(out)


def _segment_texts(cmd):
    """Split shell text on unquoted ; | & newline ( ) and backticks; heredoc bodies are left out."""
    cmd = _strip_heredocs(cmd)
    segs = []
    cur = []
    quote = ''
    i = 0
    n = len(cmd)

    def flush():
        segs.append(''.join(cur))
        del cur[:]

    while i < n:
        c = cmd[i]
        if quote:
            cur.append(c)
            if c == '\\' and quote == '"' and i + 1 < n:
                cur.append(cmd[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ''
        elif c == '\\' and i + 1 < n:
            cur.append(c)
            cur.append(cmd[i + 1])
            i += 2
            continue
        elif c in '\'"':
            quote = c
            cur.append(c)
        elif c in ';\n|()`':
            flush()
        elif c == '&':
            prev = cmd[i - 1] if i else ''
            nxt = cmd[i + 1] if i + 1 < n else ''
            if prev == '>' or nxt == '>':
                cur.append(c)
            else:
                flush()
        else:
            cur.append(c)
        i += 1
    flush()
    return segs


def _cmds(payload):
    """Token lists, one per simple command in the Bash / ctx_execute text."""
    out = []
    for seg in _segment_texts(_command_text(payload)):
        seg = seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        if toks:
            out.append(toks)
    return out


def _words(tokens):
    """Drop a leading sudo (and its options) and VAR=value assignments."""
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t == 'sudo':
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] in ('-u', '-g', '-h', '-p', '-C', '-r', '-t', '-U'):
                    i += 1
                i += 1
        elif _ASSIGN_RE.match(t):
            i += 1
        else:
            break
    return tokens[i:]


def _split_redirects(tokens):
    """Return (plain args, [(op, target), ...])."""
    args = []
    redirs = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        m = _REDIR_RE.match(t)
        if m:
            op, tgt = m.group(2), m.group(3)
            if not tgt and i + 1 < len(tokens):
                i += 1
                tgt = tokens[i]
            redirs.append((op, tgt))
        else:
            args.append(t)
        i += 1
    return args, redirs


def _abs(path, base):
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    return os.path.realpath(path)


def _bases(payload, root):
    bases = [root]
    cwd = payload.get('cwd')
    if isinstance(cwd, str) and cwd and cwd != root:
        bases.append(cwd)
    return bases


def _harness_dir(root):
    return os.path.realpath(os.path.join(root, '.claude', 'harness'))


def _is_protected(path, root, include_dir=False):
    hd = _harness_dir(root)
    if path == hd:
        return include_dir
    if not path.startswith(hd + os.sep):
        return False
    state = os.path.join(hd, 'state')
    if path == state or path.startswith(state + os.sep):
        return False
    if path == os.path.join(hd, 'config.json'):
        return False
    return True


def _inplace_flag(arg):
    if arg == '--in-place' or arg.startswith('--in-place='):
        return True
    return re.match(r'^-[A-Za-z]*i', arg) is not None


def _resume_path(root, config):
    rel = (config or {}).get('resume') or 'docs/RESUME.md'
    return os.path.realpath(os.path.join(root, rel)), rel


def git_status_porcelain(cwd):
    """stdout of 'git status --porcelain' run in cwd (raises on failure)."""
    res = subprocess.run(
        ['git', 'status', '--porcelain'],
        cwd=cwd, capture_output=True, text=True, timeout=5,
    )
    if res.returncode != 0:
        raise RuntimeError('git status failed')
    return res.stdout


# ------------------------------------------------------------------ rules

_TIER_BAD = ('worker', 'general-purpose', 'claude', 'fork',
             'caveman:cavecrew-builder')
_ESCAPE_RE = re.compile(r'(?:ROUTE RUN BLOCKED:|NEEDS OPUS:)([^\n]*)')


def rule_agent_tier(payload, root, config):
    if _tool(payload) not in ('Agent', 'Task'):
        return _ALLOW
    ti = _ti(payload)
    st = ti.get('subagent_type') or 'general-purpose'
    if not isinstance(st, str):
        st = str(st)
    model = ti.get('model')
    bad_type = st in _TIER_BAD
    bad_model = model in ('opus', 'fable') and st != 'planner'
    if not (bad_type or bad_model):
        return _ALLOW
    prompt = ti.get('prompt')
    if isinstance(prompt, str):
        for m in _ESCAPE_RE.finditer(prompt):
            if len(re.sub(r'\s', '', m.group(1))) >= 3:
                return _ALLOW
    why = "subagent_type '%s'" % st
    if bad_model:
        why += " with model '%s'" % model
    reason = (
        "Agent call refused: %s must not be spawned directly. "
        "A read-only job (audit, review, research, search): use subagent_type 'explorer' "
        "with no model override; it is allowed as is. "
        "A build: route it through ./hx route run \"<slice contract>\" --test \"CMD\". "
        "Its worktree is a snapshot of the tree on disk, uncommitted and new files included, "
        "so a dirty tree is not a reason. "
        "If that is impossible, put 'ROUTE RUN BLOCKED: <why>' "
        "(or 'NEEDS OPUS: <why>') on one line of the prompt and retry."
    ) % why
    return ('agent_tier', reason)


_ENV_READERS = ('cat', 'head', 'tail', 'less', 'more', 'bat', 'strings',
                'xxd', 'od')
_ECHO_SECRET_RE = re.compile(
    r'(?i)\$\{?[A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)')


def _is_env_file(path):
    base = os.path.basename(path.rstrip('/'))
    if base in ('.env.example', '.env.sample'):
        return False
    return base == '.env' or base.startswith('.env.')


def rule_secret_read(payload, root, config):
    reason = ("Secret access refused. Never print key values, tokens or .env "
              "contents; check presence with test -n \"$NAME\" or grep -c "
              "instead.")
    ti = _ti(payload)
    # Edits may name the path (rules, docs); only reads and commands are refused.
    if _tool(payload) not in _EDIT_TOOLS and 'antigravity-oauth-token' in json.dumps(ti, default=str):
        return ('secret_read', reason)
    name = _tool(payload)
    if name == 'Read':
        fp = ti.get('file_path')
        if isinstance(fp, str) and fp and _is_env_file(fp):
            return ('secret_read', reason)
        return _ALLOW
    for tokens in _cmds(payload):
        w = _words(tokens)
        if not w:
            continue
        args, _redirs = _split_redirects(w)
        base = os.path.basename(w[0])
        if base in _ENV_READERS:
            for a in w[1:]:
                a = a.lstrip('<')
                if a and not a.startswith('-') and _is_env_file(a):
                    return ('secret_read', reason)
        if base in ('env', 'printenv') and len(args) == 1:
            return ('secret_read', reason)
        if base == 'printenv':
            for a in args[1:]:
                if not a.startswith('-') and _SECRET_RE.search(a):
                    return ('secret_read', reason)
        if base == 'echo':
            for a in args[1:]:
                if _ECHO_SECRET_RE.search(a):
                    return ('secret_read', reason)
    return _ALLOW


def rule_installed_copy(payload, root, config):
    reason = ("The installed harness copy under .claude/harness/ is generated "
              "and must not be edited: fix templates/harness in the source "
              "repo and reinstall, or record the problem with "
              "./hx harness-bug.")
    ti = _ti(payload)
    name = _tool(payload)
    if name in _EDIT_TOOLS:
        fp = ti.get('file_path') or ti.get('notebook_path')
        if isinstance(fp, str) and fp and _is_protected(_abs(fp, root), root):
            return ('installed_copy', reason)
        return _ALLOW
    bases = _bases(payload, root)
    assigned = {}   # NAME=value seen earlier in the same command line

    def expand(tok):
        # A shell variable is not a relative path: '$S/out.json' with S=/tmp/x
        # was read as <cwd>/$S/out.json. Expand the ones this
        # command assigns or the environment holds; an unknown one is skipped.
        def sub(m):
            name = m.group(1) or m.group(2)
            val = assigned.get(name, os.environ.get(name))
            if val is None:
                raise KeyError(name)
            return val
        return re.sub(r'\$\{(\w+)\}|\$(\w+)', sub, tok)

    def prot(tok, include_dir=False):
        if not tok or tok.startswith('-'):
            return False
        if '$' in tok:
            try:
                tok = expand(tok)
            except KeyError:
                return False
        return any(_is_protected(_abs(tok, b), root, include_dir)
                   for b in bases)

    for tokens in _cmds(payload):
        for a in tokens:
            m = re.match(r'^([A-Za-z_]\w*)=(.*)$', a)
            if not m:
                break
            assigned[m.group(1)] = m.group(2)
        w = _words(tokens)
        if not w:
            continue
        args, redirs = _split_redirects(w)
        for op, tgt in redirs:
            if op in ('>', '>>', '>|') and prot(tgt):
                return ('installed_copy', reason)
        if not args:
            continue
        base = os.path.basename(args[0])
        rest = args[1:]
        if base in ('sed', 'perl'):
            if any(_inplace_flag(a) for a in rest) and any(prot(a) for a in rest):
                return ('installed_copy', reason)
        elif base == 'tee':
            if any(prot(a) for a in rest):
                return ('installed_copy', reason)
        elif base in ('cp', 'mv', 'install'):
            if rest and prot(rest[-1]):
                return ('installed_copy', reason)
        elif base == 'rm':
            if any(prot(a, True) for a in rest):
                return ('installed_copy', reason)
    return _ALLOW


def rule_resume_append_only(payload, root, config):
    reason = ("RESUME is append-only: never rewrite earlier checkpoints. "
              "Append a new '## CP' block at the end (for example with >>).")
    resume, rel = _resume_path(root, config)
    ti = _ti(payload)
    name = _tool(payload)
    if name in ('Write', 'Edit'):
        fp = ti.get('file_path')
        if not (isinstance(fp, str) and fp and _abs(fp, root) == resume):
            return _ALLOW
        if name == 'Write':
            return ('resume_append_only', reason) if os.path.exists(resume) else _ALLOW
        old = ti.get('old_string')
        if not isinstance(old, str) or not old:
            return _ALLOW
        with open(resume, encoding='utf-8', errors='replace') as fh:
            text = fh.read()
        idx = text.find(old)
        if idx < 0:
            return _ALLOW
        cps = [m.start() for m in re.finditer(r'^## CP', text, re.M)]
        if cps and idx < cps[-1]:
            return ('resume_append_only', reason)
        return _ALLOW
    fname = os.path.basename(rel)
    bases = _bases(payload, root)
    for tokens in _cmds(payload):
        w = _words(tokens)
        if not w:
            continue
        args, redirs = _split_redirects(w)
        for op, tgt in redirs:
            if op in ('>', '>|') and tgt and any(_abs(tgt, b) == resume for b in bases):
                return ('resume_append_only', reason)
        if args and os.path.basename(args[0]) in ('sed', 'perl'):
            rest = args[1:]
            if any(_inplace_flag(a) for a in rest) and any(fname in a for a in rest):
                return ('resume_append_only', reason)
    return _ALLOW


def rule_bare_console(payload, root, config):
    for tokens in _cmds(payload):
        w = _words(tokens)
        for i in range(1, len(w)):
            if w[i] != 'console':
                continue
            prev = w[i - 1]
            if os.path.basename(prev) != 'hx' and not prev.endswith('harness.py'):
                continue
            args, _redirs = _split_redirects(w[i + 1:])
            if '--check' in args:
                continue
            if args and args[0] in ('update', '--help', '-h'):
                continue
            return ('bare_console',
                    "A bare ./hx console opens a second console window (memory never-launch-console). "
                    "Run ./hx console --check, ./hx console update --web-only, or capture-window.ps1 instead.")
    return _ALLOW


def _git_sub(w):
    """Return (subcommand, args) of a git command, else ('', [])."""
    if not w or os.path.basename(w[0]) != 'git':
        return '', []
    i = 1
    while i < len(w) and w[i].startswith('-'):
        if w[i] in ('-C', '-c', '--git-dir', '--work-tree', '--namespace'):
            i += 1
        i += 1
    if i >= len(w):
        return '', []
    return w[i], w[i + 1:]


def _discards(sub, rest):
    if sub == 'reset':
        return '--hard' in rest
    if sub == 'checkout':
        if '-f' in rest or '--force' in rest or '.' in rest:
            return True
        return '--' in rest and rest.index('--') < len(rest) - 1
    if sub == 'restore':
        staged = '--staged' in rest or '-S' in rest
        worktree = '--worktree' in rest or '-W' in rest
        return (not staged) or worktree
    if sub == 'clean':
        for a in rest:
            if a == '--force':
                return True
            if a.startswith('-') and not a.startswith('--') and 'f' in a:
                return True
        return False
    if sub == 'stash':
        return bool(rest) and rest[0] in ('drop', 'clear')
    if sub == 'switch':
        return any(a in ('-f', '--force', '--discard-changes') for a in rest)
    return False


def rule_discard_work(payload, root, config):
    hit = False
    for tokens in _cmds(payload):
        w = _words(tokens)
        args, _redirs = _split_redirects(w)
        sub, rest = _git_sub(args)
        if sub and _discards(sub, rest):
            hit = True
            break
    if not hit:
        return _ALLOW
    try:
        status = git_status_porcelain(payload.get('cwd') or root)
        dirty = bool(status.strip())
    except Exception:
        dirty = True
    if not dirty:
        return _ALLOW
    return ('discard_work',
            "This command would throw away uncommitted work. Do not run it: "
            "ask the owner first, or commit/stash the changes instead.")


_DEP_PREFIXES = (
    ('pip', 'install'),
    ('python3', '-m', 'pip', 'install'),
    ('uv', 'add'),
    ('uv', 'pip', 'install'),
    ('npm', 'install'),
    ('npm', 'i'),
    ('npm', 'add'),
    ('yarn', 'add'),
    ('pnpm', 'add'),
    ('cargo', 'add'),
    ('cargo', 'install'),
    ('gem', 'install'),
    ('go', 'get'),
    ('apt', 'install'),
    ('apt-get', 'install'),
    ('brew', 'install'),
)
_OPT_VALUE = ('-r', '--requirement', '-e', '--editable', '-c', '--constraint',
              '-t', '--target', '--prefix', '-i', '--index-url',
              '--extra-index-url', '-f', '--find-links', '--registry',
              '--path', '--git', '--root', '--cache', '--python')


def _has_package(args):
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith('-'):
            if a in _OPT_VALUE:
                skip = True
            continue
        if a in ('.', '..') or a.startswith(('./', '../', '/', '~')):
            continue
        return True
    return False


def rule_new_dependency(payload, root, config):
    for tokens in _cmds(payload):
        w = _words(tokens)
        args, _redirs = _split_redirects(w)
        if not args:
            continue
        head = list(args[:4])
        base = os.path.basename(head[0])
        if re.match(r'^python[\d.]*$', base):
            base = 'python3'
        elif re.match(r'^pip[\d.]*$', base):
            base = 'pip'
        head[0] = base
        for pre in _DEP_PREFIXES:
            if tuple(head[:len(pre)]) == pre:
                if _has_package(args[len(pre):]):
                    return ('new_dependency',
                            "No new dependencies without asking. Ask the owner "
                            "to approve the package; the owner then runs it "
                            "with '! <command>' in the prompt.")
                break
    return _ALLOW


def rule_generated_file(payload, root, config):
    if _tool(payload) not in ('Edit', 'Write', 'MultiEdit'):
        return _ALLOW
    fp = _ti(payload).get('file_path')
    if not (isinstance(fp, str) and fp):
        return _ALLOW
    gen = os.path.realpath(os.path.join(root, 'graphify-out'))
    p = _abs(fp, root)
    if p == gen or p.startswith(gen + os.sep):
        return ('generated_file',
                "graphify-out/ is generated output and must not be edited by "
                "hand: regenerate it with ./hx graph.")
    return _ALLOW


RULES = [
    ('agent_tier', rule_agent_tier),
    ('secret_read', rule_secret_read),
    ('installed_copy', rule_installed_copy),
    ('resume_append_only', rule_resume_append_only),
    ('bare_console', rule_bare_console),
    ('discard_work', rule_discard_work),
    ('new_dependency', rule_new_dependency),
    ('generated_file', rule_generated_file),
]


def check(payload, root, config=None):
    """Return ('', '') when allowed, else (rule_name, reason)."""
    try:
        if not isinstance(payload, dict):
            return _ALLOW
        cfg = config if isinstance(config, dict) else {}
        tr = cfg.get('tool_rules')
        off = tr.get('off') if isinstance(tr, dict) else None
        if not isinstance(off, (list, tuple, set)):
            off = []
        for name, fn in list(RULES):
            if name in off:
                continue
            try:
                res = fn(payload, root, cfg)
            except Exception:
                continue
            if res and (res[0] or res[1]):
                return (res[0] or name, res[1])
    except Exception:
        pass
    return _ALLOW
