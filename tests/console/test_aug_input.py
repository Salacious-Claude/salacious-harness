import json
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    'aug_input', Path(__file__).resolve().parents[2] / 'templates/console/aug_input.py')
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


class ReferenceTests(unittest.TestCase):
    def test_bug_refs_from_inbox(self):
        with tempfile.TemporaryDirectory() as root:
            for ident, body in [('open', '# Broken tool\nStAtUs: OPEN\n'),
                                ('fixed', '# Fixed\nstatus: fixed\n'),
                                ('closed', '# Closed\nSTATUS: CLOSED\n'),
                                ('fixed-version', '# Fixed version\nstatus: FiXeD (1.0.53)\n'),
                                ('closed-dup', '# Duplicate\nstatus: closed - dup\n'),
                                ('missing', '# No status\n')]:
                (Path(root) / (ident + '.md')).write_text(body)
            refs = a.bug_refs(root, '')
            self.assertEqual([r['id'] for r in refs], ['missing', 'open'])
            self.assertEqual(a.bug_refs(root, 'BROKEN')[0]['summary'], 'Broken tool')
            self.assertEqual(a.bug_refs(root, 'OPEN')[0]['path'], str(Path(root) / 'open.md'))

    def test_file_refs_bounded(self):
        seen = []
        def paths():
            for i in range(6000):
                seen.append(i)
                yield f'src/file{i}.py'
        self.assertEqual(len(a.file_refs(paths(), '')), 50)
        self.assertEqual(len(seen), 5000)
        self.assertEqual(a.file_refs(['src/a.py', 'src/B.py'], '.PY', {'src/B.py'})[0]['id'], 'src/B.py')
        self.assertEqual(a.file_refs(['other/a.py', 'src/a.py'], '', {'src/a.py'})[0]['id'], 'src/a.py')
        self.assertEqual(a.file_refs(['other/a.py', 'src/a.py'], '', {'a.py'})[0]['id'], 'other/a.py')
        self.assertEqual(a.file_refs([f'f{i}' for i in range(6000)], 'f5999'), [])

    def test_ref_query_no_traversal(self):
        for query in ('../x', 'a/../x', '/x', 'a\x00b'):
            self.assertEqual(a.file_refs(['x', '../x', '/x'], query), [])

    def test_list_refs_matches_id_and_summary(self):
        items = [dict(id='cx-1', title='Repair composer'), dict(id='P2', summary='Other')]
        self.assertEqual(a.list_refs(items, 'REPAIR')[0]['id'], 'cx-1')
        self.assertEqual(a.list_refs(items, 'p2')[0]['summary'], 'Other')
        self.assertEqual(len(a.list_refs(items * 40, '')), 50)

    def test_graph_hint_optional(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(a.graph_names(root), set())
            graph = Path(root) / 'graphify-out' / 'graph.json'
            graph.parent.mkdir()
            graph.write_text('{"nodes": [{"id": "1", "label": "a", "source_file": "src/a.py"}]}')
            self.assertEqual(a.graph_names(root), {'src/a.py'})
            for error in (RecursionError, MemoryError):
                with mock.patch.object(a.json, 'loads', side_effect=error):
                    self.assertEqual(a.graph_names(root), set())
            graph.write_text('broken')
            self.assertEqual(a.graph_names(root), set())
            with graph.open('wb') as stream:
                stream.truncate(20 * 1024 * 1024)
            self.assertEqual(a.graph_names(root), set())


class InputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lease = a.InputLease(Path(self.tmp.name))
        self.lease.take('composer', 's1', 'g1')
        self.run = mock.Mock()
        self.sender = a.Sender(self.lease, run=self.run)
        self.sleep = mock.patch.object(a.time, 'sleep')
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def send(self, client_id='c1', current='g1'):
        return self.sender.send('s1', 'g1', '%8', client_id, 'hello', current)

    def test_send_uses_bracketed_paste_then_enter(self):
        text = 'line one\n/help is text\n!echo no\nreply only OK'
        a.send_text('%8', text, run=self.run)
        self.assertEqual([c.args[0] for c in self.run.call_args_list], [
            ['tmux', 'load-buffer', '-b', 'hxaug', '-'],
            ['tmux', 'paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', '%8'],
            ['tmux', 'send-keys', '-t', '%8', 'Enter']])
        self.assertEqual(self.run.call_args_list[0].kwargs['input'], text.encode())
        a.time.sleep.assert_called_once_with(0.15)

    def test_send_text_default_goes_through_session_api(self):
        with mock.patch.object(a._session_api(), 'raw_bytes') as raw_bytes:
            self.assertIsNone(a.send_text('%8', 'line one\nline two'))
        self.assertEqual(raw_bytes.call_args_list, [
            mock.call('load-buffer', '-b', 'hxaug', '-', input=b'line one\nline two', timeout=5, run=None),
            mock.call('paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', '%8', input=None, timeout=5, run=None),
            mock.call('send-keys', '-t', '%8', 'Enter', input=None, timeout=5, run=None),
        ])

    def test_multiline_commands_are_one_paste_and_enter(self):
        text = 'a\n/compact\n!ls'
        self.sender.send('s1', 'g1', '%8', 'multi', text, 'g1')
        self.assertEqual([c.args[0] for c in self.run.call_args_list], [
            ['tmux', 'load-buffer', '-b', 'hxaug', '-'],
            ['tmux', 'paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', '%8'],
            ['tmux', 'send-keys', '-t', '%8', 'Enter']])
        self.assertEqual(self.run.call_args_list[0].kwargs['input'], text.encode())

    def test_duplicate_client_id_sends_once(self):
        first = self.send()
        self.assertEqual(first, {'ok': True, 'id': 'c1'})
        self.assertEqual(self.send(), first)
        self.assertEqual(self.run.call_count, 3)

    def test_refused_when_terminal_owns(self):
        self.lease.take('terminal', 's1', 'g1')
        self.assertEqual(self.send(), {'ok': False, 'reason': 'owner'})
        self.run.assert_not_called()

    def test_refused_on_generation_change(self):
        self.assertEqual(self.send(current='g2'), {'ok': False, 'reason': 'generation'})
        self.run.assert_not_called()

    def test_writing_lock_serialises(self):
        ready, release = threading.Event(), threading.Event()
        def hold():
            with self.lease.writing('helper'):
                ready.set()
                release.wait(2)
        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(ready.wait(1))
            with self.assertRaises(TimeoutError):
                with self.lease.writing('composer', timeout=0.2):
                    self.fail('lock acquired while held')
        finally:
            release.set()
            thread.join(2)

    def test_lease_file_survives_corrupt_json(self):
        (Path(self.tmp.name) / 'input_lease.json').write_text('garbage')
        self.assertIsNone(self.lease.get()['owner'])

    def test_interrupt_sends_escape_once(self):
        a.interrupt('%8', run=self.run)
        self.assertEqual(self.run.call_args.args[0], ['tmux', 'send-keys', '-t', '%8', 'Escape'])
        self.assertEqual(self.run.call_count, 1)

    def test_interrupt_default_goes_through_session_api(self):
        with mock.patch.object(a._session_api(), 'raw_bytes') as raw_bytes:
            self.assertIsNone(a.interrupt('%8'))
        raw_bytes.assert_called_once_with('send-keys', '-t', '%8', 'Escape', input=None, timeout=5, run=None)

    def test_permission_failure_and_repeat(self):
        self.run.side_effect = PermissionError('denied')
        result = self.send()
        self.assertEqual(result, {'ok': False, 'reason': 'permission', 'pasted': False})
        self.assertEqual(self.send(), result)
        self.assertEqual(self.run.call_count, 2)

    def test_busy_failure(self):
        with mock.patch.object(self.lease, 'writing', side_effect=TimeoutError):
            self.assertEqual(self.send(), {'ok': False, 'reason': 'busy'})
        self.run.assert_not_called()

    def test_refusals_allow_retry_with_same_client_id(self):
        for reason in ('busy', 'owner', 'generation', 'permission'):
            with self.subTest(reason=reason):
                self.lease.take('composer', 's1', 'g1')
                self.run.reset_mock(side_effect=True)
                if reason == 'busy':
                    with mock.patch.object(self.lease, 'writing', side_effect=TimeoutError):
                        result = self.send(reason)
                elif reason == 'owner':
                    self.lease.take('terminal', 's1', 'g1')
                    result = self.send(reason)
                    self.lease.take('composer', 's1', 'g1')
                elif reason == 'generation':
                    result = self.send(reason, current='g2')
                else:
                    with mock.patch.object(self.lease, 'writing', side_effect=PermissionError):
                        result = self.send(reason)
                self.assertEqual(result, {'ok': False, 'reason': reason})
                self.assertEqual(self.send(reason), {'ok': True, 'id': reason})
                self.assertEqual(self.run.call_count, 3)

    def test_tmux_failures_cache_only_after_paste(self):
        errors = (subprocess.CalledProcessError(1, 'tmux'),
                  FileNotFoundError('tmux'), OSError('tmux failed'))
        for step in range(3):
            for i, error in enumerate(errors):
                with self.subTest(step=step, error=type(error).__name__):
                    client_id = f'failure-{step}-{i}'
                    self.run.reset_mock()
                    self.run.side_effect = [None] * step + [error]
                    result = self.send(client_id)
                    self.assertEqual(result, {'ok': False, 'reason': 'tmux', 'pasted': step == 2})
                    self.assertEqual(self.run.call_count, step + 1)
                    self.run.reset_mock(side_effect=True)
                    retry = self.send(client_id)
                    if step == 2:
                        self.assertEqual(retry, result)
                        self.run.assert_not_called()
                    else:
                        self.assertEqual(retry, {'ok': True, 'id': client_id})
                        self.assertEqual(self.run.call_count, 3)

    def test_paste_strips_controls_and_normalizes_newlines(self):
        text = 'a\x1b[201~\n/quit\r\n!echo\rend\t' + ''.join(map(chr, range(32))) + '\x7f'
        a.send_text('%8', text, run=self.run)
        loaded = self.run.call_args_list[0].kwargs['input']
        self.assertEqual(loaded, b'a[201~\n/quit\n!echo\nend\t\t\n\n')
        self.assertNotIn(b'\x1b', loaded)

    def test_last_200_results_retained(self):
        for i in range(201):
            self.send(str(i))
        self.send('1')
        self.assertEqual(self.run.call_count, 603)
        self.send('0')
        self.assertEqual(self.run.call_count, 606)

    def test_mark_outside_preserves_generation(self):
        state = self.lease.mark_outside('s1')
        self.assertEqual((state['owner'], state['session'], state['generation']),
                         ('outside', 's1', 'g1'))
        self.assertEqual(state, self.lease.get())


class CursorStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 't.jsonl'
        self.path.touch()


    def test_first_read_of_huge_transcript_reads_only_tail(self):
        line = json.dumps({'type': 'user', 'uuid': 'old', 'message': {'role': 'user', 'content': 'x' * 1000}}) + '\n'
        last = json.dumps({'type': 'user', 'uuid': 'last', 'message': {'role': 'user', 'content': 'hello'}}) + '\n'
        self.path.write_text(line * 600 + last)
        cursor = a.TranscriptCursor(self.path)
        events = cursor.read()
        self.assertLess(len(events), 300)
        self.assertEqual(events[-1].get('uuid'), 'last')
        self.assertEqual(cursor.offset, self.path.stat().st_size)
    def test_partial_line_kept(self):
        cursor = a.TranscriptCursor(self.path)
        self.path.write_text('{"type":"user","uuid":"u","message":{"content":"hi"}}')
        self.assertEqual(cursor.read(), [])
        with self.path.open('a') as f:
            f.write('\n')
        self.assertEqual(cursor.read()[0]['text'], 'hi')
        self.assertEqual(cursor.read(), [])

    def test_rotation_resets(self):
        self.path.write_text('{"type":"user","message":{"content":"hello"}}\n')
        cursor = a.TranscriptCursor(self.path)
        cursor.read()
        self.path.write_text('')
        self.assertEqual(cursor.read(), [{'kind': 'reset'}])
        replacement = self.path.with_suffix('.new')
        replacement.write_text('{}\n')
        replacement.replace(self.path)
        self.assertEqual(cursor.read(), [{'kind': 'reset'}])

    def test_tool_event_one_line(self):
        self.path.write_text(json.dumps(dict(type='assistant', uuid='a', message=dict(content=[
            dict(type='tool_use', name='Bash', input=dict(command='echo hi\nls'))]))) + '\n')
        event, = a.TranscriptCursor(self.path).read()
        self.assertEqual(event['tool'], 'Bash')
        self.assertNotIn('\n', event['target'])

    def test_state_precedence(self):
        self.assertEqual(a.session_state(dict(time=100, busy='busy'), {}, [{}], 100)['state'], 'permission')
        for busy, attention, expected in [('compacting', 'waiting', 'compacting'),
                                          ('busy', 'waiting', 'working'), ('idle', 'waiting', 'question'),
                                          ('idle', '', 'idle')]:
            self.assertEqual(a.session_state(dict(time=100, busy=busy), dict(attention=attention), [], 100)['state'], expected)

    def test_stale_is_unknown(self):
        self.assertEqual(a.session_state(dict(time=100, busy='idle'), {}, [], 116)['state'], 'unknown')
        self.assertEqual(a.session_state({}, {}, [], 116)['state'], 'unknown')

    def test_working_tool(self):
        state = a.session_state(dict(time=100, busy='busy', tool='Bash'), {}, [], 100)
        self.assertEqual(state['state'], 'working')
        self.assertEqual(state['tool'], 'Bash')

    def test_send_held_when_unknown_or_permission(self):
        lease = a.InputLease(Path(self.tmp.name) / 'state')
        lease.take('composer', 's', 'g')
        run = mock.Mock()
        bridge = a.AugmentedInput(lease, a.Sender(lease, run), clock=lambda: 100)
        for state, reason in [('unknown', 'busy'), ('working', 'busy'), ('compacting', 'busy'), ('permission', 'permission')]:
            result = bridge.send('s', 'g', '%1', 'c', 'hello', 'g', dict(state=state), self.path)
            self.assertEqual(result, dict(ok=False, reason=reason))
        run.assert_not_called()

    def test_delivery_uncertain_after_20s(self):
        now = [100]
        lease = a.InputLease(Path(self.tmp.name) / 'state')
        lease.take('composer', 's', 'g')
        run = mock.Mock()
        bridge = a.AugmentedInput(lease, a.Sender(lease, run), clock=lambda: now[0])
        with mock.patch.object(a.time, 'sleep'):
            bridge.send('s', 'g', '%1', 'c', 'hello', 'g', dict(state='idle'), self.path)
        now[0] += 20
        self.assertEqual(bridge.stream('s', self.path)['deliveries']['c'], 'uncertain')
        self.assertEqual(run.call_count, 3)

    def test_delivery_event_precedes_expiry(self):
        for elapsed in (20, 21):
            with self.subTest(elapsed=elapsed):
                now = [100]
                bridge = a.AugmentedInput(mock.Mock(), mock.Mock(), clock=lambda: now[0])
                bridge._poll('s', self.path)
                bridge.sessions['s']['pending']['c'] = dict(at=100, prefix='hello', status='pending')
                self.path.write_text(json.dumps(dict(type='user', uuid=str(elapsed),
                                                    message=dict(content='hello'))) + '\n')
                now[0] += elapsed
                self.assertEqual(bridge.stream('s', self.path)['deliveries']['c'], 'delivered')
                self.path.write_text('')


class BridgeTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('aug_backend', Path(__file__).resolve().parents[2] / 'templates/console/backend.py')
        self.b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.b)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'transcript.jsonl'
        self.path.touch()
        self.service = self.b.Service.__new__(self.b.Service)
        self.service.generation = 'g'
        self.service.aug_paths = {}
        self.run = mock.Mock()
        lease = self.b.aug_input.InputLease(Path(self.tmp.name) / 'state')
        self.service.aug = self.b.aug_input.AugmentedInput(lease, self.b.aug_input.Sender(lease, self.run, self.service.console_written))
        self.service.permissions = mock.Mock()
        self.service.permissions.snapshot.return_value = []
        self.service.emit = mock.Mock()
        self.row = dict(session='$1', path=self.tmp.name, attention='',
                        status=dict(time=100, busy='idle', transcript=str(self.path), session_id='claude-1'))
        for name, value in [('inventory', [self.row]), ('list_panes', ['%1'])]:
            patch = mock.patch.object(self.b, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(self.b.time, 'time', return_value=100)
        patch.start()
        self.addCleanup(patch.stop)

    def request(self, kind, **extra):
        self.service.handle(dict(v=self.b.VERSION, id='r', generation='g', session='$1', pane=None,
                                 type=kind, **extra))
        return self.service.emit.call_args.kwargs

    def idle_pane(self, other=None):
        """Fake the pane capture as the idle input box; other tmux calls return `other`, or run as before."""
        real = self.b.tmux
        screen = ('─' * 20 + '\n❯ \n' + '─' * 20 + '\n').encode()

        def tmux(*args):
            if args[0] == 'capture-pane':
                return screen
            return real(*args) if other is None else other

        return mock.patch.object(self.b, 'tmux', side_effect=tmux)

    def test_aug_refs_unknown_prefix(self):
        self.assertEqual(self.request('aug_refs', prefix='unknown', query='')['refs'], [])
        self.assertEqual(self.service.emit.call_args.args, ('aug_refs',))

    def test_aug_refs_files_and_git_failure(self):
        with mock.patch.object(self.b, 'session_project', return_value=self.tmp.name), \
             mock.patch.object(self.b.subprocess, 'run', return_value=mock.Mock(stdout='A.py\x00src/é.py\x00line\nb.py\x00')) as run:
            self.assertEqual(self.request('aug_refs', prefix='@', query='a')['refs'][0]['id'], 'A.py')
            self.assertEqual(run.call_args.args[0], ['git', 'ls-files', '-z'])
            self.assertEqual(self.request('aug_refs', prefix='@', query='é')['refs'][0]['id'], 'src/é.py')
            self.assertEqual(self.request('aug_refs', prefix='@', query='line')['refs'][0]['id'], 'line\nb.py')
            self.assertEqual(run.call_args.kwargs['timeout'], 5)
            run.side_effect = subprocess.TimeoutExpired('git', 5)
            self.assertEqual(self.request('aug_refs', prefix='@', query='')['refs'], [])
            run.reset_mock()
            self.assertEqual(self.request('aug_refs', prefix='@', query='../x')['refs'], [])
            run.assert_not_called()

    def test_aug_refs_proposal_modes(self):
        replies = {
            'bugfix': dict(proposals=[dict(id='p1', title='Repair')]),
            'consolidate': dict(error='Unavailable', proposals=[dict(id='ignored', title='Ignored')]),
            'design': dict(proposals=[dict(id='p1', title='Duplicate'),
                                      dict(id='p2', summary='Design')]),
        }
        with mock.patch.object(self.b, 'scout_reply',
                               side_effect=lambda kind, m: replies[m['mode']]) as reply:
            refs = self.request('aug_refs', prefix='#P', query='')['refs']
            self.assertEqual([(r['id'], r['summary']) for r in refs],
                             [('p1', 'Repair'), ('p2', 'Design')])
            self.assertEqual([call.args[1]['mode'] for call in reply.call_args_list],
                             list(self.b._SCOUT_MODES))
            reply.reset_mock()
            self.assertEqual(self.request('aug_refs', prefix='#P', query='design', mode='design')['refs'][0]['id'], 'p2')
            reply.assert_called_once()
            self.assertEqual(reply.call_args.args[1]['mode'], 'design')

    def test_terminal_input_takes_lease(self):
        client = mock.Mock(pane='%1', claimed=100)
        client.pane_allowed.return_value = True
        self.service.clients = {'$1': client}
        self.request('aug_take')
        with mock.patch.object(self.service.aug.lease, 'take',
                               wraps=self.service.aug.lease.take) as take:
            for _ in range(2):
                self.service.handle(dict(v=self.b.VERSION, id='i', generation='g',
                                         session='$1', pane='%1', type='input', data='eA=='))
            take.assert_called_once_with('terminal', '$1', 'g')
        self.assertEqual(self.service.aug.lease.get()['owner'], 'terminal')
        self.assertEqual(client.command.call_count, 2)
        self.assertEqual(self.service.aug.lease.last_console_write, 100)

    def test_outside_activity_marks_outside(self):
        self.assertFalse(a.outside_activity(None, 5, 0, 100, 'idle'))
        self.assertFalse(a.outside_activity(5, 5, 0, 100, 'idle'))
        self.assertFalse(a.outside_activity(5, 6, 99, 100, 'idle'))
        self.assertTrue(a.outside_activity(5, 6, 98, 100, 'idle'))
        with mock.patch.object(self.b, 'tmux', side_effect=[b'5', b'6', b'7']):
            self.request('aug_take')
            self.request('aug_state')
            self.service.aug.lease.last_console_write = 99
            self.assertEqual(self.request('aug_stream')['lease']['owner'], 'composer')
            self.service.aug.lease.last_console_write = 97
            self.assertEqual(self.request('aug_state')['lease']['owner'], 'outside')

    def test_working_output_is_not_outside(self):
        self.assertFalse(a.outside_activity(5, 6, 0, 100, 'working'))
        self.assertFalse(a.outside_activity(6, 6, 100, 102.1, 'idle'))
        self.row['status']['busy'] = 'busy'
        self.service.aug_activity = {'$1': 5}
        with mock.patch.object(self.b, 'tmux', return_value=b'6'):
            self.request('aug_take')
            self.assertEqual(self.request('aug_state')['lease']['owner'], 'composer')

    def test_writes_refresh_activity_baseline(self):
        client = mock.Mock(pane='%1', claimed=100)
        client.pane_allowed.return_value = True
        self.service.clients = {'$1': client}
        for kind in ('input', 'aug_send', 'aug_interrupt'):
            with self.subTest(kind=kind), self.idle_pane(b'6'):
                self.request('aug_take')
                self.service.aug_activity = {'$1': 5}
                if kind == 'input':
                    self.request(kind, data='eA==')
                elif kind == 'aug_send':
                    self.request(kind, client_id='baseline', text='hello')
                else:
                    self.request(kind)
                self.assertEqual(self.service.aug_activity['$1'], 6)
                owner = self.service.aug.lease.get()['owner']
                with mock.patch.object(self.b.time, 'time', return_value=102.1):
                    self.assertEqual(self.request('aug_state')['lease']['owner'], owner)

    def test_poll_skips_busy_lock_and_terminal_reports_busy(self):
        import fcntl
        lease = self.service.aug.lease
        real_writing = lease.writing
        client = mock.Mock(pane='%1', claimed=100)
        client.pane_allowed.return_value = True
        self.service.clients = {'$1': client}
        with (lease.state_dir / 'input_lease.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(lease, 'writing',
                                   side_effect=lambda who: real_writing(who, timeout=0.02)), \
                    mock.patch.object(self.b.sys, 'stderr') as log:
                self.assertEqual(self.request('aug_state')['state']['state'], 'idle')
                self.assertEqual(self.request('input', data='eA==')['message'], 'busy')
                self.assertEqual(self.service.emit.call_args.args, ('error',))
                client.command.assert_not_called()
                self.assertTrue(log.write.called)

    def test_paste_upload_reports_busy_lock(self):
        import fcntl
        lease = self.service.aug.lease
        real_writing = lease.writing
        client = mock.Mock(pane='%1', claimed=100)
        client.pane_allowed.return_value = True
        self.service.clients = {'$1': client}
        self.service.paste_uploads = {}
        self.service.feed_lock = threading.Lock()
        self.service.feed_busy = {'paste'}
        with (lease.state_dir / 'input_lease.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(lease, 'writing',
                                   side_effect=lambda who: real_writing(who, timeout=0.02)), \
                    mock.patch.object(self.b, 'HARNESS_DIR', self.tmp.name), \
                    mock.patch.object(self.b, 'prune_pastes'), \
                    mock.patch.object(self.b.sys, 'stderr') as log:
                self.service.paste_probe(dict(type='pasteimage', id='paste', session='$1',
                    pane='%1', upload='Upload000', seq=0, total=1, mime='image/png',
                    data='iVBOR3Rlc3Q='))
                self.assertEqual(self.service.emit.call_args.args, ('error',))
                self.assertEqual(self.service.emit.call_args.kwargs['message'], 'busy')
                client.command.assert_not_called()
                self.assertEqual(log.write.call_args_list[0].args[0], 'console: paste input busy')

    def test_dispatch_state_take_interrupt_and_unknown(self):
        self.assertEqual(self.request('aug_state')['state']['state'], 'idle')
        self.assertEqual(self.request('aug_take')['lease']['owner'], 'composer')
        self.request('aug_interrupt')
        self.assertEqual(self.run.call_args.args[0], ['tmux', 'send-keys', '-t', '%1', 'Escape'])
        self.row['session'] = '$2'
        self.request('aug_state')
        self.assertEqual(self.service.emit.call_args.args, ('error',))

    def test_telemetry_pane_pins_send_interrupt_and_activity(self):
        for pin, expected in [('%2', '%2'), ('%gone', '%1'), (None, '%1')]:
            with self.subTest(pin=pin), mock.patch.object(self.b, 'list_panes', return_value=['%1', '%2']), \
                    mock.patch.object(self.service, 'pane_activity', return_value=0) as activity:
                self.row['status']['pane'] = pin
                self.request('aug_take')
                self.request('aug_state')
                activity.assert_called_with(expected)
                with mock.patch.object(self.b.aug_input.time, 'sleep'), self.idle_pane():
                    self.request('aug_send', client_id=str(pin), text='hello')
                self.assertEqual(self.run.call_args.args[0], ['tmux', 'send-keys', '-t', expected, 'Enter'])
                self.request('aug_interrupt')
                self.assertEqual(self.run.call_args.args[0], ['tmux', 'send-keys', '-t', expected, 'Escape'])

    def test_interrupt_refuses_terminal_and_outside_owners(self):
        for owner in ('terminal', 'outside'):
            with self.subTest(owner=owner):
                self.service.aug.lease.take(owner, '$1', 'g')
                result = self.request('aug_interrupt')
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], 'owner')
                self.assertEqual(result['lease']['owner'], owner)
                self.run.assert_not_called()

    def test_interrupt_refusal_includes_stream_and_missing_generation_is_refused(self):
        for reason in ('owner', 'generation'):
            with self.subTest(reason=reason):
                self.request('aug_take')
                if reason == 'owner':
                    self.service.aug.lease.take('terminal', '$1', 'g')
                with self.path.open('a') as transcript:
                    transcript.write(json.dumps(dict(type='user', uuid=reason,
                                                     message=dict(content='hello'))) + '\n')
                message = dict(session='$1', type='aug_interrupt')
                if reason == 'owner':
                    message['generation'] = 'g'
                result = self.service.augmented_request(message)
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], reason)
                self.assertIn(reason, [event.get('uuid') for event in result['events']])
                self.assertIn('deliveries', result)
                self.assertIn('lease', result)
                self.assertIn('state', result)
                self.run.assert_not_called()

    def test_dispatch_holds_send(self):
        for status, permissions, reason in [({}, [], 'busy'),
                (dict(time=100, busy='busy'), [], 'busy'),
                (dict(time=100, busy='idle', session_id='claude-1'), [dict(session_id='claude-1')], 'permission')]:
            self.row['status'] = status
            self.service.permissions.snapshot.return_value = permissions
            with mock.patch.object(self.b, 'main_transcript', return_value=str(self.path)), self.idle_pane():
                self.assertEqual(self.request('aug_send', client_id='c', text='hello')['reason'], reason)

        self.run.assert_not_called()

    def test_dispatch_rejects_control_only_text(self):
        self.request('aug_take')
        with mock.patch.object(self.service.aug.sender, 'send') as send, self.idle_pane():
            result = self.request('aug_send', client_id='c', text='\x00\x01\x1b\x7f')
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'empty')
        send.assert_not_called()
        self.assertEqual(self.request('aug_stream')['deliveries'], {})

    def test_session_status_preserves_tool(self):
        directory = Path(self.tmp.name) / '.claude/harness/state/sessions'
        directory.mkdir(parents=True)
        record = dict(v=1, session_id='claude-1', pane='%1', tmux_socket='',
                      time=100, busy='busy', tokens=1, zone='green', model='test', tool='Bash')
        for tool in ('Bash', None, 123):
            record['tool'] = tool
            (directory / 'claude-1.json').write_text(json.dumps(record))
            with mock.patch.object(self.b, 'current_boot_id', return_value=None):
                status = self.b.session_status(self.tmp.name, ['%1'], '', now=100)
            state = a.session_state(status, {}, [], 100)
            self.assertEqual(state['state'], 'working')
            self.assertEqual(state['tool'], 'Bash' if tool == 'Bash' else None)

    def test_delivered_and_stream_after_uuid(self):
        self.request('aug_take')
        with mock.patch.object(self.b.aug_input.time, 'sleep'), self.idle_pane():
            self.assertTrue(self.request('aug_send', client_id='c', text='hello')['ok'])
        self.path.write_text(json.dumps(dict(type='user', uuid='u', message=dict(content='hello world'))) + '\n')
        result = self.request('aug_stream')
        self.assertEqual(result['deliveries']['c'], 'delivered')
        self.assertEqual(result['events'][0]['uuid'], 'u')
        self.assertEqual(self.request('aug_stream', after_uuid='u')['events'], [])
        with self.idle_pane():
            self.request('aug_send', client_id='c', text='hello')
        self.assertEqual(self.run.call_count, 3)


if __name__ == '__main__':
    unittest.main()
