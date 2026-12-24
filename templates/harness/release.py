#!/usr/bin/env python3
"""Release a harness fix: bump, selftest, commit, push, update, verify, close.

Usage: ./hx release <id> --note "..." [--dry-run] [--from STEP]
Runs only in the harness repo. Stages only explicit paths under install.py, templates/, tests/ and docs/.
"""
import argparse
import os
import re
import subprocess
import sys

STEPS = ['bump', 'selftest', 'commit', 'push', 'update', 'verify', 'close']
CO_AUTHOR = 'Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'
VERSION_RE = re.compile(r"^(VERSION = ')(\d+)\.(\d+)\.(\d+)(')", re.M)
STAGE_PREFIXES = ('templates/', 'tests/', 'docs/')


def is_harness_repo(root):
    return (os.path.isfile(os.path.join(root, 'install.py'))
            and os.path.isfile(os.path.join(root, 'templates', 'harness', 'harness.py')))


def read_ticket(root, id):
    """Return (title, project_root) of docs/inbox/<id>.md; raise ValueError with a clear message."""
    path = os.path.join(root, 'docs', 'inbox', id + '.md')
    if not os.path.isfile(path):
        raise ValueError('ticket not found: docs/inbox/%s.md' % id)
    with open(path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    title = None
    project_root = None
    for line in lines:
        if title is None and line.startswith('# '):
            title = line[2:].strip()
        if project_root is None and line.startswith('root:'):
            project_root = line[len('root:'):].strip()
    if not title:
        raise ValueError('ticket docs/inbox/%s.md has no title line (# ...)' % id)
    if not project_root:
        raise ValueError('ticket docs/inbox/%s.md has no root: line' % id)
    return title, project_root


def current_version(text):
    m = VERSION_RE.search(text)
    if not m:
        raise ValueError("install.py has no VERSION = 'X.Y.Z' line")
    return '%s.%s.%s' % (m.group(2), m.group(3), m.group(4))


def bump_patch(text):
    """Raise only the patch number of the VERSION line; return (new_text, old, new)."""
    m = VERSION_RE.search(text)
    if not m:
        raise ValueError("install.py has no VERSION = 'X.Y.Z' line")
    major, minor, patch = m.group(2), m.group(3), m.group(4)
    old = '%s.%s.%s' % (major, minor, patch)
    new = '%s.%s.%d' % (major, minor, int(patch) + 1)
    new_text = text[:m.start()] + m.group(1) + new + m.group(5) + text[m.end():]
    return new_text, old, new


def _git(root, *args):
    return subprocess.run(['git'] + list(args), cwd=root, capture_output=True, text=True)


def _allowed(path):
    if path == 'CLAUDE.md':
        return False
    return path == 'install.py' or path.startswith(STAGE_PREFIXES)


def stage_list(root):
    """Changed and untracked files under install.py, templates/, tests/ and docs/ (never CLAUDE.md)."""
    p = _git(root, 'status', '--porcelain', '-uall')
    if p.returncode != 0:
        raise RuntimeError('git status failed: %s' % (p.stderr.strip() or p.returncode))
    files = []
    for line in p.stdout.splitlines():
        if len(line) < 4:
            continue
        for path in line[3:].split(' -> '):
            if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            if _allowed(path) and path not in files:
                files.append(path)
    return files


def short_head(root):
    p = _git(root, 'rev-parse', '--short', 'HEAD')
    return p.stdout.strip() if p.returncode == 0 else ''


def commit_message(version, title, id, note):
    return 'Harness %s: %s (%s)\n\n%s\n\n%s' % (version, title, id, note, CO_AUTHOR)


class Runner:
    """Default runner: real selftest, project hx and harness-bug close."""

    def selftest(self, root):
        here = os.path.join(root, 'templates', 'harness')
        if here not in sys.path:
            sys.path.insert(0, here)
        import selftest
        return selftest.run(root, strict=True)

    def project(self, project_root, cmd):
        return subprocess.run([os.path.join(project_root, 'hx'), cmd], cwd=project_root).returncode

    def close(self, root, id, note):
        return subprocess.run(['./hx', 'harness-bug', 'close', id, '--note', note], cwd=root).returncode


def run(root, ticket, note, dry_run=False, from_step=None, runner=None, out=print):
    """Run STEPS in order from from_step; stop at the first failure. Return the exit code."""
    root = os.path.abspath(root)
    if not is_harness_repo(root):
        out('release: only in the harness repo')
        return 2
    try:
        title, project_root = read_ticket(root, ticket)
    except ValueError as e:
        out('release: %s' % e)
        return 2
    if from_step is not None and from_step not in STEPS:
        out('release: unknown step %s; steps: %s' % (from_step, ', '.join(STEPS)))
        return 2
    todo = STEPS[STEPS.index(from_step):] if from_step else list(STEPS)
    install = os.path.join(root, 'install.py')
    with open(install, 'rb') as f:
        original = f.read()
    text = original.decode('utf-8')
    try:
        if 'bump' in todo:
            new_text, old, version = bump_patch(text)
        else:
            new_text, old, version = text, None, current_version(text)
    except ValueError as e:
        out('release: %s' % e)
        return 2
    message = commit_message(version, title, ticket, note)

    if dry_run:
        try:
            files = stage_list(root)
        except RuntimeError as e:
            out('release: %s' % e)
            return 2
        if 'bump' in todo and 'install.py' not in files:
            files.insert(0, 'install.py')
        out('version: %s' % (version if old is None else '%s -> %s' % (old, version)))
        out('would stage: %s' % ' '.join(files))
        out('commit message:\n%s' % message)
        out('project root: %s' % project_root)
        out('steps: %s' % ', '.join(todo))
        return 0

    runner = runner or Runner()
    done = []
    sha = None

    def fail(step, reason):
        out('release: step %s failed: %s; done: %s; to continue: ./hx release %s --note "..." --from %s'
            % (step, reason, ', '.join(done), ticket, step))
        return 1

    for step in todo:
        if step == 'bump':
            with open(install, 'wb') as f:
                f.write(new_text.encode('utf-8'))
            out('release: version %s -> %s' % (old, version))
        elif step == 'selftest':
            try:
                rc = runner.selftest(root)
                reason = 'selftest returned %s' % rc
            except Exception as e:
                rc, reason = 1, 'selftest raised %s' % e
            if rc != 0:
                if 'bump' in done:
                    with open(install, 'wb') as f:
                        f.write(original)
                    reason += '; install.py restored'
                return fail(step, reason)
        elif step == 'commit':
            try:
                files = stage_list(root)
            except RuntimeError as e:
                return fail(step, str(e))
            out('staged: %s' % ' '.join(files))
            if not files:
                return fail(step, 'nothing to stage')
            p = _git(root, 'add', '--', *files)
            if p.returncode != 0:
                return fail(step, 'git add failed: %s' % p.stderr.strip())
            p = _git(root, 'commit', '-m', message, '--', *files)
            if p.returncode != 0:
                return fail(step, 'git commit failed: %s' % (p.stderr.strip() or p.stdout.strip()))
            sha = short_head(root)
        elif step == 'push':
            if sha is None:
                sha = short_head(root)
            p = _git(root, 'push')
            if p.returncode != 0:
                return fail(step, 'git push failed (commit %s stays): %s' % (sha, p.stderr.strip()))
        elif step in ('update', 'verify'):
            try:
                rc = runner.project(project_root, step)
                reason = '%s/hx %s returned %s' % (project_root, step, rc)
            except Exception as e:
                rc, reason = 1, '%s/hx %s raised %s' % (project_root, step, e)
            if rc != 0:
                return fail(step, reason)
        elif step == 'close':
            if sha is None:
                sha = short_head(root)
            try:
                rc = runner.close(root, ticket, note + ' (%s)' % sha)
                reason = 'harness-bug close returned %s' % rc
            except Exception as e:
                rc, reason = 1, 'harness-bug close raised %s' % e
            if rc != 0:
                return fail(step, reason)
        done.append(step)
    out('release: %s done (%s); steps: %s' % (version, sha or short_head(root), ', '.join(done)))
    return 0


def main(argv=None, root=None):
    parser = argparse.ArgumentParser(prog='hx release', description='Release a harness fix.')
    parser.add_argument('ticket')
    parser.add_argument('--note', required=True)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--from', dest='from_step', choices=STEPS, metavar='STEP')
    args = parser.parse_args(argv)
    return run(root or os.getcwd(), args.ticket, args.note, dry_run=args.dry_run, from_step=args.from_step)


if __name__ == '__main__':
    sys.exit(main())
