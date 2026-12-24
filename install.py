#!/usr/bin/env python3
"""Install or update the agent harness in a project. Standard library only; safe to run again.

  python3 install.py                      (inside a public clone: set up the harness in the clone itself)
  python3 install.py --project-dir DIR --name NAME --layout "one line on what is where" \
      --check "CMD" [--check "CMD" ...] [--window 200000|1000000] [--ceiling-tokens 150000]
      [--resume docs/RESUME.md] [--no-codex] [--codex-rule "TEXT" ...] [--auto-tabs] [--no-wrapper]
      [--drop-legacy-guard] [--force] [--dry-run]

--drop-legacy-guard removes hook entries that call an older ctx_guard.py outside .claude/harness/ (the file stays).

What it writes (existing files that differ are kept unless --force; the new version then lands in
.claude/harness/incoming/ and the path is printed as CONFLICT):
  .claude/harness/        ctx_guard.py spend_guard.py tool_updates.py agent_watch.py codex_delegate.py harness.py CODEX.md config.json
                          route.py route_run.py ROUTING.md tests/test_guards.py tests/test_route.py tests/test_route_run.py
  .claude/agents/         explorer.md worker.md tester.md planner.md (an unsticker.md the installer wrote and nobody
                          changed is removed, with a copy in backup/)
  .claude/skills/         checkpoint/SKILL.md brainstorm/SKILL.md codex/SKILL.md
  .claude/commands/       tabs.md cookies.md uncookies.md update.md park.md unpark.md archive.md typo.md
  .claude/settings.json   the guard's hooks are merged in; every other hook is kept
  CLAUDE.md               one section between <!-- harness:begin --> and <!-- harness:end -->
  docs/RESUME.md, docs/STANDING.md   seeded when missing
  hx                      wrapper for .claude/harness/harness.py
  .gitignore              .claude/harness/state/, backup/, incoming/ and graphify-out/
  .git/hooks/post-commit  records each commit in the ticket log (only with a .git directory; a foreign hook is kept)
"""
import argparse
import ast
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

SKILL = os.path.dirname(os.path.abspath(__file__))
# The real skill folder. An install runs from an export of the last commit (SKILL is then that export) and the
# re-run gets HARNESS_SOURCE set to the folder it was exported from.
SOURCE = os.environ.get('HARNESS_SOURCE') or SKILL
TPL = os.path.join(SKILL, 'templates')
VERSION = '1.0.505'


def clone_version(skill):
    """Version of the clone in `skill`; a public clone with local-only commits gets a +local.<sha> suffix."""
    version = VERSION
    try:
        with open(os.path.join(skill, 'install.py'), encoding='utf-8') as f:
            m = re.search(r"^VERSION = '([^']+)'", f.read(), re.M)
        if m:
            version = m.group(1)
    except Exception:
        pass
    repo = SOURCE if skill == SKILL else skill   # an export of the last commit has no .git or PUBLIC_RELEASE
    if not os.path.exists(os.path.join(repo, 'PUBLIC_RELEASE')):
        return version
    try:
        ahead = subprocess.run(['git', 'rev-list', 'origin/main..local'], cwd=repo,
                               capture_output=True, text=True, timeout=30)
        if ahead.returncode != 0 or not ahead.stdout.strip():
            return version
        head = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=repo,
                              capture_output=True, text=True, timeout=30)
        sha = head.stdout.strip()
        if head.returncode != 0 or not sha:
            return version
        return version + '+local.' + sha
    except (OSError, subprocess.SubprocessError, ValueError):
        return version

SCOUT_FILES = ('code_scout.py', 'doc_scout.py', 'doc_checks.py', 'doc_dupes.py', 'design_scout.py', 'aug_input.py', 'review_store.py', 'session_send.py', 'quota_forecast.py', 'quota_autooff.py', 'token_ledger.py', 'session_view.py', 'session_wait.py')
HARNESS_DIR = '.claude/harness/'
CONSOLE_DIR = HARNESS_DIR + 'console/'
LOADER_TARGETS = (
    ('console/backend.py', 'agent_watch.py', HARNESS_DIR),
    ('console/backend.py', 'route.py', HARNESS_DIR),
    ('console/backend.py', 'planner_launch.py', HARNESS_DIR),
    ('console/backend.py', 'perm_console.py', HARNESS_DIR),
    ('console/backend.py', 'code_scout.py', CONSOLE_DIR),
    ('console/backend.py', 'doc_scout.py', CONSOLE_DIR),
    ('console/backend.py', 'design_scout.py', CONSOLE_DIR),
    ('console/backend.py', 'aug_input.py', CONSOLE_DIR),
    ('console/backend.py', 'review_store.py', CONSOLE_DIR),
)
MERGED = '<!-- harness: merged -->'   # last line of a project file that was merged by hand
OWNED = ('spend_guard.py', 'mempalace_lease.py', 'tool_updates.py', 'ctx_guard.py', 'agent_watch.py', 'codex_delegate.py', 'harness.py', 'rename_project.py', 'CODEX.md',
         'route.py', 'route_run.py', 'freeze.py', 'providers.py', 'tool_rules.py', 'ROUTING.md', 'tests/scratch_tmp.py', 'tests/test_guards.py', 'tests/test_tool_rules.py', 'tests/test_freeze.py', 'tests/test_providers.py', 'tests/test_typo.py', 'tests/test_agent_watch.py', 'tests/test_route.py', 'tests/test_route_run.py', 'web_route.py', 'tests/test_web_route.py',
         'session_pick.py', 'disk_guard.py', 'crash_recovery.py', 'transcript_repair.py',
         'gpu_lease.py', 'gpu_watchdog.py', 'tests/test_gpu_lease.py', 'tests/test_gpu_watchdog.py',
         'cpu_lease.py', 'tests/test_cpu_lease.py', 'tests/test_cpu_lease_run.py', 'tests/test_route_cpu.py',
         'queue_eta.py', 'tests/test_queue_eta.py', 'tests/test_cpu_lease_eta.py', 'tests/test_gpu_lease_eta.py',
         'announce.py', 'tests/test_announce.py', 'tests/test_announce_cli.py', 'tests/test_announce_failopen.py', 'tests/test_announce_guard.py',
         'session_api.py', 'tests/test_session_api.py',
         'tickets.py', 'ticket_cli.py', 'ticket_route.py',
         'tests/test_tickets.py', 'tests/test_ticket_cli.py', 'tests/test_ticket_hooks.py', 'tests/test_ticket_route.py',
         'proposer_daemon.py', 'proposer_inbox.py', 'tests/test_proposer_daemon.py', 'tests/test_proposer_daemon_life.py', 'tests/test_proposer_inbox.py',
         'proposer_profile.py', 'tests/test_proposer_cli.py', 'tests/test_proposer_inbox_score.py', 'tests/test_proposer_profile.py',
         'tests/test_proposer_score.py', 'tests/test_proposer_self_report.py',
         'park_override.py', 'tests/test_park_override.py', 'tests/test_park_override_remote.py',
         'quota_note.py', 'tests/test_quota_note.py',
         'tests/test_gpu_guard.py', 'tests/test_gpu_gates.py',
         'colab.py', 'colab_job.py', 'tests/test_colab.py', 'tests/test_colab_job.py',
         'tests/test_colab_job_watch.py', 'tests/test_colab_guard.py', 'tests/test_colab_cli.py',
         'disk_ledger.py', 'disk_cap.py', 'disk_preflight.py', 'cpu_preflight.py',
         'tests/test_disk_ledger.py', 'tests/test_disk_cap.py', 'tests/test_disk_preflight.py', 'tests/test_disk_hook.py', 'tests/test_disk_lease.py',
         'tests/test_disk_cli.py', 'tests/test_cpu_preflight.py', 'tests/test_spend_stop.py', 'tests/test_cpu_hook.py', 'tests/test_gpu_cpu_slot.py',
         'tests/test_transcript_repair.py', 'tests/test_session_pick.py', 'tests/test_disk_guard.py', 'tests/test_crash_recovery.py', 'tests/test_disk_gates.py', 'tests/test_start_resume.py',
         'perm_console.py', 'tests/test_perm_console.py', 'perm_popup.py', 'perm_popup_ask.py', 'perm_popup.ps1', 'tests/test_perm_popup.py', 'tests/test_perm_popup_ask.py',
         'planner_launch.py', 'tests/test_planner_launch.py', 'release_watch.py', 'tests/test_release_watch.py',
         'route_opinion.py', 'tests/test_route_opinion.py',
         'route_diag.py', 'route_steer.py', 'route_events.py',
         'tests/test_route_diag.py', 'tests/test_route_steer.py', 'tests/test_route_events.py',
         'contract_gate.py', 'provider_week.py', 'tests/test_contract_gate.py', 'tests/test_provider_week.py',
         'tests/test_spend_gemini.py', 'tests/test_spend_status.py',
         'selftest.py', 'release.py', 'week_notice.py', 'tests/test_selftest.py', 'tests/test_release.py',
         'tests/test_week_notice.py', 'tests/test_week_notice_text.py', 'tests/test_cli_wiring.py')   # replaced on update
HOOKS = [('SessionStart', 'start'), ('UserPromptSubmit', 'prompt'), ('PostToolUse', 'tool'), ('Stop', 'stop'),
         ('PreCompact', 'precompact'), ('PreToolUse', 'pre'),
         ('SubagentStart', 'agentstart'), ('SubagentStop', 'agentstop'), ('Notification', 'notify'), ('PermissionRequest', 'permission'),
         ('ConfigChange', 'config')]
STATUS_LINE = {
    'type': 'command',
    'command': 'python3 "$CLAUDE_PROJECT_DIR/.claude/harness/harness.py" statusline --render',
}


def _is_harness_statusline(entry):
    """True only when entry's command has a token with basename 'harness.py' immediately followed by 'statusline'."""
    if not isinstance(entry, dict):
        return False
    cmd = entry.get('command')
    if not isinstance(cmd, str):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    return any(os.path.basename(tokens[i]) == 'harness.py' and tokens[i + 1] == 'statusline'
               for i in range(len(tokens) - 1))

def _spend_defaults():
    """The spend defaults come from the template itself, so they cannot drift."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('_tpl_spend_guard', os.path.join(TPL, 'harness', 'spend_guard.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return json.loads(json.dumps(mod.DEFAULTS))


CODEX_DEFAULTS = {'resume_max_context': 150000, 'auto_compact_tokens': 120000,
                  'tool_output_tokens': 2500}


def merge_defaults(target, defaults):
    """Fill missing keys, including nested thresholds, without replacing overrides."""
    for key, value in defaults.items():
        if key not in target:
            target[key] = value
        elif isinstance(value, dict) and isinstance(target[key], dict):
            merge_defaults(target[key], value)


def check_local_imports(files, available, local=None):
    """Report unresolved imports of template modules in one directory."""
    if local is None:
        local = {os.path.splitext(os.path.basename(name))[0] for name in files}
    errors = []
    for name, source in files.items():
        try:
            tree = ast.parse(source, filename=name)
        except (SyntaxError, ValueError) as why:
            errors.append(f'install: {name}: cannot read/parse: {why}')
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                candidates = [node.module] if node.module else [alias.name for alias in node.names]
            else:
                continue
            for candidate in candidates:
                stem = candidate.split('.', 1)[0]
                if stem in local and stem not in available:
                    errors.append(f'install: {name}:{node.lineno}: missing local module {stem}')
    return errors


def check_loader_targets(installed, loader_sources=None):
    """Check the declared dynamic imports against their specific locations."""
    sources = loader_sources if loader_sources is not None else {}
    errors = []
    for loader, target, location in LOADER_TARGETS:
        if target in installed.get(location, ()):
            continue
        stem = os.path.splitext(target)[0]
        line = next((number for number, text in enumerate(sources.get(loader, '').splitlines(), 1)
                     if target in text or stem in text), 0)
        errors.append(f'install: {loader}:{line}: missing local module {stem}')
    return errors


def _run_import_checks(root, *, planned=False, prune=()):
    """Read template sources for the plan or installed sources after copying."""
    template_dirs = {
        HARNESS_DIR: ('harness', {name for name in OWNED if '/' not in name}),
        CONSOLE_DIR: ('console', {'backend.py', *SCOUT_FILES}),
    }
    errors = []

    def directory_files(path):
        try:
            with os.scandir(path) as entries:
                return {entry.name for entry in entries if entry.is_file() or entry.is_symlink()}
        except FileNotFoundError:
            return set()
        except OSError as why:
            errors.append(f'install: {path}: cannot read/parse: {why}')
            return set()

    installed = {}
    loader_sources = {}
    locations = set(template_dirs) | {location for _, _, location in LOADER_TARGETS}
    for location in sorted(locations):
        target_dir = os.path.join(root, location)
        names = directory_files(target_dir)
        template, copies = template_dirs.get(location, (None, set()))
        if planned:
            names.update(copies)
            names = {name for name in names if os.path.normpath(os.path.join(location, name)) not in prune}
        installed[location] = names
        if template is None:
            continue

        template_dir = os.path.join(TPL, template)
        local = {name[:-3] for name in directory_files(template_dir) if name.endswith('.py')}
        available = {name[:-3] for name in names if name.endswith('.py')}
        source_dir = template_dir if planned else target_dir
        sources = {}
        for name in sorted(copies & names if planned else names):
            if not name.endswith('.py'):
                continue
            try:
                with open(os.path.join(source_dir, name)) as stream:
                    sources[name] = stream.read()
            except (OSError, UnicodeDecodeError) as why:
                errors.append(f'install: {name}: cannot read/parse: {why}')
        errors.extend(check_local_imports(sources, available, local))
        if location == CONSOLE_DIR:
            loader_sources['console/backend.py'] = sources.get('backend.py', '')
    errors.extend(check_loader_targets(installed, loader_sources))
    return errors


# The console voice needs files the harness does not ship (same paths as templates/console/voice/tts.py).
VOICE_FILES = (
    ('ai-shared/voice/jarvis_ref.wav', 'your own reference voice clip; not shipped'),
    ('ai-shared/voice/jarvis_ref.txt', 'the transcript of that clip; not shipped'),
    ('ai-shared/models/piper/en_GB-alan-medium.onnx', 'Piper voice model; download it yourself'),
    ('ai-shared/models/hf', 'Hugging Face cache; filled on first run'),
)


def live_console_dirs(proc_root='/proc'):
    """The .claude/harness folders of every running console backend (from /proc, Linux only)."""
    found = set()
    for cmdline in glob.glob(os.path.join(proc_root, '[0-9]*', 'cmdline')):
        try:
            argv = open(cmdline, 'rb').read().split(b'\0')
        except OSError:
            continue
        for arg in argv:
            text = arg.decode('utf-8', 'replace')
            if text.endswith('/console/backend.py') and os.path.isabs(text):
                found.add(os.path.dirname(os.path.dirname(text)))
    return found


def sync_live_consoles(installed_console, live_dirs=None):
    """The running console may be another project's backend: a project's update gives it the new console files too,
    or a backend fix never reaches the console the owner is using until someone runs `./hx console update`
    (20261205-055412: 1.0.335 shipped, the live backend kept the old copy). backend.py is replaced
    atomically and the backend re-executes itself when it changes; the reload marker is touched as in --web-only."""
    if os.environ.get('HARNESS_NO_CONSOLE_SYNC'):
        return []
    done = []
    # session_api.py sits one level above console/: backend.py, session_send.py and aug_input.py load it from there.
    names = ['../session_api.py', 'backend.py', *SCOUT_FILES]
    voice = os.path.join(installed_console, 'voice')
    for base, dirs, files in os.walk(voice):
        dirs[:] = [x for x in dirs if x != '__pycache__']
        names += [os.path.relpath(os.path.join(base, f), installed_console) for f in files if not f.endswith('.pyc')]
    for target in sorted(live_dirs if live_dirs is not None else live_console_dirs()):
        console = os.path.join(target, 'console')
        if os.path.realpath(console) == os.path.realpath(installed_console):
            continue
        changed = []
        # backend.py last: its change makes the backend re-execute, so its siblings must already be new.
        for name in sorted(names, key=lambda n: n == 'backend.py'):
            src, dest = os.path.join(installed_console, name), os.path.join(console, name)
            if not os.path.isfile(src):
                continue
            data = open(src, 'rb').read()
            try:
                if open(dest, 'rb').read() == data:
                    continue
            except OSError:
                pass
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                staged = os.path.join(os.path.dirname(dest), '.%s.new' % os.path.basename(dest))
                with open(staged, 'wb') as fh:
                    fh.write(data)
                os.replace(staged, dest)
                changed.append(name)
            except OSError as e:
                print('console sync: %s in %s not written (%s)' % (name, target, e))
        if changed:
            try:
                os.makedirs(os.path.join(target, 'state'), exist_ok=True)
                open(os.path.join(target, 'state', 'console_reload'), 'a').close()
                os.utime(os.path.join(target, 'state', 'console_reload'))
            except OSError:
                pass
            print('console sync: running console in %s updated (%s)' % (target, ', '.join(changed)))
            done.append((target, changed))
    return done


def voice_files_note(home):
    """The user-supplied voice files missing under HOME, each with where it goes and how to get it; '' when none is."""
    missing = [(rel, how) for rel, how in VOICE_FILES if not os.path.exists(os.path.join(home, rel))]
    if not missing:
        return ''
    return '\n'.join(['console voice: these files are yours to supply:']
                     + ['  ~/%s  (%s)' % (rel, how) for rel, how in missing])


POST_COMMIT_MARKER = '# harness: ticket log-commit'
# git runs post-commit from the top of the work tree. The hook is silent and always exits 0.
POST_COMMIT_HOOK = ('#!/bin/sh\n' + POST_COMMIT_MARKER + '\n'
                    'python3 .claude/harness/ticket_cli.py log-commit >/dev/null 2>&1 || true\n'
                    'exit 0\n')


def install_post_commit_hook(root):
    """Write root/.git/hooks/post-commit, which records each commit in the ticket log. Returns a note, '' when there
    is none. Skipped without a .git directory; a hook without our marker line is kept; an error never stops the install."""
    try:
        git_dir = os.path.join(root, '.git')
        if not os.path.isdir(git_dir):
            return ''
        path = os.path.join(git_dir, 'hooks', 'post-commit')
        if os.path.lexists(path):
            with open(path, 'rb') as f:
                if POST_COMMIT_MARKER.encode() not in f.read().splitlines():
                    return 'post-commit hook kept (not ours)'
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(POST_COMMIT_HOOK.encode())
        os.chmod(path, 0o755)
    except Exception:
        pass
    return ''


CLONE_EXCLUDE = ('CLAUDE.md', '.claude/', 'hx', 'docs/inbox/', '.gitignore', 'docs/RESUME.md', '__pycache__/')


MEMPALACE_SERVER = 'mempalace-light'


def mempalace_idle_off(paths, dry_run=False):
    """Set MEMPALACE_MCP_IDLE_HOURS=0 on every mempalace-light MCP entry in `paths` (a Claude config JSON or a
    project .mcp.json: top-level mcpServers and each projects/<dir>/mcpServers). The server's idle watchdog
    (default 8 h, unset included) exits the process, and Claude Code never restarts an exited stdio server: after
    a park or a long wait the session had no MemPalace. Returns the files changed.
    A file is rewritten atomically and only when an entry changes; one that does not parse is left alone."""
    changed = []
    for path in paths:
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        tables = [data.get('mcpServers')]
        projects = data.get('projects')
        if isinstance(projects, dict):
            tables += [p.get('mcpServers') for p in projects.values() if isinstance(p, dict)]
        hit = False
        for table in tables:
            entry = table.get(MEMPALACE_SERVER) if isinstance(table, dict) else None
            if not isinstance(entry, dict):
                continue
            env = entry.get('env')
            if not isinstance(env, dict):
                env = entry['env'] = {}
            if env.get('MEMPALACE_MCP_IDLE_HOURS') != '0':
                env['MEMPALACE_MCP_IDLE_HOURS'] = '0'
                hit = True
        if not hit:
            continue
        changed.append(path)
        if dry_run:
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        fd, tmp = tempfile.mkstemp(prefix='.mempalace.', dir=os.path.dirname(os.path.abspath(path)))
        try:
            with os.fdopen(fd, 'w') as out:
                json.dump(data, out, indent=2)
                out.write('\n')
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return changed


def setup_clone(skill, self_host=True):
    """Set up a public clone of the skill: local branch, private excludes, CLAUDE.md, own harness.
    Returns the notes; [] when all is well or when skill is not a public clone (no PUBLIC_RELEASE)."""
    if not os.path.exists(os.path.join(skill, 'PUBLIC_RELEASE')):
        return []

    def git(*args):
        return subprocess.run(['git', '-C', skill] + list(args), capture_output=True, text=True)

    if not os.path.exists(os.path.join(skill, '.git')):
        return ['clone setup skipped: %s has no .git' % skill]
    if git('remote', 'get-url', 'origin').returncode != 0:
        return ['clone setup skipped: no origin remote']
    if git('status', '--porcelain', '--untracked-files=no').stdout.strip():
        return ['clone setup skipped: tracked files have uncommitted changes']
    head = git('symbolic-ref', '-q', '--short', 'HEAD')
    branch = head.stdout.strip() if head.returncode == 0 else ''
    if not branch:
        return ['clone setup skipped: HEAD is detached; check out main first']
    if branch not in ('main', 'local'):
        return ['clone setup skipped: on branch %s, not main or local' % branch]

    notes = []
    exclude = os.path.join(skill, '.git', 'info', 'exclude')
    old = open(exclude, errors='ignore').read() if os.path.exists(exclude) else ''
    need = [l for l in CLONE_EXCLUDE if l not in old.split('\n')]
    if need:
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, 'a') as f:
            f.write(('' if old.endswith('\n') or not old else '\n') + '\n'.join(need) + '\n')

    has_local = git('show-ref', '--verify', '--quiet', 'refs/heads/local').returncode == 0
    if not has_local and branch == 'main':
        r = git('checkout', '-q', '-b', 'local', '--track', 'origin/main')
        if r.returncode != 0:
            notes.append('clone setup: could not create branch local: %s' % r.stderr.strip())

    doc = os.path.join(skill, 'CLAUDE.md')
    tpl = os.path.join(skill, 'templates', 'CLAUDE.public-home.md')
    if not os.path.exists(doc):
        if os.path.exists(tpl):
            shutil.copyfile(tpl, doc)
        else:
            notes.append('clone setup: templates/CLAUDE.public-home.md is missing; no CLAUDE.md written')

    if self_host and not os.path.exists(os.path.join(skill, '.claude', 'harness', 'config.json')):
        r = subprocess.run([sys.executable, os.path.join(skill, 'install.py'), '--project-dir', skill, '--self-host'])
        if r.returncode != 0:
            notes.append('clone setup: self-host install failed (exit %d)' % r.returncode)
    return notes


def render_template(name, fill):
    t = open(os.path.join(TPL, name)).read()
    for k, v in fill.items():
        t = t.replace(k, v)
    return t


def agents_md_block(section):
    begin, _, body = section.partition('\n')
    body, end, _ = body.rpartition('<!-- harness:end -->')
    marker = '<!-- generated file: source templates/CLAUDE.section.md; rebuild with ./hx update; do not edit inside -->'
    return f'{begin}\n{marker}\n{body}{end}'.encode('utf-8')


def splice_agents_md(old, block):
    if old is None:
        return block
    match = re.search(rb'<!-- harness:begin.*?<!-- harness:end -->', old, re.S)
    if match:
        return old[:match.start()] + block + old[match.end():]
    separator = b'\r\n' if b'\r\n' in old else b'\n'
    return old + separator + block


def _run_from_head():
    """Re-run this install from an export of SKILL's last commit, never its working tree. Returns the exit code."""
    tmp = tempfile.mkdtemp(prefix='hx-head-')
    try:
        git = tar = None
        reason = ''
        try:
            # Only the paths the last commit holds: git archive refuses a pathspec that matches nothing, and a
            # clone may lack tests/console (2026-12-16: test_public_home clean merge got no version, no install).
            paths = ['install.py', 'templates', 'tests/console']
            ls = subprocess.run(['git', '-C', SKILL, 'ls-tree', '--name-only', 'HEAD', '--'] + paths,
                                capture_output=True, text=True, timeout=30)
            held = set(ls.stdout.split()) if ls.returncode == 0 else set(paths)
            paths = [p for p in paths if p in held] or paths
            git = subprocess.Popen(['git', '-C', SKILL, 'archive', 'HEAD'] + paths,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            tar = subprocess.Popen(['tar', '-x', '-C', tmp], stdin=git.stdout, stderr=subprocess.PIPE)
            git.stdout.close()
            tar_err = tar.communicate()[1]
            git_err = git.stderr.read()
            git.stderr.close()
            git.wait()
            if git.returncode != 0:
                reason = git_err.decode(errors='replace') or 'git archive exited %d' % git.returncode
            elif tar.returncode != 0:
                reason = tar_err.decode(errors='replace') or 'tar exited %d' % tar.returncode
        except OSError as exc:
            reason = str(exc) or exc.__class__.__name__
            if git is not None and git.poll() is None:
                git.kill()
                git.wait()
        if reason:
            reason = '; '.join(l.strip() for l in reason.splitlines() if l.strip())
            print('install: could not export the last commit of %s: %s' % (SKILL, reason), file=sys.stderr)
            return 1
        env = dict(os.environ, HARNESS_HEAD_EXPORT='1', HARNESS_SOURCE=SKILL)
        return subprocess.run([sys.executable, os.path.join(tmp, 'install.py')] + sys.argv[1:], env=env).returncode
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--project-dir', help='the project to install into (default: the current folder; '
                    'with no --project-dir inside a public clone, the clone itself)')
    ap.add_argument('--name')
    ap.add_argument('--layout')
    ap.add_argument('--check', action='append', default=[])
    ap.add_argument('--window', type=int)
    ap.add_argument('--ceiling-tokens', type=int)
    ap.add_argument('--resume')
    ap.add_argument('--claude-cmd', help='command ./hx start types to launch Claude Code (default: claude)')
    ap.add_argument('--no-codex', action='store_true')
    ap.add_argument('--codex-rule', action='append', default=[])
    ap.add_argument('--auto-tabs', action='store_true')
    ap.add_argument('--no-wrapper', action='store_true')
    ap.add_argument('--drop-legacy-guard', action='store_true')
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--self-host', action='store_true',
                    help='install into the skill folder itself (its git must ignore .claude/ and hx)')
    ap.add_argument('--print-version', action='store_true',
                    help='print this clone\'s version and exit')
    ap.add_argument('--setup-clone', action='store_true',
                    help='set up this public clone (local branch, private excludes, CLAUDE.md, own harness) and exit')
    a = ap.parse_args()

    # Installs come from the last commit, never the working tree (ticket 20261216-085417). Only a run of
    # install.py as a script re-runs from the export; main() called in-process (tests patch this module) does not.
    # A run aimed at the skill folder itself installs nothing from the working tree into another project: it is
    # refused below, or (bare run in a public clone) becomes a self-host, so it needs no export either.
    target = os.path.abspath(a.project_dir or os.getcwd())
    into_skill = not a.print_version and os.path.commonpath([target, SKILL]) == SKILL
    if (os.path.exists(os.path.join(SKILL, '.git')) and 'HARNESS_HEAD_EXPORT' not in os.environ
            and not a.self_host and not a.setup_clone and not into_skill and __name__ == '__main__'):
        sys.exit(_run_from_head())

    if a.print_version:
        print(clone_version(SKILL))
        sys.exit(0)
    if a.setup_clone:
        for note in setup_clone(SKILL):
            print(note)
        sys.exit(0)

    bare_clone = False
    if a.project_dir is None:
        cwd = os.path.abspath(os.getcwd())
        if os.path.commonpath([cwd, SOURCE]) == SOURCE and os.path.exists(os.path.join(SOURCE, 'PUBLIC_RELEASE')):
            # A bare run inside a public clone: the clone is the first project. Set it up (local branch,
            # excludes, CLAUDE.md), then install the harness into it as a self-host.
            notes = setup_clone(SOURCE, self_host=False)
            for note in notes:
                print(note)
            if any('skipped' in n for n in notes):
                sys.exit('install stopped; fix the note above and run python3 install.py again')
            a.self_host = True
            a.project_dir = SOURCE
            bare_clone = True
        else:
            a.project_dir = cwd
    root = os.path.abspath(a.project_dir)
    if not os.path.isdir(root):
        sys.exit('no such directory: ' + root)
    if a.self_host:
        if root != SOURCE:
            sys.exit('--self-host is only for the skill folder itself: ' + SOURCE)
        unignored = [p for p in ('.claude/harness/config.json', 'hx')
                     if subprocess.run(['git', '-C', root, 'check-ignore', '-q', p]).returncode != 0]
        if unignored:
            sys.exit('--self-host needs the skill repository to ignore .claude/ and hx (not ignored: %s)'
                     % ', '.join(unignored))
    elif os.path.commonpath([root, SOURCE]) == SOURCE or root == os.path.expanduser('~'):
        sys.exit('refusing to install into the skill folder or the home directory')
    hdir = os.path.join(root, os.path.normpath(HARNESS_DIR))
    stamp = time.strftime('%Y%m%d-%H%M%S')
    log = []

    def rel(p):
        return os.path.relpath(p, root)

    def backup(path):
        dst = os.path.join(hdir, 'backup', stamp, rel(path))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(path, dst)

    mpath0 = os.path.join(hdir, 'installed.json')     # hash of every file as the installer wrote it
    try:
        manifest = json.load(open(mpath0))
    except Exception:
        manifest = {}

    def digest(s):
        return hashlib.sha256(s.encode()).hexdigest()

    def put(path, text, owned=False, mode=None):
        """-> written | same | conflict"""
        old = None
        if os.path.exists(path):
            old = open(path, errors='ignore').read()
        if old == text:
            manifest[rel(path)] = digest(text)
            log.append(('SAME', rel(path)))
            return 'same'
        if old is not None and manifest.get(rel(path)) == digest(old):
            owned = True                         # untouched since the installer wrote it: safe to update
        if old is not None and MERGED in old and not a.force:
            log.append(('SAME', rel(path)))      # merged by hand and marked: the project's version stands
            return 'same'
        if old is not None and not (owned or a.force):
            inc = os.path.join(hdir, 'incoming', rel(path))
            if not a.dry_run:
                os.makedirs(os.path.dirname(inc), exist_ok=True)
                open(inc, 'w').write(text)
            log.append(('CONFLICT', '%s (yours kept; new version: %s)' % (rel(path), rel(inc))))
            return 'conflict'
        if not a.dry_run:
            if old is not None:
                backup(path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, 'w').write(text)
            if mode:
                os.chmod(path, mode)
        manifest[rel(path)] = digest(text)
        log.append(('UPDATED' if old is not None else 'NEW', rel(path)))
        return 'written'

    old_agent = os.path.join(root, '.claude', 'agents', 'unsticker.md')
    old_agent_rel = rel(old_agent)

    def should_prune_old_agent():
        with open(old_agent, errors='ignore') as stream:
            unchanged = manifest.get(old_agent_rel) == digest(stream.read())
        return unchanged or a.force

    def require_imports(**kwargs):
        errors = _run_import_checks(root, **kwargs)
        if errors:
            print(*errors, sep='\n', file=sys.stderr)
            sys.exit(1)

    prune = {old_agent_rel} if os.path.exists(old_agent) and should_prune_old_agent() else set()
    require_imports(planned=True, prune=prune)

    # ---- config: what is given wins, what exists is kept, the rest is default
    cpath = os.path.join(hdir, 'config.json')
    try:
        cfg = json.load(open(cpath))
    except Exception:
        cfg = {}
    before = json.dumps(cfg, sort_keys=True)
    cfg['project'] = a.name or cfg.get('project') or os.path.basename(root)
    cfg['layout'] = a.layout or cfg.get('layout') or 'see CLAUDE.md'
    if a.check:
        cfg['checks'] = a.check
    cfg.setdefault('checks', [])
    cfg['window'] = a.window or cfg.get('window') or 200000
    if a.ceiling_tokens or a.window or 'ceiling' not in cfg:
        cfg['ceiling'] = round(min(0.6, (a.ceiling_tokens or 150000) / cfg['window']), 3)
    cfg['resume'] = a.resume or cfg.get('resume') or 'docs/RESUME.md'
    cfg.setdefault('tmux_session', re.sub(r'\W', '-', cfg['project']).lower())
    cfg.setdefault('write_commands', [])
    cfg.setdefault('disk_warn_gib', 50)   # disk guard: absolute GiB only, an owner value is never overwritten
    cfg.setdefault('disk_trip_gib', 20)
    cfg.setdefault('disk_check_s', 60)
    cfg.setdefault('gpu_poll_s', 5)
    cfg.setdefault('cpu_slots', 2)   # cpu lease: matches cpu_lease.DEFAULTS, an owner value is never overwritten
    cfg.setdefault('cpu_min_free_gib', 8)
    cfg.setdefault('cpu_busy_pct', 80)
    cfg.setdefault('cpu_warn_ram_pct', 50)
    cfg.setdefault('cpu_force_after_min', 10)
    cfg.setdefault('cpu_max_jobs', 4)   # cpu pre-flight: an unwrapped -j/--jobs above this is refused (owner 2026-12-17)
    cfg.setdefault('cpu_poll_s', 2)
    cfg.setdefault('gpu_total_mib', 16384)
    cfg.setdefault('gpu_busy_mib', 3000)
    cfg.setdefault('gpu_busy_util', 50)
    cfg.setdefault('gpu_tick_s', 2)
    cfg.setdefault('gpu_drift_s', 8)
    cfg.setdefault('gpu_spill_mib', 512)
    cfg.setdefault('gpu_smi_stall_s', 10)
    cfg.setdefault('gpu_kill_grace_s', 5)
    cfg.setdefault('gpu_guard', {'patterns': [], 'allow': []})
    cfg.setdefault('crash_recent_h', 12)
    cfg.setdefault('colab_gpu', 'T4')
    cfg.setdefault('colab_cu_floor', 20)
    cfg.setdefault('colab_cu_month', 200)
    cfg.setdefault('colab_cap_min', 120)
    cfg.setdefault('colab_cap_max_min', 720)
    cfg.setdefault('colab_check_s', 60)
    cfg.setdefault('colab_approval_min', 30)
    cfg['claude_cmd'] = a.claude_cmd or cfg.get('claude_cmd') or 'claude'
    codex = cfg.setdefault('codex', {})
    if a.no_codex:
        codex['enabled'] = False
    codex.setdefault('enabled', True)
    if codex.get('model') == 'gpt-6.1-sol':   # old default: move to the router's resident model
        codex['model'] = 'gpt-6.2-sol'
    codex.setdefault('model', 'gpt-6.2-sol')
    # 'gpt-6.2-sol' is the built-in id; codex_delegate maps it to the effective (maybe adopted) id at run time
    codex.pop('plan_first_models', None)   # retired: slice handling is decided by the harness alone
    if a.codex_rule:
        codex['rules'] = a.codex_rule
    codex.setdefault('rules', [])
    merge_defaults(codex, CODEX_DEFAULTS)
    merge_defaults(cfg.setdefault('spend', {}), _spend_defaults())
    merge_defaults(cfg.setdefault('console', {}), {'project_roots': ['~', '~/projects']})
    cfg['source'] = SOURCE
    if os.path.exists(os.path.join(cfg['source'], 'PUBLIC_RELEASE')) and 'labs' not in cfg:
        cfg['labs'] = {'codex': False, 'gemini': False}   # public install: Claude only until a lab is turned on
    cfg['harness_version'] = clone_version(SKILL)
    if json.dumps(cfg, sort_keys=True) != before:
        if not a.dry_run:
            os.makedirs(hdir, exist_ok=True)
            if os.path.exists(cpath):
                backup(cpath)
            open(cpath, 'w').write(json.dumps(cfg, indent=1) + '\n')
        log.append(('UPDATED' if before != '{}' else 'NEW', rel(cpath)))

    window, ceiling = cfg['window'], cfg['ceiling']
    checks = ', '.join('`%s`' % c for c in cfg['checks']) if cfg['checks'] else \
        'none recorded yet (add them to `.claude/harness/config.json` and run the installer again)'
    fill = {
        '@@PROJECT@@': cfg['project'], '@@WING@@': ''.join(c for c in cfg['project'].lower() if c.isalnum()) or 'project',
        '@@LAYOUT@@': cfg['layout'].rstrip('.'), '@@CHECKS@@': checks,
        '@@RESUME@@': cfg['resume'], '@@WINDOW_K@@': str(window // 1000),
        '@@CEILING_PCT@@': '%g' % round(ceiling * 100, 1), '@@CEILING_K@@': str(int(window * ceiling) // 1000),
        '@@SOFT_K@@': str(int(window * ceiling * 0.8) // 1000), '@@HARD_K@@': str(int(window * ceiling * 4 / 3) // 1000),
    }

    def render(name):
        return render_template(name, fill)

    # ---- tools (owned by the harness: replaced on update, old copy in backup/)
    for f in OWNED:
        put(os.path.join(hdir, f), render('harness/' + f), owned=True)
    # Console backend and portable acceptance fixture; Windows builds remain manual.
    put(os.path.join(hdir, 'console', 'backend.py'), render('console/backend.py'), owned=True)
    # The code and doc scouts go beside backend.py too: the backend loads them from its own directory.
    for name in SCOUT_FILES:
        put(os.path.join(hdir, 'console', name), render('console/' + name), owned=True)
    # `./hx console shot` runs this beside backend.py (headless PrintWindow capture; no focus, no input).
    put(os.path.join(hdir, 'console', 'capture-window.ps1'), render('console/capture-window.ps1'), owned=True)
    # The Jarvis voice worker goes beside backend.py (the backend starts it from there), as in `console update`.
    voice_src = os.path.join(TPL, 'console', 'voice')
    for base, dirs, files in os.walk(voice_src):
        dirs[:] = sorted(x for x in dirs if x != '__pycache__')
        for name in sorted(files):
            if name.endswith('.pyc'):
                continue
            source = os.path.join(base, name)
            put(os.path.join(hdir, 'console', 'voice', os.path.relpath(source, voice_src)), open(source).read(), owned=True)
    note = voice_files_note(os.path.expanduser('~'))
    if note:
        print(note)
    claude_dir = os.environ.get('CLAUDE_CONFIG_DIR')
    mcp_files = [os.path.join(claude_dir, '.claude.json') if claude_dir else os.path.expanduser('~/.claude.json'),
                 os.path.join(root, '.mcp.json')]
    for path in mempalace_idle_off(mcp_files, dry_run=a.dry_run):
        print('%s: %s idle exit turned off (MEMPALACE_MCP_IDLE_HOURS=0); a running session picks it up after '
              '/mcp reconnect or a restart' % (path, MEMPALACE_SERVER))
    put(os.path.join(hdir, 'tests', 'console', 'fixture.py'),
        open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tests', 'console', 'fixture.py')).read(), owned=True)
    # ---- agents, skills, command (the project may have its own: kept unless --force)
    # the unsticker role was replaced by the planner (1.0.42): drop the old file only when it is still as installed
    if os.path.exists(old_agent):
        if should_prune_old_agent():
            if not a.dry_run:
                backup(old_agent)
                os.remove(old_agent)
            manifest.pop(rel(old_agent), None)
            log.append(('REMOVED', rel(old_agent)))
        else:
            log.append(('CONFLICT', '%s (changed by hand; the role is gone, delete it yourself)' % rel(old_agent)))
    for f in ('agents/explorer.md', 'agents/worker.md', 'agents/tester.md', 'agents/planner.md',
              'skills/checkpoint/SKILL.md', 'skills/brainstorm/SKILL.md', 'commands/tabs.md', 'commands/cookies.md', 'commands/uncookies.md', 'commands/update.md', 'commands/park.md', 'commands/unpark.md', 'commands/archive.md', 'commands/typo.md', 'commands/gemini.md', 'commands/gpu.md') + (('skills/codex/SKILL.md',) if codex['enabled'] else ()):
        put(os.path.join(root, '.claude', f), render(f))
    if not a.no_wrapper:
        put(os.path.join(root, 'hx'), '#!/bin/sh\n# harness driver: ./hx status | verify | tabs | panes | start | codex ...\n'
            'exec python3 "$(dirname "$0")/.claude/harness/harness.py" "$@"\n', mode=0o755)

    # ---- settings.json: merge the hooks
    spath = os.path.join(root, '.claude', 'settings.json')
    try:
        settings = json.load(open(spath)) if os.path.exists(spath) else {}
    except ValueError:
        sys.exit('STOP: %s is not valid JSON; fix it by hand, then run again' % rel(spath))
    sbefore = json.dumps(settings, sort_keys=True)
    hooks = settings.setdefault('hooks', {})
    legacy = []
    for event, mode in HOOKS + [('SessionStart', 'update'), ('SessionStart', 'graph')] + ([('SessionStart', 'tabs')] if a.auto_tabs else []):
        groups = hooks.setdefault(event, [])
        if a.drop_legacy_guard:
            for g in groups:
                g['hooks'] = [h for h in g.get('hooks', []) if not re.search(r'(?<!harness/)ctx_guard\.py', h.get('command', ''))]
            groups[:] = [g for g in groups if g.get('hooks')]
        cmds = [h.get('command', '') for g in groups for h in g.get('hooks', [])]
        legacy += ['%s: %s' % (event, c) for c in cmds if re.search(r'(?<!harness/)ctx_guard\.py', c)]
        if mode == 'tabs':
            cmd = '[ -n "$TMUX" ] && python3 "$CLAUDE_PROJECT_DIR/.claude/harness/harness.py" tabs >/dev/null 2>&1; exit 0'
            present = any('harness/harness.py" tabs' in c for c in cmds)
        elif mode == 'graph':
            cmd = 'python3 "$CLAUDE_PROJECT_DIR/.claude/harness/harness.py" graph --hook >/dev/null 2>&1; exit 0'
            present = any('harness/harness.py" graph' in c for c in cmds)
        elif mode == 'update':
            cmd = 'python3 "$CLAUDE_PROJECT_DIR/.claude/harness/harness.py" update --hook 2>/dev/null; exit 0'
            present = any('harness/harness.py" update' in c for c in cmds)
        else:
            cmd = 'python3 "$CLAUDE_PROJECT_DIR/.claude/harness/ctx_guard.py" ' + mode
            present = any('harness/ctx_guard.py' in c and c.rstrip().endswith(mode) for c in cmds)
        tmo = 60 if mode == 'update' else 600 if mode == 'permission' else 30 if mode == 'pre' else 10
        if not present:
            groups.append({'hooks': [{'type': 'command', 'command': cmd, 'timeout': tmo}]})
        elif mode == 'pre':
            # Owner 2026-12-17: the disk and CPU pre-flight checks need up to 30 s; raise an older 10 s hook.
            for g in groups:
                for h in g.get('hooks', []):
                    c = h.get('command', '')
                    if 'harness/ctx_guard.py' in c and c.rstrip().endswith(' pre') and h.get('timeout', 0) < 30:
                        h['timeout'] = 30
    # Owner 2026-11-21: an idle window always compacts before the 1-hour prompt cache expires. Claude Code's
    # Claude Code's own idle compaction (~54 idle minutes) only runs for a window of at least this many tokens.
    # 100000 is the owner's value; never change it without the owner's say.
    settings.setdefault('env', {})['CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS'] = '100000'
    # Owner 2026-12-16: Left on an empty prompt opens Claude Code's agent view (a list of every session), which
    # contradicts the harness's own session management (tmux panes, the console). Turned off in every project.
    settings['env']['CLAUDE_CODE_DISABLE_AGENT_VIEW'] = '1'
    # Owner 2026-12-15: Claude Code 2.1.347 defaults to its fullscreen (alt-screen) renderer, which leaves a tmux
    # pane with no scrollback (wheel and PageUp scroll nothing) and capture-pane with only the visible screen.
    # The classic renderer keeps tmux scrollback.
    settings['env']['CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN'] = '1'
    if settings.get('idleCompaction') is False:
        del settings['idleCompaction']
    # Owner 2026-12-22: a per-project status line, empty until `./hx statusline full`. A foreign one is never replaced.
    if 'statusLine' not in settings or _is_harness_statusline(settings.get('statusLine')):
        settings['statusLine'] = dict(STATUS_LINE)
    else:
        print('note: %s has its own statusLine; left untouched (./hx statusline has no effect here)' % rel(spath))
    if json.dumps(settings, sort_keys=True) != sbefore:
        if not a.dry_run:
            if os.path.exists(spath):
                backup(spath)
            os.makedirs(os.path.dirname(spath), exist_ok=True)
            open(spath, 'w').write(json.dumps(settings, indent=2) + '\n')
        log.append(('UPDATED' if sbefore != '{}' else 'NEW', rel(spath) + ' (hooks merged)'))
    else:
        log.append(('SAME', rel(spath)))
    for l in legacy:
        log.append(('LEGACY', 'older context guard hook still wired (run again with --drop-legacy-guard): ' + l))

    # ---- CLAUDE.md section
    mpath = os.path.join(root, 'CLAUDE.md')
    block = render('CLAUDE.section.md').strip() + '\n'
    existed = os.path.exists(mpath)
    md = open(mpath).read() if os.path.exists(mpath) else '# %s\n\n%s\n' % (cfg['project'], cfg['layout'])
    m = re.search(r'<!-- harness:begin.*?<!-- harness:end -->\n?', md, re.S)
    new = md[:m.start()] + block + md[m.end():] if m else md.rstrip('\n') + '\n\n' + block
    if new != md or not existed:
        if not a.dry_run:
            if os.path.exists(mpath):
                backup(mpath)
            open(mpath, 'w').write(new)
        log.append(('UPDATED' if existed else 'NEW', 'CLAUDE.md (harness section)'))
    else:
        log.append(('SAME', 'CLAUDE.md'))
    for head in ('## Agent tree', '## Token rules', 'Context ceiling'):
        outside = (new[:new.find('<!-- harness:begin')] + new[new.find('<!-- harness:end -->'):])
        if head in outside:
            log.append(('LEGACY', 'CLAUDE.md has an older "%s" section outside the harness block; merge its project-specific '
                                  'lines and delete the duplicate' % head))

    # ---- AGENTS.md section
    apath = os.path.join(root, 'AGENTS.md')
    old_agents = None
    if os.path.exists(apath):
        with open(apath, 'rb') as f:
            old_agents = f.read()
    new_agents = splice_agents_md(old_agents, agents_md_block(render('CLAUDE.section.md')))
    if new_agents != old_agents:
        if not a.dry_run:
            if old_agents is not None:
                backup(apath)
            with open(apath, 'wb') as f:
                f.write(new_agents)
        log.append(('UPDATED' if old_agents is not None else 'NEW', 'AGENTS.md (harness section)'))
    else:
        log.append(('SAME', 'AGENTS.md'))

    # ---- seeds
    rpath = os.path.join(root, cfg['resume'])
    today = time.strftime('%Y-%m-%d %H:%M')
    if not os.path.exists(rpath):
        put(rpath, '# Resume log\n\nCheckpoint blocks, newest last. The last block is put in context at session start.\n\n'
            '## CP0 (%s) harness installed -- safe to /compact\n- ITEMS: agent harness %s: WRITTEN, not yet committed.\n'
            '- RUNNING: none\n- UNVERIFIED: no project work recorded yet.\n- NEXT: the first task.\n' % (today, VERSION))
    elif '\n## CP' not in '\n' + open(rpath, errors='ignore').read():
        log.append(('LEGACY', '%s has no "## CP<n>" block; append one that restates the current state' % cfg['resume']))
    spath2 = os.path.join(root, 'docs', 'STANDING.md')
    if not os.path.exists(spath2):
        put(spath2, '# Standing rules\n\nOwner instructions that last beyond one task, dated, in the owner\'s words where they set '
            'a rule. A new one is written here in the same turn it is given.\n\n## Always\n\n(none yet)\n')
    gpath = os.path.join(root, '.gitignore')
    gi = open(gpath).read() if os.path.exists(gpath) else ''
    need = [l for l in ('.claude/harness/state/', '.claude/harness/backup/', '.claude/harness/incoming/', 'graphify-out/') if l not in gi.split('\n')]
    if need:
        if not a.dry_run:
            open(gpath, 'w').write(gi + ('' if gi.endswith('\n') or not gi else '\n') + '\n'.join(need) + '\n')
        log.append(('UPDATED' if gi else 'NEW', '.gitignore (+%d lines)' % len(need)))

    if not a.dry_run and os.path.isdir(hdir):
        open(mpath0, 'w').write(json.dumps(manifest, indent=1, sort_keys=True) + '\n')
    if not a.dry_run:
        require_imports()
        sync_live_consoles(os.path.join(hdir, 'console'))
        note = install_post_commit_hook(root)
        if note:
            print('note: ' + note)
    order =['CONFLICT', 'LEGACY', 'NEW', 'UPDATED', 'SAME']
    for kind in order:
        items = [x for k, x in log if k == kind]
        if kind == 'SAME':
            if items:
                print('SAME     %d file(s) already current' % len(items))
            continue
        for x in items:
            print('%-8s %s' % (kind, x))
    n = sum(1 for k, _ in log if k in ('CONFLICT', 'LEGACY'))
    print('%sharness %s: %d to resolve by hand%s' % ('DRY RUN, nothing written. ' if a.dry_run else '', VERSION, n,
                                                     '' if a.dry_run else '; next: ./hx verify'))
    if bare_clone and not a.dry_run:
        print('the harness is installed in this clone. Next: ./hx verify, then ./hx console and click New project '
              'to make your first project and session')
    if not a.dry_run and not a.self_host and os.path.exists(os.path.join(SOURCE, 'PUBLIC_RELEASE')):
        for note in setup_clone(SOURCE):
            print(note)
    return 0


if __name__ == '__main__':
    sys.exit(main())
