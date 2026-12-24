"""Install into a project that was never harness managed keeps its files: python3 tests/console/test_install_import.py"""
import io
import importlib.util
import shutil
import os
import subprocess
import sys
import tempfile
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

INSTALL_VERSION = re.search(r"^VERSION = '([^']+)'", open(os.path.join(os.path.dirname(__file__), '..', '..', 'install.py')).read(), re.M).group(1)

SKILL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Installs in these tests must never write into a real running console's folder.
os.environ['HARNESS_NO_CONSOLE_SYNC'] = '1'

with mock.patch.object(sys, 'path', [SKILL, *sys.path]), mock.patch.object(sys, 'dont_write_bytecode', True):
    import install

import glob
import json

NAME = 'shop-app'
CLAUDE_MD = ('# Shop app\n'
             '\n'
             'Run `make test` before every commit.\n'
             'Never edit vendor/ by hand.\n')
SETTINGS = {
    'hooks': {
        'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'echo project-pre-tool-hook'}]}],
        'Stop': [{'hooks': [{'type': 'command', 'command': 'echo project-stop-hook'}]}],
    },
    'includeCoAuthoredBy': False,
}
WORKER_MD = ('---\n'
             'name: worker\n'
             'description: the shop app worker\n'
             '---\n'
             'Project worker text: build the shop app checkout page.\n')
GITIGNORE = 'node_modules/\n*.log\n'
SOURCE_REL = 'src/app.py'
SOURCE = 'print("shop app")\n'
PROJECT_FILES = ('CLAUDE.md', '.claude/settings.json', '.claude/agents/worker.md', '.gitignore')


def make_imported_project(base):
    """A never-harness-managed folder inside base: own files, `git init -q`, then the installer.
    -> (root, {rel: original bytes}, installer result)"""
    root = os.path.join(base, NAME)
    files = {
        'CLAUDE.md': CLAUDE_MD,
        '.claude/settings.json': json.dumps(SETTINGS, indent=2) + '\n',
        '.claude/agents/worker.md': WORKER_MD,
        '.gitignore': GITIGNORE,
        SOURCE_REL: SOURCE,
    }
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text(text)
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    originals = {rel: Path(root, rel).read_bytes() for rel in files}
    return root, originals, run_install(root)


def run_install(root):
    return subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', root, '--name', NAME],
                          capture_output=True, text=True, timeout=120)


class ImportInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.originals, r = make_imported_project(tmp.name)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        self.hdir = os.path.join(self.root, '.claude', 'harness')

    def backups(self, rel):
        return [Path(p).read_bytes() for p in glob.glob(os.path.join(self.hdir, 'backup', '*', rel))]

    def assert_originals_kept(self):
        """Every project file the installer changed has its original text still in place or under backup/<stamp>/."""
        for rel, old in self.originals.items():
            new = Path(self.root, rel).read_bytes()
            if new == old:
                continue
            in_place = new.startswith(old)
            self.assertTrue(in_place or old in self.backups(rel),
                            '%s changed and its original is neither still in place nor under '
                            '.claude/harness/backup/<stamp>/' % rel)

    def test_import_install_keeps_claude_md_lines(self):
        text = Path(self.root, 'CLAUDE.md').read_text()
        lines = text.splitlines()
        for line in CLAUDE_MD.splitlines():
            self.assertIn(line, lines)
        self.assertEqual(text.count('<!-- harness:begin'), 1, text)
        self.assertEqual(text.count('<!-- harness:end -->'), 1, text)
        begin, end = text.find('<!-- harness:begin'), text.find('<!-- harness:end -->')
        self.assertLess(begin, end)
        self.assertIn('use the `brainstorm` skill, not `superpowers:brainstorming`', text[begin:end])
        self.assertIn(self.originals['CLAUDE.md'], self.backups('CLAUDE.md'), 'no CLAUDE.md copy under backup/<stamp>/')
        self.assert_originals_kept()

    def test_import_install_merges_settings_hooks(self):
        settings = json.loads(Path(self.root, '.claude', 'settings.json').read_text())
        self.assertIn('includeCoAuthoredBy', settings)
        self.assertIs(settings['includeCoAuthoredBy'], False)
        for event, groups in SETTINGS['hooks'].items():
            for group in groups:
                self.assertIn(group, settings['hooks'].get(event, []))
        cmds = [h.get('command', '') for groups in settings['hooks'].values() for g in groups for h in g.get('hooks', [])]
        self.assertTrue(any('.claude/harness/ctx_guard.py' in c for c in cmds), cmds)
        self.assertTrue(any('harness/harness.py" update' in c for c in cmds), cmds)
        self.assertIn(self.originals['.claude/settings.json'], self.backups('.claude/settings.json'),
                      'no settings.json copy under backup/<stamp>/')
        self.assert_originals_kept()

    def test_import_install_keeps_foreign_agent_file(self):
        worker = Path(self.root, '.claude', 'agents', 'worker.md').read_bytes()
        if worker == self.originals['.claude/agents/worker.md']:
            incoming = Path(self.hdir, 'incoming', '.claude', 'agents', 'worker.md')
            self.assertTrue(incoming.is_file(), 'harness worker.md not under .claude/harness/incoming/')
            self.assertNotEqual(incoming.read_bytes(), worker)
        else:
            self.assertIn(self.originals['.claude/agents/worker.md'], self.backups('.claude/agents/worker.md'),
                          'worker.md replaced without a copy under .claude/harness/backup/')
        self.assert_originals_kept()

    def test_import_install_keeps_gitignore_and_is_idempotent(self):
        lines = Path(self.root, '.gitignore').read_text().splitlines()
        for line in GITIGNORE.splitlines():
            self.assertIn(line, lines)
        self.assert_originals_kept()
        first = {rel: Path(self.root, rel).read_bytes() for rel in PROJECT_FILES}
        cpath = os.path.join(self.hdir, 'config.json')
        cfg = json.loads(Path(cpath).read_text())
        cfg.setdefault('console', {})['imported_projects'] = [self.root]
        Path(cpath).write_text(json.dumps(cfg, indent=1) + '\n')
        r = run_install(self.root)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        for rel in PROJECT_FILES:
            self.assertEqual(Path(self.root, rel).read_bytes(), first[rel], rel + ' changed by the second install')
        cfg = json.loads(Path(cpath).read_text())
        self.assertEqual(cfg['console']['imported_projects'], [self.root])
        self.assert_originals_kept()


if __name__ == '__main__':
    unittest.main()
