#!/usr/bin/env python3
"""Installs come from the skill's last commit, never its working tree (ticket 20261216-085417).

Run: python3 tests/console/test_install_head.py
"""
import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VERSION_LINE = re.compile(r"^VERSION = '([^']+)'", re.M)
MARKER = '# UNCOMMITTED-MARKER'


def clean_env():
    """The caller's env without the head-export variables (and without GIT_* that would point git elsewhere)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.pop('HARNESS_HEAD_EXPORT', None)
    env.pop('HARNESS_SOURCE', None)
    env['HARNESS_NO_CONSOLE_SYNC'] = '1'   # never write into a real running console's folder
    return env


def git(*args, cwd):
    subprocess.run(['git', '-c', 'user.name=hx-test', '-c', 'user.email=hx-test@example.invalid',
                    '-c', 'commit.gpgsign=false', *args], cwd=cwd, env=clean_env(), check=True,
                   capture_output=True, text=True, timeout=120)


def make_skill(tmp, commit=True):
    """Fake skill repo in tmp/skill: install.py, templates/ and tests/console/ from this repo, committed (unless
    commit is False), then changed without a commit. Returns (skill path, committed VERSION)."""
    skill = os.path.join(tmp, 'skill')
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc')
    os.makedirs(os.path.join(skill, 'tests'))
    shutil.copy2(os.path.join(REPO, 'install.py'), os.path.join(skill, 'install.py'))
    shutil.copytree(os.path.join(REPO, 'templates'), os.path.join(skill, 'templates'), ignore=ignore)
    shutil.copytree(os.path.join(REPO, 'tests', 'console'), os.path.join(skill, 'tests', 'console'), ignore=ignore)
    git('init', '-q', cwd=skill)
    if commit:
        git('add', '-A', cwd=skill)
        git('commit', '-q', '-m', 'skill', cwd=skill)
    inst = os.path.join(skill, 'install.py')
    with open(inst, encoding='utf-8') as f:
        text = f.read()
    version = VERSION_LINE.search(text).group(1)
    assert version != '9.9.9'
    with open(inst, 'w', encoding='utf-8') as f:
        f.write(VERSION_LINE.sub("VERSION = '9.9.9'", text, count=1))
    with open(os.path.join(skill, 'templates', 'harness', 'ctx_guard.py'), 'a', encoding='utf-8') as f:
        f.write('\n' + MARKER + '\n')
    return skill, version


def head_dirs():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), 'hx-head-*')))


class InstallFromHead(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='test-install-head-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _proj(self):
        proj = os.path.join(self.tmp, 'proj')
        os.makedirs(proj)
        git('init', '-q', proj, cwd=self.tmp)
        return proj

    def _install(self, skill, proj):
        return subprocess.run([sys.executable, os.path.join(skill, 'install.py'), '--project-dir', proj,
                               '--name', 'proj'], cwd=self.tmp, env=clean_env(), capture_output=True, text=True,
                              timeout=300)

    def test_install_ships_last_commit_not_working_tree(self):
        skill, version = make_skill(self.tmp)
        proj = self._proj()
        before = head_dirs()
        r = self._install(skill, proj)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        harness = os.path.join(proj, '.claude', 'harness')
        with open(os.path.join(harness, 'ctx_guard.py'), encoding='utf-8') as f:
            self.assertNotIn('UNCOMMITTED-MARKER', f.read())
        with open(os.path.join(harness, 'config.json'), encoding='utf-8') as f:
            cfg = json.load(f)
        self.assertEqual(cfg['harness_version'], version)
        self.assertNotEqual(cfg['harness_version'], '9.9.9')
        self.assertEqual(cfg['source'], os.path.realpath(skill))
        self.assertEqual(head_dirs() - before, set())

    def test_print_version_is_committed(self):
        skill, version = make_skill(self.tmp)
        r = subprocess.run([sys.executable, os.path.join(skill, 'install.py'), '--print-version'], cwd=self.tmp,
                           env=clean_env(), capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), version)
        self.assertNotIn('9.9.9', r.stdout)

    def test_no_commit_fails_without_fallback(self):
        skill, _ = make_skill(self.tmp, commit=False)
        proj = self._proj()
        r = self._install(skill, proj)
        self.assertNotEqual(r.returncode, 0, r.stdout[-2000:])
        self.assertIn('could not export the last commit', r.stderr)
        self.assertFalse(os.path.exists(os.path.join(proj, '.claude', 'harness', 'ctx_guard.py')))

    def test_source_version_head_vs_root(self):
        skill, version = make_skill(self.tmp)
        state = os.path.join(self.tmp, 'state')
        os.makedirs(state)
        harness_dir = os.path.join(REPO, 'templates', 'harness')
        env = {'HARNESS_STATE_DIR': state,   # never the live state (as test_guards.py sets it)
               'HARNESS_GEMINI_PLAN_CACHE': os.path.join(self.tmp, 'no-gemini-plan.tsv')}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, 'path', [harness_dir, *sys.path]), \
                mock.patch.object(sys, 'dont_write_bytecode', True):
            spec = importlib.util.spec_from_file_location('_install_head_harness',
                                                          os.path.join(harness_dir, 'harness.py'))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertEqual(mod._source_version(skill), version)
            with mock.patch.object(mod, 'ROOT', skill):
                self.assertEqual(mod._source_version(skill), '9.9.9')


if __name__ == '__main__':
    unittest.main(verbosity=2)
