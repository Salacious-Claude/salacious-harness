#!/usr/bin/env python3
"""hx rename: move a harness project to a new folder and name without breaking its links.

  ./hx rename NEW_NAME [--to /abs/new/path] [--apply] [--no-link] [--tmux NAME] [--keep-prose]
  ./hx rename --undo [MANIFEST]
  ./hx rename --drop-link [MANIFEST]
  ./hx rename NEW_NAME --apply --when-claude-exits   (from inside the Claude session, as its last tool call)

Without --apply it is a dry run: it prints every move and rewrite and changes nothing.
Run it from outside the project (cd ~) with no Claude or Codex process in the project.

What moves: the folder; Claude's per-project dir ($CLAUDE_CONFIG_DIR/projects/<slug>: transcripts,
memory); the projects[...] keys in .claude.json; git worktree links (git worktree repair).
What is rewritten (exact old path -> new path, old slug -> new slug): the live harness config and
state files in REWRITE. The name itself changes in config.json "project", "tmux_session", the
CLAUDE.md title and .claude/agents/*.md (unless --keep-prose). Everything else that still names the
old path (history, generated files, Codex history, files outside the project) is reported, never
edited. The old path becomes a symlink to the new one (unless --no-link).
Every step goes into a manifest under $CLAUDE_CONFIG_DIR/harness/renames/, which --undo reverses.

--when-claude-exits: a detached helper types /exit into the session's tmux pane, waits for Claude Code to
end, closes the agent feed windows, renames the tmux session instead of stopping it, applies the rename and
resumes the same session at the new path (on a failure: undo, and resume at the old path). Claude Code's
/rename NAME triggers the offer: the hooks and the spend watcher see the session title change (title_offer).
"""
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))

# live files read back by the harness: path and slug are rewritten exactly
REWRITE = ['.claude/harness/config.json', '.claude/harness/state/sessions/*.json',
           '.claude/harness/state/spend/accounting.json', '.claude/settings.json', '.claude/settings.local.json']
# where the "left" scan looks for the old path inside the project (report only)
SCAN_IN = ['CLAUDE.md', 'AGENTS.md', 'docs', '.claude', 'hx']
SCAN_SKIP = ('.git', 'node_modules', 'backup', '__pycache__')
BLOCKERS = re.compile(r'^(claude|node|codex|MainThread)$')


def slug(path):
    """Claude Code's project dir name: every non-alphanumeric character becomes '-'."""
    return re.sub(r'[^A-Za-z0-9]', '-', path)


def md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def write_atomic(path, data):
    mode = os.stat(path).st_mode & 0o7777 if os.path.exists(path) else 0o644
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.rename-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def bounded(s):
    """Match s only where it is not part of a longer path or name (Github-Management, not -Old)."""
    return re.compile(r'(?<![A-Za-z0-9_.-])' + re.escape(s) + r'(?![A-Za-z0-9_.-])')


def tmux_name(name):
    return re.sub(r'\W', '-', name).lower()


def tree_pids(procs, roots):
    """roots and all their descendants, from procs ({pid, ppid})."""
    kids = {}
    for p in procs:
        kids.setdefault(p['ppid'], []).append(p['pid'])
    seen, stack = set(), list(roots)
    while stack:
        q = stack.pop()
        if q not in seen:
            seen.add(q)
            stack += kids.get(q, [])
    return seen


class Env:
    """Everything that touches processes, tmux or the clock; the self-test swaps it for a fake."""
    def __init__(self, root=ROOT):
        self.root = os.path.realpath(root)
        self.home = os.path.expanduser('~')
        self.cwd = os.getcwd()
        self.claude_dir = self._claude_dir()
        self.fail_at = None

    def _claude_dir(self):
        d = os.environ.get('CLAUDE_CONFIG_DIR')
        if not d:
            try:
                cmd = json.load(open(os.path.join(self.root, '.claude/harness/config.json'))).get('claude_cmd', '')
            except (OSError, ValueError):
                cmd = ''
            m = re.search(r'CLAUDE_CONFIG_DIR="?([^"\s]+)', cmd)
            d = os.path.expandvars(m.group(1)) if m else os.path.join(self.home, '.claude')
        return os.path.abspath(os.path.expanduser(d))

    def now(self):
        return time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())

    def procs(self):
        """[{pid, ppid, comm, cwd, files}] for every readable process."""
        out = []
        for p in glob.glob('/proc/[0-9]*'):
            try:
                pid = int(os.path.basename(p))
                comm = open(p + '/comm').read().strip()
                ppid = int(open(p + '/stat').read().rsplit(')', 1)[1].split()[1])
                cwd = os.readlink(p + '/cwd')
            except (OSError, ValueError, IndexError):
                continue
            files = []
            try:
                for fd in os.listdir(p + '/fd'):
                    try:
                        files.append(os.readlink('%s/fd/%s' % (p, fd)))
                    except OSError:
                        pass
            except OSError:
                pass
            try:
                cmd = open(p + '/cmdline', 'rb').read().decode('utf-8', 'replace').split('\0')
            except OSError:
                cmd = []
            out.append({'pid': pid, 'ppid': ppid, 'comm': comm, 'cwd': cwd, 'files': files, 'cmd': cmd})
        return out

    def self_pids(self):
        pids, p = set(), os.getpid()
        while p > 1:
            pids.add(p)
            try:
                p = int(open('/proc/%d/stat' % p).read().rsplit(')', 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                break
        return pids

    def kill(self, pid):
        """SIGTERM, then SIGKILL after 5 s. True when the process is gone."""
        for sig, wait in ((15, 5.0), (9, 2.0)):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            end = time.time() + wait
            while time.time() < end:
                if not os.path.exists('/proc/%d' % pid):
                    return True
                time.sleep(0.1)
        return False

    def tmux(self, *args):
        import session_api
        try:
            rc, out, _err = session_api.raw(*args, timeout=20)
        except subprocess.TimeoutExpired:
            return 1, ''
        return rc, out

    def git(self, cwd, *args):
        r = subprocess.run(['git', '-C', cwd] + list(args), capture_output=True, text=True, timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()

    def hx_status(self, root):
        hx = os.path.join(root, 'hx')
        if not os.path.isfile(hx):
            return 0, 'no hx'
        r = subprocess.run([hx, 'status'], cwd=root, capture_output=True, text=True, timeout=120)
        return r.returncode, (r.stdout + r.stderr)[-300:]

    def claude(self):
        """(pid, argv, env prefix) of the Claude Code process this command runs under; pid 0 when none.
        The prefix carries CLAUDE_CONFIG_DIR and CLAUDE_CODE_SHELL: the harness's claude_cmd sets them on the
        command line, so the pane's shell may not have them."""
        pid = int(os.environ['CLAUDE_PID']) if os.environ.get('CLAUDE_PID', '').isdigit() else 0
        if not pid:
            for p in sorted(self.self_pids(), reverse=True):
                try:
                    a0 = open('/proc/%d/cmdline' % p, 'rb').read().split(b'\0')[0].decode(errors='replace')
                except OSError:
                    continue
                if os.path.basename(a0) == 'claude':
                    pid = p
                    break
        try:
            argv = [a for a in open('/proc/%d/cmdline' % pid, 'rb').read().decode().split('\0') if a]
            envs = dict(x.split('=', 1) for x in open('/proc/%d/environ' % pid, 'rb').read().decode(
                errors='replace').split('\0') if '=' in x)
        except (OSError, ValueError):
            return 0, [], ''
        import shlex
        pre = ' '.join('%s=%s' % (k, shlex.quote(envs[k])) for k in ('CLAUDE_CODE_SHELL', 'CLAUDE_CONFIG_DIR') if k in envs)
        return pid, argv, pre

    def alive(self, pid):
        return os.path.exists('/proc/%d' % pid)

    def spawn(self, argv, log):
        env = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_PROJECT_DIR', 'HARNESS_STATE_DIR')}
        with open(log, 'a') as out:
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    cwd='/', start_new_session=True, env=env).pid

    def sleep(self, s):
        time.sleep(s)


class Refuse(Exception):
    pass


# ---------------------------------------------------------------- planning

class Plan:
    def __init__(self, env, new_name, to=None, link=True, tmux=None, prose=True):
        self.env = env
        self.old = env.root
        self.old_name = os.path.basename(self.old)
        self.new = os.path.abspath(to) if to else os.path.join(os.path.dirname(self.old), new_name)
        self.new_name = new_name
        self.old_slug, self.new_slug = slug(self.old), slug(self.new)
        self.projects = os.path.join(env.claude_dir, 'projects')
        self.link, self.prose = link, prose
        cfg = self.cfg()
        self.old_tmux = cfg.get('tmux_session') or re.sub(r'\W', '-', self.old_name)
        self.new_tmux = tmux or tmux_name(new_name)
        self.p_old, self.p_new = bounded(self.old), bounded(self.new)
        self.s_old = bounded(self.old_slug)
        self.n_old = bounded(self.old_name)

    def cfg(self):
        try:
            return json.load(open(os.path.join(self.old, '.claude/harness/config.json')))
        except (OSError, ValueError):
            return {}

    def rewrite_text(self, rel, text):
        t = self.p_old.sub(lambda m: self.new, text)
        t = self.s_old.sub(lambda m: self.new_slug, t)
        if rel == '.claude/harness/config.json':
            t = re.sub(r'("project"\s*:\s*)"%s"' % re.escape(self.old_name),
                       lambda m: m.group(1) + json.dumps(self.new_name), t)
            t = re.sub(r'("tmux_session"\s*:\s*)"[^"]*"', lambda m: m.group(1) + json.dumps(self.new_tmux), t)
        if self.prose and self.old_name != self.new_name:
            if rel == 'CLAUDE.md':
                t = re.sub(r'\A# %s[ \t]*$' % re.escape(self.old_name), '# ' + self.new_name, t, count=1, flags=re.M)
            elif rel.startswith('.claude/agents/') and rel.endswith('.md'):
                t = self.n_old.sub(lambda m: self.new_name, t)
        return t

    def rewrites(self, base=None):
        """[(rel, old_text, new_text)] for every file that changes."""
        base = base or self.old
        rels = []
        for pat in REWRITE + ['CLAUDE.md', '.claude/agents/*.md']:
            for p in sorted(glob.glob(os.path.join(base, pat))):
                if os.path.isfile(p) and not os.path.islink(p):
                    rels.append(os.path.relpath(p, base))
        out = []
        for rel in rels:
            try:
                text = open(os.path.join(base, rel), encoding='utf-8').read()
            except (OSError, UnicodeDecodeError):
                continue
            new = self.rewrite_text(rel, text)
            if new != text:
                out.append((rel, text, new))
        return out

    def memory_rewrites(self, sd=None):
        """[(abs_path, old_text, new_text)] for Claude memory files (live memory, not transcripts)."""
        sd = sd or os.path.join(self.projects, self.old_slug)
        out = []
        for p in sorted(glob.glob(os.path.join(sd, 'memory', '*.md'))):
            if os.path.islink(p):
                continue
            try:
                text = open(p, encoding='utf-8').read()
            except (OSError, UnicodeDecodeError):
                continue
            new = self.s_old.sub(lambda m: self.new_slug, self.p_old.sub(lambda m: self.new, text))
            if new != text:
                out.append((p, text, new))
        return out

    def claude_jsons(self):
        """[(path, [keys to re-key])] for .claude.json files holding the project."""
        out = []
        for p in dict.fromkeys([os.path.join(self.env.claude_dir, '.claude.json'),
                                os.path.join(self.env.home, '.claude.json')]):
            try:
                d = json.load(open(p))
            except (OSError, ValueError):
                continue
            keys = [k for k in (d.get('projects') or {}) if k == self.old or k.startswith(self.old + '/')]
            if keys:
                out.append((p, keys))
        return out

    def git_repos(self, base):
        """Repos to repair: the root, depth-2 children, Codex worktrees."""
        cands = [base]
        for d1 in sorted(os.listdir(base)):
            p1 = os.path.join(base, d1)
            if d1.startswith('.') or not os.path.isdir(p1) or os.path.islink(p1):
                continue
            cands.append(p1)
            try:
                for d2 in sorted(os.listdir(p1)):
                    p2 = os.path.join(p1, d2)
                    if not d2.startswith('.') and os.path.isdir(p2) and not os.path.islink(p2):
                        cands.append(p2)
            except OSError:
                pass
        cands += sorted(glob.glob(os.path.join(base, '.claude/harness/state/codex/wt/*')))
        return [c for c in cands if os.path.exists(os.path.join(c, '.git'))]

    def worktree_fixes(self, base, frm, to):
        """[(main_repo, [worktree paths])] to pass to `git worktree repair`, paths translated frm -> to."""
        def tr(p):
            return to + p[len(frm):] if p == frm or p.startswith(frm + '/') else p
        fixes = {}
        for repo in self.git_repos(base):
            g = os.path.join(repo, '.git')
            if os.path.isdir(g):
                for f in glob.glob(os.path.join(g, 'worktrees/*/gitdir')):
                    wt = os.path.dirname(open(f).read().strip())
                    fixes.setdefault(tr(repo), set()).add(tr(wt))
            elif os.path.isfile(g):
                m = re.match(r'gitdir:\s*(.+)', open(g).read().strip())
                if m:
                    main = tr(m.group(1).strip()).split('/.git/worktrees/')[0]
                    fixes.setdefault(main, set()).add(tr(repo))
        return sorted((m, sorted(w)) for m, w in fixes.items())

    def holders(self, ignore=()):
        """(blockers, tmux_ok): processes with cwd or an open file under the old path. ignore: pids that the
        --when-claude-exits helper ends itself (Claude Code and its children, the feed windows)."""
        mine = self.env.self_pids() | set(ignore)
        procs = self.env.procs()
        rc, out = self.env.tmux('list-panes', '-s', '-t', '=' + self.old_tmux, '-F', '#{pane_pid}')
        pane_roots = {int(x) for x in out.split()} if rc == 0 else set()
        in_tmux = tree_pids(procs, pane_roots)
        under = lambda s: s == self.old or s.startswith(self.old + '/')
        block, tmux_held, self.daemons = [], [], []
        guard = os.path.join(self.old, '.claude/harness/spend_guard.py')
        for p in procs:
            if p['pid'] in mine:
                continue
            if not (under(p['cwd']) or any(under(f) for f in p['files'])):
                continue
            cmd = p.get('cmd') or []
            if len(cmd) > 2 and cmd[1] == guard and cmd[2] == 'watch':
                self.daemons.append(p)  # the spend guard's watcher: stopped by apply, restarted by the next session
                continue
            if BLOCKERS.match(p['comm']) or p['pid'] not in in_tmux:
                block.append(p)
            else:
                tmux_held.append(p)
        tmux_blocked = any(BLOCKERS.match(p['comm']) for p in procs if p['pid'] in in_tmux and p['pid'] not in mine)
        return block, tmux_held, bool(pane_roots), tmux_blocked

    def outside_refs(self):
        """[(file, count)] outside the project that name the old path (report only)."""
        e, hits = self.env, []
        files = [os.path.join(e.home, f) for f in ('.bashrc', '.profile', '.bash_aliases', '.zshrc', '.codex/config.toml')]
        files += [os.path.join(e.claude_dir, f) for f in ('settings.json', 'CLAUDE.md')]
        files += self.cfg().get('rename_scan', [])
        for f in files:
            try:
                n = len(self.p_old.findall(open(os.path.expanduser(f), encoding='utf-8', errors='replace').read()))
            except OSError:
                continue
            if n:
                hits.append((f, n))
        try:
            ct = subprocess.run(['crontab', '-l'], capture_output=True, text=True, timeout=10).stdout
            if self.p_old.search(ct):
                hits.append(('crontab', len(self.p_old.findall(ct))))
        except (OSError, subprocess.TimeoutExpired):
            pass
        db = os.path.join(e.home, '.codex/state_5.sqlite')
        if os.path.isfile(db):
            try:
                con = sqlite3.connect('file:%s?mode=ro' % db, uri=True)
                n = con.execute("select count(*) from threads where cwd = ? or cwd like ?",
                                (self.old, self.old + '/%')).fetchone()[0]
                con.close()
                if n:
                    hits.append((db + ' threads.cwd (Codex history, left)', n))
            except sqlite3.Error:
                pass
        return hits

    def left_refs(self, base, rewritten):
        """[(rel, count)] inside the project that still name the old path and are not rewritten."""
        hits = []
        for top in SCAN_IN:
            p = os.path.join(base, top)
            walk = [(os.path.dirname(p), [], [top])] if os.path.isfile(p) else os.walk(p)
            for d, dirs, fs in walk:
                dirs[:] = [x for x in dirs if x not in SCAN_SKIP]
                for f in fs:
                    fp = os.path.join(d, f)
                    rel = os.path.relpath(fp, base)
                    if rel in rewritten or os.path.islink(fp) or os.path.getsize(fp) > 4 << 20:
                        continue
                    try:
                        n = len(self.p_old.findall(open(fp, encoding='utf-8', errors='strict').read()))
                    except (OSError, UnicodeDecodeError):
                        continue
                    if n:
                        hits.append((rel, n))
        return hits

    def preflight(self, apply, ignore=None):
        """ignore (a pid set, --when-claude-exits): those processes are ended by the helper, and the current
        directory may be inside the project (the helper runs from /)."""
        errs, e = [], self.env
        cwd = os.path.realpath(e.cwd)
        if apply and ignore is None and (cwd == self.old or cwd.startswith(self.old + '/')):
            errs.append('the current directory is inside the project; run it from outside: cd ~ && %s/hx rename ...' % self.old)
        if os.path.lexists(self.new):
            errs.append('the new path already exists: %s' % self.new)
        if os.path.lexists(os.path.join(self.projects, self.new_slug)):
            errs.append('the new Claude project dir already exists: %s' % os.path.join(self.projects, self.new_slug))
        if not os.path.isdir(os.path.dirname(self.new)):
            errs.append('the new parent dir does not exist: %s' % os.path.dirname(self.new))
        elif os.stat(self.old).st_dev != os.stat(os.path.dirname(self.new)).st_dev:
            errs.append('old and new path are on different filesystems')
        for p, keys in self.claude_jsons():
            d = json.load(open(p))
            if any(self.new + k[len(self.old):] in d['projects'] for k in keys):
                errs.append('%s already has a projects key for the new path' % p)
        if self.new == self.old:
            errs.append('the new path equals the old one')
        if not re.match(r'^[A-Za-z0-9._-]+$', self.new_name):
            errs.append('the new name may hold only letters, digits, ".", "_" and "-"')
        try:
            q = json.load(open(os.path.join(self.old, '.claude/harness/state/codex/queue.json')))
            for t in (q.get('tasks') or {}).values():
                if t.get('state') == 'RUNNING':
                    errs.append('Codex task %s is RUNNING; wait for it or stop it first' % t.get('id'))
        except (OSError, ValueError, AttributeError):
            pass
        block, held, has_tmux, tmux_blocked = self.holders(ignore or ())
        for p in block[:12]:
            errs.append('process %d (%s) has its cwd or a file in the project; exit it first' % (p['pid'], p['comm']))
        if len(block) > 12:
            errs.append('... and %d more processes' % (len(block) - 12))
        if tmux_blocked:
            errs.append('tmux session %s still runs claude/node/codex; exit Claude first' % self.old_tmux)
        return errs, held, has_tmux


# ---------------------------------------------------------------- manifest

def manifest_dir(env):
    return os.path.join(env.claude_dir, 'harness', 'renames')


def save(man):
    os.makedirs(os.path.dirname(man['path']), exist_ok=True)
    tmp = man['path'] + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(man, f, indent=1)
    os.replace(tmp, man['path'])


def latest_manifest(env, field, value):
    for p in sorted(glob.glob(os.path.join(manifest_dir(env), '*.json')), reverse=True):
        try:
            m = json.load(open(p))
        except (OSError, ValueError):
            continue
        if m.get(field) == value:
            return p
    return None


def done(man, step, **info):
    man['steps'].append(dict(step=step, **info))
    save(man)


# ---------------------------------------------------------------- dry run and apply

def show_plan(pl, errs, held, has_tmux):
    rw = pl.rewrites()
    print('rename %s -> %s' % (pl.old, pl.new))
    print('  move  folder')
    sd = os.path.join(pl.projects, pl.old_slug)
    print('  move  %s -> %s' % (sd, pl.new_slug) if os.path.isdir(sd) else '  skip  no Claude project dir %s' % sd)
    for p, keys in pl.claude_jsons():
        print('  rekey %s projects: %s' % (p, ', '.join(keys)))
    for p in getattr(pl, 'daemons', []):
        print('  stop  spend guard watcher pid %d (the next Claude session starts it again)' % p['pid'])
    for p, a, b in pl.memory_rewrites():
        print('  edit  memory/%s (%d paths)' % (os.path.basename(p), len(pl.p_old.findall(a)) + len(pl.s_old.findall(a))))
    for rel, a, b in rw:
        print('  edit  %s' % rel)
        for x, y in zip(a.splitlines(), b.splitlines()):
            if x != y:
                print('        - %s\n        + %s' % (x.strip()[:150], y.strip()[:150]))
    for m, wts in pl.worktree_fixes(pl.old, pl.old, pl.new):
        print('  git   worktree repair in %s: %s' % (os.path.relpath(m, pl.new) if m.startswith(pl.new + '/') else m,
                                                     ', '.join(os.path.relpath(w, pl.new) if w.startswith(pl.new) else w for w in wts)))
    if has_tmux and getattr(pl, 'keep_tmux', False):
        print('  tmux  rename session %s -> %s; the pane resumes this Claude session at the new path' % (pl.old_tmux, pl.new_tmux))
    elif has_tmux:
        print('  tmux  stop session %s (%d project processes in it); ./hx start makes %s' % (pl.old_tmux, len(held), pl.new_tmux))
    print('  link  %s -> %s' % (pl.old, pl.new) if pl.link else '  link  none (--no-link)')
    print('  log   one line in %s' % pl.cfg().get('resume', 'docs/RESUME.md'))
    left = pl.left_refs(pl.old, {r for r, _, _ in rw})
    if left:
        print('left (history or generated, not edited; the symlink keeps them working):')
        for rel, n in left[:40]:
            print('  %4d  %s' % (n, rel))
        if len(left) > 40:
            print('  ... %d more files' % (len(left) - 40))
    out = pl.outside_refs()
    print('outside the project: ' + ('none found' if not out else ''))
    for f, n in out:
        print('  %4d  %s' % (n, f))
    for e in errs:
        print('REFUSE ' + e)


def apply(pl):
    e = pl.env
    ts = e.now()
    mdir = manifest_dir(e)
    man = {'path': os.path.join(mdir, '%s-%s-%s.json' % (ts, pl.old_name, pl.new_name)), 'backup': os.path.join(mdir, ts),
           'old': pl.old, 'new': pl.new, 'old_slug': pl.old_slug, 'new_slug': pl.new_slug,
           'claude_dir': e.claude_dir, 'old_tmux': pl.old_tmux, 'new_tmux': pl.new_tmux, 'steps': [], 'files': []}
    rw = pl.rewrites()
    mem = pl.memory_rewrites()
    fixes = pl.worktree_fixes(pl.old, pl.old, pl.new)
    os.makedirs(man['backup'], exist_ok=True)
    save(man)

    def fail(step):
        if e.fail_at == step:
            raise RuntimeError('injected failure at ' + step)

    try:
        for p in getattr(pl, 'daemons', []):
            if not e.kill(p['pid']):
                raise RuntimeError('could not stop the spend guard watcher pid %d' % p['pid'])
            done(man, 'daemon', pid=p['pid'], cmd=p.get('cmd', [])[:3])
        rc, _ = e.tmux('has-session', '-t', '=' + pl.old_tmux)
        if rc == 0 and getattr(pl, 'keep_tmux', False):  # --when-claude-exits: the pane resumes the session
            e.tmux('rename-session', '-t', '=' + pl.old_tmux, pl.new_tmux)
            done(man, 'tmux_rename', old=pl.old_tmux, new=pl.new_tmux)
        elif rc == 0:
            e.tmux('kill-session', '-t', '=' + pl.old_tmux)
            done(man, 'tmux', name=pl.old_tmux)
        fail('move')
        os.rename(pl.old, pl.new)
        done(man, 'move')
        sd, nd = os.path.join(pl.projects, pl.old_slug), os.path.join(pl.projects, pl.new_slug)
        if os.path.isdir(sd):
            os.rename(sd, nd)
            done(man, 'slug')
            for i, (p, a, b) in enumerate(mem):
                p = os.path.join(nd, os.path.relpath(p, sd))
                bk = os.path.join(man['backup'], 'm%03d-%s' % (i, os.path.basename(p)))
                shutil.copy2(p, bk)
                write_atomic(p, b)
                man['files'].append({'rel': 'memory/' + os.path.basename(p), 'abs': p, 'backup': bk,
                                     'old_md5': md5(bk), 'new_md5': md5(p)})
                done(man, 'memory', file=p)
        for i, (p, keys) in enumerate(pl.claude_jsons()):
            bk = os.path.join(man['backup'], 'claude-json-%d' % i)
            shutil.copy2(p, bk)
            d = json.load(open(p))
            for k in keys:
                d['projects'][pl.new + k[len(pl.old):]] = d['projects'].pop(k)
            write_atomic(p, json.dumps(d, indent=2))
            done(man, 'claude_json', file=p, backup=bk, keys=keys, md5=md5(p))
        fail('rewrite')
        for i, (rel, a, b) in enumerate(rw):
            p = os.path.join(pl.new, rel)
            bk = os.path.join(man['backup'], 'f%03d-%s' % (i, os.path.basename(rel)))
            shutil.copy2(p, bk)
            write_atomic(p, b)
            man['files'].append({'rel': rel, 'backup': bk, 'old_md5': md5(bk), 'new_md5': md5(p)})
            done(man, 'rewrite', rel=rel)
        for main, wts in fixes:
            if not os.path.isdir(main):
                done(man, 'worktree', repo=main, rc=1, out='main repo missing, skipped')
                continue
            rc, out = e.git(main, 'worktree', 'repair', *wts)
            done(man, 'worktree', repo=main, rc=rc, out=out[-200:])
        if pl.link:
            os.symlink(pl.new, pl.old)
            done(man, 'link')
        rp = os.path.join(pl.new, pl.cfg_new().get('resume', 'docs/RESUME.md'))
        if os.path.isfile(rp):
            with open(rp, 'a') as f:
                f.write('- RENAME %s: %s -> %s by ./hx rename (manifest %s; undo: %s/hx rename --undo)\n'
                        % (time.strftime('%Y-%m-%d %H:%M'), pl.old, pl.new, man['path'], pl.new))
            done(man, 'resume', file=rp)
    except Exception as ex:
        man['error'] = repr(ex)
        save(man)
        print('FAILED: %r\nnothing more was changed. Undo what was done: cd ~ && %s/hx rename --undo %s'
              % (ex, pl.new if os.path.isdir(pl.new) else pl.old, man['path']))
        return 1, man
    return post_check(pl, man), man


def _cfg_new(self):
    try:
        return json.load(open(os.path.join(self.new, '.claude/harness/config.json')))
    except (OSError, ValueError):
        return {}


Plan.cfg_new = _cfg_new


def post_check(pl, man):
    bad = []
    e = pl.env
    if not os.path.isdir(pl.new):
        bad.append('new path missing')
    if os.path.lexists(pl.old) and not os.path.islink(pl.old):
        bad.append('old path still a real dir')
    sid = ''
    try:
        sid = open(os.path.join(pl.new, '.claude/harness/state/session')).read().strip()
    except OSError:
        pass
    if sid and not os.path.isfile(os.path.join(pl.projects, pl.new_slug, sid + '.jsonl')):
        bad.append('session %s.jsonl not in the new Claude project dir' % sid)
    for s in man['steps']:
        if s['step'] == 'claude_json':
            d = json.load(open(s['file']))['projects']
            if pl.old in d or (pl.old in s['keys'] and pl.new not in d):
                bad.append('%s keys not moved' % s['file'])
    for repo in pl.git_repos(pl.new):
        rc, out = e.git(repo, 'rev-parse', '--git-dir')
        if rc:
            bad.append('git broken in %s: %s' % (os.path.relpath(repo, pl.new), out[-120:]))
        rc, out = e.git(repo, 'worktree', 'list', '--porcelain')
        if 'prunable' in out:
            bad.append('prunable worktree in %s' % os.path.relpath(repo, pl.new))
    rc, out = e.hx_status(pl.new)
    if rc:
        bad.append('./hx status failed: %s' % out.strip()[-120:])
    man['post_check'] = bad
    save(man)
    for b in bad:
        print('CHECK FAIL ' + b)
    print('renamed %s -> %s%s\nmanifest %s\nnext: cd %s && ./hx start   (undo: cd ~ && %s/hx rename --undo)'
          % (pl.old, pl.new, '' if not bad else ' WITH %d FAILED CHECKS' % len(bad), man['path'], pl.new, pl.new))
    return 1 if bad else 0


# ---------------------------------------------------------------- undo and drop-link

def undo(env, mpath):
    mpath = mpath or latest_manifest(env, 'new', env.root) or latest_manifest(env, 'old', env.root)
    if not mpath:
        print('no rename manifest for %s in %s' % (env.root, manifest_dir(env)))
        return 1
    man = json.load(open(mpath))
    if man.get('undone'):
        print('already undone: %s' % mpath)
        return 1
    old, new, steps = man['old'], man['new'], {s['step'] for s in man['steps']}
    cwd = os.path.realpath(env.cwd)
    if any(cwd == p or cwd.startswith(p + '/') for p in (old, new)):
        print('REFUSE the current directory is inside the project; cd ~ first')
        return 1
    env.root = new if 'move' in steps else old
    pl = Plan(env, os.path.basename(old), to=old)  # holders of the current location
    pl.old_tmux = man['new_tmux']
    block, _, _, tmux_blocked = pl.holders()
    if block or tmux_blocked:
        for p in block[:12]:
            print('REFUSE process %d (%s) is in the project; exit it first' % (p['pid'], p['comm']))
        if tmux_blocked:
            print('REFUSE tmux session %s runs claude/node/codex' % man['new_tmux'])
        return 1
    if os.path.lexists(old) and not os.path.islink(old) and 'move' in steps:
        print('REFUSE %s exists and is not the rename link' % old)
        return 1
    for p in pl.daemons:  # a watcher a session started at the new path since
        env.kill(p['pid'])
    kept = []
    if os.path.islink(old):
        os.unlink(old)
    if 'tmux_rename' in steps:
        env.tmux('rename-session', '-t', '=' + man['new_tmux'], man['old_tmux'])
    elif 'move' in steps:
        env.tmux('kill-session', '-t', '=' + man['new_tmux'])
    base =new if 'move' in steps else old
    for f in reversed(man['files']):
        p = f.get('abs') or os.path.join(base, f['rel'])
        if os.path.isfile(p) and md5(p) != f['new_md5']:
            kept.append(f['rel'])
            continue
        shutil.copy2(f['backup'], p)
    for s in reversed(man['steps']):
        if s['step'] == 'claude_json':
            if md5(s['file']) == s['md5']:
                shutil.copy2(s['backup'], s['file'])
            else:  # Claude wrote it since: re-key back instead of restoring
                d = json.load(open(s['file']))
                for k in s['keys']:
                    nk = new + k[len(old):]
                    if nk in d['projects']:
                        d['projects'][k] = d['projects'].pop(nk)
                write_atomic(s['file'], json.dumps(d, indent=2))
    projects = os.path.join(man['claude_dir'], 'projects')
    if 'slug' in steps:
        os.rename(os.path.join(projects, man['new_slug']), os.path.join(projects, man['old_slug']))
    if 'move' in steps:
        os.rename(new, old)
        env.root = old
        pl = Plan(env, os.path.basename(old), to=old)
        for main, wts in pl.worktree_fixes(old, new, old):
            if os.path.isdir(main):
                env.git(main, 'worktree', 'repair', *wts)
    rp = os.path.join(old, pl.cfg().get('resume', 'docs/RESUME.md'))
    if 'resume' in steps and os.path.isfile(rp):
        with open(rp, 'a') as f:
            f.write('- RENAME UNDONE %s: %s is back at %s (manifest %s)\n' % (time.strftime('%Y-%m-%d %H:%M'), new, old, mpath))
    man['undone'] = env.now()
    man['kept'] = kept
    save(man)
    for k in kept:
        print('KEPT %s: changed after the rename, not restored (backup in %s)' % (k, man['backup']))
    print('undone: %s is back at %s; next: cd %s && ./hx start' % (new, old, old))
    return 0


def drop_link(env, mpath):
    mpath = mpath or latest_manifest(env, 'new', env.root)
    if not mpath:
        print('no rename manifest for %s' % env.root)
        return 1
    man = json.load(open(mpath))
    old = man['old']
    if not os.path.islink(old) or os.path.realpath(old) != os.path.realpath(man['new']):
        print('%s is not the rename link' % old)
        return 1
    os.unlink(old)
    man['steps'] = [s for s in man['steps'] if s['step'] != 'link']
    save(man)
    print('removed the link %s' % old)
    return 0


# ---------------------------------------------------------------- /rename offer and --when-claude-exits

OFFERS = 'rename_offers.json'  # in the harness state dir: session id -> the last /rename title seen


def session_title(transcript, tail=1 << 20):
    """The last /rename title (a custom-title entry) in the last MB of a transcript; None when there is none.
    Claude Code writes the entry again now and then, so only a change of the value counts."""
    try:
        with open(transcript, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail))
            data = f.read()
    except OSError:
        return None
    title = None
    for line in data.split(b'\n'):
        if b'"custom-title"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get('type') == 'custom-title' and d.get('customTitle'):
            title = d['customTitle']
    return title


def title_offer(root, sid, transcript):
    """The folder name to offer when /rename changed this session's title since it was last seen and it is not
    the folder's name already; else None. Each title is offered once per session, the first sight included (a
    /rename can come before the hooks ever saw the session); a session with no title is not recorded (the hooks and
    the spend watcher both ask; the state file is locked)."""
    import fcntl
    if not sid:
        return None
    title = session_title(transcript)
    path = os.path.join(root, '.claude/harness/state', OFFERS)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + '.lock', 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                seen = json.load(open(path))
            except (OSError, ValueError):
                seen = {}
            if title is None or seen.get(sid) == title:
                return None  # no title (none yet, or it left the tail: keep the last one) or already offered
            seen[sid] = title
            write_atomic(path, json.dumps(seen, indent=1))
    except OSError:
        return None
    name = re.sub(r'[^A-Za-z0-9._-]+', '-', title).strip('-.')
    return name if name and name != os.path.basename(os.path.realpath(root)) else None


def offer_prompt(name, root):
    root = os.path.realpath(root)
    hx = os.path.join(root, 'hx')
    return ('/rename set this session\'s title to %s. Offer the owner the matching project folder rename %s -> %s: run '
            '`%s rename %s --when-claude-exits` (a dry run), show the plan in a few lines and ask whether to apply it. '
            'Only on a yes, run `%s rename %s --apply --when-claude-exits` as the last tool call and end the turn: Claude '
            'Code then exits, the folder moves, and this session resumes at the new path. On a no, change nothing.'
            % (name, root, os.path.join(os.path.dirname(root), name), hx, name, hx, name))


def _load_guard(root):
    """ctx_guard.py of the project at root, loaded fresh: its state paths follow the file's own location."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('ctx_guard_' + slug(root).replace('-', '_'),
                                                  os.path.join(root, '.claude/harness/ctx_guard.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _harness_attr(name):
    main = sys.modules.get('__main__')
    if hasattr(main, name):
        return getattr(main, name)
    sys.path.insert(0, HERE)
    import harness
    return getattr(harness, name)


def when_claude_exits(pl, argv, do_apply):
    """Run from inside the Claude session. Dry run: the plan, ignoring this Claude process and its children
    (the helper ends them). --apply: start the detached helper, which does the rest once this turn ends."""
    e = pl.env
    pl.keep_tmux = True
    pid, cargv, prefix = e.claude()
    pane, sid = os.environ.get('TMUX_PANE', ''), os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    errs = []
    if not pid:
        errs.append('no Claude Code process found above this command; --when-claude-exits runs inside a session')
    if not pane:
        errs.append('not inside tmux; exit Claude Code and run: cd ~ && %s/hx rename %s --apply' % (pl.old, pl.new_name))
    if not sid:
        errs.append('CLAUDE_CODE_SESSION_ID not set')
    ignore = tree_pids(e.procs(), {pid}) if pid else set()
    more, held, has_tmux = pl.preflight(do_apply, ignore=ignore)
    errs += more
    if not do_apply:
        show_plan(pl, errs, held, has_tmux)
        print('dry run: nothing changed.' + (' Fix the REFUSE lines first.' if errs else
              ' Apply (as the last tool call of the turn): %s/hx rename %s --apply --when-claude-exits'
              % (pl.old, ' '.join(a for a in argv if a != '--when-claude-exits'))))
        return 1 if errs else 0
    if errs:
        for x in errs:
            print('REFUSE ' + x)
        return 1
    command = _harness_attr('restart_command')(cargv, sid)
    mdir = manifest_dir(e)
    os.makedirs(mdir, exist_ok=True)
    spec = {'root': pl.old, 'name': pl.new_name, 'to': pl.new, 'link': pl.link, 'tmux': pl.new_tmux, 'prose': pl.prose,
            'pane': pane, 'pid': pid, 'kids': sorted(ignore - {pid}), 'command': command, 'prefix': prefix,
            'session': sid, 'feeds': list(_harness_attr('ROLES')), 'log': os.path.join(mdir, 'helper.log')}
    path = os.path.join(mdir, 'helper-%s.json' % e.now())
    write_atomic(path, json.dumps(spec, indent=1))
    hpid = e.spawn([sys.executable, os.path.abspath(__file__), '--helper', path], spec['log'])
    print('rename: helper pid %s. When this turn ends it types /exit, renames %s -> %s, then types into this pane:\n'
          '  cd %s && %s\nand a prompt for the resumed session. On a failure it undoes the rename and resumes here. '
          'Log: %s. End the turn now.' % (hpid, pl.old, pl.new, pl.new, (prefix + ' ' + command).strip(), spec['log']))
    return 0


def _wait_gone(env, pids, secs):
    end = time.time() + secs
    while True:
        left = [p for p in pids if env.alive(p)]
        if not left or time.time() >= end:
            return left
        env.sleep(1)


def _say(text):
    print('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), text), flush=True)


def helper(spec_path, env=None, load=_load_guard):
    """The detached half of --when-claude-exits: /exit, wait for Claude Code and its children to end, close the
    feed windows, apply (keeping the tmux session), resume the session at the new path; undo on a failure."""
    spec = json.load(open(spec_path))
    env = env or Env(spec['root'])
    env.root, env.cwd = spec['root'], '/'
    g, pane = load(spec['root']), spec['pane']
    # Owner 2026-12-02 (task stoppage): /exit waits for background subagents, shells and monitors to end,
    # counted again right before it is typed.
    typed = g.type_after_live_work(pane, '/exit', '/exit', g.restart_transcript(spec.get('command', '')),
                                   cap=int(os.environ.get('HARNESS_RESTART_BG_WAIT', 1800)))
    if not typed:
        _say('gave up: /exit not typed (background work still running, or the session never went idle)')
        return 1
    if _wait_gone(env, [spec['pid']], int(os.environ.get('HARNESS_RESTART_EXIT_WAIT', 60))):
        g.give_up(pane, 'rename', 'Claude Code (pid %s) still running after /exit; nothing renamed' % spec['pid'])
        return 1
    kids = [p for p in spec['kids'] if p != os.getpid()]
    for p in _wait_gone(env, kids, 30):
        env.kill(p)
        _say('stopped leftover child %d' % p)
    pl = Plan(env, spec['name'], to=spec['to'], link=spec['link'], tmux=spec['tmux'], prose=spec['prose'])
    pl.keep_tmux = True
    rc, out = env.tmux('list-windows', '-t', '=' + pl.old_tmux, '-F', '#{window_id} #{window_name}')
    for line in (out.splitlines() if rc == 0 else []):
        wid, _, wname = line.partition(' ')
        if wname in spec['feeds']:
            env.tmux('kill-window', '-t', wid)
            _say('closed feed window %s %s' % (wid, wname))
    errs, _, _ = pl.preflight(True, ignore=set())
    man = None
    if errs:
        why = '; '.join(errs)
    else:
        rc, man = apply(pl)
        why = man.get('error') if rc else None
        if rc and not why:
            why = None  # applied, but a post check failed: resume at the new path and say so
        if why:
            urc = undo(env, man['path'])
            why += '; undo %s' % ('done' if urc == 0 else 'FAILED (rc %d), see %s' % (urc, spec['log']))
    at = spec['root'] if why else pl.new
    started = int(time.time())
    line = 'cd %s && %s' % (_q(at), (spec['prefix'] + ' ' + spec['command']).strip())
    env.tmux('send-keys', '-t', pane, '-l', line)
    env.tmux('send-keys', '-t', pane, 'Enter')
    _say('typed: ' + line)
    g2 = load(at)
    g2.clog('rename: %s; resumed at %s' % ('FAILED ' + why if why else 'renamed %s -> %s' % (spec['root'], pl.new), at))
    end = time.time() + int(os.environ.get('HARNESS_RESTART_START_WAIT', 120))
    while True:
        try:
            if int(open(g2.TURN_STATE).read().split()[1]) >= started:
                break
        except (OSError, ValueError, IndexError):
            pass
        if time.time() >= end:
            g2.give_up(pane, 'rename prompt', 'the resumed session never ran its SessionStart hook')
            return 1
        env.sleep(2)
    if why:
        prompt = ('The project folder rename to %s failed and was undone (%s). This session resumed at %s. Tell the owner '
                  'in two lines, with the log %s, then go on from the last checkpoint\'s Next step if work was in progress.'
                  % (spec['name'], why, at, spec['log']))
    else:
        prompt = ('The project folder was renamed %s -> %s by ./hx rename --when-claude-exits and this session resumed '
                  'there (manifest %s%s). Confirm it in one line, then go on from the last checkpoint\'s Next step if work '
                  'was in progress; otherwise end the turn. ./hx tabs reopens the agent feeds.'
                  % (spec['root'], pl.new, man['path'], '; post checks FAILED: %s' % man.get('post_check') if man.get('post_check') else ''))
    return 0 if g2.type_when_idle(pane, prompt, 'rename prompt', confirm=True) and not why else 1


def _q(p):
    import shlex
    return shlex.quote(p)


# ---------------------------------------------------------------- entry

def run(argv, env):
    args, opts = [], {}
    it = iter(argv)
    for a in it:
        if a in ('--to', '--tmux', '--helper'):
            opts[a] = next(it, None)
        elif a == '--offer':
            opts[a] = (next(it, ''), next(it, ''))
        elif a.startswith('--'):
            opts[a] = True
        else:
            args.append(a)
    if '--helper' in opts:
        return helper(opts['--helper'], env)
    if '--offer' in opts:
        g = _load_guard(env.root)
        return 0 if g.type_when_idle(opts['--offer'][0], offer_prompt(opts['--offer'][1], env.root), 'rename offer',
                                     wait=600) else 1
    if '--undo' in opts:
        return undo(env, args[0] if args else None)
    if '--drop-link' in opts:
        return drop_link(env, args[0] if args else None)
    if len(args) != 1:
        print(__doc__.strip())
        return 2
    pl = Plan(env, args[0], to=opts.get('--to'), link='--no-link' not in opts,
              tmux=opts.get('--tmux'), prose='--keep-prose' not in opts)
    if '--when-claude-exits' in opts:
        return when_claude_exits(pl, argv, '--apply' in opts)
    errs, held, has_tmux = pl.preflight('--apply' in opts)
    if '--apply' not in opts:
        show_plan(pl, errs, held, has_tmux)
        print('dry run: nothing changed.' + (' Fix the REFUSE lines, then' if errs else '') +
              ' Apply from outside the project: cd ~ && %s/hx rename %s --apply' % (pl.old, ' '.join(argv)))
        return 1 if errs else 0
    if errs:
        for x in errs:
            print('REFUSE ' + x)
        return 1
    rc, _ = apply(pl)
    return rc


def main(argv):
    return run(argv, Env())


# ---------------------------------------------------------------- self-test

def self_test(c):
    if not shutil.which('git'):
        c.warn(False, 'rename: git missing, self-test skipped')
        return
    tmp = tempfile.mkdtemp(prefix='hx-rename-test-')
    try:
        _self_test(c, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class FakeEnv(Env):
    def __init__(self, root, home, cdir):
        self.root, self.home, self.claude_dir, self.cwd = root, home, cdir, home
        self.fail_at, self.fake_procs, self.tmux_calls, self.n, self.killed = None, [], [], 0, []

    def kill(self, pid):
        self.killed.append(pid)
        return True

    def now(self):
        self.n += 1
        return '20260101T00000%dZ' % self.n

    def procs(self):
        return self.fake_procs

    def self_pids(self):
        return set()

    def tmux(self, *a):
        self.tmux_calls.append(a)
        return 1, ''

    def hx_status(self, root):
        return 0, ''


def _tree(paths):
    out = {}
    for base in paths:
        for d, dirs, fs in os.walk(base):
            dirs[:] = [x for x in dirs if x != '.git']
            for f in fs + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
                p = os.path.join(d, f)
                out[os.path.relpath(p, os.path.dirname(base))] = (os.readlink(p) if os.path.islink(p) else md5(p))
    return out


def _self_test(c, tmp):
    home = os.path.join(tmp, 'home')
    cdir = os.path.join(home, '.cfg')
    old = os.path.join(home, 'Old.Proj_x')
    G = ['-c', 'user.email=t@t', '-c', 'user.name=t', '-c', 'init.defaultBranch=main']

    def git(cwd, *a):
        subprocess.run(['git'] + G + ['-C', cwd] + list(a), capture_output=True, check=True)

    def w(p, s):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, 'w').write(s)

    sl = slug(old)
    c.ok(slug('/h/a.b_c') == '-h-a-b-c', 'rename: slug turns /, ".", "_" into "-"')
    w(old + '/.claude/harness/config.json', json.dumps({'project': 'Old.Proj_x', 'tmux_session': 'old', 'resume': 'docs/RESUME.md'}, indent=2) + '\n')
    w(old + '/.claude/harness/state/session', 's1\n')
    w(old + '/.claude/harness/state/sessions/s1.json', '{"project": "%s", "transcript": "%s/projects/%s/s1.jsonl"}\n' % (old, cdir, sl))
    w(old + '/.claude/harness/state/spend/accounting.json', '{"cwd": "%s/sub", "other": "%s-other"}\n' % (old, old))
    w(old + '/CLAUDE.md', '# Old.Proj_x\n\nsome text naming Old.Proj_x stays\n')
    w(old + '/.claude/agents/worker.md', '---\nname: worker\n---\nWorks in the Old.Proj_x repository.\n')
    w(old + '/docs/RESUME.md', '# Resume\n- history at %s\n' % old)
    w(old + '/tools/out/gen.txt', 'generated %s\n' % old)
    w(old + '/repos/A/a.txt', 'a\n')
    git(old, 'init', '-q'); git(old, 'add', '-A'); git(old, 'commit', '-qm', 'x')
    git(old + '/repos/A', 'init', '-q'); git(old + '/repos/A', 'add', '-A'); git(old + '/repos/A', 'commit', '-qm', 'x')
    git(old + '/repos/A', 'worktree', 'add', '-q', '-b', 'pages', old + '/repos/A-pages')
    w(cdir + '/projects/%s/s1.jsonl' % sl, '{}\n')
    w(cdir + '/projects/%s/memory/MEMORY.md' % sl, '- note\n')
    w(cdir + '/projects/%s/memory/tools.md' % sl, 'tool at %s/tools, look-alike %s-other\n' % (old, old))
    w(cdir + '/.claude.json', json.dumps({'projects': {old: {'trust': True}, old + '/repos/A': {}, old + '-other': {}}}))
    new = os.path.join(home, 'New-Dev')
    nsl = slug(new)
    snap = lambda: _tree([old if os.path.isdir(old) and not os.path.islink(old) else new, cdir])
    before = _tree([old, cdir])

    env = FakeEnv(old, home, cdir)
    out = _capture(lambda: run(['New-Dev'], env))
    c.ok(_tree([old, cdir]) == before and not os.path.exists(new), 'rename: dry run changes nothing')
    c.ok('edit  .claude/harness/config.json' in out[1] and 'docs/RESUME.md' in out[1], 'rename: dry run lists the edits and the files left')

    env.fake_procs = [{'pid': 9, 'ppid': 1, 'comm': 'claude', 'cwd': old, 'files': []}]
    rc, out = _capture(lambda: run(['New-Dev', '--apply'], env))
    c.ok(rc == 1 and 'process 9 (claude)' in out and not os.path.exists(new), 'rename: apply refuses while claude runs in the project')
    env.fake_procs = []
    env.cwd = old + '/docs'
    rc, out = _capture(lambda: run(['New-Dev', '--apply'], env))
    c.ok(rc == 1 and 'inside the project' in out, 'rename: apply refuses when run from inside the project')
    env.cwd = home
    os.makedirs(new)
    rc, out = _capture(lambda: run(['New-Dev', '--apply'], env))
    c.ok(rc == 1 and 'already exists' in out, 'rename: apply refuses when the new path exists')
    os.rmdir(new)

    guard = old + '/.claude/harness/spend_guard.py'
    env.fake_procs = [{'pid': 7, 'ppid': 1, 'comm': 'python3', 'cwd': '/', 'files': [old + '/.claude/harness/state/spend/w.lock'],
                       'cmd': ['/usr/bin/python3', guard, 'watch', '--lock-fd', '3']}]
    rc, out = _capture(lambda: run(['New-Dev', '--apply'], env))
    env.fake_procs = []
    c.ok(rc == 0 and env.killed == [7], 'rename: apply stops the spend guard watcher instead of refusing on it')
    mem = open(cdir + '/projects/%s/memory/tools.md' % nsl).read()
    c.ok(mem == 'tool at %s/tools, look-alike %s-other\n' % (new, old), 'rename: memory files rewritten, a look-alike path untouched')
    cj = json.load(open(cdir + '/.claude.json'))['projects']
    c.ok(rc == 0 and os.path.isdir(new) and os.path.islink(old) and os.path.isfile(cdir + '/projects/%s/s1.jsonl' % nsl)
         and not os.path.exists(cdir + '/projects/' + sl), 'rename: apply moves the folder and the Claude project dir, links the old path')
    c.ok(new in cj and new + '/repos/A' in cj and old not in cj and old + '-other' in cj and cj[new] == {'trust': True},
         'rename: .claude.json keys move, values kept, a look-alike key untouched')
    cfg = json.load(open(new + '/.claude/harness/config.json'))
    acc = open(new + '/.claude/harness/state/spend/accounting.json').read()
    ses = open(new + '/.claude/harness/state/sessions/s1.json').read()
    c.ok(cfg['project'] == 'New-Dev' and cfg['tmux_session'] == 'new-dev' and new + '/sub' in acc and old + '-other' in acc
         and nsl in ses and sl not in ses, 'rename: live config and state rewritten, a look-alike path untouched')
    c.ok(open(new + '/CLAUDE.md').read().startswith('# New-Dev\n') and 'naming Old.Proj_x stays' in open(new + '/CLAUDE.md').read()
         and 'the New-Dev repository' in open(new + '/.claude/agents/worker.md').read(), 'rename: title and agent prose renamed, other prose kept')
    c.ok(open(new + '/tools/out/gen.txt').read() == 'generated %s\n' % old and ('history at %s' % old) in open(new + '/docs/RESUME.md').read()
         and 'RENAME' in open(new + '/docs/RESUME.md').read(), 'rename: generated and history files left, one RESUME line added')
    wl = subprocess.run(['git', '-C', new + '/repos/A', 'worktree', 'list', '--porcelain'], capture_output=True, text=True).stdout
    os.unlink(old)  # prove the links do not depend on the symlink
    wl2 = subprocess.run(['git', '-C', new + '/repos/A-pages', 'status', '--porcelain'], capture_output=True, text=True)
    os.symlink(new, old)
    c.ok(new + '/repos/A-pages' in wl and 'prunable' not in wl and wl2.returncode == 0, 'rename: git worktree links valid at the new path')

    rc, out = _capture(lambda: run(['--undo'], FakeEnv(new, home, cdir)))
    c.ok(rc == 0 and _strip_resume(snap()) == _strip_resume(before), 'rename: undo restores the tree, the Claude dir and .claude.json')
    wl = subprocess.run(['git', '-C', old + '/repos/A-pages', 'status', '--porcelain'], capture_output=True, text=True)
    c.ok(wl.returncode == 0, 'rename: undo repairs the worktree links at the old path')

    env = FakeEnv(old, home, cdir)
    _capture(lambda: run(['New-Dev', '--apply', '--no-link'], env))
    w(new + '/.claude/harness/config.json', '{"project": "edited later"}\n')
    rc, out = _capture(lambda: run(['--undo'], FakeEnv(new, home, cdir)))
    c.ok(rc == 0 and 'KEPT .claude/harness/config.json' in out and 'edited later' in open(old + '/.claude/harness/config.json').read()
         and not os.path.exists(new), 'rename: undo keeps a file edited after the rename and reports it')
    git(old, 'checkout', '-q', '--', '.claude/harness/config.json')

    env = FakeEnv(old, home, cdir)
    env.fail_at = 'rewrite'
    before = snap()
    rc, out = _capture(lambda: run(['New-Dev', '--apply'], env))
    c.ok(rc == 1 and 'FAILED' in out and os.path.isdir(new), 'rename: an injected failure stops with a manifest')
    rc, out = _capture(lambda: run(['--undo'], FakeEnv(new, home, cdir)))
    c.ok(rc == 0 and _strip_resume(snap()) == _strip_resume(before) and not os.path.exists(new),
         'rename: undo after a failed apply restores everything')

    # --when-claude-exits helper, with a recording tmux and ctx_guard
    log = []
    ts = os.path.join(tmp, 'turn_state')
    open(ts, 'w').write('idle 9999999999\n')

    class G:
        TURN_STATE = ts

        def __init__(self, root):
            self.root = root

        def type_when_idle(self, pane, text, what, wait=None, confirm=False):
            log.append(('type', what, self.root, text))
            return True

        def type_after_live_work(self, pane, text, what, transcript, confirm=False, stale=None, cap=None):
            return self.type_when_idle(pane, text, what, confirm=confirm)

        def restart_transcript(self, command):
            return ''

        def give_up(self, pane, what, why):
            log.append(('give_up', what, why))

        def clog(self, text):
            pass

    class TmuxEnv(FakeEnv):
        live = set()

        def tmux(self, *a):
            log.append(('tmux',) + a)
            return (0, '@1 main\n@2 explorer\n@3 codex\n') if a[0] == 'list-windows' else (0, '')

        def alive(self, pid):
            return pid in self.live

        def sleep(self, s):
            pass

    spec = os.path.join(tmp, 'spec.json')
    sd = {'root': old, 'name': 'New-Dev', 'to': new, 'link': True, 'tmux': 'new-dev', 'prose': True, 'pane': '%1',
          'pid': 9, 'kids': [], 'command': 'claude --resume s1', 'prefix': 'CLAUDE_CONFIG_DIR=/c', 'session': 's1',
          'feeds': ['explorer', 'codex'], 'log': os.path.join(tmp, 'helper.log')}
    open(spec, 'w').write(json.dumps(sd))
    before = snap()
    rc, out = _capture(lambda: helper(spec, TmuxEnv(old, home, cdir), load=G))
    steps = [x[1] if x[0] == 'type' else x[1] + (' ' + x[-1] if x[1] in ('kill-window', 'send-keys') else '') for x in log
             if x[0] == 'type' or x[1] in ('kill-window', 'rename-session', 'send-keys')]
    c.ok(rc == 0 and os.path.isdir(new) and steps == ['/exit', 'kill-window @2', 'kill-window @3', 'rename-session',
         'send-keys cd %s && CLAUDE_CONFIG_DIR=/c claude --resume s1' % new, 'send-keys Enter', 'rename prompt']
         and log[-1][2] == new, 'rename: helper exits, closes feeds, renames tmux, resumes at the new path, prompts there')
    log[:] = []
    rc, out = _capture(lambda: run(['--undo'], TmuxEnv(new, home, cdir)))
    c.ok(rc == 0 and ('tmux', 'rename-session', '-t', '=new-dev', 'old') in log and _strip_resume(snap()) == _strip_resume(before),
         'rename: undo renames the tmux session back')
    log[:] = []
    env = TmuxEnv(old, home, cdir)
    env.fail_at = 'rewrite'
    rc, out = _capture(lambda: helper(spec, env, load=G))
    c.ok(rc == 1 and not os.path.exists(new) and _strip_resume(snap()) == _strip_resume(before)
         and ('tmux', 'send-keys', '-t', '%1', '-l', 'cd %s && CLAUDE_CONFIG_DIR=/c claude --resume s1' % old) in log
         and 'failed and was undone' in log[-1][3], 'rename: a failed helper apply is undone and resumes at the old path')
    log[:] = []
    TmuxEnv.live = {9}
    rc, out = _capture(lambda: helper(spec, TmuxEnv(old, home, cdir), load=G))
    c.ok(rc == 1 and log[-1][0] == 'give_up' and not os.path.exists(new), 'rename: helper renames nothing while Claude Code still runs')

    # /rename title -> offer
    tr = os.path.join(tmp, 't.jsonl')
    add = lambda t: open(tr, 'a').write(json.dumps({'type': 'custom-title', 'customTitle': t, 'sessionId': 's1'}) + '\n')
    open(tr, 'w').write('{"type": "user"}\n')
    r1 = title_offer(old, 's1', tr)
    add('My New Name')
    r2, r3 = title_offer(old, 's1', tr), title_offer(old, 's1', tr)
    add('My New Name')
    r4 = title_offer(old, 's1', tr)
    add('Old.Proj_x')
    r5 = title_offer(old, 's1', tr)
    add('Other')
    r6, r7 = title_offer(old, 's2', tr), title_offer(old, 's2', tr)
    seen = json.load(open(os.path.join(old, '.claude/harness/state', OFFERS)))
    c.ok((r1, r2, r3, r4, r5, r6, r7) == (None, 'My-New-Name', None, None, None, 'Other', None) and 's1' in seen,
         'rename: a /rename title is offered once, at first sight too; a repeat or the current name is not')


def _strip_resume(t):
    return {k: v for k, v in t.items() if not k.endswith('RESUME.md') and '/harness/renames/' not in k}


def _capture(fn):
    import io
    buf, old = io.StringIO(), sys.stdout
    sys.stdout = buf
    try:
        rc = fn()
    finally:
        sys.stdout = old
    return rc, buf.getvalue()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
