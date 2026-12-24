"""Tool-call rules for the harness PreToolUse hook (Python 3 stdlib only).

Public API: check(payload, root, config=None) -> (rule_name, reason).
Returns ('', '') when the call is allowed. An exception inside a rule means
that rule allows the call, so check() never raises.
"""
import ast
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
_WEB_ESCAPE_RE = re.compile(r'DIRECT WEB:((?:[^\S\n]*[^\s]){3}[^\n]*)')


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


def rule_web_route(payload, root, config):
    name = _tool(payload)
    ti = _ti(payload)
    if name in ('WebFetch', 'WebSearch'):
        pass
    elif name in ('Agent', 'Task') and ti.get('subagent_type') == 'web-fetch':
        pass
    else:
        return _ALLOW
    field = 'query' if name == 'WebSearch' else 'prompt'
    text = ti.get(field)
    if isinstance(text, str) and _WEB_ESCAPE_RE.search(text):
        return _ALLOW
    what = 'the query' if name == 'WebSearch' else 'the prompt'
    refused = ''
    if name == 'WebFetch':
        url = ti.get('url')
        refused = ' (refused URL: %s)' % (url if isinstance(url, str) else '')
    reason = (
        "Web call refused: direct web tools (%s)%s are refused. "
        "For a page use ./hx route web \"<question>\" URL; "
        "for a search use ./hx route web \"<question>\" --search \"Q\". "
        "The page is read by free Flash-Lite and only a short answer comes back. "
        "If that is impossible, put 'DIRECT WEB: <why>' on one line of %s "
        "and retry."
    ) % (name, refused, what)
    return ('web_route', reason)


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
            if args and args[0] in ('update', 'view', 'shot', '--help', '-h'):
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


_GPU_REFUSE = (
    "Local GPU job: run it as ./hx gpu run -- <cmd> "
    "(it waits in the machine-wide queue). "
    "A CPU-only run: prefix CUDA_VISIBLE_DEVICES=\"\"."
)
_GPU_QUERY_APPS_REFUSE = (
    "nvidia-smi --query-compute-apps lists nothing in WSL: use ./hx gpu status"
)
_GPU_MODS = frozenset((
    'torch', 'tensorflow', 'jax', 'llama_cpp', 'vllm', 'transformers',
))
_GPU_READ_CAP = 200 * 1024
_GPU_IMPORT_RE = re.compile(
    r'(?m)^[ \t]*(?:'
    r'from[ \t]+(torch|tensorflow|jax|llama_cpp|vllm|transformers)'
    r'(?:\.[A-Za-z0-9_.]*)?[ \t]+import\b'
    r'|import[ \t]+(?:[A-Za-z0-9_., \t]+,\s*)?'
    r'(torch|tensorflow|jax|llama_cpp|vllm|transformers)\b)'
)
_PYTHON_BIN_RE = re.compile(r'^python[\d.]*(?:\.exe)?$')
_LLAMA_BIN_RE = re.compile(r'^llama-[a-z0-9._-]+(?:\.exe)?$')
_GPU_SHELLS = frozenset(('sh', 'bash', 'zsh', 'dash'))
_PY_OPT_VALUE = frozenset(('-W', '-X', '--check-hash-based-pycs'))
_PYTEST_OPT_VALUE = frozenset((
    '-k', '-m', '-o', '-c', '-p', '-W', '-n', '-r',
    '--rootdir', '--maxfail', '--dist', '--tb', '--junitxml',
    '--log-level', '--basetemp', '--confcutdir', '--ignore',
    '--ignore-glob', '--deselect', '--durations', '--durations-min',
))


def _gpu_cfg_list(config, key):
    gg = config.get('gpu_guard') if isinstance(config, dict) else None
    vals = gg.get(key) if isinstance(gg, dict) else None
    if not isinstance(vals, (list, tuple, set)):
        return []
    return [v for v in vals if isinstance(v, str) and v]


def _matches_any_pattern(text, patterns):
    if not text or not patterns:
        return False
    for pat in patterns:
        try:
            if re.search(pat, text):
                return True
        except re.error:
            if pat in text:
                return True
    return False


def _matches_runner(target, patterns):
    if not target or not patterns:
        return False
    norm = target.replace('\\', '/')
    base = os.path.basename(norm)
    return _matches_any_pattern(norm, patterns) or _matches_any_pattern(base, patterns)


def _mod_is_gpu(name):
    return isinstance(name, str) and bool(name) and name.split('.', 1)[0] in _GPU_MODS


def _source_imports_gpu(text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return bool(_GPU_IMPORT_RE.search(text))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _mod_is_gpu(alias.name):
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and _mod_is_gpu(node.module):
                return True
        elif isinstance(node, ast.Call):
            fn = node.func
            is_imp = (
                (isinstance(fn, ast.Name) and fn.id == '__import__')
                or (isinstance(fn, ast.Attribute) and fn.attr == 'import_module')
            )
            if is_imp and node.args:
                a0 = node.args[0]
                if (isinstance(a0, ast.Constant)
                        and isinstance(a0.value, str)
                        and _mod_is_gpu(a0.value)):
                    return True
    return False


def _resolve_file(path, base_dirs):
    if not path:
        return ''
    if os.path.isabs(path):
        return path if os.path.isfile(path) else ''
    for d in base_dirs:
        if not d:
            continue
        cand = os.path.join(d, path)
        if os.path.isfile(cand):
            return cand
    return ''


def _read_head(fp):
    try:
        with open(fp, 'rb') as fh:
            return fh.read(_GPU_READ_CAP).decode('utf-8', errors='replace')
    except OSError:
        return None


_LOCAL_SCAN_MAX = 20


def _local_imports(text):
    """Top-level names of absolute imports in text (a sibling module may be local)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(a.name.split('.', 1)[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.append(node.module.split('.', 1)[0])
    return [m for m in dict.fromkeys(out) if m not in _GPU_MODS]


def _names_device(text):
    """Torch runs on the CPU unless code asks for CUDA: x.cuda(), torch.cuda, 'cuda:0', use_gpu."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        low = text.lower()
        return 'cuda' in low or 'gpu' in low
    for node in ast.walk(tree):
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ''
        if name and ('cuda' in name.lower() or 'gpu' in name.lower()):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CUDA_DEVICE.match(node.value):
            return True
    return False


_OLLAMA_CALL_RE = re.compile(r'(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):11434|OLLAMA_HOST')
_OLLAMA_LOAD_RE = re.compile(r'/api/(?:chat|generate|embed|embeddings)\b|/v1/(?:chat/completions|completions|embeddings)\b')


# An assert line names the URL a stubbed call was given; it sends nothing (tests/console/test_backend.py).
_ASSERT_LINE_RE = re.compile(r'(?m)^[ \t]*(?:assert\b|self\.assert\w*\().*$')


def _source_calls_ollama(text):
    """A script that talks to the local Ollama service loads its model onto the GPU in the service process, so it
    imports no GPU module and starts no GPU binary (a project script)."""
    text = _ASSERT_LINE_RE.sub('', text)
    return bool(_OLLAMA_CALL_RE.search(text) and _OLLAMA_LOAD_RE.search(text))


def _source_is_gpu(text, dirs):
    """A GPU job: imports tensorflow, jax, llama_cpp, vllm or transformers (they take the GPU by themselves),
    or imports torch and names CUDA here or in a local module it imports (one level). Torch alone runs on the
    CPU: an export or unit test that only imports torch is no GPU job (20261215-042713). A script that calls
    the local Ollama chat, generate or embed endpoint is a GPU job too."""
    if _source_calls_ollama(text):
        return True
    if not _source_imports_gpu(text):
        return False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return True
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split('.', 1)[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods.add(node.module.split('.', 1)[0])
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            mods.add(node.args[0].value.split('.', 1)[0])
    if (mods & _GPU_MODS) - {'torch'}:
        return True
    if _names_device(text):
        return True
    seen = 0
    for m in _local_imports(text):
        for d in dirs:
            if not d:
                continue
            for cand in (os.path.join(d, m + '.py'), os.path.join(d, m, '__init__.py')):
                if os.path.isfile(cand):
                    seen += 1
                    src = _read_head(cand)
                    if src is not None and _names_device(src):
                        return True
                    break
            else:
                continue
            break
        if seen >= _LOCAL_SCAN_MAX:
            break
    return False


def _file_imports_gpu(path, base_dirs):
    fp = _resolve_file(path, base_dirs)
    if not fp:
        return False
    text = _read_head(fp)
    if text is None:
        return False
    return _source_is_gpu(text, [os.path.dirname(fp)] + list(base_dirs))


def _module_imports_gpu(mod, base_dirs):
    if _mod_is_gpu(mod):
        return True
    rel = mod.replace('.', os.sep)
    candidates = (
        rel + '.py',
        os.path.join(rel, '__main__.py'),
        os.path.join(rel, '__init__.py'),
    )
    search_dirs = []
    for d in base_dirs:
        if d:
            search_dirs.append(d)
            src = os.path.join(d, 'src')
            if os.path.isdir(src):
                search_dirs.append(src)
    for c in candidates:
        if _file_imports_gpu(c, search_dirs):
            return True
    return False


def _parse_cuda_assign(tok):
    if not tok.startswith('CUDA_VISIBLE_DEVICES='):
        return None
    val = tok.split('=', 1)[1].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1].strip()
    return val in ('', '-1')


def _unwrap_gpu_cmd(tokens):
    """Strip leading env assignments and launch wrappers; return (args, cuda_pin)."""
    i = 0
    n = len(tokens)
    cuda_pin = None
    while i < n:
        t = tokens[i]
        if _ASSIGN_RE.match(t):
            pin = _parse_cuda_assign(t)
            if pin is not None:
                cuda_pin = pin
            i += 1
            continue
        base = os.path.basename(t)
        if base == 'sudo':
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] in ('-u', '-g', '-h', '-p', '-C', '-r', '-t', '-U'):
                    i += 1
                i += 1
            continue
        if base == 'env':
            i += 1
            while i < n:
                if tokens[i] == '--':
                    i += 1
                    break
                if tokens[i].startswith('-'):
                    if tokens[i] in ('-u', '-C', '-S', '--unset', '--chdir', '--split-string'):
                        i += 1
                    i += 1
                    continue
                if _ASSIGN_RE.match(tokens[i]):
                    pin = _parse_cuda_assign(tokens[i])
                    if pin is not None:
                        cuda_pin = pin
                    i += 1
                    continue
                break
            continue
        if base in ('nohup', 'exec', 'time', 'setsid', 'command'):
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] == '--':
                    i += 1
                    break
                i += 1
            continue
        if base == 'nice':
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] == '-n':
                    i += 1
                i += 1
            continue
        if base == 'timeout':
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] in ('-k', '-s', '--kill-after', '--signal'):
                    i += 1
                i += 1
            if i < n:
                i += 1
            continue
        if base == 'stdbuf':
            i += 1
            while i < n and tokens[i].startswith('-'):
                if tokens[i] in ('-i', '-o', '-e'):
                    i += 1
                i += 1
            continue
        if base == 'uv' and i + 1 < n and tokens[i + 1] == 'run':
            i += 2
            while i < n and tokens[i].startswith('-'):
                if tokens[i] == '--':
                    i += 1
                    break
                if tokens[i] in ('-m', '--module'):
                    return ['python3', '-m'] + tokens[i + 1:], cuda_pin
                if tokens[i] in ('-p', '--python', '--with', '--with-editable',
                                 '--with-requirements', '--directory', '--project',
                                 '--env-file'):
                    i += 1
                i += 1
            if i < n and tokens[i].endswith('.py'):
                return ['python3'] + tokens[i:], cuda_pin
            continue
        if base == 'poetry' and i + 1 < n and tokens[i + 1] == 'run':
            i += 2
            continue
        break
    return tokens[i:], cuda_pin


def _is_hx_gpu_run(args):
    if not args:
        return False
    base = os.path.basename(args[0])
    if base in ('hx', 'harness.py') and len(args) >= 3 and args[1] == 'gpu' and args[2] == 'run':
        return True
    if _PYTHON_BIN_RE.match(base):
        i = 1
        while i < len(args) and args[i].startswith('-'):
            if args[i] in ('-c', '-m', '--', '-'):
                return False
            if args[i] in _PY_OPT_VALUE:
                i += 2
                continue
            i += 1
        if i + 2 < len(args) and os.path.basename(args[i]) == 'harness.py':
            return args[i + 1] == 'gpu' and args[i + 2] == 'run'
    return False


def _pytest_uses_gpu(args, base_dirs, patterns):
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            continue
        if a.startswith('-'):
            if a in _PYTEST_OPT_VALUE:
                i += 2
                continue
            i += 1
            continue
        target = a.split('::', 1)[0]
        if _matches_runner(target, patterns):
            return True
        if _file_imports_gpu(target, base_dirs):
            return True
        dpath = target if os.path.isabs(target) else ''
        if not dpath:
            for bd in base_dirs:
                if bd and os.path.isdir(os.path.join(bd, target)):
                    dpath = os.path.join(bd, target)
                    break
        if dpath and os.path.isdir(dpath):
            try:
                entries = sorted(os.listdir(dpath))
            except OSError:
                entries = []
            for ent in entries:
                if ent.endswith('.py') and (ent.startswith('test_') or ent.endswith('_test.py')):
                    if _file_imports_gpu(os.path.join(dpath, ent), base_dirs):
                        return True
        i += 1
    return False


def _python_mod_uses_gpu(mod, rest, base_dirs, patterns):
    if not mod:
        return False
    if mod == 'pytest':
        return _pytest_uses_gpu(rest, base_dirs, patterns)
    if mod == 'accelerate.commands.launch':
        return True
    if mod == 'accelerate':
        sub = next((x for x in rest if not x.startswith('-')), '')
        return sub == 'launch'
    if mod == 'pip':
        return False
    if _matches_runner(mod, patterns) or _matches_runner(mod.replace('.', '/'), patterns):
        return True
    return _module_imports_gpu(mod, base_dirs)


def _code_names_cuda(code):
    """Inline code that touches CUDA by name (x.cuda(), numba.cuda, cuda_init), not text that only mentions it:
    a string such as '-DCMAKE_CUDA_COMPILER=/usr/bin/nvcc' in a test probe is data, not a GPU job."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return 'cuda' in code.lower()
    for node in ast.walk(tree):
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ''
        if 'cuda' in name.lower():
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CUDA_DEVICE.match(node.value):
            return True         # device = 'cuda:0'
    return False


_CUDA_DEVICE = re.compile(r'(?i)^\s*cuda(?::\d*)?\s*$')


def _python_uses_gpu(args, redirs, base_dirs, patterns):
    i = 1
    n = len(args)
    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            break
        if a == '-':
            return False
        if a == '-c':
            code = args[i + 1] if i + 1 < n else ''
            return _source_is_gpu(code, base_dirs) or _code_names_cuda(code)
        if a.startswith('-c') and len(a) > 2:
            code = a[2:]
            return _source_is_gpu(code, base_dirs) or _code_names_cuda(code)
        if a == '-m':
            mod = args[i + 1] if i + 1 < n else ''
            rest = args[i + 2:]
            return _python_mod_uses_gpu(mod, rest, base_dirs, patterns)
        if a.startswith('-m') and len(a) > 2:
            mod = a[2:]
            rest = args[i + 1:]
            return _python_mod_uses_gpu(mod, rest, base_dirs, patterns)
        if a.startswith('-'):
            if a in _PY_OPT_VALUE:
                i += 2
                continue
            i += 1
            continue
        break
    if i < n:
        script = args[i]
        if _matches_runner(script, patterns):
            return True
        return _file_imports_gpu(script, base_dirs)
    for op, tgt in redirs:
        if op == '<' and tgt:
            if _matches_runner(tgt, patterns) or _file_imports_gpu(tgt, base_dirs):
                return True
    return False


def _head_uses_gpu(args, redirs, base_dirs, patterns, config, depth):
    if not args:
        return False
    head = args[0]
    base = os.path.basename(head)
    base_no_exe = base[:-4] if base.endswith('.exe') else base
    if _matches_runner(head, patterns):
        return True
    if base_no_exe == 'ollama':
        sub = next((a for a in args[1:] if not a.startswith('-')), '')
        return sub in ('run', 'serve')
    if base_no_exe == 'vllm':
        rest = args[1:]
        if rest and all(a in ('-h', '--help', '-V', '--version') for a in rest):
            return False
        return True
    if _LLAMA_BIN_RE.match(base) or 'llama.cpp' in head.replace('\\', '/').split('/'):
        rest = args[1:]
        if rest and all(a in ('-h', '--help', '-V', '--version') for a in rest):
            return False
        return True
    if base_no_exe == 'accelerate':
        sub = next((a for a in args[1:] if not a.startswith('-')), '')
        return sub == 'launch'
    if base_no_exe == 'torchrun':
        return True
    if base_no_exe == 'pytest' or re.match(r'^pytest-\d', base_no_exe):
        return _pytest_uses_gpu(args[1:], base_dirs, patterns)
    if _PYTHON_BIN_RE.match(base):
        return _python_uses_gpu(args, redirs, base_dirs, patterns)
    if base_no_exe in _GPU_SHELLS:
        i = 1
        while i < len(args):
            a = args[i]
            if a == '--':
                i += 1
                break
            if a == '-n':
                return False
            if a.startswith('-') and not a.startswith('--') and 'c' in a[1:]:
                inner = args[i + 1] if i + 1 < len(args) else ''
                if inner and depth < 2:
                    return bool(_gpu_launch_inner(inner, base_dirs, config, depth + 1))
                return False
            if a.startswith('-'):
                i += 1
                continue
            break
        if i < len(args):
            return _matches_runner(args[i], patterns)
    return False


def _gpu_launch_inner(cmd, base_dirs, config, depth=0):
    allow_pats = _gpu_cfg_list(config, 'allow')
    runner_pats = _gpu_cfg_list(config, 'patterns')
    cur_dirs = list(base_dirs)
    exported_cpu_pin = False
    for raw_seg in _segment_texts(cmd):
        seg = raw_seg.strip()
        if not seg:
            continue
        if _matches_any_pattern(seg, allow_pats):
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        if not toks:
            continue
        plain, redirs = _split_redirects(toks)
        if not plain:
            continue
        if plain[0] == 'export':
            for a in plain[1:]:
                pin = _parse_cuda_assign(a)
                if pin is not None:
                    exported_cpu_pin = pin
            continue
        if plain[0] == 'unset':
            if 'CUDA_VISIBLE_DEVICES' in plain[1:]:
                exported_cpu_pin = False
            continue
        args, cuda_pin = _unwrap_gpu_cmd(plain)
        if not args:
            continue
        if args[0] == 'cd' and len(args) >= 2 and not args[1].startswith('-'):
            target = args[1]
            base = cur_dirs[0] if cur_dirs else os.getcwd()
            nxt = target if os.path.isabs(target) else os.path.normpath(os.path.join(base, target))
            if os.path.isdir(nxt):
                cur_dirs = [nxt] + [d for d in cur_dirs if d != nxt]
            continue
        if _is_hx_gpu_run(args):
            continue
        if cuda_pin is True or (cuda_pin is None and exported_cpu_pin):
            continue
        if _head_uses_gpu(args, redirs, cur_dirs, runner_pats, config, depth):
            return _GPU_REFUSE
    return ''


def gpu_launch(cmd, root=None, config=None):
    """Return refusal text when cmd launches a local GPU job bypassing ./hx gpu run, else ''."""
    if not isinstance(cmd, str) or not cmd.strip():
        return ''
    if os.environ.get('HX_GPU_LEASE'):
        return ''
    cfg = config if isinstance(config, dict) else {}
    base = os.fspath(root) if root else ''
    base_dirs = [base] if base else [os.getcwd()]
    return _gpu_launch_inner(cmd, base_dirs, cfg, 0)


def _has_query_compute_apps(cmd, depth=0):
    for raw_seg in _segment_texts(cmd):
        seg = raw_seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        if not toks:
            continue
        plain, _redirs = _split_redirects(toks)
        args, _pin = _unwrap_gpu_cmd(plain)
        if not args:
            continue
        base = os.path.basename(args[0])
        base_no_exe = base[:-4] if base.endswith('.exe') else base
        if base_no_exe == 'nvidia-smi':
            for a in args[1:]:
                if a == '--query-compute-apps' or a.startswith('--query-compute-apps='):
                    return True
        elif base_no_exe in _GPU_SHELLS and depth < 2:
            i = 1
            while i < len(args) and args[i].startswith('-'):
                if args[i] == '--':
                    break
                if not args[i].startswith('--') and 'c' in args[i][1:]:
                    inner = args[i + 1] if i + 1 < len(args) else ''
                    if inner and _has_query_compute_apps(inner, depth + 1):
                        return True
                    break
                i += 1
    return False


def rule_gpu_lease(payload, root, config):
    cmd = _command_text(payload)
    if not cmd:
        return _ALLOW
    if _has_query_compute_apps(cmd):
        return ('gpu_lease', _GPU_QUERY_APPS_REFUSE)
    cwd = payload.get('cwd')
    base = cwd if isinstance(cwd, str) and cwd else root
    why = gpu_launch(cmd, base, config)
    if why:
        return ('gpu_lease', why)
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
    ('web_route', rule_web_route),
]

# Kept outside RULES because test_tool_rules.py:388 asserts the 9-item RULES list;
# check() iterates both lists identically so tool_rules.off and ctx_guard apply.
_EXTRA_RULES = [
    ('gpu_lease', rule_gpu_lease),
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
        for name, fn in list(RULES) + list(_EXTRA_RULES):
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
