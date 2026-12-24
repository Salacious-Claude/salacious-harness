"""An install ships the ticket modules and the post-commit hook: python3 tests/console/test_install_tickets.py"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

SKILL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Installs in these tests must never write into a real running console's folder or the real ticket store.
os.environ['HARNESS_NO_CONSOLE_SYNC'] = '1'
os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp(prefix='hx-tickets-')
atexit.register(shutil.rmtree, os.environ['HX_TICKETS_DIR'], ignore_errors=True)

with mock.patch.object(sys, 'path', [SKILL, *sys.path]), mock.patch.object(sys, 'dont_write_bytecode', True):
    import install

MODULES = ('tickets.py', 'ticket_cli.py', 'ticket_route.py')
MARKER = b'# harness: ticket log-commit'
KEPT_NOTE = 'post-commit hook kept (not ours)'


def _install_project(root):
    """Install into root from a copy of the working tree beside it; returns the installer's output."""
    # The installer refuses targets inside its own source directory, and a clone installs its last commit.
    skill = root.parent / 'skill'
    if not skill.exists():
        shutil.copytree(Path(SKILL, 'templates'), skill / 'templates', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(Path(SKILL, 'install.py'), skill / 'install.py')
        fixture = skill / 'tests/console/fixture.py'
        fixture.parent.mkdir(parents=True)
        shutil.copy2(Path(SKILL, 'tests/console/fixture.py'), fixture)
    root.mkdir(exist_ok=True)
    result = subprocess.run(
        [sys.executable, str(skill / 'install.py'), '--project-dir', str(root), '--name', 'Test Project'],
        env={**os.environ, 'CLAUDE_CONFIG_DIR': str(root)}, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    return result.stdout


def _git_project(d):
    root = Path(d, 'project')
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    assert (root / '.git').is_dir()
    return root


def test_version_and_owned_ticket_modules():
    assert tuple(map(int, install.VERSION.split('.'))) >= (1, 0, 471), install.VERSION
    for name in MODULES:
        assert name in install.OWNED, name
        assert Path(SKILL, 'templates/harness', name).is_file(), name


def test_install_copies_ticket_modules():
    with tempfile.TemporaryDirectory() as d:
        root = _git_project(d)
        _install_project(root)
        for name in MODULES:
            assert (root / '.claude/harness' / name).is_file(), name


def test_post_commit_hook_created_and_idempotent():
    with tempfile.TemporaryDirectory() as d:
        root = _git_project(d)
        hook = root / '.git/hooks/post-commit'
        assert not hook.exists()
        assert KEPT_NOTE not in _install_project(root)
        assert hook.is_file()
        assert os.access(hook, os.X_OK)
        first = hook.read_bytes()
        lines = first.splitlines()
        assert lines[0] == b'#!/bin/sh', first
        assert MARKER in lines, first
        assert b'python3 .claude/harness/ticket_cli.py log-commit >/dev/null 2>&1 || true' in lines, first
        # No commit to record, then no ticket_cli.py at all: the hook stays silent and exits 0.
        for _ in range(2):
            run = subprocess.run([str(hook)], cwd=root, capture_output=True, timeout=60)
            assert (run.returncode, run.stdout, run.stderr) == (0, b'', b''), run
            (root / '.claude/harness/ticket_cli.py').unlink(missing_ok=True)
        assert KEPT_NOTE not in _install_project(root)
        assert hook.read_bytes() == first
        assert os.access(hook, os.X_OK)


def test_foreign_post_commit_left_untouched():
    with tempfile.TemporaryDirectory() as d:
        root = _git_project(d)
        hook = root / '.git/hooks/post-commit'
        hook.parent.mkdir(exist_ok=True)
        original = b'#!/bin/sh\necho my own hook\n'
        hook.write_bytes(original)
        hook.chmod(0o700)
        output = _install_project(root)
        assert hook.read_bytes() == original
        assert hook.stat().st_mode & 0o777 == 0o700
        assert KEPT_NOTE in output, output[-2000:]


def test_non_git_install_does_not_fail():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d, 'project')
        output = _install_project(root)
        assert (root / '.claude/harness/ticket_cli.py').is_file()
        assert not (root / '.git').exists()
        assert KEPT_NOTE not in output


if __name__ == '__main__':
    test_version_and_owned_ticket_modules()
    test_install_copies_ticket_modules()
    test_post_commit_hook_created_and_idempotent()
    test_foreign_post_commit_left_untouched()
    test_non_git_install_does_not_fail()
    print('5 tests passed')
