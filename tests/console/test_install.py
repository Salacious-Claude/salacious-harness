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
# Installs in these tests must never write into a real running console's folder.
os.environ['HARNESS_NO_CONSOLE_SYNC'] = '1'

with mock.patch.object(sys, 'path', [SKILL, *sys.path]), mock.patch.object(sys, 'dont_write_bytecode', True):
    import install


class FreshInstall(unittest.TestCase):
    def test_sync_live_consoles(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {'HARNESS_NO_CONSOLE_SYNC': ''}):
            src = os.path.join(d, 'p1/.claude/harness/console')
            live = os.path.join(d, 'p2/.claude/harness')
            os.makedirs(os.path.join(src, 'voice'))
            os.makedirs(os.path.join(live, 'console'))
            Path(src, 'backend.py').write_text('new')
            Path(src, 'code_scout.py').write_text('scout')
            Path(src, 'voice/tts.py').write_text('tts')
            Path(src, '../session_api.py').write_text('api')
            Path(live, 'console/backend.py').write_text('old')
            Path(live, 'console/code_scout.py').write_text('scout')
            with redirect_stdout(io.StringIO()):
                done = install.sync_live_consoles(src, {live, os.path.dirname(src)})
            self.assertEqual(done, [(live, ['../session_api.py', 'voice/tts.py', 'backend.py'])])
            # the module backend.py loads must land with it (bug: console 'SESSION_API.PY NOT FOUND')
            self.assertEqual(Path(live, 'session_api.py').read_text(), 'api')
            self.assertEqual(Path(live, 'console/backend.py').read_text(), 'new')
            self.assertEqual(Path(live, 'console/voice/tts.py').read_text(), 'tts')
            self.assertTrue(Path(live, 'state/console_reload').exists())
            self.assertFalse(Path(live, 'console/.backend.py.new').exists())
            with redirect_stdout(io.StringIO()):
                self.assertEqual(install.sync_live_consoles(src, {live}), [])
            with mock.patch.dict(os.environ, {'HARNESS_NO_CONSOLE_SYNC': '1'}):
                Path(src, 'backend.py').write_text('newer')
                self.assertEqual(install.sync_live_consoles(src, {live}), [])
            proc = os.path.join(d, 'proc/42')
            os.makedirs(proc)
            Path(proc, 'cmdline').write_bytes(b'python3\0-u\0/x/.claude/harness/console/backend.py\0')
            self.assertEqual(install.live_console_dirs(os.path.join(d, 'proc')), {'/x/.claude/harness'})

    def test_brainstorm_skill_installed_small_and_named_in_claude_md(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            skill = os.path.join(d, '.claude', 'skills', 'brainstorm', 'SKILL.md')
            self.assertTrue(os.path.isfile(skill), 'brainstorm skill not installed')
            self.assertLessEqual(os.path.getsize(skill), 6 * 1024, 'brainstorm skill over its 6 KB budget')
            text = Path(skill).read_text()
            self.assertTrue(text.startswith('---\nname: brainstorm\n'), text[:80])
            self.assertNotIn('@@', text)
            self.assertIn('use the `brainstorm` skill, not `superpowers:brainstorming`',
                          Path(d, 'CLAUDE.md').read_text())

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

    def test_session_api_installed_in_harness_dir(self):
        # The console modules load session_api.py from the harness folder, one level above console/.
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            self.assertTrue(os.path.isfile(os.path.join(d, '.claude', 'harness', 'session_api.py')),
                            'missing .claude/harness/session_api.py')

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
            # The install runs from an export of the last commit, so its version is the committed one.
            head = subprocess.run(['git', '-C', SKILL, 'show', 'HEAD:install.py'], capture_output=True, text=True).stdout
            m = re.search(r"^VERSION = '([^']+)'", head, re.M)
            self.assertEqual(cfg['harness_version'], m.group(1) if m else INSTALL_VERSION)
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
            env = json.load(open(os.path.join(d, '.claude', 'settings.json')))['env']
            self.assertEqual(env.get('CLAUDE_CODE_DISABLE_AGENT_VIEW'), '1')   # owner 2026-12-16: no Left-arrow agent view

    def test_install_copies_disk_crash_and_session_modules(self):
        names = ('session_pick.py', 'disk_guard.py', 'crash_recovery.py', 'transcript_repair.py',
                 'tests/test_transcript_repair.py', 'tests/test_session_pick.py', 'tests/test_disk_guard.py',
                 'tests/test_crash_recovery.py', 'tests/test_disk_gates.py', 'tests/test_start_resume.py',
                 'gpu_lease.py', 'gpu_watchdog.py', 'tests/test_gpu_lease.py', 'tests/test_gpu_watchdog.py',
                 'tests/test_gpu_guard.py', 'tests/test_gpu_gates.py',
                 'cpu_lease.py', 'tests/test_cpu_lease.py', 'tests/test_cpu_lease_run.py', 'tests/test_route_cpu.py')
        for name in names:
            self.assertIn(name, install.OWNED)
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            r = subprocess.run([sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            hdir = os.path.join(d, '.claude', 'harness')
            for name in names:
                self.assertTrue(os.path.isfile(os.path.join(hdir, name)), 'missing ' + name)

    def test_install_sets_disk_defaults_without_overwriting_owner_values(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            config = os.path.join(d, '.claude', 'harness', 'config.json')
            with open(config) as stream:
                cfg = json.load(stream)
            self.assertEqual((cfg['disk_warn_gib'], cfg['disk_trip_gib'], cfg['disk_check_s']), (50, 20, 60))
            cfg.update(disk_warn_gib=80, disk_trip_gib=30, disk_check_s=120)
            with open(config, 'w') as stream:
                json.dump(cfg, stream)
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            with open(config) as stream:
                cfg = json.load(stream)
            self.assertEqual((cfg['disk_warn_gib'], cfg['disk_trip_gib'], cfg['disk_check_s']), (80, 30, 120))

    def test_gpu_config_defaults_keep_owner_values(self):
        import json
        defaults = {'gpu_poll_s': 5, 'gpu_total_mib': 16384, 'gpu_busy_mib': 3000,
                    'gpu_busy_util': 50, 'gpu_tick_s': 2, 'gpu_drift_s': 8, 'gpu_spill_mib': 512,
                    'gpu_smi_stall_s': 10, 'gpu_kill_grace_s': 5,
                    'gpu_guard': {'patterns': [], 'allow': []}, 'crash_recent_h': 12}
        owner_values = {'gpu_poll_s': 3, 'gpu_total_mib': 24576, 'gpu_busy_mib': 0,
                        'gpu_busy_util': 70, 'gpu_tick_s': 1, 'gpu_drift_s': 4, 'gpu_spill_mib': 1024,
                        'gpu_smi_stall_s': 15, 'gpu_kill_grace_s': 7,
                        'gpu_guard': {'patterns': ['exp/train']}, 'crash_recent_h': 24}
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            config = Path(d) / '.claude' / 'harness' / 'config.json'
            cfg = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual({key: cfg.get(key) for key in defaults}, defaults)
            cfg.update(owner_values)
            config.write_text(json.dumps(cfg), encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            cfg = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual({key: cfg.get(key) for key in owner_values}, owner_values)

    def test_cpu_config_defaults_keep_owner_values(self):
        import json
        defaults = {'cpu_slots': 2, 'cpu_min_free_gib': 8, 'cpu_busy_pct': 80,
                    'cpu_warn_ram_pct': 50, 'cpu_force_after_min': 10, 'cpu_poll_s': 2}
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            config = Path(d) / '.claude' / 'harness' / 'config.json'
            cfg = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual({key: cfg.get(key) for key in defaults}, defaults)
            cfg['cpu_slots'] = 3
            config.write_text(json.dumps(cfg), encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            cfg = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual(cfg.get('cpu_slots'), 3)

    def test_install_copies_colab_modules(self):
        names = ('colab.py', 'colab_job.py', 'tests/test_colab.py', 'tests/test_colab_job.py',
                 'tests/test_colab_job_watch.py', 'tests/test_colab_guard.py', 'tests/test_colab_cli.py')
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            hdir = Path(d) / '.claude' / 'harness'
            for name in names:
                with self.subTest(name=name):
                    self.assertTrue((hdir / name).is_file(), 'missing ' + name)

    def test_install_sets_colab_config_defaults_without_overwriting_owner_values(self):
        import json
        defaults = {'colab_gpu': 'T4', 'colab_cu_floor': 20, 'colab_cu_month': 200,
                    'colab_cap_min': 120, 'colab_cap_max_min': 720, 'colab_check_s': 60,
                    'colab_approval_min': 30}
        owner_values = {'colab_gpu': 'L4', 'colab_cu_floor': 25, 'colab_cu_month': 300,
                        'colab_cap_min': 90, 'colab_cap_max_min': 480, 'colab_check_s': 45,
                        'colab_approval_min': 15}
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git', 'init', '-q', d], check=True)
            command = [sys.executable, os.path.join(SKILL, 'install.py'), '--project-dir', d]
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            config = Path(d) / '.claude' / 'harness' / 'config.json'
            cfg = json.loads(config.read_text(encoding='utf-8'))
            for key, value in defaults.items():
                with self.subTest(key=key):
                    self.assertEqual(cfg[key], value)
            cfg.update(owner_values)
            config.write_text(json.dumps(cfg), encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            cfg = json.loads(config.read_text(encoding='utf-8'))
            for key, value in owner_values.items():
                with self.subTest(key=key):
                    self.assertEqual(cfg[key], value)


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
    env = {k: v for k, v in os.environ.items() if k != 'HARNESS_SOURCE'}  # the release check sets it
    return subprocess.run([sys.executable, os.path.join(skill, 'install.py'), '--project-dir', skill, *extra],
                          capture_output=True, text=True, timeout=120, env=env)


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
                               capture_output=True, text=True, timeout=120,
                               env={k: v for k, v in os.environ.items() if k != 'HARNESS_SOURCE'})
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
                               capture_output=True, text=True, timeout=120,
                               env={k: v for k, v in os.environ.items() if k != 'HARNESS_SOURCE'})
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


class MempalaceIdleOff(unittest.TestCase):
    """The installer turns off mempalace-light's idle exit: Claude Code never restarts an exited stdio server."""

    def test_sets_idle_hours_zero_everywhere_and_keeps_the_rest(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            cfg, mcp, other = (os.path.join(d, n) for n in ('.claude.json', '.mcp.json', 'none.json'))
            entry = {'command': 'mempalace-light-mcp', 'env': {'MEMPALACE_MCP_IDLE_HOURS': '2', 'KEEP': '1'}}
            json.dump({'mcpServers': {'mempalace-light': entry, 'x': {'command': 'x'}},
                       'projects': {'/p': {'mcpServers': {'mempalace-light': {'command': 'm'}}}}, 'n': 5},
                      open(cfg, 'w'))
            json.dump({'mcpServers': {'mempalace-light': {'command': 'm', 'env': {'MEMPALACE_MCP_IDLE_HOURS': '0'}}}},
                      open(mcp, 'w'))
            open(other, 'w').write('{not json')
            before = os.stat(mcp).st_mtime_ns
            self.assertEqual(install.mempalace_idle_off([cfg, mcp, other, os.path.join(d, 'gone')], dry_run=True), [cfg])
            self.assertEqual(json.load(open(cfg))['mcpServers']['mempalace-light']['env']['MEMPALACE_MCP_IDLE_HOURS'], '2')
            self.assertEqual(install.mempalace_idle_off([cfg, mcp, other]), [cfg])
            data = json.load(open(cfg))
            self.assertEqual(data['mcpServers']['mempalace-light']['env'], {'MEMPALACE_MCP_IDLE_HOURS': '0', 'KEEP': '1'})
            self.assertEqual(data['projects']['/p']['mcpServers']['mempalace-light']['env'], {'MEMPALACE_MCP_IDLE_HOURS': '0'})
            self.assertEqual((data['n'], data['mcpServers']['x']), (5, {'command': 'x'}))
            self.assertEqual(os.stat(mcp).st_mtime_ns, before)   # already 0: not rewritten
            self.assertEqual(install.mempalace_idle_off([cfg]), [])
            self.assertEqual(os.listdir(d).count('.claude.json'), 1)
            self.assertFalse([n for n in os.listdir(d) if n.startswith('.mempalace.')])


AGENTS_BLOCK = re.compile(rb'<!-- harness:begin[^\r\n]*-->\r?\n(.*?)<!-- harness:end -->', re.S)


def _install_project(root, *extra):
    # The installer refuses targets inside its own source directory.
    skill = root.parent / 'skill'
    if not skill.exists():
        shutil.copytree(Path(SKILL, 'templates'), skill / 'templates')
        shutil.copy2(Path(SKILL, 'install.py'), skill / 'install.py')
        fixture = skill / 'tests/console/fixture.py'
        fixture.parent.mkdir(parents=True)
        shutil.copy2(Path(SKILL, 'tests/console/fixture.py'), fixture)
    root.mkdir(exist_ok=True)
    result = subprocess.run(
        [sys.executable, str(skill / 'install.py'), '--project-dir', str(root),
         '--name', 'Test Project', '--check', 'python3 check.py', '--window', '100000',
         '--ceiling-tokens', '50000', '--resume', 'docs/TEST.md', *extra],
        env={**os.environ, 'CLAUDE_CONFIG_DIR': str(root)}, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]


def _expected_agents_body():
    section = install.render_template('CLAUDE.section.md', {
        '@@PROJECT@@': 'Test Project', '@@WING@@': 'testproject', '@@LAYOUT@@': 'see CLAUDE.md',
        '@@CHECKS@@': '`python3 check.py`', '@@RESUME@@': 'docs/TEST.md', '@@WINDOW_K@@': '100',
        '@@CEILING_PCT@@': '50', '@@CEILING_K@@': '50', '@@SOFT_K@@': '40', '@@HARD_K@@': '66',
    }).encode('utf-8')
    body = AGENTS_BLOCK.fullmatch(section.removesuffix(b'\n'))
    assert body is not None
    return (b'<!-- generated file: source templates/CLAUDE.section.md; rebuild with ./hx update; '
            b'do not edit inside -->\n' + body[1])


def test_agents_md_created_with_marker():
    with tempfile.TemporaryDirectory(dir=SKILL) as d:
        root = Path(d, 'project')
        path = root / 'AGENTS.md'
        assert not path.exists()
        _install_project(root)
        block = AGENTS_BLOCK.match(path.read_bytes())
        assert block is not None
        assert block[1] == _expected_agents_body()


def test_agents_md_existing_text_kept_block_appended():
    with tempfile.TemporaryDirectory(dir=SKILL) as d:
        for label, eol in (('lf', b'\n'), ('crlf', b'\r\n')):
            root = Path(d, label)
            root.mkdir()
            path = root / 'AGENTS.md'
            original = eol.join((b'# Local rules', b'Keep this text.', b''))
            path.write_bytes(original)
            _install_project(root)
            installed = path.read_bytes()
            assert installed.startswith(original + eol)
            block = AGENTS_BLOCK.match(installed, len(original + eol))
            assert block is not None
            backups = list((root / '.claude/harness/backup').glob('*/AGENTS.md'))
            assert len(backups) == 1
            assert backups[0].read_bytes() == original


def test_agents_md_block_replaced_on_rerun():
    with tempfile.TemporaryDirectory(dir=SKILL) as d:
        for label, eol, suffix in (('lf', b'\n', b'\nKeep this tail.\n'),
                                   ('crlf', b'\r\n', b'\r\nKeep this tail.\r\n'),
                                   ('eof', b'\n', b'')):
            root = Path(d, label)
            _install_project(root)
            path = root / 'AGENTS.md'
            prefix = b'# Local rules' + eol
            old_block = eol.join((b'<!-- harness:begin (old block) -->', b'Old body', b'<!-- harness:end -->'))
            path.write_bytes(prefix + old_block + suffix)
            _install_project(root)
            installed = path.read_bytes()
            assert installed.count(b'<!-- harness:begin') == installed.count(b'<!-- harness:end -->') == 1
            block = AGENTS_BLOCK.search(installed)
            assert block is not None
            assert block[1] == _expected_agents_body()
            assert installed[:block.start()] == prefix
            assert installed[block.end():] == suffix


def test_agents_md_dry_run_writes_nothing():
    with tempfile.TemporaryDirectory(dir=SKILL) as d:
        root = Path(d, 'project')
        path = root / 'AGENTS.md'
        backup = root / '.claude/harness/backup'
        _install_project(root, '--dry-run')
        assert not path.exists()
        assert not backup.exists()
        original = b'# Local rules\r\nKeep this text.\r\n'
        path.write_bytes(original)
        _install_project(root, '--dry-run')
        assert path.read_bytes() == original
        assert not backup.exists()


def test_new_route_modules_installed():
    names = ('route_diag.py', 'route_steer.py', 'route_events.py',
             'tests/test_route_diag.py', 'tests/test_route_steer.py', 'tests/test_route_events.py')
    for name in names:
        assert name in install.OWNED, name
    with tempfile.TemporaryDirectory(dir=SKILL) as d:
        root = Path(d, 'project')
        _install_project(root)
        for name in names:
            assert (root / '.claude/harness' / name).is_file(), name


if __name__ == '__main__':
    test_agents_md_created_with_marker()
    test_agents_md_existing_text_kept_block_appended()
    test_agents_md_block_replaced_on_rerun()
    test_agents_md_dry_run_writes_nothing()
    test_new_route_modules_installed()
    unittest.main()
