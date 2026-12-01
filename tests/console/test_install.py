"""A fresh install puts the whole console beside backend.py: python3 -m unittest tests/console/test_install.py"""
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

with mock.patch.object(sys, 'path', [SKILL, *sys.path]), mock.patch.object(sys, 'dont_write_bytecode', True):
    import install


class FreshInstall(unittest.TestCase):
    def test_voice_worker_beside_backend(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            voice = os.path.join(d, '.claude', 'harness', 'console', 'voice')
            harness = os.path.join(d, '.claude', 'harness')
            for name in install.SCOUT_FILES:
                self.assertTrue(os.path.isfile(os.path.join(harness, 'console', name)), 'missing console/' + name)
            self.assertTrue(os.path.isfile(os.path.join(harness, 'planner_launch.py')), 'missing planner_launch.py')
            for name in ('jarvis_voice.py', 'requirements.txt'):
                self.assertTrue(os.path.isfile(os.path.join(voice, name)), 'missing console/voice/' + name)
            self.assertFalse(os.path.exists(os.path.join(voice, '__pycache__')))

    def test_console_update_copies_every_scout_file(self):
        # `hx console update` keeps its own list; it must name every file the installer ships beside backend.py.
        import re
        src = open(os.path.join(SKILL, 'templates', 'harness', 'harness.py')).read()
        m = re.search(r"for name in \(('code_scout\.py'[^)]*)\):", src)
        self.assertIsNotNone(m)
        self.assertEqual(set(re.findall(r"'([^']+)'", m.group(1))), set(install.SCOUT_FILES))

    def test_project_roots_default_preserves_owner_value(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            config = os.path.join(d, '.claude', 'harness', 'config.json')
            with open(config) as stream:
                cfg = json.load(stream)
            self.assertEqual(cfg['console']['project_roots'], ['~', '~/projects'])
            self.assertEqual(cfg['harness_version'], INSTALL_VERSION)
            cfg['console']['project_roots'] = ['~/work']
            with open(config, 'w') as stream:
                json.dump(cfg, stream)
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            with open(config) as stream:
                self.assertEqual(json.load(stream)['console']['project_roots'], ['~/work'])

    def test_permission_popup_hook_and_files(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            hdir = os.path.join(d, '.claude', 'harness')
            for name in ('perm_console.py', 'tests/test_perm_console.py', 'perm_popup.py', 'perm_popup_ask.py', 'perm_popup.ps1'):
                self.assertTrue(os.path.isfile(os.path.join(hdir, name)), 'missing ' + name)
            loaded = subprocess.run(
                [sys.executable, '-c',
                 'import backend; assert backend.permission_transport.MAX_PAYLOAD == 65536'],
                cwd=os.path.join(hdir, 'console'), capture_output=True, text=True, timeout=10)
            self.assertEqual(loaded.returncode, 0, loaded.stderr[-2000:])
            hooks = json.load(open(os.path.join(d, '.claude', 'settings.json')))['hooks']
            found = [h for g in hooks.get('PermissionRequest', []) for h in g['hooks']
                     if 'ctx_guard.py' in h['command'] and h['command'].rstrip().endswith('permission')]
            self.assertEqual([h['timeout'] for h in found], [600])


def _skill_copy(d, ignore_rules):
    """A copy of the skill folder as its own git repository, so a self-host install never touches the real one."""
    import shutil
    dst = os.path.join(d, 'skill')
    shutil.copytree(SKILL, dst, ignore=shutil.ignore_patterns('.git', '.claude', 'hx', '__pycache__'))
    subprocess.run(['git', 'init', '-q', dst], check=True)
    gi = os.path.join(dst, '.gitignore')
    lines = []
    if os.path.isfile(gi):  # the public tree ships no .gitignore
        with open(gi) as f:
            lines = [l for l in f.read().splitlines() if l.strip() not in ('.claude/', 'hx')]
    with open(gi, 'w') as f:
        f.write('\n'.join(lines + (['.claude/', 'hx'] if ignore_rules else [])) + '\n')
    return dst


def _install(skill, *extra):
    return subprocess.run([sys.executable, os.path.join(skill, 'install.py'), '--project-dir', skill, *extra],
                          capture_output=True, text=True, timeout=120)


class SelfHost(unittest.TestCase):
    def test_skill_folder_refused_without_flag(self):
        with tempfile.TemporaryDirectory() as d:
            r = _install(_skill_copy(d, True))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('refusing', r.stderr)

    def test_self_host_needs_ignored_install(self):
        with tempfile.TemporaryDirectory() as d:
            skill = _skill_copy(d, False)
            r = _install(skill, '--self-host')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('--self-host needs', r.stderr)
            self.assertFalse(os.path.exists(os.path.join(skill, '.claude', 'harness')))

    def test_self_host_installs_into_skill_folder(self):
        with tempfile.TemporaryDirectory() as d:
            skill = _skill_copy(d, True)
            r = _install(skill, '--self-host')
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            self.assertTrue(os.path.isfile(os.path.join(skill, '.claude', 'harness', 'config.json')))
            self.assertTrue(os.path.isfile(os.path.join(skill, 'hx')))
            st = subprocess.run(['git', '-C', skill, 'status', '--porcelain', '--', '.claude', 'hx'],
                                capture_output=True, text=True).stdout
            self.assertEqual(st.strip(), '', 'installed files must stay ignored: ' + st)

    def test_self_host_refused_for_other_folders(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d, '--self-host'],
                               capture_output=True, text=True, timeout=120)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('--self-host is only for', r.stderr)


class ImportChecks(unittest.TestCase):
    def _verify_installed_imports(self, root, source=SKILL):
        spec = importlib.util.spec_from_file_location(
            '_test_harness_imports', os.path.join(SKILL, 'templates', 'harness', 'harness.py'))
        harness = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'dont_write_bytecode', True):
            spec.loader.exec_module(harness)
        output = io.StringIO()
        counter = harness.Check()
        original_path = list(sys.path)
        bytecode = sys.dont_write_bytecode
        with mock.patch.multiple(harness, ROOT=root), mock.patch.object(
                harness, '_find_source', return_value=source), mock.patch.object(
                harness, 'config', return_value={'harness_version': 'installed-test'}), mock.patch.object(
                sys, 'argv', ['hx', 'verify', 'imports']), mock.patch.object(
                harness.subprocess, 'run', side_effect=AssertionError('imports selector ran subprocess')):
            with redirect_stdout(output):
                status = harness.cmd_verify()
        self.assertEqual(sys.path, original_path)
        self.assertEqual(sys.dont_write_bytecode, bytecode)
        return status, output.getvalue()

    def _copy_import_tree(self, root):
        target = Path(root, '.claude', 'harness')
        shutil.copytree(Path(SKILL, 'templates', 'harness'), target,
                        ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(Path(SKILL, 'templates', 'console'), target / 'console',
                        ignore=shutil.ignore_patterns('__pycache__'))
        return target

    def test_verify_imports_intact(self):
        with tempfile.TemporaryDirectory() as root:
            self._copy_import_tree(root)
            status, output = self._verify_installed_imports(root)
        self.assertEqual(status, 0, output)
        self.assertEqual(output, 'imports: PASS local imports and loader targets\n')

    def test_verify_imports_missing_route(self):
        with tempfile.TemporaryDirectory() as root:
            target = self._copy_import_tree(root)
            (target / 'route.py').unlink()
            status, output = self._verify_installed_imports(root)
        self.assertEqual(status, 1, output)
        self.assertIn('imports: FAIL ', output)
        self.assertIn('missing local module route', output)

    def test_verify_imports_missing_loader_target(self):
        with tempfile.TemporaryDirectory() as root:
            target = self._copy_import_tree(root)
            (target / 'console' / 'design_scout.py').unlink()
            status, output = self._verify_installed_imports(root)
        self.assertEqual(status, 1, output)
        self.assertIn('imports: FAIL ', output)
        self.assertIn('missing local module design_scout', output)

    def test_verify_imports_source_not_found(self):
        with tempfile.TemporaryDirectory() as root:
            status, output = self._verify_installed_imports(root, source=None)
        self.assertEqual(status, 0, output)
        self.assertEqual(output, 'imports: WARN harness repository not found; local-import check skipped\n')

    def test_verify_imports_incompatible_checker(self):
        for body in ("VERSION = 'source-test'\n", "VERSION = 'source-test'\nraise RuntimeError('broken checker')\n"):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as root:
                Path(root, 'install.py').write_text(body)
                status, output = self._verify_installed_imports(root, source=root)
                self.assertFalse(Path(root, '__pycache__').exists())
            self.assertEqual(status, 1, output)
            self.assertIn('imports: FAIL checker unavailable', output)
            self.assertIn('installed version installed-test, source version source-test', output)

    def test_find_source_config_dir_fallback_preserves_precedence(self):
        spec = importlib.util.spec_from_file_location(
            '_test_harness_discovery', os.path.join(SKILL, 'templates', 'harness', 'harness.py'))
        harness = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, 'dont_write_bytecode', True):
            spec.loader.exec_module(harness)
        candidates = ['/env', '/configured', '/default/skills/setup-harness',
                      '/account/skills/setup-harness']
        with mock.patch.dict(os.environ, {'HARNESS_SOURCE': '/env', 'CLAUDE_CONFIG_DIR': '/account'}), mock.patch.object(
                harness.os.path, 'expanduser', return_value=candidates[2]):
            for first in range(len(candidates)):
                available = {os.path.join(p, 'install.py') for p in candidates[first:]}
                with mock.patch.object(harness.os.path, 'isfile', side_effect=lambda p: p in available):
                    self.assertEqual(harness._find_source({'source': '/configured'}), candidates[first])

    def test_missing_sibling(self):
        files = {'a.py': '# heading\nimport route\n', 'route.py': ''}
        self.assertEqual(install.check_local_imports(files, {'a'}),
                         ['install: a.py:2: missing local module route'])

    def test_import_inside_function(self):
        files = {'a.py': 'def f():\n    import route\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}, {'a', 'route'}),
                         ['install: a.py:2: missing local module route'])

    def test_imports_inside_try_and_except(self):
        files = {'a.py': 'try:\n    import route\nexcept ImportError:\n    import fallback\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}, {'a', 'route', 'fallback'}),
                         ['install: a.py:2: missing local module route',
                          'install: a.py:4: missing local module fallback'])

    def test_external_imports(self):
        files = {'a.py': 'import requests, json\nfrom os import path\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}), [])

    def test_aliased_and_dotted_imports(self):
        files = {'a.py': 'import route as r\nfrom route import x\n'
                 'import route.sub as r\nfrom route.sub import x\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}, {'a', 'route'}),
                         [f'install: a.py:{line}: missing local module route' for line in range(1, 5)])
        self.assertEqual(install.check_local_imports(files, {'a', 'route'}, {'a', 'route'}), [])

    def test_distinct_imports_on_one_line(self):
        files = {'a.py': 'import route; from route import x\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}, {'a', 'route'}),
                         ['install: a.py:1: missing local module route'] * 2)

    def test_relative_imports(self):
        files = {'a.py': 'from . import x, z\nfrom .x import y\nfrom ..z.sub import y\n'}
        self.assertEqual(install.check_local_imports(files, {'a'}, {'a', 'x', 'z'}),
                         ['install: a.py:1: missing local module x',
                          'install: a.py:1: missing local module z',
                          'install: a.py:2: missing local module x',
                          'install: a.py:3: missing local module z'])

    def test_unparsable_source_continues_to_next_file(self):
        files = {'broken.py': 'def (:\n', 'a.py': 'import route\n'}
        errors = install.check_local_imports(files, {'a'}, {'a', 'route'})
        self.assertEqual(len(errors), 2)
        self.assertTrue(errors[0].startswith('install: broken.py: cannot read/parse: '))
        self.assertEqual(errors[1], 'install: a.py:1: missing local module route')

    def test_loader_targets(self):
        self.assertEqual(install.LOADER_TARGETS, (
            ('console/backend.py', 'agent_watch.py', '.claude/harness/'),
            ('console/backend.py', 'route.py', '.claude/harness/'),
            ('console/backend.py', 'planner_launch.py', '.claude/harness/'),
            ('console/backend.py', 'perm_console.py', '.claude/harness/'),
            ('console/backend.py', 'code_scout.py', '.claude/harness/console/'),
            ('console/backend.py', 'doc_scout.py', '.claude/harness/console/'),
            ('console/backend.py', 'design_scout.py', '.claude/harness/console/'),
            ('console/backend.py', 'aug_input.py', '.claude/harness/console/'),
            ('console/backend.py', 'review_store.py', '.claude/harness/console/'),
        ))

    def test_loader_target_needs_its_exact_directory(self):
        harness = '.claude/harness/'
        console = '.claude/harness/console/'
        targets = (('console/backend.py', 'route.py', harness),)
        sources = {'console/backend.py': '# heading\n# route\n# route.py\n'}
        with mock.patch.object(install, 'LOADER_TARGETS', targets):
            self.assertEqual(install.check_loader_targets({console: {'route.py'}}, sources),
                             ['install: console/backend.py:2: missing local module route'])
            self.assertEqual(install.check_loader_targets({harness: {'route.py'}}), [])

    def test_static_import_needs_its_own_directory(self):
        with tempfile.TemporaryDirectory() as d:
            templates = Path(d, 'templates')
            (templates / 'harness').mkdir(parents=True)
            (templates / 'console').mkdir()
            (templates / 'harness' / 'a.py').write_text('import route\n')
            (templates / 'harness' / 'route.py').write_text('')
            (templates / 'console' / 'route.py').write_text('')
            (templates / 'console' / 'backend.py').write_text('import route\n')
            with mock.patch.multiple(install, TPL=templates, OWNED=('a.py',),
                                     SCOUT_FILES=('route.py',), LOADER_TARGETS=()):
                self.assertEqual(install._run_import_checks(d, planned=True),
                                 ['install: a.py:1: missing local module route'])

    def test_real_templates(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(install._run_import_checks(d, planned=True), [])

    def test_missing_template_source_reports_read_error(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(install, 'OWNED', ('absent.py',)):
            errors = install._run_import_checks(d, planned=True)
            self.assertTrue(any(error.startswith('install: absent.py: cannot read/parse: ')
                                for error in errors))

    def test_preflight_failure_leaves_target_empty(self):
        targets = install.LOADER_TARGETS + (('console/backend.py', 'missing_target.py', '.claude/harness/'),)
        for flags in ([], ['--dry-run']):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as d:
                stderr = io.StringIO()
                with mock.patch.object(install, 'LOADER_TARGETS', targets), redirect_stderr(stderr):
                    with mock.patch.object(sys, 'argv', ['install.py', '--project-dir', d, *flags]):
                        with self.assertRaises(SystemExit) as result:
                            install.main()
                self.assertNotEqual(result.exception.code, 0)
                self.assertEqual(stderr.getvalue(), 'install: console/backend.py:0: missing local module missing_target\n')
                self.assertEqual(os.listdir(d), [])

    def test_dry_run_excludes_planned_prune(self):
        targets = install.LOADER_TARGETS + (('console/backend.py', 'unsticker.md', '.claude/agents/'),)
        with tempfile.TemporaryDirectory() as d:
            old_agent = Path(d, '.claude', 'agents', 'unsticker.md')
            old_agent.parent.mkdir(parents=True)
            old_agent.write_text('old agent\n')
            stderr = io.StringIO()
            argv = ['install.py', '--project-dir', d, '--dry-run', '--force']
            with mock.patch.object(install, 'LOADER_TARGETS', targets), redirect_stderr(stderr):
                with mock.patch.object(sys, 'argv', argv), self.assertRaises(SystemExit) as result:
                    install.main()
            self.assertNotEqual(result.exception.code, 0)
            self.assertIn('install: console/backend.py:0: missing local module unsticker\n', stderr.getvalue())
            self.assertEqual(old_agent.read_text(), 'old agent\n')
            self.assertFalse(Path(d, '.claude', 'harness').exists())

    def test_postcopy_reads_installed_sources(self):
        with tempfile.TemporaryDirectory() as d:
            hdir = Path(d, '.claude', 'harness')
            hdir.mkdir(parents=True)
            (hdir / 'broken.py').write_text('def (:\n')
            stderr = io.StringIO()
            with mock.patch.multiple(sys, argv=['install.py', '--project-dir', d], dont_write_bytecode=True):
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as result:
                    install.main()
            self.assertNotEqual(result.exception.code, 0)
            self.assertIn('install: broken.py: cannot read/parse: ', stderr.getvalue())
            self.assertTrue((hdir / 'console' / 'backend.py').is_file())


class PublicMarker(unittest.TestCase):
    """PUBLIC_RELEASE beside install.py makes a new project Claude only (labs codex/gemini off)."""

    def _labs(self, marker, preset=None):
        import json
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'skill')
            shutil.copytree(SKILL, src, ignore=shutil.ignore_patterns('.git', '.claude', 'hx', '__pycache__',
                                                                      'node_modules', 'target', '.superpowers'))
            if marker:
                open(os.path.join(src, 'PUBLIC_RELEASE'), 'w').close()
            elif os.path.exists(os.path.join(src, 'PUBLIC_RELEASE')):
                os.remove(os.path.join(src, 'PUBLIC_RELEASE'))  # the public tree ships the marker
            proj = os.path.join(d, 'proj')
            os.makedirs(proj)
            subprocess.run(['git', 'init', '-q', proj], check=True)
            if preset is not None:
                os.makedirs(os.path.join(proj, '.claude', 'harness'))
                with open(os.path.join(proj, '.claude', 'harness', 'config.json'), 'w') as f:
                    json.dump(preset, f)
            r = subprocess.run([sys.executable, os.path.join(src, 'install.py'), '--project-dir', proj],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-800:] + r.stderr[-800:])
            with open(os.path.join(proj, '.claude', 'harness', 'config.json')) as f:
                return json.load(f).get('labs', 'ABSENT')

    def test_public_marker_writes_labs_off(self):
        self.assertEqual(self._labs(True), {'codex': False, 'gemini': False})

    def test_no_marker_no_labs(self):
        self.assertEqual(self._labs(False), 'ABSENT')

    def test_existing_labs_kept(self):
        self.assertEqual(self._labs(True, {'labs': {'codex': True}}), {'codex': True})


class VoiceFilesNote(unittest.TestCase):
    """The installer tells a new user which voice files they must supply themselves."""

    def test_voice_note_lists_missing(self):
        with tempfile.TemporaryDirectory() as home:
            note = install.voice_files_note(home)
        self.assertIn('jarvis_ref.wav', note)
        self.assertIn('en_GB-alan-medium.onnx', note)
        self.assertNotIn(home, note)  # paths shown as ~/..., never this machine's home
        self.assertNotIn(os.path.expanduser('~'), note)

    def test_voice_note_silent_when_present(self):
        with tempfile.TemporaryDirectory() as home:
            for rel in ('ai-shared/voice/jarvis_ref.wav', 'ai-shared/voice/jarvis_ref.txt',
                        'ai-shared/models/piper/en_GB-alan-medium.onnx'):
                os.makedirs(os.path.dirname(os.path.join(home, rel)), exist_ok=True)
                open(os.path.join(home, rel), 'w').close()
            os.makedirs(os.path.join(home, 'ai-shared/models/hf'))
            self.assertEqual(install.voice_files_note(home), '')


if __name__ == '__main__':
    unittest.main()
