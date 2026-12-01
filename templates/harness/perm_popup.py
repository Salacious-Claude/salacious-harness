"""Pure decision logic for the permission pop-up (no UI, stdlib only).

eligible(payload)            -> should the pop-up be offered for this call
propose_rule(payload)        -> (tool_name, rule_content_or_None, forever_ok)
rule_label(tool, rule)       -> human-readable rule label
decision(choice, tool, rule) -> PermissionRequest hook output dict, or None
handle(payload, ask)         -> hook stdout string ('' = no opinion)
"""
import json
import os
import re
import shlex
import urllib.parse

TWO_WORD = {'git', 'npm', 'npx', 'pnpm', 'yarn', 'cargo', 'docker', 'kubectl',
            'gh', 'pip', 'pip3', 'uv', 'go', 'make', './hx', 'python3',
            'python', 'node'}
NO_WIDEN_FIRST = {'rm', 'sudo', 'su', 'dd', 'mkfs', 'chmod', 'chown', 'curl',
                  'wget', 'eval', 'exec', 'bash', 'sh', 'zsh', 'env', 'xargs',
                  'find'}
NO_WIDEN_GIT = {'push', 'reset', 'clean', 'checkout', 'rebase', 'branch'}
SECRET_WORDS = ('spend resume', 'allow-fallback', 'antigravity-oauth-token',
                '.env', 'id_rsa', 'credentials')
SECRET_RE = re.compile(r'(?i)(KEY|TOKEN|SECRET|PASSWORD)')
FILE_TOOLS = {'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'Read'}
DENY_MESSAGE = 'The owner did not approve this call in the pop-up.'

_SHELL_META = ('\n', ';', '&', '|', '`', '$(', '>', '<')
_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')


def _tool_input(payload):
    if isinstance(payload, dict):
        ti = payload.get('tool_input')
        if isinstance(ti, dict):
            return ti
    return {}


def _has_fallback_header(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == 'header' and isinstance(v, str) and v.strip().lower() == 'fallback':
                return True
            if _has_fallback_header(v):
                return True
    elif isinstance(obj, list):
        for v in obj:
            if _has_fallback_header(v):
                return True
    return False


def eligible(payload):
    if not isinstance(payload, dict):
        return False
    name = payload.get('tool_name')
    if not isinstance(name, str) or not name:
        return False
    if name in ('AskUserQuestion', 'ExitPlanMode'):
        return False
    ti = payload.get('tool_input')
    if _has_fallback_header(ti):
        return False
    try:
        text = json.dumps(ti, default=str)
    except Exception:
        text = str(ti)
    if 'allow-fallback' in text.lower():
        return False
    return True


def _secret(text):
    return any(w in text for w in SECRET_WORDS) or bool(SECRET_RE.search(text))


_OPERATORS = {'&&', '||', ';', '|', '&'}
_HARMLESS_REDIRECT_RE = re.compile(r'\s(?:[12]?>\s*/dev/null|2>&1)(?=\s|$)')
_SHELL_WORDS = {'for', 'while', 'until', 'if', 'then', 'else', 'elif', 'fi', 'do', 'done', 'case', 'esac',
                '{', '}', '(', ')', 'function', '!'}


def _bash_rule(cmd):
    """-> one rule string, or a list of rule strings (one per part of a pipe or list).

    Bug 1.0.69 (owner 2026-11-21, "Im getting spammed with approvals"): a command with a pipe, ';' or '&&'
    was saved forever as its exact text, so it never matched again (almost every call pipes to tail or grep).
    Claude Code checks each part of such a command on its own, so each part gets its own widened rule.
    """
    if '\n' in cmd or '`' in cmd or '$(' in cmd or '<(' in cmd:
        return cmd
    if not any(m in cmd for m in _SHELL_META):
        return _simple_rule(cmd)
    try:
        lex = shlex.shlex(_HARMLESS_REDIRECT_RE.sub('', ' ' + cmd), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return cmd
    parts, cur = [], []
    for tok in tokens + [';']:
        if tok in _OPERATORS:
            if not cur:
                return cmd
            parts.append(cur)
            cur = []
        elif tok and tok[0] in '<>':
            return cmd   # a redirect to a file writes it: keep the exact command
        else:
            cur.append(tok)
    rules = []
    for words in parts:
        if words[0] in _SHELL_WORDS:
            return cmd
        if words[0] == 'cd' and len(words) <= 2:
            continue   # Claude Code checks the directory itself
        rule = _words_rule(words)
        if rule is None:
            return cmd
        if rule not in rules:
            rules.append(rule)
    if not rules:
        return cmd
    return rules[0] if len(rules) == 1 else rules


def _simple_rule(cmd):
    try:
        words = shlex.split(cmd)
    except ValueError:
        return cmd
    return _words_rule(words) or cmd


def _words_rule(words):
    """-> 'prefix *' for one simple command, or None when it must stay exact."""
    i = 0
    while i < len(words) and _ASSIGN_RE.match(words[i]):
        i += 1
    words = words[i:]
    if not words:
        return None
    first = words[0]
    second = words[1] if len(words) > 1 else None
    if first in NO_WIDEN_FIRST or (first == 'git' and second in NO_WIDEN_GIT):
        return None
    if first in TWO_WORD:
        # No subcommand (git -C d push, python3 -c ..., node -e ...): 'git *' or 'python3 *' would allow anything.
        if second is None or second.startswith('-'):
            return None
        prefix = first + ' ' + second
    else:
        prefix = first
    return prefix + ' *'


def _propose_bash(ti):
    cmd = ti.get('command')
    if not isinstance(cmd, str):
        return ('Bash', None, False)
    cmd = cmd.strip()
    if not cmd or cmd == '*':
        return ('Bash', None, False)
    rule = _bash_rule(cmd)
    if not rule or rule == '*' or (isinstance(rule, list) and '*' in rule):
        return ('Bash', None, False)
    return ('Bash', rule, not _secret(cmd))


def _propose_file(tool, payload, ti):
    path = ti.get('file_path') or ti.get('notebook_path')
    if not isinstance(path, str) or not path:
        return (tool, None, False)
    cwd = payload.get('cwd')
    has_cwd = isinstance(cwd, str) and bool(cwd)
    if not os.path.isabs(path) and has_cwd:
        path = os.path.join(cwd, path)
    path = os.path.normpath(path)
    d = os.path.dirname(path)
    # Always absolute ('//abs/dir/**'): a single leading '/' is not reliably the project root
    # (a live deny rule Edit(/docs/x/**) did not match <project>/docs/x/).
    rule = '//' + d.lstrip('/') + '/**'
    parts = [p for p in path.split('/') if p]
    harness = any(parts[j] == '.claude' and parts[j + 1] == 'harness'
                  for j in range(len(parts) - 1))
    forever = not (_secret(path) or harness or '.git' in parts)
    return (tool, rule, forever)


def propose_rule(payload):
    tool = payload.get('tool_name') if isinstance(payload, dict) else None
    ti = _tool_input(payload)
    if tool == 'Bash':
        return _propose_bash(ti)
    if tool in FILE_TOOLS:
        return _propose_file(tool, payload, ti)
    if tool == 'WebFetch':
        url = ti.get('url')
        host = None
        if isinstance(url, str):
            try:
                host = urllib.parse.urlparse(url).hostname
            except ValueError:
                host = None
        if host:
            return ('WebFetch', 'domain:' + host, True)
        return ('WebFetch', None, False)
    return (tool, None, True)


def rule_label(tool_name, rule_content):
    if rule_content is None:
        return tool_name
    if isinstance(rule_content, list):
        return ' + '.join('%s(%s)' % (tool_name, r) for r in rule_content)
    return '%s(%s)' % (tool_name, rule_content)


def decision(choice, tool_name, rule_content, message=None):
    if choice in ('forever', 'once'):
        dec = {'behavior': 'allow'}
        if choice == 'forever':
            contents = rule_content if isinstance(rule_content, list) else [rule_content]
            rules = []
            for content in contents:
                rule = {'toolName': tool_name}
                if content is not None:
                    rule['ruleContent'] = content
                rules.append(rule)
            dec['updatedPermissions'] = [{
                'type': 'addRules',
                'rules': rules,
                'behavior': 'allow',
                'destination': 'localSettings',
            }]
    elif choice == 'deny':
        dec = {'behavior': 'deny', 'message': message or DENY_MESSAGE}
    else:
        return None
    return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest',
                                   'decision': dec}}


def _detail(tool, ti):
    if tool == 'Bash':
        v = ti.get('command')
    elif tool in FILE_TOOLS:
        v = ti.get('file_path') or ti.get('notebook_path')
    elif tool == 'WebFetch':
        v = ti.get('url')
    else:
        v = json.dumps(ti, default=str)
    if not isinstance(v, str):
        v = '' if v is None else str(v)
    return v[:300]


def handle(payload, ask):
    try:
        if not eligible(payload):
            return ''
        tool_name = payload['tool_name']
        tool, rule, forever_ok = propose_rule(payload)
        label = rule_label(tool, rule)
        detail = _detail(tool_name, _tool_input(payload))
        try:
            answer = ask(tool_name, detail, label, forever_ok,
                         project_root=payload.get('project_root') or os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd', ''),
                         session_id=payload.get('session_id', ''))
        except Exception:
            return ''
        if answer == 'forever' and not forever_ok:
            answer = 'once'
        d = decision(answer, tool, rule)
        return '' if d is None else json.dumps(d)
    except Exception:
        return ''
