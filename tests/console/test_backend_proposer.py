import importlib.util
import io
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('backend', Path(__file__).resolve().parents[2] / 'templates/console/backend.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

b._announce_path()
import proposer_daemon  # noqa: E402
import proposer_profile  # noqa: E402
import providers  # noqa: E402


class StubScout:
    """Fake scout: no model, no window, no network."""
    state_dir = 'code_scout'

    def __init__(self, root):
        self.directory = os.path.join(root, '.claude', 'harness', 'state', self.state_dir)
        self.items = {}
        self.revision = 1
        self.rows = []

    def log_event(self, kind, detail='', id=None, **extra):
        self.rows.append(dict(kind=kind, detail=detail, id=id, **extra))

    def read_activity(self, limit=200):
        return list(reversed(self.rows))[:limit]

    def stop(self, attempts=31):
        event = getattr(self, 'stop_event', None)
        if event is not None:
            event.set()
        return dict(state='stopped', mode='bugfix', cursor=dict(path='a.py', start=3))

    def step(self):
        return dict(state='scouting', detail='stub')

    def run_forever(self, stop_event, interval):
        while not stop_event.is_set():
            stop_event.wait(.005)

    def snapshot(self):
        return dict(revision=self.revision, proposals=list(self.items.values()))

    def pending_count(self):
        return 0

    def detail(self, proposal_id):
        return self.items.get(proposal_id)


class ProposerBackendTests(unittest.TestCase):
    def isolate(self):
        """Called first in each test: temp HX_PROPOSER_HOME and a fake scout module."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = os.path.join(self.temp.name, 'proposer-home')
        self.root = os.path.join(self.temp.name, 'A')
        os.makedirs(self.root)
        patch = mock.patch.dict(os.environ, {'HX_PROPOSER_HOME': self.home, 'HX_TEST_RUN': '1'})
        patch.start()
        self.addCleanup(patch.stop)
        self.saved_workers = b._scout_workers
        b._scout_workers = {}
        self.addCleanup(self.restore_workers)
        patch = mock.patch.object(b, '_scout_module', mock.Mock(Scout=StubScout))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(b, 'session_project', side_effect=lambda session, fallback=False: self.root if session == 'A' else None)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ('report_guard', 'refresh_ticket'):
            patch = mock.patch.object(b.ScoutWorker, name)
            patch.start()
            self.addCleanup(patch.stop)

    def restore_workers(self):
        for worker in b._scout_workers.values():
            worker.stop_event.set()
            if worker.thread:
                worker.thread.join(1)
            if worker.stop_thread:
                worker.stop_thread.join(2)
            if worker.planner_thread:
                worker.planner_thread.join(2)
        b._scout_workers = self.saved_workers

    def assertNotErrorReply(self, reply):
        self.assertIsInstance(reply, dict)
        self.assertNotEqual(reply.get('type'), 'error')
        self.assertNotIn('error', reply)

    def test_scoutqueue_has_proposer_block(self):
        self.isolate()
        proposer_daemon.set_drive('manual')
        proposer_profile.append(self.home, {'candidates': 3, 'kept': 2})
        reply = b.feed_reply('scoutqueue', dict(session='A'))
        self.assertNotErrorReply(reply)
        self.assertIn('proposals', reply)
        self.assertIn('worker', reply)
        proposer = reply['proposer']
        self.assertEqual(proposer['drive'], 'manual')
        stats = proposer['stats']
        self.assertEqual(stats['days'], 7)
        for key in ('passes', 'kept', 'precision'):
            self.assertIn(key, stats)
        self.assertEqual(stats['passes'], 1)
        self.assertEqual(stats['kept'], 2)
        self.assertIsNone(stats['precision'])

    def test_scoutqueue_proposer_null_on_read_failure(self):
        self.isolate()
        for target, name in ((proposer_daemon, 'get_drive'), (proposer_profile, 'stats')):
            with self.subTest(name=name), mock.patch.object(target, name, side_effect=RuntimeError('boom')):
                reply = b.feed_reply('scoutqueue', dict(session='A'))
                self.assertNotErrorReply(reply)
                self.assertIn('proposer', reply)
                self.assertIsNone(reply['proposer'])
                self.assertEqual(reply['mode'], 'bugfix')
                self.assertEqual(reply['proposals'], [])
                self.assertIn('worker', reply)

    def test_proposerdrive_sets_manual_and_auto(self):
        self.isolate()
        reply = b.feed_reply('proposerdrive', dict(value='manual'))
        self.assertNotErrorReply(reply)
        self.assertEqual(reply['drive'], 'manual')
        self.assertEqual(proposer_daemon.get_drive(), 'manual')
        reply = b.feed_reply('proposerdrive', dict(value='auto'))
        self.assertNotErrorReply(reply)
        self.assertEqual(reply['drive'], 'auto')
        self.assertEqual(proposer_daemon.get_drive(), 'auto')

    def test_proposerdrive_bad_value_errors(self):
        self.isolate()
        proposer_daemon.set_drive('manual')
        with mock.patch.object(proposer_daemon, 'set_drive', wraps=proposer_daemon.set_drive) as setter:
            for m in (dict(value='bogus'), dict(value=''), dict(value=None), {}):
                with self.subTest(m=m):
                    reply = b.feed_reply('proposerdrive', m)
                    self.assertEqual(reply.get('type'), 'error')
                    self.assertTrue(reply.get('reason'))
            setter.assert_not_called()
        self.assertEqual(proposer_daemon.get_drive(), 'manual')

    def run_main(self, generation, reload_changed, frames, enabled=True, ensure=None):
        """Run b.main() with a fake Service, reader frames and reload check; return the stop recorder."""
        stops = []
        emitted = []
        self.ensures = []
        self.startup_threads = []
        real_thread = threading.Thread

        def make_thread(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            if kwargs.get('target') is b.console_proposer_ensure:
                self.startup_threads.append(thread)
            return thread

        def record_ensure(*args, **kwargs):
            self.ensures.append((args, kwargs))
            if ensure is not None:
                return ensure(*args, **kwargs)

        class FakeService:
            def __init__(self):
                self.generation = generation
                self.comfy = None
                self.voice = mock.Mock()
                self.tail_commands = mock.Mock()
                self.tail_worker = mock.Mock()
                self.clients = {}
                self.out = mock.Mock()
                self.writer_thread = mock.Mock()

            def emit(self, kind, *args, **kwargs):
                emitted.append(kind)

            def handle(self, m):
                pass

        reload_check = mock.Mock()
        reload_check.changed.return_value = reload_changed
        frames = iter(frames)
        patches = [
            mock.patch.object(b, 'Service', FakeService),
            mock.patch.object(b, 'ReloadCheck', return_value=reload_check),
            mock.patch.object(b, 'start_restore_thread'),
            mock.patch.object(b, 'ollama_warm'),
            mock.patch.object(b, 'scout_shutdown'),
            mock.patch.object(b, 'read_frame', side_effect=lambda stream: next(frames, None)),
            mock.patch.object(b.sys, 'stdin', mock.Mock()),
            mock.patch.object(b.sys, 'argv', ['backend.py']),
            mock.patch.object(proposer_daemon, 'stop', side_effect=lambda *a, **k: stops.append((a, k))),
            mock.patch.object(proposer_daemon, 'ensure', side_effect=record_ensure),
            mock.patch.object(providers, 'proposer_enabled', return_value=enabled),
            mock.patch.object(b.threading, 'Thread', side_effect=make_thread),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        b.main()
        self.wait_startup()
        return stops, emitted

    def wait_startup(self):
        """Join the console_proposer_ensure startup thread main() started."""
        self.assertEqual(len(self.startup_threads), 1)
        for thread in self.startup_threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def project_root(self):
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(b.__file__))))

    def test_console_startup_calls_ensure_with_root_and_version(self):
        self.isolate()
        self.run_main(generation=None, reload_changed=False, frames=[])
        self.assertEqual(self.ensures, [((self.project_root(), b.harness_version()), {})])

    def test_console_startup_skips_when_proposer_disabled(self):
        self.isolate()
        self.run_main(generation=None, reload_changed=False, frames=[], enabled=False)
        self.assertEqual(self.ensures, [])

    def test_console_startup_skips_when_drive_manual(self):
        self.isolate()
        self.assertEqual(os.environ['HX_PROPOSER_HOME'], self.home)
        proposer_daemon.set_drive('manual')
        self.assertTrue(os.path.isfile(os.path.join(self.home, 'drive.json')))
        self.run_main(generation=None, reload_changed=False, frames=[])
        self.assertEqual(self.ensures, [])

    def test_console_startup_calls_ensure_when_drive_file_missing(self):
        self.isolate()
        self.assertFalse(os.path.exists(os.path.join(self.home, 'drive.json')))
        self.assertEqual(proposer_daemon.get_drive(), 'auto')
        self.run_main(generation=None, reload_changed=False, frames=[])
        self.assertEqual(len(self.ensures), 1)
        self.assertEqual(self.ensures[0][0][0], self.project_root())

    def test_console_startup_survives_ensure_raising(self):
        self.isolate()

        def boom(*args, **kwargs):
            raise RuntimeError('boom')
        err = io.StringIO()
        with mock.patch.object(b.sys, 'stderr', err), \
                mock.patch.object(proposer_daemon, 'ensure', side_effect=boom), \
                mock.patch.object(providers, 'proposer_enabled', return_value=True):
            self.assertIsNone(b.console_proposer_ensure())
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('boom', lines[0])
        err = io.StringIO()
        with mock.patch.object(b.sys, 'stderr', err):
            stops, emitted = self.run_main(generation=None, reload_changed=False, frames=[], ensure=boom)
        self.assertEqual(len(self.ensures), 1)
        self.assertEqual(len(stops), 1)   # startup went on through the message loop to the EOF stop
        self.assertEqual([line for line in err.getvalue().splitlines() if 'boom' in line], ['console proposer ensure failed: boom'])

    def test_eof_exit_stops_proposer(self):
        self.isolate()
        stops, emitted = self.run_main(generation=None, reload_changed=False, frames=[])
        self.assertNotIn('restart', emitted)
        self.assertEqual(len(stops), 1)

    def test_restart_exit_keeps_proposer(self):
        self.isolate()
        stops, emitted = self.run_main(generation=1, reload_changed=True, frames=[])
        self.assertIn('restart', emitted)
        self.assertEqual(stops, [])


if __name__ == '__main__':
    unittest.main()
