#!/usr/bin/env python3
"""backend.py feed kinds aug_view and aug_view_image, and the wait check of aug_send.
Transcripts are synthetic and tmux is faked; no session is started."""
import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


b = load('session_view_backend', REPO / 'templates/console/backend.py')

BOX = '─' * 40 + '\n❯ \n' + '─' * 40 + '\n  ⏵⏵ auto mode on · 2 shells\n'
INPUT = '● Done.\n\n' + BOX
BUSY = '● Reading.\n\n✻ Working… (3s · esc to interrupt)\n\n' + BOX
PERMISSION = '● Bash(ls)\n\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n'
IMAGE = 'aW1hZ2UtYm9keQ=='


def user(uuid, content):
    return dict(type='user', uuid=uuid, message=dict(role='user', content=content))


def assistant(uuid, *blocks):
    return dict(type='assistant', uuid=uuid, message=dict(role='assistant', model='model-t', content=list(blocks)))


def image(data):
    return dict(type='image', source=dict(type='base64', media_type='image/png', data=data))


class SessionViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'transcript.jsonl'
        self.append(user('u1', 'hello'),
                    assistant('a1', dict(type='text', text='hi'),
                              dict(type='tool_use', id='t1', name='Read', input=dict(file_path='/x.png'))),
                    user('u2', [dict(type='tool_result', tool_use_id='t1', content=[image(IMAGE)])]))
        self.service = b.Service.__new__(b.Service)
        self.service.generation = 'g'
        self.service.aug_paths = {}
        self.run_tmux = mock.Mock()
        lease = b.aug_input.InputLease(Path(tmp.name) / 'state')
        self.service.aug = b.aug_input.AugmentedInput(
            lease, b.aug_input.Sender(lease, self.run_tmux, self.service.console_written))
        self.service.permissions = mock.Mock()
        self.service.permissions.snapshot.return_value = []
        self.service.emit = mock.Mock()
        row = dict(session='$1', path=tmp.name, attention='', tokens=dict(week=7),
                   status=dict(time=time.time(), busy='idle', transcript=str(self.path), session_id='claude-1',
                               model='model-s', effort='high', tokens=1234))
        self.screen, self.captures, self.now = INPUT, [], 100.0
        for name, value in (('inventory', lambda: [row]), ('list_panes', lambda session: ['%1']),
                            ('tmux', self.fake_tmux), ('cache_clock', lambda: self.now)):
            patch = mock.patch.object(b, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def fake_tmux(self, *args):
        if args[0] == 'capture-pane':
            self.captures.append(args)
            if self.screen is None:
                raise ValueError('tmux command failed: capture-pane')
            return self.screen.encode()
        if args[0] == 'display-message':
            return b'0\n'
        raise AssertionError('unexpected tmux call: %r' % (args,))

    def append(self, *records):
        with self.path.open('a') as stream:
            stream.writelines(json.dumps(record) + '\n' for record in records)

    def request(self, kind, **extra):
        self.service.handle(dict(v=b.VERSION, id='r', generation='g', session='$1', pane=None, type=kind, **extra))
        self.reply_kind = self.service.emit.call_args.args[0]
        reply = dict(self.service.emit.call_args.kwargs)
        self.assertEqual(reply.pop('request'), 'r')
        reply.pop('session', None)
        return reply

    def test_aug_view_returns_items_facts_and_wait(self):
        reply = self.request('aug_view', after=None)
        self.assertEqual(self.reply_kind, 'aug_view')
        self.assertEqual(set(reply), {'items', 'reset', 'facts', 'wait'})
        self.assertEqual([(i['id'], i['kind']) for i in reply['items']],
                         [('u1', 'owner'), ('a1:0', 'reply'), ('tool:t1', 'tool')])
        self.assertIs(reply['reset'], False)
        self.assertEqual(reply['wait'], 'input')
        self.assertEqual(reply['facts'], dict(
            model='model-s', effort='high', context=1234, five_hour=None, week=None, tokens=dict(week=7),
            permission_mode='auto', bg_shells=2, park=None, wait='input'))

        # Images travel only through aug_view_image, one per ref, at most 4 MiB.
        ref = dict(id='tool:t1', index=0, media_type='image/png')
        self.assertEqual(reply['items'][2]['images'], [ref])
        self.assertNotIn(IMAGE, json.dumps(reply))
        self.assertEqual(self.request('aug_view_image', ref=ref), dict(media_type='image/png', data=IMAGE))
        self.assertEqual(self.reply_kind, 'aug_view_image')
        self.append(user('u3', [image('A' * (4 * 1024 * 1024 * 4 // 3 + 8))]))
        self.assertEqual(self.request('aug_view_image', ref=dict(id='u3', index=0)),
                         dict(message='image too large'))
        self.assertEqual(self.reply_kind, 'error')

        # Only the new item after a known id; one capture per second per session.
        store = self.service.view_store('$1', str(self.path))
        self.assertEqual([i['id'] for i in self.request('aug_view', after='tool:t1')['items']], ['u3'])
        self.assertIs(self.service.view_store('$1', str(self.path)), store)
        self.assertEqual(self.captures, [('capture-pane', '-p', '-t', '=$1:0.0')])
        self.now += 1
        self.screen = BUSY
        self.assertEqual(self.request('aug_view', after='u3')['wait'], 'busy')
        self.assertEqual(len(self.captures), 2)

    def test_aug_view_after_unknown_id_resets(self):
        self.assertIs(self.request('aug_view', after='a1:0')['reset'], False)
        reply = self.request('aug_view', after='gone')
        self.assertIs(reply['reset'], True)
        self.assertEqual([i['id'] for i in reply['items']], ['u1', 'a1:0', 'tool:t1'])

    def test_aug_send_refused_while_wait_not_input(self):
        self.request('aug_take')
        for screen in (PERMISSION, BUSY, None):
            with self.subTest(screen=screen):
                self.screen = screen
                self.now += 1
                reply = self.request('aug_send', client_id='c', text='hello')
                self.assertEqual((reply['ok'], reply['reason']), (False, 'wait'))
                self.run_tmux.assert_not_called()
        self.screen = INPUT
        self.now += 1
        reply = self.request('aug_send', client_id='c', text='hello')
        self.assertEqual((reply['ok'], reply['id']), (True, 'c'))
        self.assertEqual([call.args[0][1] for call in self.run_tmux.call_args_list],
                         ['load-buffer', 'paste-buffer', 'send-keys'])

    def test_capture_failure_reports_unknown_not_idle(self):
        self.assertEqual(self.request('aug_view', after=None)['wait'], 'input')
        self.screen = None
        self.now += 1
        reply = self.request('aug_view', after=None)
        self.assertEqual(self.reply_kind, 'aug_view')
        self.assertEqual(reply['wait'], 'unknown')
        self.assertEqual(reply['facts']['wait'], 'unknown')
        self.assertIsNone(reply['facts']['permission_mode'])
        self.assertIsNone(reply['facts']['bg_shells'])
        self.assertEqual(len(reply['items']), 3)

    def test_scout_files_list_session_view_and_wait(self):
        install = load('session_view_install', REPO / 'install.py')
        self.assertIn('session_view.py', install.SCOUT_FILES)
        self.assertIn('session_wait.py', install.SCOUT_FILES)


if __name__ == '__main__':
    unittest.main()
