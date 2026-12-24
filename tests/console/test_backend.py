import importlib.util
import io
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('backend', Path(__file__).resolve().parents[2] / 'templates/console/backend.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class OutputRecoveryTests(unittest.TestCase):
    def service(self):
        s = b.Service.__new__(b.Service)
        s.generation, s.clients = 1, {}
        s.credit_lock = threading.Lock()
        s.outstanding, s.output_bytes, s.sequence, s.output_sent_at = {}, 0, 0, {}
        s.out, s.dropped = b.queue.Queue(), {}
        return s

    def test_unanswered_pause_retries_and_resume_recovers(self):
        s = self.service()
        s.output_bytes = 2 * b.MAX_FRAME
        with mock.patch.object(b.time, 'monotonic', return_value=0):
            s.emit('output', '$1', '%1', data='QUJD')
        self.assertEqual(s.out.get_nowait()['type'], 'paused')
        s.output_bytes = 0
        with mock.patch.object(b.time, 'monotonic', return_value=3):
            s.emit('output', '$1', '%1', data='QUJD')
        self.assertEqual(s.out.get_nowait()['type'], 'paused')
        client = mock.Mock(pane='%1')
        s.clients['$1'] = client
        s.handle(dict(v=b.VERSION, id='r', generation=1, type='resume', session='$1', pane='%1'))
        self.assertNotIn(('$1', '%1'), s.dropped)
        client.snapshot.assert_called_once_with(why='resume')
        s.out.get_nowait()
        s.emit('output', '$1', '%1', data='QUJD')
        self.assertEqual(s.out.get_nowait()['type'], 'output')

    def test_pause_retries_are_bounded_and_closed_resume_clears(self):
        s = self.service()
        s.dropped[('$1', '%1')] = False
        for now in (0, 3, 6):
            with mock.patch.object(b.time, 'monotonic', return_value=now):
                s.flush_paused()
            self.assertEqual(s.out.get_nowait()['type'], 'paused')
        with mock.patch.object(b.time, 'monotonic', return_value=9):
            s.emit('output', '$1', '%1', data='QUJD')
        self.assertEqual(s.out.get_nowait()['type'], 'output')
        s.dropped[('$1', '%1')] = False
        with self.assertRaises(ValueError):
            s.handle(dict(v=b.VERSION, id='r', generation=1, type='resume', session='$1', pane='%1'))
        self.assertNotIn(('$1', '%1'), s.dropped)

    def test_lost_ack_releases_credit_and_late_ack_is_harmless(self):
        s = self.service()
        with mock.patch.object(b.time, 'monotonic', return_value=0):
            s.emit('output', '$1', '%1', data='x' * (2 * b.MAX_FRAME))
        old = s.out.get_nowait()['id']
        with mock.patch.object(b.time, 'monotonic', return_value=10):
            s.emit('output', '$2', '%2', data='QUJD')
        self.assertEqual(s.out.get_nowait()['type'], 'output')
        self.assertEqual(s.output_bytes, 4)
        s.handle(dict(v=b.VERSION, id='a', generation=1, type='ack', session='$1', pane='%1', output=old))
        self.assertEqual(s.output_bytes, 4)


class Fragmented(io.BytesIO):
    def read(self, size=-1):
        return super().read(min(size, 1))


class ReviewBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = self.root / '.claude/harness/config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'review': {'roots': ['captures/*.png']}}))
        self.image = self.root / 'captures/test.png'
        self.image.parent.mkdir()
        self.image.write_bytes(b'\x89PNG\r\n\x1a\nimage')
        self.service = b.Service.__new__(b.Service)
        self.service.generation = 1
        self.sent = []
        self.service.emit = lambda reply_type, **fields: self.sent.append(fields)
        patcher = mock.patch.object(b, 'session_project', side_effect=lambda session, fallback: str(self.root) if session == '$1' else None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, kind, **fields):
        message = dict(v=b.VERSION, id=1, generation=1, session='$1', pane='', type=kind)
        message.update(fields)
        self.service.handle(message)
        return self.sent[-1]

    def configure_review(self, review):
        config = self.root / '.claude/harness/config.json'
        config.write_text(json.dumps({'review': review}))
        b._REVIEW_STORES.clear()

    def test_generic_transport_dispatch_and_decisions(self):
        import uuid
        (self.root / 'voice.wav').write_bytes(b'RIFF0000WAVEaudio')
        (self.root / 'notes.txt').write_text('<script>data</script>')
        self.configure_review({'roots': {'image': ['captures/*.png'],
                                        'audio': ['*.wav'], 'text': ['*.txt']}})
        rows = self.request('review_queue')['assets']
        self.assertEqual({row['kind'] for row in rows}, {'image', 'audio', 'text'})
        for row in rows:
            path, digest = row['path'], row['sha256']
            with self.subTest(kind=row['kind']):
                reply = self.request('review_asset', path=path, sha256=digest)
                self.assertEqual(reply['kind'], row['kind'])
                self.assertEqual(b.base64.b64decode(reply['data_b64']), (self.root / path).read_bytes())
                self.assertNotIn('html', reply['mime'])
                self.assertEqual(self.request('review_asset', path=path, sha256='old')['error'], 'stale')
                record = dict(id=str(uuid.uuid4()), asset=path, sha256=digest, text='fix',
                              anchor={'image': {'x': .2, 'y': .4}, 'audio': {'t': 0},
                                      'text': {'line': 1}}[row['kind']])
                saved = self.request('review_save', record=record)['record']
                self.assertEqual(saved['version'], 2)
                self.assertEqual(len(self.request('review_comments', asset=path)['comments']), 1)
                self.assertEqual(self.request('review_approve', asset=path, sha256=digest)['error'],
                                 'invalid review request')
                self.request('review_status', id=record['id'], status='done')
                self.assertIn('approval', self.request('review_approve', asset=path, sha256=digest))
                self.assertNotIn(path, [r['path'] for r in self.request('review_queue')['assets']])
                self.assertIn(path, [r['path'] for r in self.request('review_completed')['assets']])
                self.assertEqual(len(self.request('review_comments', asset=path)['comments']), 1)
                self.assertTrue(self.request('review_reopen', asset=path)['ok'])
                self.assertIn(path, [r['path'] for r in self.request('review_queue')['assets']])
                self.request('review_approve', asset=path, sha256=digest)
                with (self.root / path).open('ab') as stream:
                    stream.write(b'changed')
                self.assertIn(path, [r['path'] for r in self.request('review_queue')['assets']])
                self.assertNotIn(path, [r['path'] for r in self.request('review_completed')['assets']])
        for path in ('../outside.txt', '/tmp/outside.txt'):
            self.assertEqual(self.request('review_asset', path=path, sha256='x')['error'],
                             'invalid review request')
        (self.root / 'link.txt').symlink_to(self.root / 'notes.txt')
        self.assertEqual(self.request('review_asset', path='link.txt', sha256='x')['error'],
                         'invalid review request')

    def test_generic_setup_sources(self):
        for review, expected in [({}, True), ({'roots': {'audio': ['*.wav']}}, False),
                                 ({'roots': {'text': []}}, True),
                                 ({'reports_json': [{'glob': 'reports/*.json',
                                                    'allowed_dirs': ['captures']}]}, False)]:
            self.configure_review(review)
            for kind in ('review_queue', 'review_images'):
                self.assertEqual('setup' in self.request(kind), expected)

    def test_generic_frame_caps(self):
        for kind in ('review_queue', 'review_completed'):
            rows = [{'path': str(i), 'data': 'x' * 1000} for i in range(100)]
            with mock.patch.object(b, 'MAX_FRAME', 4096):
                frame = b.encode(dict(type=kind, assets=rows))
            reply = json.loads(frame[4:])
            self.assertTrue(reply['truncated'])
            self.assertEqual(reply['assets'], rows[:len(reply['assets'])])
            self.assertLessEqual(len(frame) - 4, 4096)
        with mock.patch.object(b, 'MAX_REVIEW_FRAME', 100):
            reply = json.loads(b.encode(dict(type='review_asset', data_b64='x' * 101))[4:])
        self.assertEqual(reply['message'], 'review asset too large')
        data = b.base64.b64encode(bytes(32 * 1024 * 1024)).decode('ascii')
        frame = b.encode(dict(type='review_asset', path='audio.wav', kind='audio',
                              mime='audio/wav', sha256='a' * 64, data_b64=data))
        self.assertLessEqual(len(frame) - 4, b.MAX_REVIEW_FRAME)
        self.assertEqual(json.loads(frame[4:])['type'], 'review_asset')

    def test_round_trip_stale_and_isolation(self):
        row = self.request('review_images')['images'][0]
        reply = self.request('review_image', path=row['path'], sha256=row['sha256'])
        self.assertEqual(b.base64.b64decode(reply['data_b64']), self.image.read_bytes())
        self.assertEqual(b.read_frame(io.BytesIO(b.encode(reply))), reply)
        self.assertEqual(self.request('review_image', path=row['path'], sha256='old')['error'], 'stale')
        self.assertEqual(self.request('review_images', session='$unknown')['error'], 'unknown session')
        with tempfile.TemporaryDirectory() as other:
            foreign = Path(other) / 'foreign.png'
            foreign.write_bytes(self.image.read_bytes())
            self.assertIn('error', self.request('review_image', path=str(foreign), sha256=row['sha256']))
            (self.image.parent / 'foreign.png').symlink_to(foreign)
            self.assertIn('error', self.request('review_image', path='captures/foreign.png', sha256=row['sha256']))
        self.assertEqual(len(self.request('review_images')['images']), 1)

    def test_mutations_errors_and_cache_reload(self):
        import uuid
        row = self.request('review_images')['images'][0]
        record = dict(id=str(uuid.uuid4()), image=row['path'], sha256=row['sha256'], x=.2, y=.4, text='fix')
        self.assertEqual(self.request('review_save', record=record)['record']['status'], 'open')
        self.assertEqual(self.request('review_status', id=record['id'], status='done')['record']['status'], 'done')
        self.assertEqual(len(self.request('review_comments')['comments']), 1)
        self.assertIn('error', self.request('review_save', record={}))
        self.assertEqual(len(self.request('review_images')['images']), 1)
        config = self.root / '.claude/harness/config.json'
        config.write_text('{}')
        os.utime(config, ns=(0, config.stat().st_mtime_ns + 1000000))
        self.assertIn('setup', self.request('review_images'))

    def test_dispatch_error_then_next_request(self):
        self.assertEqual(self.request('review_save', record={})['error'], 'invalid review request')
        self.assertEqual(len(self.request('review_images')['images']), 1)
        self.assertEqual(b.review_reply(dict(type='unknown', session='$1')),
                         {'error': 'unknown review kind'})

    def test_realpath_cache_and_config_size_stamp(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with mock.patch.object(b, 'session_project', side_effect=lambda session, fallback: str(
                alias if session == '$2' else self.root)):
            self.request('review_images')
            cached = b._REVIEW_STORES[str(self.root)][1]
            self.request('review_images', session='$2')
            self.assertIs(b._REVIEW_STORES[str(self.root)][1], cached)
            config = self.root / '.claude/harness/config.json'
            stamp = config.stat().st_mtime_ns
            config.write_text('{}')
            os.utime(config, ns=(stamp, stamp))
            self.assertIn('setup', self.request('review_images'))
            self.assertIsNot(b._REVIEW_STORES[str(self.root)][1], cached)

    def test_review_reply_exempt_from_output_credit(self):
        service = OutputRecoveryTests().service()
        service.output_bytes = 2 * b.MAX_FRAME
        service.emit('review_image', request=1, data_b64='x' * (2 * b.MAX_FRAME + 1))
        self.assertEqual(service.out.get_nowait()['type'], 'review_image')
        self.assertEqual(service.output_bytes, 2 * b.MAX_FRAME)
        service.emit('review_asset', request=2, kind='text', data_b64='eA==')
        reply = service.out.get_nowait()
        self.assertEqual((reply['type'], reply['kind']), ('review_asset', 'text'))

    def test_maximum_image_frame(self):
        with self.image.open('wb') as stream:
            stream.write(b'\x89PNG\r\n\x1a\n')
            stream.truncate(32 * 1024 * 1024)
        row = self.request('review_images')['images'][0]
        reply = self.request('review_image', path=row['path'], sha256=row['sha256'])
        rust = (Path(b.__file__).parent / 'src/main.rs').read_text()
        for name, limit in [('MAX_READ', b.MAX_REVIEW_FRAME), ('MAX_SEND', b.MAX_FRAME)]:
            match = re.search(r'const ' + name + r': usize = (\d+) \* 1024 \* 1024;', rust)
            self.assertIsNotNone(match)
            self.assertEqual(int(match[1]) * 1024 * 1024, limit)
        frame = b.encode(dict(type='review_image', **reply))
        self.assertLessEqual(len(frame), b.MAX_REVIEW_FRAME)
        decoded = json.loads(frame[4:])
        oversized = json.loads(b.encode(dict(type='review_images', id=7, generation=1,
                                             data='x' * b.MAX_FRAME))[4:])
        self.assertEqual(oversized, dict(type='error', id=7, generation=1,
                                         message='review reply too large'))
        big_image = json.loads(b.encode(dict(type='review_image', id=8, generation=1,
                                             data_b64='x' * b.MAX_REVIEW_FRAME))[4:])
        self.assertEqual(big_image, dict(type='error', id=8, generation=1,
                                         message='review image too large'))
        with self.assertRaises(ValueError):
            b.encode(dict(type='status', data='x' * b.MAX_FRAME))
        self.assertEqual(b.base64.b64decode(decoded['data_b64']), self.image.read_bytes())

    def test_bad_magic_and_oversized(self):
        self.image.write_bytes(b'not PNG')
        self.assertIn('error', self.request('review_image', path='captures/test.png', sha256='x'))
        with self.image.open('wb') as stream:
            stream.write(b'\x89PNG\r\n\x1a\n')
            stream.truncate(32 * 1024 * 1024 + 1)
        digest = b.hashlib.sha256(self.image.read_bytes()).hexdigest()
        self.assertEqual(self.request('review_image', path='captures/test.png', sha256=digest)['error'],
                         'invalid review request')


class ProtocolTests(unittest.TestCase):
    def test_fragmented_unicode_frames(self):
        message = dict(v=1, id=4, generation=2, session='$1', pane='%2', data='世界')
        stream = Fragmented(b.encode(message) * 2)
        self.assertEqual(b.read_frame(stream), message)
        self.assertEqual(b.read_frame(stream), message)
        self.assertIsNone(b.read_frame(stream))

    def test_reject_truncated_oversized_and_invalid_frames(self):
        for data in (b'\x00', struct.pack('>I', 4) + b'{}', struct.pack('>I', 4)):
            with self.assertRaises(EOFError):
                b.read_frame(io.BytesIO(data))
        for data in (struct.pack('>I', 0), struct.pack('>I', b.MAX_FRAME+1), b'\0\0\0\1\xff'):
            with self.assertRaises((ValueError, UnicodeError)):
                b.read_frame(io.BytesIO(data))

    def test_opaque_reply_and_matching_error(self):
        parser = b.Blocks()
        parser.feed(b'%begin 10 20 1')
        parser.feed(b'%end 10 21 1')
        parser.feed(b'%output %1 not terminal output')
        used, reply = parser.feed(b'%error 10 20 1')
        self.assertTrue(used)
        self.assertEqual(reply, (True, [b'%end 10 21 1', b'%output %1 not terminal output']))

    def test_octal_and_extended_fields(self):
        self.assertEqual(b.output_line(rb'%extended-output %12 10 future fields : \000\033\134\377'),
                         ('%12', b'\0\x1b\\\xff'))
        self.assertEqual(b.output_line(rb'%output %12 \303\251'), ('%12', 'é'.encode()))

    def test_hex_limits_and_explicit_target(self):
        commands = b.hex_commands('%42', bytes(range(256))*3)
        self.assertEqual(len(commands), 6)
        for command in commands:
            self.assertTrue(command.startswith('send-keys -H -t %42 '))
            self.assertEqual(len(command.split()[4:]), 128)
        with self.assertRaises(ValueError):
            b.hex_commands('%1; kill-server', b'bad')

    def test_quoted_inventory_paths_and_harness_marker(self):
        with mock.patch.object(b, 'tmux', return_value=b'$4 Project\\ Name /tmp/project\\ folder\n'), \
                mock.patch.object(b.os.path, 'isdir', return_value=True):
            rows = b.inventory()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual({k: row[k] for k in ('session', 'name', 'path', 'harness')},
                         dict(session='$4', name='Project Name', path='/tmp/project folder', harness=True))
        self.assertEqual(row['attention'], '')
        self.assertIsNone(row['attention_since'])

    def test_reject_version_and_stale_generation(self):
        service = b.Service.__new__(b.Service)
        service.generation = 2
        for version, generation in ((2, 2), (1, 1)):
            with self.assertRaises(ValueError):
                service.handle(dict(v=version, id=1, generation=generation,
                                    session='$1', pane='%1', type='input', data=''))

    def test_new_session_rejection_is_emitted(self):
        service = b.Service.__new__(b.Service)
        service.generation = 1
        sent = []
        service.emit = lambda kind, **fields: sent.append((kind, fields))
        service.handle(dict(v=b.VERSION, id=7, generation=1, session='$1', pane='%1',
                            type='newproject', mode='bogus', request_key='k'))
        self.assertEqual(sent[0][0], 'error')
        self.assertEqual(sent[0][1]['request'], 7)
        self.assertTrue(sent[0][1]['message'].startswith('new session request rejected: '))


class ClaudeResetTests(unittest.TestCase):
    def test_reset_epoch(self):
        as_of = 1767225600  # 2026-01-01 00:00 UTC
        self.assertEqual(b.claude_reset_epoch('3am (UTC)', as_of), as_of + 3 * 3600)
        self.assertEqual(b.claude_reset_epoch('Jan 2, 3:59am (UTC)', as_of), as_of + 86400 + 3 * 3600 + 59 * 60)
        # A time already past on the panel's day is the next day's.
        self.assertEqual(b.claude_reset_epoch('12am (UTC)', as_of + 60), as_of + 86400)
        # A date already past rolls into the next year.
        self.assertGreater(b.claude_reset_epoch('Dec 1, 1pm (UTC)', as_of + 60 * 86400), as_of + 300 * 86400)
        # Claude Code 2.1.347 adds a progress note after the zone.
        self.assertEqual(b.claude_reset_epoch('3am (UTC) · 1h 14m of 5h', as_of), as_of + 3 * 3600)
        self.assertEqual(b.claude_reset_epoch('Jan 2, 3:59am (UTC) · day 5 of 7', as_of),
                         as_of + 86400 + 3 * 3600 + 59 * 60)
        for bad in ('', None, 'soon', '3am (No/Such_Zone)', '3am (UTC) later'):
            self.assertIsNone(b.claude_reset_epoch(bad, as_of))


def git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t',
               GIT_COMMITTER_EMAIL='t@t', GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    subprocess.run(['git', '-C', cwd, *args], check=True, env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class BranchesTests(unittest.TestCase):
    def setUp(self):
        b._BRANCHES_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.realpath(self.tmp.name)
        self.remote, self.repo = os.path.join(root, 'remote.git'), os.path.join(root, 'repo')
        self.wt, self.plain = os.path.join(root, 'wt'), os.path.join(root, 'plain')
        os.mkdir(self.plain)
        git(root, 'init', '-q', '--bare', '-b', 'main', self.remote)
        git(root, 'init', '-q', '-b', 'main', self.repo)
        with open(os.path.join(self.repo, 'f.txt'), 'w') as f:
            f.write('one\n')
        git(self.repo, 'add', 'f.txt')
        git(self.repo, 'commit', '-q', '-m', 'one')
        git(self.repo, 'remote', 'add', 'origin', self.remote)
        git(self.repo, 'push', '-q', '-u', 'origin', 'main')
        git(self.repo, 'commit', '-q', '--allow-empty', '-m', 'two')
        git(self.repo, 'worktree', 'add', '-q', '-b', 'side', self.wt)

    def tearDown(self):
        self.tmp.cleanup()
        b._BRANCHES_CACHE.clear()

    def reply(self, *paths):
        out = ''.join('s%d %s\n' % (i, shlex.quote(p)) for i, p in enumerate(paths)).encode()
        with mock.patch.object(b, 'tmux', return_value=out):
            return b.branches_reply()['repos']

    def test_ahead_worktree_and_clean(self):
        [row] = self.reply(self.repo)
        self.assertIsNone(row['error'])
        self.assertEqual((row['name'], row['top'], row['head'], row['detached'], row['dirty']),
                         ('repo', self.repo, 'main', False, False))
        main = next(br for br in row['branches'] if br['name'] == 'main')
        self.assertEqual((main['current'], main['upstream'], main['ahead'], main['behind'], main['gone']),
                         (True, 'origin/main', 1, 0, False))
        side = next(br for br in row['branches'] if br['name'] == 'side')
        self.assertEqual(side['worktree'], self.wt)
        self.assertEqual([w['path'] for w in row['worktrees']], [self.repo, self.wt])
        wt = row['worktrees'][1]
        self.assertEqual((wt['branch'], len(wt['head']), wt['detached'], wt['locked'], wt['prunable']),
                         ('side', 7, False, False, False))
        self.assertEqual(row['more'], 0)

    def test_dirty_after_tracked_edit(self):
        with open(os.path.join(self.repo, 'f.txt'), 'w') as f:
            f.write('two\n')
        self.assertTrue(self.reply(self.repo)[0]['dirty'])

    def test_not_a_repo_and_timeout_keep_frame(self):
        rows = self.reply(self.plain, self.repo)
        self.assertEqual([r['error'] for r in rows], ['not a repo', None])
        self.assertEqual((rows[0]['branches'], rows[0]['worktrees']), ([], []))
        b._BRANCHES_CACHE.clear()
        with mock.patch.object(b, 'git_run', side_effect=subprocess.TimeoutExpired('git', 5)):
            [row] = self.reply(self.repo)
        self.assertEqual((row['error'], row['branches'], row['worktrees']), ('timeout', [], []))

    def test_sessions_in_one_repo_give_one_row(self):
        rows = self.reply(self.repo, self.wt, self.repo)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['path'], self.repo)

    def test_cache_and_feed_kind(self):
        with mock.patch.object(b, 'git_run', wraps=b.git_run) as run:
            self.reply(self.repo)
            self.reply(self.repo)
        self.assertLessEqual(run.call_count, 4)
        with mock.patch.object(b, 'tmux', return_value=b''):
            self.assertEqual(b.feed_reply('branches', {}), dict(repos=[]))



class ModelChipTests(unittest.TestCase):
    def test_model_matches(self):
        self.assertTrue(b.model_matches('opus', 'claude-opus-5-5'))
        self.assertTrue(b.model_matches('claude-opus-5-5', 'claude-opus-5-5-20261001'))
        self.assertFalse(b.model_matches('opus', 'claude-sonnet-5-5'))
        self.assertFalse(b.model_matches('haiku', 'claude-haikuish-1'))
        self.assertTrue(b.model_matches(None, 'claude-sonnet-5-5'))
        self.assertTrue(b.model_matches('inherit', 'claude-sonnet-5-5'))

    def test_project_models_reads_newest_subagent_transcript_per_role(self):
        import json
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, 'proj')
            os.makedirs(os.path.join(root, '.claude', 'agents'))
            for role, model in (('worker', 'opus'), ('tester', 'haiku')):
                with open(os.path.join(root, '.claude', 'agents', role + '.md'), 'w') as f:
                    f.write('---\nname: %s\nmodel: %s\n---\nbody\n' % (role, model))
            sub = os.path.join(home, '.claude-x', 'projects', root.replace('/', '-').replace('.', '-').replace('_', '-'), 's1', 'subagents')
            os.makedirs(sub)
            def agent(name, role, models, mtime):
                with open(os.path.join(sub, name + '.meta.json'), 'w') as f:
                    json.dump(dict(agentType=role, model='claude-meta-1'), f)
                path = os.path.join(sub, name + '.jsonl')
                with open(path, 'w') as f:
                    for m in models:
                        f.write(json.dumps(dict(type='assistant', timestamp='2026-11-21T10:00:00Z', message=dict(model=m))) + '\n')
                os.utime(path, (mtime, mtime))
            agent('a1', 'worker', ['claude-opus-5-5'], 100)
            agent('a2', 'worker', ['claude-opus-5-5', 'claude-sonnet-5-5'], 200)
            agent('a3', 'tester', ['claude-haiku-5-5', '<synthetic>'], 150)
            b.MODELS_CACHE.clear()
            with mock.patch.dict(os.environ, HOME=home):
                rows = {r['role']: r for r in b.project_models(root, 'claude-fable-5-2')}
        self.assertEqual((rows['worker']['live'], rows['worker']['configured'], rows['worker']['fallback']),
                         ('claude-sonnet-5-5', 'opus', True))
        self.assertEqual((rows['tester']['live'], rows['tester']['fallback']), ('claude-haiku-5-5', False))
        self.assertEqual((rows['main']['live'], rows['main']['fallback']), ('claude-fable-5-2', False))
        self.assertIsNone(rows['planner']['live'])
        self.assertIsNone(rows['route']['live'])

    def test_project_models_route_chip_reads_newest_route_report(self):
        import json
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, 'proj')
            runs = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs')
            for name, author in (('20261121-010000-1', 'sol'), ('20261121-020000-2', 'neon')):
                os.makedirs(os.path.join(runs, name))
                with open(os.path.join(runs, name, 'report.json'), 'w') as f:
                    json.dump(dict(slices=[dict(slice_id='s1', author=author)]), f)
            os.makedirs(os.path.join(runs, '20261121-030000-3'))   # running: no report yet
            b.MODELS_CACHE.clear()
            with mock.patch.dict(os.environ, HOME=home):
                rows = {r['role']: r for r in b.project_models(root, 'claude-opus-5-5')}
        self.assertEqual((rows['route']['live'], rows['route']['fallback']), ('neon', False))

    def worker_fixture(self, home, route_mtime, claude_model='claude-opus-5-5'):
        """Project under HOME with a Claude worker transcript (message time 2026-11-21T10:00:00Z) and,
        when route_mtime is not None, a route run report whose last slice is authored by sonnet."""
        import calendar
        import json
        root = os.path.join(home, 'proj')
        os.makedirs(os.path.join(root, '.claude', 'agents'))
        with open(os.path.join(root, '.claude', 'agents', 'worker.md'), 'w') as f:
            f.write('---\nname: worker\nmodel: opus\neffort: medium\n---\nbody\n')
        with open(os.path.join(root, '.claude', 'settings.local.json'), 'w') as f:
            json.dump(dict(model='opus', effortLevel='xhigh'), f)
        sub = os.path.join(home, '.claude-x', 'projects', root.replace('/', '-').replace('.', '-').replace('_', '-'), 's1', 'subagents')
        os.makedirs(sub)
        with open(os.path.join(sub, 'a1.meta.json'), 'w') as f:
            json.dump(dict(agentType='worker', model='claude-meta-1'), f)
        with open(os.path.join(sub, 'a1.jsonl'), 'w') as f:
            f.write(json.dumps(dict(type='assistant', timestamp='2026-11-21T10:00:00Z', message=dict(model=claude_model))) + '\n')
        claude_at = calendar.timegm((2026, 11, 21, 10, 0, 0))
        if route_mtime is not None:
            run = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', '20261121-020000-2')
            os.makedirs(run)
            with open(os.path.join(run, 'report.json'), 'w') as f:
                json.dump(dict(slices=[dict(slice_id='s1', author='sonnet')],
                               report=dict(calls=[dict(model='haiku', effort='low'), dict(model='sonnet', effort='low'),
                                                  dict(model='sonnet', effort='high'), dict(model='opus', effort='medium')])), f)
            os.utime(os.path.join(run, 'report.json'), (claude_at + route_mtime, claude_at + route_mtime))
        b.MODELS_CACHE.clear()
        return root

    def test_project_models_worker_row_prefers_newer_route_run(self):
        with tempfile.TemporaryDirectory() as home:
            root = self.worker_fixture(home, 1000)   # report.json newer than the transcript
            with mock.patch.dict(os.environ, HOME=home):
                rows = {r['role']: r for r in b.project_models(root, 'claude-opus-5-5')}
        self.assertEqual(rows['worker']['live'], 'sonnet')
        self.assertEqual(rows['worker']['via'], 'route')
        self.assertIs(rows['worker']['fallback'], False)
        self.assertEqual(rows['worker']['configured'], 'route')
        self.assertEqual((rows['route']['live'], rows['route']['via']), ('sonnet', None))
        self.assertIsNone(rows['main']['via'])
        # Owner 2026-11-21: effort beside the model; route effort is the newest call of the author's model.
        self.assertEqual((rows['worker']['effort'], rows['route']['effort'], rows['main']['effort']), ('high', 'high', 'xhigh'))

    def test_project_models_worker_row_claude_newer_than_route(self):
        with tempfile.TemporaryDirectory() as home:
            root = self.worker_fixture(home, -1000)   # transcript newer than the route run
            with mock.patch.dict(os.environ, HOME=home):
                rows = {r['role']: r for r in b.project_models(root, 'claude-opus-5-5')}
        self.assertEqual(rows['worker']['live'], 'claude-opus-5-5')
        self.assertEqual(rows['worker']['via'], 'claude')
        self.assertIs(rows['worker']['fallback'], True)
        self.assertEqual(rows['worker']['configured'], 'opus')
        self.assertEqual(rows['worker']['effort'], 'medium')
        self.assertEqual((rows['route']['live'], rows['route']['via']), ('sonnet', None))
        # Owner 2026-11-21 (salaciousharness chip 'main opus-5-5' with no effort, none configured): the
        # session record's live effort (from its transcript) wins over the configured one.
        with mock.patch.dict(os.environ, HOME=home):
            live = {r['role']: r for r in b.project_models(root, 'claude-opus-5-5', main_effort='medium')}
        self.assertEqual(live['main']['effort'], 'medium')

    def test_effort_reply_between_prompts_is_read_past_the_pin(self):
        # Owner 2026-11-21 ('/effort medium' left the chip on high until the next prompt): no hook fires
        # for /effort, so the console reads its transcript reply past the record's pin.
        with tempfile.TemporaryDirectory() as d:
            t = os.path.join(d, 's.jsonl')
            old = '{"type":"user","message":{"content":"<local-command-stdout>Set effort level to high (saved)"}}\n'
            with open(t, 'w') as f:
                f.write(old)
            pin = os.path.getsize(t)
            self.assertIsNone(b.transcript_effort_since(t, pin))
            with open(t, 'a') as f:
                f.write(old.replace('high', 'medium'))
            self.assertEqual(b.transcript_effort_since(t, pin), 'medium')
            with open(t, 'a') as f:     # the same text quoted inside a tool call does not count
                f.write(json.dumps(dict(type='assistant', message=dict(content=[dict(type='tool_use', input=dict(
                    command=old))]))) + '\n')
            self.assertEqual(b.transcript_effort_since(t, pin), 'medium')
            self.assertIsNone(b.transcript_effort_since('rel.jsonl', 0))
            self.assertIsNone(b.transcript_effort_since(t, None))

    def test_project_models_worker_row_claude_when_no_route_run(self):
        with tempfile.TemporaryDirectory() as home:
            root = self.worker_fixture(home, None)
            with mock.patch.dict(os.environ, HOME=home):
                rows = {r['role']: r for r in b.project_models(root, 'claude-opus-5-5')}
        self.assertEqual(rows['worker']['live'], 'claude-opus-5-5')
        self.assertEqual(rows['worker']['via'], 'claude')
        self.assertIs(rows['worker']['fallback'], True)
        self.assertEqual((rows['route']['live'], rows['route']['via']), (None, None))


class TmuxGoneStatusTests(unittest.TestCase):
    def test_tmux_gone_detects_missing_server(self):
        for text in (
            'no server running on /tmp/tmux-1000/default',
            "can't find session: foo",
            'error connecting to /tmp/tmux-1000/default (No such file or directory)',
            'session not found: bar',
            'no sessions',
        ):
            self.assertTrue(b.tmux_gone(text), text)
        for text in ('unknown option -- z', '', None):
            self.assertFalse(b.tmux_gone(text), repr(text))

    def test_tmux_raises_tmuxgone_when_server_missing(self):
        failed = subprocess.CompletedProcess(
            ['tmux', 'display-message', '-p', '-t', 'dead', '#{status-style}'],
            returncode=1,
            stdout=b'',
            stderr=b'no server running on /tmp/tmux-1000/default\n',
        )
        with mock.patch.object(b.subprocess, 'run', return_value=failed):
            with self.assertRaises(b.TmuxGone) as ctx:
                b.tmux('display-message', '-p', '-t', 'dead', '#{status-style}')
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual(str(ctx.exception), 'tmux command failed: display-message')

    def test_tmux_status_gone_is_quiet(self):
        failed = subprocess.CompletedProcess(
            ['tmux', 'display-message', '-p', '-t', 'dead', '#{status-style}'],
            returncode=1,
            stdout=b'',
            stderr=b"can't find session: dead\n",
        )
        with mock.patch.object(b.subprocess, 'run', return_value=failed):
            result = b.tmux_status('dead')
        self.assertIsInstance(result, dict)
        self.assertIs(result.get('gone'), True)
        self.assertEqual(result.get('session'), 'dead')
        self.assertEqual(result.get('segments'), [])

    def test_reply_compute_status_gone_has_no_error(self):
        failed = subprocess.CompletedProcess(
            ['tmux', 'display-message', '-p', '-t', 'dead', '#{status-style}'],
            returncode=1,
            stdout=b'',
            stderr=b'no server running on /tmp/tmux-1000/default\n',
        )
        service = b.Service.__new__(b.Service)
        service.generation = 1
        service.init_replies()
        with mock.patch.object(b.subprocess, 'run', return_value=failed):
            reply = service.reply_compute('status', 'dead')
        self.assertIs(reply.get('gone'), True)
        self.assertEqual(reply.get('session'), 'dead')
        self.assertNotIn('error', reply)
        self.assertNotIn('alert', reply)

        emitted = []
        service.out = b.queue.Queue()
        service.dropped = {}
        service.credit_lock = b.threading.Lock()
        service.reply_waiting['status'] = [('dead', 'st1', 'dead', '%1')]
        service.reply_running.add('status')
        with mock.patch.object(b.subprocess, 'run', return_value=failed):
            service.reply_worker('status')
        while not service.out.empty():
            emitted.append(service.out.get_nowait())
        self.assertEqual(len(emitted), 1)
        msg = emitted[0]
        self.assertEqual(msg['type'], 'status')
        self.assertEqual(msg['session'], 'dead')
        self.assertIs(msg.get('gone'), True)
        self.assertNotIn('error', msg)
        self.assertNotIn('alert', msg)

        service.request_reply('status', 'st2', 'dead', '%1')
        cached = service.out.get_nowait()
        self.assertEqual(cached['type'], 'status')
        self.assertEqual(cached['session'], 'dead')
        self.assertIs(cached.get('gone'), True)
        self.assertNotIn('error', cached)
        self.assertNotIn('alert', cached)

    def test_tmux_status_other_error_still_raises(self):
        failed = subprocess.CompletedProcess(
            ['tmux', 'display-message', '-p', '-t', '$1', '#{status-style}'],
            returncode=1,
            stdout=b'',
            stderr=b'unknown option -- z\n',
        )
        with mock.patch.object(b.subprocess, 'run', return_value=failed):
            with self.assertRaises(ValueError) as ctx:
                b.tmux_status('$1')
        self.assertNotIsInstance(ctx.exception, b.TmuxGone)
        self.assertEqual(str(ctx.exception), 'tmux command failed: display-message')


class FakeTmux:
    """Stands in for b.tmux: records every call, never starts a real tmux server."""
    def __init__(self, sessions=(), paths=None, fail_new=(), pid=1001):
        self.sessions = list(sessions)
        self.paths = paths or {}
        self.fail_new = set(fail_new)
        self.pid = pid
        self._next_pid = 1001
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == 'list-sessions':
            return ''.join('$%d %s %s\n' % (i, shlex.quote(n), shlex.quote(self.paths.get(n, '/nonexistent')))
                           for i, n in enumerate(self.sessions)).encode()
        if args[0] == 'list-panes':
            return b''
        if args[0] == 'display':
            return b'/tmp/fake-socket'
        if args[0] == 'has-session':
            target = args[2]
            matched = (target[1:] in self.sessions) if target.startswith('=') else any(s.startswith(target) for s in self.sessions)
            if not matched:
                raise ValueError('tmux command failed: has-session')
            return b''
        if args[0] == 'new-session':
            name = args[args.index('-s') + 1]
            if name in self.fail_new:
                raise ValueError('tmux command failed: new-session')
            self.sessions.append(name)
            if self.pid is None:
                self.pid = self._next_pid
            return b''
        if args[0] == 'display-message':
            fmt = args[-1]
            if fmt == '#{pid}':
                if self.pid is None:
                    raise b.TmuxGone('tmux command failed: display-message')
                return (str(self.pid) + '\n').encode()
            if fmt == '#{pane_current_path}':
                target = args[args.index('-t') + 1] if '-t' in args else ''
                key = target[1:].rstrip(':') if target.startswith('=') else target.rstrip(':')
                return (self.paths.get(key, '/nonexistent') + '\n').encode()
            return b'bash\n'
        return b''

    def named(self, command):
        return [c for c in self.calls if c[0] == command]


class OpenSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = os.path.join(self.tmp.name, 'state', 'console_open_sessions.json')
        patches = [mock.patch.object(b, 'OPEN_SESSIONS_FILE', self.record),
                   mock.patch.object(b, '_last_recorded_sessions', None),
                   mock.patch.object(b, '_status_socket', 'fake-socket'),
                   mock.patch.object(b, 'redraw_log'),
                   mock.patch.object(b, 'restore_sleep', lambda s: None),
                   mock.patch.object(b, 'claude_config_dir', return_value=None)]
        self.real_config_dir = b.claude_config_dir
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_config_dir_from_host_session_and_launch_passes_it(self):
        # 2026-11-23: a console-launched project ran Claude on ~/.claude (no CLAUDE_CONFIG_DIR).
        home = b.os.path.join(self.tmp.name, 'home')
        sid = '866697f8-bf92-4a50-bf96-939c4894bc24'
        b.os.makedirs(b.os.path.join(home, '.claude-x', 'projects', 'p'))
        open(b.os.path.join(home, '.claude-x', 'projects', 'p', sid + '.jsonl'), 'w').close()
        harness = b.os.path.join(self.tmp.name, 'harness')
        b.os.makedirs(b.os.path.join(harness, 'state'))
        with open(b.os.path.join(harness, 'state', 'session'), 'w') as f:
            f.write(sid + '\n')
        calls = []
        def fake_tmux(*args):
            calls.append(args)
            return b''
        with mock.patch.dict(b.os.environ, {'HOME': home}, clear=True), \
                mock.patch.object(b, 'HARNESS_DIR', harness), mock.patch.object(b, 'tmux', side_effect=fake_tmux), \
                mock.patch.object(b, 'tmux_has_session', return_value=False), \
                mock.patch.object(b, 'live_session_names', return_value=[]), \
                mock.patch.object(b, 'wait_pane_shell', return_value=True), \
                mock.patch.object(b, 'claude_config_dir', self.real_config_dir):
            self.assertEqual(self.real_config_dir(), b.os.path.join(home, '.claude-x'))
            self.assertTrue(b.launch_project('newp', self.tmp.name))
        new = [c for c in calls if c[0] == 'new-session'][0]
        self.assertIn('CLAUDE_CONFIG_DIR=' + b.os.path.join(home, '.claude-x'), new)

    def project(self, name, harness=True, hx=True):
        root = os.path.join(self.tmp.name, name)
        os.makedirs(root)
        if harness:
            os.makedirs(os.path.join(root, '.claude', 'harness'))
            Path(root, '.claude', 'harness', 'config.json').write_text('{}')
        if hx:
            Path(root, 'hx').write_text('#!/bin/sh\n')
            os.chmod(os.path.join(root, 'hx'), 0o755)
        return root

    def write_record(self, entries):
        os.makedirs(os.path.dirname(self.record), exist_ok=True)
        Path(self.record).write_text(json.dumps(entries))

    def inventory(self, fake, projects):
        with mock.patch.object(b, 'tmux', fake), \
                mock.patch.object(b, 'session_project', side_effect=lambda n, fallback=True: projects.get(n, self.tmp.name if fallback else None)):
            return b.inventory()

    def read_record(self):
        return json.loads(Path(self.record).read_text())

    def test_record_written_on_change(self):
        one = self.project('one')
        two = self.project('two')
        fake = FakeTmux(['alpha'])
        with mock.patch.object(b.os, 'replace', wraps=os.replace) as replace:
            rows = self.inventory(fake, {'alpha': one})
            self.assertEqual([r['name'] for r in rows], ['alpha'])
            self.assertEqual(self.read_record(), [{'name': 'alpha', 'project': one}])
            self.assertEqual(replace.call_count, 1)
            self.inventory(fake, {'alpha': one})
            self.assertEqual(replace.call_count, 1)
            # A fresh process reads the file lazily and still does not rewrite an identical record.
            b._last_recorded_sessions = None
            self.inventory(fake, {'alpha': one})
            self.assertEqual(replace.call_count, 1)
            fake.sessions.append('beta')
            self.inventory(fake, {'alpha': one, 'beta': two})
            self.assertEqual(replace.call_count, 2)
        self.assertEqual(self.read_record(), [{'name': 'alpha', 'project': one}, {'name': 'beta', 'project': two}])

    def test_record_skips_non_harness_projects(self):
        one = self.project('one')
        plain = self.project('plain', harness=False)
        fake = FakeTmux(['alpha', 'plain'])
        self.inventory(fake, {'alpha': one, 'plain': plain})
        self.assertEqual(self.read_record(), [{'name': 'alpha', 'project': one}])
        os.remove(self.record)
        b._last_recorded_sessions = None
        self.inventory(FakeTmux(['plain']), {'plain': plain})
        self.assertFalse(os.path.exists(self.record))

    def test_empty_inventory_keeps_record(self):
        one = self.project('one')
        self.write_record([{'name': 'alpha', 'project': one}])
        before = Path(self.record).read_bytes()
        self.assertEqual(self.inventory(FakeTmux([]), {}), [])
        self.assertEqual(Path(self.record).read_bytes(), before)

        def failing(*args):
            raise ValueError('tmux command failed: list-sessions')
        self.assertEqual(self.inventory(failing, {}), [])
        self.assertEqual(Path(self.record).read_bytes(), before)
        b.record_open_sessions([])
        self.assertEqual(Path(self.record).read_bytes(), before)

    def test_record_failure_never_raises(self):
        one = self.project('one')
        with mock.patch.object(b, 'tmux', FakeTmux(['alpha'])), \
                mock.patch.object(b, 'session_project', return_value=one), \
                mock.patch.object(b.os, 'replace', side_effect=OSError('disk full')):
            self.assertEqual(len(b.inventory()), 1)
        self.assertFalse(os.path.exists(self.record))
        self.assertEqual(os.listdir(os.path.dirname(self.record)), [])

    def test_restore_creates_only_missing_sessions(self):
        live = self.project('live')
        gone = self.project('gone')
        self.write_record([{'name': 'live', 'project': live}, {'name': 'gone', 'project': gone}])
        fake = FakeTmux(['live'])
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['gone'])
        self.assertEqual(fake.named('new-session'), [('new-session', '-d', '-s', 'gone', '-c', gone)])
        self.assertEqual(fake.named('send-keys'), [('send-keys', '-t', '=gone:', './hx start', 'Enter')])

    def test_restore_skips_duplicate_project_and_missing_hx(self):
        shared = self.project('shared')
        nohx = self.project('nohx', hx=False)
        plainhx = self.project('plainhx', hx=False)
        Path(plainhx, 'hx').write_text('x')
        os.chmod(os.path.join(plainhx, 'hx'), 0o644)
        self.write_record([{'name': 'a', 'project': shared}, {'name': 'b', 'project': shared},
                           {'name': 'c', 'project': nohx}, {'name': 'd', 'project': plainhx},
                           {'bad': 1}, 'junk'])
        fake = FakeTmux()
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['a'])
        self.assertEqual(fake.named('new-session'), [('new-session', '-d', '-s', 'a', '-c', shared)])
        self.assertEqual(len(fake.named('send-keys')), 1)

    def test_restore_skips_project_live_under_another_name_and_drops_stale_entries(self):
        # bug 1.0.82: record {test: DemoGame} while 'hg' ran DemoGame made a second claude on one transcript
        game = self.project('game')
        other = self.project('other')
        self.write_record([{'name': 'test', 'project': game}, {'name': 'gone', 'project': other}])
        fake = FakeTmux(['hg'], paths={'hg': game})
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            fake.paths['gone'] = other
            self.assertEqual(b.restore_open_sessions(), ['gone'])
        self.assertEqual([c[3] for c in fake.named('new-session')], ['gone'])
        self.assertEqual(self.read_record(), [{'name': 'gone', 'project': other}, {'name': 'hg', 'project': game}])

    def test_restore_flag_off_skips(self):
        gone = self.project('gone')
        self.write_record([{'name': 'gone', 'project': gone}])
        fake = FakeTmux()
        with mock.patch.object(b, 'tmux', fake), \
                mock.patch.object(b, 'console_config', return_value={'restore_sessions': False}):
            self.assertEqual(b.restore_open_sessions(), [])
        self.assertEqual(fake.named('new-session'), [])
        self.assertEqual(fake.named('send-keys'), [])
        self.assertTrue(b.restore_sessions_enabled({}))
        self.assertTrue(b.restore_sessions_enabled(None))
        self.assertTrue(b.restore_sessions_enabled({'console': {}}))
        self.assertTrue(b.restore_sessions_enabled({'console': {'restore_sessions': True}}))
        self.assertFalse(b.restore_sessions_enabled({'console': {'restore_sessions': False}}))

    def test_restore_failure_does_not_stop_others(self):
        first = self.project('first')
        second = self.project('second')
        self.write_record([{'name': 'first', 'project': first}, {'name': 'second', 'project': second}])
        fake = FakeTmux(fail_new=['first'])
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['second'])
        self.assertEqual([c[3] for c in fake.named('new-session')], ['first', 'second'])
        self.assertEqual(fake.named('send-keys'), [('send-keys', '-t', '=second:', './hx start', 'Enter')])

    def test_restore_no_keys_when_shell_not_ready(self):
        gone = self.project('gone')
        self.write_record([{'name': 'gone', 'project': gone}])
        fake = FakeTmux()
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}), \
                mock.patch.object(b, 'wait_pane_shell', return_value=False):
            self.assertEqual(b.restore_open_sessions(), [])
        self.assertEqual(len(fake.named('new-session')), 1)
        self.assertEqual(fake.named('send-keys'), [])

    def test_restore_missing_or_invalid_record(self):
        fake = FakeTmux()
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), [])
            self.write_record({'not': 'a list'})
            self.assertEqual(b.restore_open_sessions(), [])
        self.assertEqual(fake.calls, [])

    def test_wait_pane_shell_polls_until_shell_or_timeout(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
        answers = [b'node\n', b'claude\n', b'zsh\n']
        fake = mock.Mock(side_effect=lambda *a: answers.pop(0) if answers else b'node\n')
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'restore_sleep', sleep), \
                mock.patch.object(b, 'restore_clock', lambda: now[0]):
            self.assertTrue(b.wait_pane_shell('s'))
            self.assertEqual(fake.call_count, 3)
            self.assertEqual(fake.call_args[0], ('display-message', '-p', '-t', '=s:', '#{pane_current_command}'))
            self.assertFalse(b.wait_pane_shell('s', timeout=1.0, interval=0.25))
            self.assertGreaterEqual(now[0], 1.0)

    def test_tmux_has_session(self):
        with mock.patch.object(b, 'tmux', FakeTmux(['here'])):
            self.assertTrue(b.tmux_has_session('here'))
            self.assertFalse(b.tmux_has_session('gone'))
        with mock.patch.object(b, 'tmux', side_effect=b.TmuxGone('no server')):
            self.assertFalse(b.tmux_has_session('here'))
        with mock.patch.object(b, 'tmux', side_effect=subprocess.TimeoutExpired('tmux', 5)):
            self.assertFalse(b.tmux_has_session('here'))

    def test_restore_uses_exact_tmux_targets(self):
        gone = self.project('gone')
        self.write_record([{'name': 'gone', 'project': gone}])
        fake = FakeTmux(['gone-2'])
        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['gone'])
        self.assertIn(('has-session', '-t', '=gone'), fake.calls)
        self.assertEqual(fake.named('new-session'), [('new-session', '-d', '-s', 'gone', '-c', gone)])
        targeted = [c for c in fake.named('display-message') + fake.named('send-keys') if '-t' in c]
        self.assertTrue(any(c[0] == 'display-message' for c in targeted))
        self.assertTrue(any(c[0] == 'send-keys' for c in targeted))
        for call in targeted:
            target = call[call.index('-t') + 1]
            self.assertNotEqual(target, 'gone')
            self.assertTrue(target in ('=gone:', '=gone-2:') or target.startswith('%'), call)

    def test_restore_runs_in_daemon_thread_not_blocking_start(self):
        gone = self.project('gone')
        self.write_record([{'name': 'gone', 'project': gone}])
        fake = FakeTmux()
        entered = threading.Event()
        release = threading.Event()
        wait_calls = []

        def blocking_wait(name, *args, **kwargs):
            wait_calls.append(name)
            entered.set()
            release.wait(timeout=5.0)
            return True

        with mock.patch.object(b, 'tmux', fake), mock.patch.object(b, 'console_config', return_value={}), \
                mock.patch.object(b, 'wait_pane_shell', blocking_wait), \
                mock.patch.object(b, '_restore_thread', None):
            start = time.monotonic()
            thread = b.start_restore_thread()
            elapsed = time.monotonic() - start
            try:
                self.assertLess(elapsed, 1.0)
                self.assertIsInstance(thread, threading.Thread)
                self.assertTrue(thread.daemon)
                self.assertTrue(entered.wait(timeout=2.0))
                second = b.start_restore_thread()
                self.assertIs(second, thread)
            finally:
                release.set()
                thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(wait_calls, ['gone'])
        self.assertEqual(len(fake.named('new-session')), 1)

    def test_restore_handled_only_after_success(self):
        proj = self.project('proj')
        self.write_record([{'name': 'live', 'project': proj}, {'name': 'missing', 'project': proj}])
        fake_mixed = FakeTmux(['live'], pid=2101)
        with mock.patch.object(b, 'tmux', fake_mixed), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['missing'])
        self.assertEqual(fake_mixed.named('new-session'), [('new-session', '-d', '-s', 'missing', '-c', proj)])

        self.write_record([{'name': 'miss1', 'project': proj}, {'name': 'miss2', 'project': proj}])
        fake_missing = FakeTmux([], pid=2102)
        with mock.patch.object(b, 'tmux', fake_missing), mock.patch.object(b, 'console_config', return_value={}):
            self.assertEqual(b.restore_open_sessions(), ['miss1'])
        self.assertEqual(fake_missing.named('new-session'), [('new-session', '-d', '-s', 'miss1', '-c', proj)])

    def test_record_open_sessions_skips_unknown_project(self):
        fallback_proj = self.project('fallback')
        known = self.project('known')
        foreign = self.project('foreign', harness=False, hx=False)
        fake = FakeTmux(['known', 'foreign'], paths={'known': known, 'foreign': foreign})
        with mock.patch.object(b, 'PROJECT', fallback_proj), mock.patch.object(b, 'tmux', fake):
            self.assertEqual(b.session_project('foreign'), fallback_proj)
            self.assertIsNone(b.session_project('foreign', fallback=False))
            b.record_open_sessions(['foreign'])
            self.assertFalse(os.path.exists(self.record))
            b.record_open_sessions(['known', 'foreign'])
        entries = self.read_record()
        self.assertEqual(entries, [{'name': 'known', 'project': known}])
        self.assertFalse(any(e['project'] == fallback_proj for e in entries))

    def test_session_status_ignores_record_from_other_boot(self):
        proj = self.project('statusproj')
        sessions_dir = os.path.join(proj, '.claude', 'harness', 'state', 'sessions')
        os.makedirs(sessions_dir, exist_ok=True)
        now = int(time.time())

        def write_status(name, **fields):
            rec = dict(v=1, session_id=name, pane='%1', tmux_socket='/fake/sock',
                       tokens=1234, zone='ok', model='claude-opus', busy='idle', time=now)
            rec.update(fields)
            Path(sessions_dir, name + '.json').write_text(json.dumps(rec))

        boot_file = os.path.join(self.tmp.name, 'boot_id')
        Path(boot_file).write_text('A\n')
        with mock.patch.object(b, 'BOOT_ID_PATH', boot_file):
            self.assertEqual(b.current_boot_id(), 'A')
            write_status('other_boot', boot_id='B', tokens=2000, time=now + 10)
            write_status('no_boot', tokens=3000, time=now + 20)
            self.assertIsNone(b.session_status(proj, {'%1'}, '/fake/sock'))
            write_status('same_boot', boot_id='A', tokens=4000, time=now)
            status = b.session_status(proj, {'%1'}, '/fake/sock')
            self.assertIsNotNone(status)
            self.assertEqual(status['tokens'], 4000)

        os.remove(os.path.join(sessions_dir, 'same_boot.json'))
        with mock.patch.object(b, 'BOOT_ID_PATH', os.path.join(self.tmp.name, 'missing_boot_id')):
            self.assertIsNone(b.current_boot_id())
            status = b.session_status(proj, {'%1'}, '/fake/sock')
            self.assertIsNotNone(status)
            self.assertEqual(status['tokens'], 3000)

    def test_restore_once_per_tmux_server(self):
        gone = self.project('gone')
        self.write_record([{'name': 'gone', 'project': gone}])
        server1 = FakeTmux([], pid=4100)
        with mock.patch.object(b, 'tmux', server1), mock.patch.object(b, 'console_config', return_value={}):
            self.assertTrue(b.restore_needed())
            self.assertEqual(b.restore_open_sessions(), ['gone'])
            self.assertEqual(len(server1.named('new-session')), 1)
            self.assertFalse(b.restore_needed())
            server1.sessions.clear()
            self.assertEqual(b.restore_open_sessions(), [])
            self.assertEqual(len(server1.named('new-session')), 1)

        server2 = FakeTmux([], pid=4200)
        with mock.patch.object(b, 'tmux', server2), mock.patch.object(b, 'console_config', return_value={}):
            self.assertTrue(b.restore_needed())
            self.assertEqual(b.restore_open_sessions(), ['gone'])
            self.assertEqual(len(server2.named('new-session')), 1)
            self.assertFalse(b.restore_needed())


class AttentionParseTests(unittest.TestCase):
    def test_flag_on_a_feed_or_shell_pane_is_not_an_alert(self):
        # bug 1.0.75: a project's worker feed tab (python3 agent_watch.py) carried @needs_input; no alert for it
        lines = ('$1 %1 waiting 100 claude\n$1 %9 waiting 50 python3\n$2 %4 waiting 60 bash\n'
                 '$3 %5 permission 70 node\n$4 %6  claude\n$5 %7 waiting 80\n')
        self.assertEqual(b.attention_parse(lines), {'$1': ('waiting', 100.0), '$3': ('permission', 70.0),
                                                    '$5': ('waiting', 80.0)})


class OllamaWarmTests(unittest.TestCase):
    def test_warm_posts_model_and_keep_alive_without_prompt(self):
        seen = {}

        class Resp:
            def close(self):
                pass

        def fake(request, timeout):
            seen.update(url=request.full_url, body=json.loads(request.data), timeout=timeout)
            return Resp()
        with mock.patch.object(b.urllib.request, 'urlopen', fake):
            b.ollama_warm()
        self.assertEqual(seen['url'], 'http://127.0.0.1:11434/api/generate')
        self.assertEqual(seen['body'], dict(model=b.OLLAMA_MODEL, keep_alive=b.OLLAMA_KEEP_ALIVE, options=b.OLLAMA_OPTIONS))
        self.assertGreaterEqual(seen['timeout'], 300)

    def test_warm_ignores_errors(self):
        def boom(request, timeout):
            raise OSError('connection refused')
        with mock.patch.object(b.urllib.request, 'urlopen', boom):
            b.ollama_warm()

    def test_keep_alive_matches_brain(self):
        brain = (Path(__file__).resolve().parents[2] / 'templates/console/voice/brain.py').read_text()
        self.assertIn('KEEP_ALIVE = "%s"' % b.OLLAMA_KEEP_ALIVE, brain)
        self.assertIn('MODEL = "%s"' % b.OLLAMA_MODEL, brain)
        self.assertIn('OPTIONS = {"num_gpu": 0}', brain)
        self.assertEqual(b.OLLAMA_OPTIONS, {'num_gpu': 0})


class ScoutTests(unittest.TestCase):
    class StubScout:
        state_dir = 'code_scout'

        def __init__(self, root):
            self.directory = os.path.join(root, '.claude', 'harness', 'state', self.state_dir)
            self.items = {}
            self.revision = 1
            self.steps = 0
            self.stops = 0
            self.rows = []

        def log_event(self, kind, detail='', id=None, **extra):
            self.rows.append(dict(kind=kind, detail=detail, id=id, **extra))

        def read_activity(self, limit=200):
            return list(reversed(self.rows))[:limit]

        def stop(self, attempts=31):
            self.stops += 1
            event = getattr(self, 'stop_event', None)
            if event is not None:
                event.set()
            mode = 'consolidate' if isinstance(self, ScoutTests.StubDocScout) else 'bugfix'
            return dict(state='stopped', mode=mode, cursor=dict(path='a.py', start=3))

        def step(self):
            self.steps += 1
            return dict(state='scouting', detail='stub')

        def run_forever(self, stop_event, interval):
            while not stop_event.is_set():
                self.step()
                stop_event.wait(.005)

        def snapshot(self):
            return dict(revision=self.revision, proposals=list(self.items.values()))

        def pending_count(self):
            return sum(p['owner']['decision'] is None for p in self.items.values())

        def detail(self, proposal_id):
            return self.items.get(proposal_id)

        def decide(self, proposal_id, decision, revision):
            p = self.items[proposal_id]
            if revision < self.revision:
                raise ValueError('Revision conflict')
            if p['owner']['decision'] is not None:
                raise ValueError('Proposal is not pending')
            p['owner']['decision'] = decision
            self.revision += 1
            return self.revision

    class StubDocScout(StubScout):
        state_dir = 'code_scout_consolidate'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.roots = {name: os.path.join(self.temp.name, name) for name in ('A', 'B')}
        self.saved_workers = b._scout_workers
        b._scout_workers = {}
        self.addCleanup(self.restore_workers)
        self.module = mock.Mock(Scout=self.StubScout)
        patch = mock.patch.object(b, '_scout_module', self.module)
        patch.start()
        self.addCleanup(patch.stop)
        self.doc_module = mock.Mock(DocScout=self.StubDocScout)
        patch = mock.patch.object(b, '_doc_scout_module', self.doc_module)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(b, 'session_project', side_effect=lambda session, fallback=False: self.roots.get(session))
        patch.start()
        self.addCleanup(patch.stop)
        self.pid = 'a' * 32
        self.real_report = b.ScoutWorker.report_guard
        patch = mock.patch.object(b.ScoutWorker, 'report_guard')
        self.reporter = patch.start()
        self.addCleanup(patch.stop)
        self.real_refresh = b.ScoutWorker.refresh_ticket
        patch = mock.patch.object(b.ScoutWorker, 'refresh_ticket')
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

    def request(self, kind, session='A', **fields):
        return b.feed_reply(kind, dict(session=session, **fields))

    def seed(self, session='A', mode=None, proposal_id=None):
        fields = {} if mode is None else dict(mode=mode)
        self.request('scoutqueue', session, **fields)
        effective_mode = 'bugfix' if mode is None else mode
        worker = b._scout_workers[(os.path.realpath(self.roots[session]), effective_mode)]
        pid = proposal_id or self.pid
        worker.scout.items[pid] = dict(id=pid, owner=dict(decision=None),
                                       planner=dict(status=None, plan_path=None, error=None))
        return worker

    def test_guard_persist_dedupe_report_and_manual_actions(self):
        worker = self.seed()
        worker.guard(self.pid, 'review', 'broken')
        self.assertEqual(json.loads((Path(worker.directory) / 'guard.json').read_text())[self.pid]['state'], 'paused')
        worker.guard(self.pid, 'review', 'again')
        self.assertEqual(worker.guards[self.pid]['attempt_id'], 1)
        self.assertEqual(self.request('scoutdecision', proposal=self.pid, decision='agreed', revision=1)['error'], 'proposal paused or dismissed')
        incident = worker.guards[self.pid]['incident']
        run = mock.Mock(returncode=0, stdout='HARNESS_BUG_ID=bug-1\n', stderr='')
        with mock.patch.object(b.subprocess, 'run', return_value=run) as call:
            self.real_report(worker, self.pid)
        argv = call.call_args.args[0]
        self.assertIn('--no-wait', argv)
        self.assertEqual(argv[argv.index('--incident') + 1], incident)
        self.assertEqual(worker.guards[self.pid]['ticket']['id'], 'bug-1')
        restored = b.ScoutWorker(worker.root, self.module)
        self.assertEqual(restored.guards[self.pid]['incident'], incident)
        self.assertIn('error', self.request('scoutretryreport', proposal=self.pid))
        worker.guards[self.pid]['ticket']['status'] = 'error'
        self.assertNotIn('error', self.request('scoutretryreport', proposal=self.pid))
        self.assertEqual(worker.guards[self.pid]['ticket']['status'], 'pending')
        self.assertNotIn('error', self.request('scoutresume', proposal=self.pid))
        self.assertFalse(worker.blocked(self.pid))
        worker.guard(self.pid, 'review', 'broken again')
        self.assertEqual(worker.guards[self.pid]['attempt_id'], 2)
        self.request('scoutdismiss', proposal=self.pid)
        self.assertEqual(worker.proposal(worker.scout.detail(self.pid))['state'], 'dismissed')
        self.assertTrue(worker.blocked(self.pid))

    def test_stale_exception_and_scan_failure_guard(self):
        worker = self.seed()
        worker.scout._review_payload = mock.Mock(side_effect=ValueError('bad checker'))
        with self.assertRaisesRegex(RuntimeError, 'stale checker failed'):
            worker.stale_reason(worker.scout.detail(self.pid))
        self.assertEqual(worker.guards[self.pid]['stage'], 'stale')
        worker.scout.items[self.pid]['step_failure'] = dict(error='review runner broke')
        worker.guards.clear()
        worker.scout.step()
        self.assertTrue(worker.blocked(self.pid))

    def merge_fixture(self):
        worker = self.prepare_apply()
        def git(*args):
            return b.subprocess.run(['git', *args], cwd=worker.root, capture_output=True, text=True, check=True)
        git('init')
        git('config', 'user.email', 'test@example.test')
        git('config', 'user.name', 'Test')
        target = Path(worker.root) / 'example.txt'
        target.write_text('before\n')
        git('add', 'example.txt')
        git('commit', '--allow-empty', '-m', 'initial')
        target.write_text('after\n')
        patch = Path(worker.directory) / 'change.patch'
        patch.write_text(git('diff').stdout)
        target.write_text('before\n')
        worker.apply[self.pid] = dict(status='ready', patch=str(patch))
        return worker, target, git

    def test_overlap_refuses_without_apply_commit_or_guard(self):
        worker, target, git = self.merge_fixture()
        before = git('rev-parse', 'HEAD').stdout
        target.write_text('my WIP\n')
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(target.read_text(), 'my WIP\n')
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        self.assertTrue(worker.apply[self.pid]['merge_refusal'].startswith(
            'Merge refused: the patch conflicts with uncommitted changes in example.txt.'))
        self.assertFalse(worker.blocked(self.pid))

    def test_commit_hook_failure_leaves_change_then_resume_commits_once(self):
        worker, target, git = self.merge_fixture()
        hook = Path(worker.root) / '.git/hooks/pre-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        before = git('rev-parse', 'HEAD').stdout
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.guards[self.pid]['stage'], 'commit')
        self.assertIn('left uncommitted', worker.guards[self.pid]['reason'])
        self.assertEqual(target.read_text(), 'after\n')
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        self.assertIn('example.txt', git('diff', '--name-only').stdout)
        hook.unlink()
        self.request('scoutresume', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'applied')
        self.assertEqual(git('rev-list', '--count', 'HEAD').stdout.strip(), '2')
        self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), worker.apply[self.pid]['commit_sha'])
        message = git('log', '-1', '--format=%B').stdout
        for text in ('Proposer:', 'Proposal: ' + self.pid, 'Mode: bugfix', 'Tokens:', 'Plan:'):
            self.assertIn(text, message)

    def test_merge_apply_and_verification_breakage_guard(self):
        for broken_command in ('apply', 'verify'):
            worker, target, git = self.merge_fixture()
            worker.guards.clear()
            original = b.subprocess.run
            def run(argv, **kw):
                is_apply = argv[0] == 'git' and 'apply' in argv
                if is_apply and '--numstat' not in argv:
                    if broken_command == 'apply' and '--check' not in argv:
                        return mock.Mock(returncode=1, stdout='', stderr='apply broke after check')
                    if broken_command == 'verify' and '--reverse' in argv:
                        return mock.Mock(returncode=1, stdout='', stderr='verification mismatch')
                return original(argv, **kw)
            with mock.patch.object(b.subprocess, 'run', side_effect=run):
                self.request('scoutmerge', proposal=self.pid)
            self.assertTrue(worker.blocked(self.pid))
            self.assertEqual(worker.guards[self.pid]['stage'], 'merge')
            # Reset fixture repository for the next case.
            target.write_text('before\n')

    def test_discard_persistence_failure_guard(self):
        worker = self.seed()
        worker.apply[self.pid] = dict(status='ready')
        with mock.patch.object(worker, 'save_apply', side_effect=OSError('disk full')):
            self.request('scoutdiscard', proposal=self.pid)
        self.assertEqual(worker.guards[self.pid]['stage'], 'discard')
        self.request('scoutresume', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'discarded')

    def test_apply_broken_and_normal_reports(self):
        cases = [(7, {'status': 'harness_bug'}, 'diff', True),
                 (0, None, 'diff', True), (0, [], 'diff', True),
                 (0, {'status': 'done'}, '', True),
                 (1, {'status': 'crashed', 'error': 'runner broke'}, 'diff', True),
                 (1, {'status': 'judge_rejected'}, '', False),
                 (1, {'status': 'test_failed'}, '', False),
                 (4, None, '', False)]
        for code, data, diff, broken in cases:
            worker = self.prepare_apply()
            worker.guards.clear()
            worker.apply.clear()
            patch = Path(worker.directory) / 'diff.patch'
            patch.write_text(diff)
            report = Path(worker.directory) / 'report.json'
            report.write_text(json.dumps(data))
            output = 'report: ' + str(report) + '\npatch: ' + str(patch)
            with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False)), mock.patch.object(b.subprocess, 'run', return_value=mock.Mock(returncode=code, stdout=output, stderr='')):
                self.request('scoutapply', proposal=self.pid)
                worker.apply_thread.join(2)
            self.assertEqual(worker.blocked(self.pid), broken, (code, data))
            if broken:
                self.assertEqual(worker.guards[self.pid]['stage'], 'apply')

    def test_status_reconciles_pending_without_refiling_or_auto_resume(self):
        worker = self.seed()
        worker.guard(self.pid, 'review', 'broken')
        with mock.patch.object(b.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='bug-1  closed\nHARNESS_BUG_ID=bug-1\n', stderr='')):
            self.real_refresh(worker, self.pid)
        self.assertEqual(worker.guards[self.pid]['ticket']['state'], 'closed')
        self.assertTrue(worker.blocked(self.pid))
        self.assertEqual(worker.guards[self.pid]['ticket']['status'], 'filed')

    def test_scan_pause_blocks_until_manual_resume(self):
        worker = self.seed()
        worker.guard('scan', 'scout', 'scan runner broke')
        self.assertEqual(worker.scout.step()['state'], 'paused')
        snapshot = self.request('scoutqueue')
        self.assertEqual(snapshot['scan_paused']['stage'], 'scout')
        self.assertNotIn('error', self.request('scoutresume', proposal='scan'))
        self.assertFalse(worker.blocked('scan'))
        self.assertNotEqual(worker.scout.step()['state'], 'paused')

    def test_apply_late_result_ignored_after_dismiss(self):
        worker = self.prepare_apply()
        entered, release = threading.Event(), threading.Event()
        def run(argv, **kw):
            entered.set()
            release.wait(2)
            return mock.Mock(returncode=7, stdout='', stderr='late runner error')
        with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False)), mock.patch.object(b.subprocess, 'run', side_effect=run):
            self.request('scoutapply', proposal=self.pid)
            self.assertTrue(entered.wait(1))
            worker.guard(self.pid, 'apply', 'owner paused')
            self.request('scoutdismiss', proposal=self.pid)
            release.set()
            worker.apply_thread.join(2)
        self.assertEqual(worker.guards[self.pid]['state'], 'dismissed')
        self.assertEqual(worker.guards[self.pid]['attempt_id'], 1)
        self.assertNotEqual(worker.apply[self.pid].get('reason'), 'late runner error')

    def test_planner_harness_failure_pauses_only_broken_proposal(self):
        worker = self.seed()
        other = 'b' * 32
        self.seed(proposal_id=other)
        launcher = mock.Mock(launch=mock.Mock(side_effect=[
            dict(status='failed', error='broken planner', failure_kind='harness_bug'),
            dict(status='refused', error='spend refused', failure_kind='refused')]))
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher), mock.patch.object(worker, 'start_planner'):
            self.agree()
            self.agree(other, revision=2)
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            worker._run_planner()
        self.assertTrue(worker.blocked(self.pid))
        self.assertFalse(worker.blocked(other))
        self.assertEqual(worker.planner[other]['status'], 'refused')
        self.assertEqual(launcher.launch.call_count, 2)

    def test_report_error_and_restart_lookup_dedupe(self):
        worker = self.seed()
        worker.guard(self.pid, 'review', 'broken')
        with mock.patch.object(b.subprocess, 'run', side_effect=subprocess.TimeoutExpired('hx', 60)):
            self.real_report(worker, self.pid)
        self.assertEqual(worker.guards[self.pid]['ticket']['status'], 'error')
        worker.guards[self.pid]['ticket']['status'] = 'pending'
        worker.save_guards()
        restored = b.ScoutWorker(worker.root, self.module)
        with mock.patch.object(b.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='bug-1  open\nHARNESS_BUG_ID=bug-1\n', stderr='')) as run:
            self.real_refresh(restored, self.pid)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(restored.guards[self.pid]['ticket']['status'], 'filed')
        self.assertTrue(restored.blocked(self.pid))

    def test_report_in_harness_repo_and_stdout_refusal(self):
        worker = self.seed()
        worker.guard(self.pid, 'review', 'broken')
        home = mock.Mock(returncode=1, stdout='this is the harness repo: fix it here\n', stderr='harness-bug: tested: not run\n')
        with mock.patch.object(b.subprocess, 'run', return_value=home):
            self.real_report(worker, self.pid)
        ticket = worker.guards[self.pid]['ticket']
        self.assertIsNone(ticket['error'])
        self.assertIn('harness repo', ticket['status'])
        worker.guards[self.pid]['ticket'] = dict(status='pending', id=None, error=None)
        refused = mock.Mock(returncode=1, stdout='harness-bug: harness repo not found\n', stderr='harness-bug: tested: not run\n')
        with mock.patch.object(b.subprocess, 'run', return_value=refused):
            self.real_report(worker, self.pid)
        self.assertIn('harness repo not found', worker.guards[self.pid]['ticket']['error'])

    def test_stale_scan_guard_dropped_when_failure_cleared(self):
        worker = self.seed()
        worker.guard('scan', 'scout', 'Step failed (URLError)')
        self.assertTrue(worker.blocked('scan'))
        worker._reconcile_failures = True
        worker.flush_log()
        self.assertFalse(worker.blocked('scan'))

    def test_planner_late_success_ignored_after_dismiss(self):
        worker = self.seed()
        entered, release = threading.Event(), threading.Event()
        def launch(*args, **kw):
            entered.set()
            release.wait(2)
            return dict(status='done', plan_path='late.json', usage=dict(input=17))
        with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(launch=launch)):
            self.agree()
            self.assertTrue(entered.wait(1))
            worker.guard(self.pid, 'planner', 'paused while running')
            self.request('scoutdismiss', proposal=self.pid)
            release.set()
            self.wait_planner(worker)
        self.assertEqual(worker.guards[self.pid]['state'], 'dismissed')
        self.assertNotEqual(worker.planner[self.pid]['status'], 'done')
        self.assertEqual(worker.planner[self.pid]['usage']['input'], 17)

    def test_rename_checks_source_wip_and_commits_both_paths(self):
        worker, target, git = self.merge_fixture()
        Path(worker.apply[self.pid]['patch']).write_text(
            'diff --git a/example.txt b/moved.txt\nsimilarity index 100%\nrename from example.txt\nrename to moved.txt\n')
        target.write_text('source WIP\n')
        git('add', 'example.txt')
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['merge_refusal'],
            'Merge refused: uncommitted changes in example.txt (staged or untracked). Commit them or Discard this proposal.')
        self.assertFalse(worker.blocked(self.pid))
        git('reset', '-q')
        target.write_text('before\n')
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'applied')
        self.assertFalse(target.exists())
        self.assertEqual((target.parent / 'moved.txt').read_text(), 'before\n')
        self.assertEqual(git('rev-list', '--count', 'HEAD').stdout.strip(), '2')

    def dirty_fixture(self, names=('example.txt',)):
        """Merge fixture whose files have 20 lines; the patch rewrites line 1 of each, so line 20 is another hunk."""
        worker, target, git = self.merge_fixture()
        root = Path(worker.root)
        lines = ['line%d\n' % number for number in range(1, 21)]
        for name in names:
            (root / name).write_text(''.join(lines))
        git('add', *names)
        git('commit', '-m', 'base')
        for name in names:
            (root / name).write_text(''.join(['patched1\n'] + lines[1:]))
        patch = Path(worker.directory) / 'dirty.patch'
        patch.write_text(git('diff').stdout)
        git('checkout', '--', *names)
        worker.apply[self.pid] = dict(status='ready', patch=str(patch))
        return worker, root, git, lines

    def test_merge_dirty_other_hunk_commits_patch_only(self):
        worker, root, git, lines = self.dirty_fixture()
        target = root / 'example.txt'
        before = git('rev-parse', 'HEAD').stdout.strip()
        target.write_text(''.join(lines[:-1] + ['owner edit\n']))
        self.request('scoutmerge', proposal=self.pid)
        entry = worker.apply[self.pid]
        self.assertNotIn('merge_refusal', entry)
        self.assertEqual(entry['status'], 'applied')
        self.assertNotIn('merge_dirty', entry)
        self.assertEqual(git('rev-parse', 'HEAD~1').stdout.strip(), before)
        committed = git('diff', 'HEAD~1', 'HEAD').stdout
        self.assertIn('+patched1', committed)
        self.assertNotIn('owner edit', committed)
        remaining = git('diff', 'HEAD', '--', 'example.txt').stdout
        self.assertIn('+owner edit', remaining)
        self.assertNotIn('patched1', remaining)
        self.assertEqual(git('diff', '--cached', '--quiet').returncode, 0)
        text = target.read_text()
        self.assertTrue(text.startswith('patched1\n') and text.endswith('owner edit\n'))
        self.assertIn('Proposal: ' + self.pid, git('log', '-1', '--format=%B').stdout)

    def test_merge_dirty_conflict_refused(self):
        worker, root, git, lines = self.dirty_fixture()
        target = root / 'example.txt'
        before = git('rev-parse', 'HEAD').stdout
        target.write_text(''.join(['owner line1\n'] + lines[1:]))
        self.request('scoutmerge', proposal=self.pid)
        refusal = worker.apply[self.pid]['merge_refusal']
        self.assertTrue(refusal.startswith('Merge refused: the patch conflicts with uncommitted changes in example.txt.'), refusal)
        self.assertIn('Commit them or Discard', refusal)
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        self.assertEqual(target.read_text(), ''.join(['owner line1\n'] + lines[1:]))
        self.assertFalse(worker.blocked(self.pid))

    def test_merge_dirty_staged_refused(self):
        worker, root, git, lines = self.dirty_fixture()
        target = root / 'example.txt'
        before = git('rev-parse', 'HEAD').stdout
        target.write_text(''.join(lines[:-1] + ['owner edit\n']))
        git('add', 'example.txt')
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['merge_refusal'],
            'Merge refused: uncommitted changes in example.txt (staged or untracked). Commit them or Discard this proposal.')
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        self.assertEqual(worker.apply[self.pid]['status'], 'ready')

    def test_merge_two_files_one_dirty_lists_only_dirty(self):
        worker, root, git, lines = self.dirty_fixture(('example.txt', 'other.txt'))
        target = root / 'example.txt'
        before = git('rev-parse', 'HEAD').stdout
        target.write_text(''.join(['owner line1\n'] + lines[1:]))
        self.request('scoutmerge', proposal=self.pid)
        refusal = worker.apply[self.pid]['merge_refusal']
        self.assertIn('uncommitted changes in example.txt.', refusal)
        self.assertNotIn('other.txt', refusal)
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        target.write_text(''.join(lines[:-1] + ['owner edit\n']))
        seen = []
        original = worker.commit_patch
        def spy(ident, current, entry, paths, run_git):
            seen.append(list(entry.get('merge_dirty') or []))
            return original(ident, current, entry, paths, run_git)
        with mock.patch.object(worker, 'commit_patch', side_effect=spy):
            self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(seen, [['example.txt']])
        entry = worker.apply[self.pid]
        self.assertEqual(entry['status'], 'applied')
        self.assertNotIn('merge_refusal', entry)
        self.assertNotIn('merge_dirty', entry)
        self.assertEqual(sorted(git('show', '--name-only', '--format=', 'HEAD').stdout.split()), ['example.txt', 'other.txt'])
        self.assertEqual(git('diff', 'HEAD~1', 'HEAD').stdout.count('+patched1'), 2)
        self.assertEqual(git('diff', 'HEAD', '--name-only').stdout.split(), ['example.txt'])
        self.assertIn('+owner edit', git('diff', 'HEAD', '--', 'example.txt').stdout)

    def dirty_patch_with(self, worker, root, git, lines, extra, names):
        """Patch = line 1 of example.txt rewritten plus extra(root) (a new file or a rename); the tree is reset after."""
        (root / 'example.txt').write_text(''.join(['patched1\n'] + lines[1:]))
        extra(root)
        git('add', '-A', '--', 'example.txt', *names)
        patch = Path(worker.directory) / 'dirty-extra.patch'
        patch.write_text(git('diff', '-M', '--cached', 'HEAD').stdout)
        git('reset', '-q', '--hard')
        worker.apply[self.pid] = dict(status='ready', patch=str(patch))
        (root / 'example.txt').write_text(''.join(lines[:-1] + ['owner edit\n']))

    def assert_dirty_merge_clean(self, worker, git, before):
        entry = worker.apply[self.pid]
        self.assertEqual(entry['status'], 'applied', entry)
        self.assertEqual(entry['reason'], '')
        self.assertEqual(entry['commit_sha'], git('rev-parse', 'HEAD').stdout.strip())
        self.assertEqual(git('rev-parse', 'HEAD~1').stdout.strip(), before)
        self.assertNotIn('owner edit', git('diff', 'HEAD~1', 'HEAD').stdout)
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no').stdout, ' M example.txt\n')

    def test_merge_dirty_with_new_file(self):
        worker, root, git, lines = self.dirty_fixture()
        before = git('rev-parse', 'HEAD').stdout.strip()
        self.dirty_patch_with(worker, root, git, lines, lambda r: (r / 'added.txt').write_text('new\n'), ['added.txt'])
        self.request('scoutmerge', proposal=self.pid)
        self.assert_dirty_merge_clean(worker, git, before)
        self.assertEqual(git('show', 'HEAD:added.txt').stdout, 'new\n')
        self.assertEqual((root / 'added.txt').read_text(), 'new\n')

    def test_merge_dirty_with_rename(self):
        worker, root, git, lines = self.dirty_fixture(('example.txt', 'other.txt'))
        before = git('rev-parse', 'HEAD').stdout.strip()
        self.dirty_patch_with(worker, root, git, lines, lambda r: (r / 'other.txt').rename(r / 'renamed.txt'), ['other.txt', 'renamed.txt'])
        self.request('scoutmerge', proposal=self.pid)
        self.assert_dirty_merge_clean(worker, git, before)
        self.assertEqual(sorted(git('ls-tree', '--name-only', 'HEAD').stdout.split()),
                         sorted(set(git('ls-tree', '--name-only', 'HEAD~1').stdout.split()) - {'other.txt'} | {'renamed.txt'}))
        self.assertFalse((root / 'other.txt').exists())
        self.assertTrue((root / 'renamed.txt').exists())

    def dirty_hook(self, root, git, body):
        hooks = root / git('rev-parse', '--git-path', 'hooks').stdout.strip()
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\n' + body + '\n')
        hook.chmod(0o755)

    def test_merge_dirty_runs_commit_hooks(self):
        worker, root, git, lines = self.dirty_fixture()
        marker = Path(worker.directory) / 'hook-ran'
        self.dirty_hook(root, git, 'echo ran > "%s"' % marker)
        (root / 'example.txt').write_text(''.join(lines[:-1] + ['owner edit\n']))
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'applied')
        self.assertTrue(marker.exists())

    def test_merge_dirty_failing_hook_blocks_commit(self):
        worker, root, git, lines = self.dirty_fixture()
        self.dirty_hook(root, git, 'exit 1')
        before = git('rev-parse', 'HEAD').stdout
        (root / 'example.txt').write_text(''.join(lines[:-1] + ['owner edit\n']))
        self.request('scoutmerge', proposal=self.pid)
        entry = worker.apply[self.pid]
        self.assertNotEqual(entry['status'], 'applied')
        self.assertIn('merge failed', entry['reason'])
        self.assertEqual(git('rev-parse', 'HEAD').stdout, before)
        self.assertEqual(git('diff', '--cached', '--quiet').returncode, 0)
        self.assertTrue((root / 'example.txt').read_text().endswith('owner edit\n'))
        self.dirty_hook(root, git, 'exit 0')
        worker.guards.pop(self.pid, None)  # the owner clears the breakage guard before a retry
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'applied', worker.apply[self.pid])
        self.assertNotIn('owner edit', git('diff', 'HEAD~1', 'HEAD').stdout)

    def test_merge_dirty_commit_killed_after_head_moved(self):
        worker, root, git, lines = self.dirty_fixture()
        before = git('rev-parse', 'HEAD').stdout.strip()
        (root / 'example.txt').write_text(''.join(lines[:-1] + ['owner edit\n']))
        original = worker._git_temp_index
        def killed(index, *args, **kwargs):
            result = original(index, *args, **kwargs)
            if args and args[0] == 'commit':
                raise subprocess.TimeoutExpired('git commit', 600)
            return result
        with mock.patch.object(worker, '_git_temp_index', side_effect=killed):
            self.request('scoutmerge', proposal=self.pid)
        entry = worker.apply[self.pid]
        self.assertEqual(entry['status'], 'applied', entry)
        self.assertEqual(git('rev-parse', 'HEAD~1').stdout.strip(), before)
        self.assertEqual(git('diff', '--cached', '--quiet').returncode, 0)

    def test_merge_dirty_reset_failure_still_applied(self):
        worker, root, git, lines = self.dirty_fixture()
        before = git('rev-parse', 'HEAD').stdout.strip()
        (root / 'example.txt').write_text(''.join(lines[:-1] + ['owner edit\n']))
        original = worker.commit_patch
        def spy(ident, current, entry, paths, run_git):
            def failing(*args):
                if args and args[0] == 'reset':
                    raise RuntimeError('index.lock exists')
                return run_git(*args)
            return original(ident, current, entry, paths, failing)
        with mock.patch.object(worker, 'commit_patch', side_effect=spy):
            self.request('scoutmerge', proposal=self.pid)
        entry = worker.apply[self.pid]
        self.assertEqual(entry['status'], 'applied')
        self.assertTrue(entry['reason'].startswith('committed, but the index still shows the old example.txt'), entry['reason'])
        self.assertIn('index.lock exists', entry['reason'])
        self.assertEqual(entry['commit_sha'], git('rev-parse', 'HEAD').stdout.strip())
        self.assertEqual(git('rev-parse', 'HEAD~1').stdout.strip(), before)

    def test_review_end_bulk_requests(self):
        worker = self.seed()
        calls = []
        worker.scout.review_end_bulk = lambda action: calls.append(action) or 2
        self.assertEqual(self.request('scoutrereview'), dict(count=2))
        self.assertEqual(self.request('scoutcleardropped'), dict(count=2))
        self.assertEqual(calls, ['rereview', 'clear'])
        del worker.scout.review_end_bulk
        self.assertIn('error', self.request('scoutrereview'))

    def test_cross_project_and_unknown(self):
        worker = self.seed('B')
        for kind in ('scoutdetail', 'scoutplan', 'scoutdecision'):
            self.assertIn('error', self.request(kind, proposal=self.pid, decision='agreed', revision=1))
        self.assertIsNone(worker.scout.items[self.pid]['owner']['decision'])
        self.assertIn('error', self.request('scoutqueue', session='missing', path=self.roots['B']))

    def test_validation(self):
        self.seed()
        for bad in ('../escape', 'A' * 32, '', None, 42):
            self.assertIn('error', self.request('scoutdetail', proposal=bad))
        for bad in (None, '1', True, 1.0):
            self.assertIn('error', self.request('scoutdecision', proposal=self.pid, decision='agreed', revision=bad))
        self.assertIn('error', self.request('scoutdecision', proposal=self.pid, decision='accept', revision=1))

    def test_worker_start_idempotent_and_cancel(self):
        worker = self.seed()
        self.assertIsNone(worker.thread)
        self.assertEqual(self.request('scoutrun'), dict(running=True))
        thread = worker.thread
        self.assertEqual(self.request('scoutrun'), dict(running=True))
        self.assertIs(thread, worker.thread)
        deadline = time.monotonic() + 1
        # wait for the tracking wrapper to record the step, not only for the stub to count it
        while worker.last['state'] != 'scouting' and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertGreater(worker.scout.steps, 0)
        queue = self.request('scoutqueue')['worker']
        self.assertEqual(queue['last']['state'], 'scouting')
        self.assertEqual((queue['pending'], queue['target']), (1, 10))
        self.assertEqual(self.request('scoutcancel'), dict(pausing=True, stopping=True))
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.request('scoutqueue')['worker']['running'])

    def test_cancel_finishes_current_step(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        class ReviewingScout(self.StubScout):
            def step(self):
                entered.set()
                release.wait(1)
                finished.set()  # Models/unload finish inside the step before exit.
                return dict(state='reviewing', detail='reviewer unloaded')
        self.module.Scout = ReviewingScout
        worker = self.seed()
        try:
            self.request('scoutrun')
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.request('scoutpause'), dict(pausing=True, stopping=True))
            self.assertTrue(worker.thread.is_alive())
            self.assertTrue(self.request('scoutqueue')['worker']['pausing'])
        finally:
            release.set()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())
        self.assertTrue(finished.is_set())
        self.assertEqual(worker.last['state'], 'paused')
        self.assertTrue(worker.last['detail'].startswith('saved'))
        queue = self.request('scoutqueue')['worker']
        self.assertFalse(queue['running'] or queue['pausing'])

    def test_shutdown_unloads_reviewer_only_when_reviewing(self):
        worker = self.seed()
        worker.scout.unload_reviewer = mock.Mock()
        worker.scout.reviewing = False
        b.scout_shutdown()
        self.assertTrue(worker.stop_event.is_set())
        worker.scout.unload_reviewer.assert_not_called()
        worker.scout.reviewing = True
        b.scout_shutdown()
        worker.scout.unload_reviewer.assert_called_once_with(attempts=5)

    def test_realpath_registry(self):
        worker = self.seed()
        alias = os.path.join(self.temp.name, 'alias')
        os.makedirs(self.roots['A'], exist_ok=True)
        os.symlink(self.roots['A'], alias)
        self.roots['B'] = alias
        self.assertEqual(self.request('scoutdetail', session='B', proposal=self.pid)['proposal']['id'], self.pid)
        self.assertEqual(len(b._scout_workers), 1)
        # Every scout reply goes through Service.emit(); its own keys must not clash with emit's frame keys.
        for kind in ('scoutqueue', 'scoutdetail'):
            reply = self.request(kind, session='B', proposal=self.pid) if kind == 'scoutdetail' else self.request(kind, session='B')
            self.assertFalse(set(reply) & {'v', 'id', 'generation', 'session', 'pane', 'type'}, kind)
        self.assertIs(b._scout_workers[(os.path.realpath(alias), 'bugfix')], worker)
        # The proposal travels as 'proposal': a field named 'id' would overwrite the frame's request id.
        self.assertEqual(self.request('scoutdetail', session='B', id=self.pid)['error'], 'Invalid proposal id')

    def test_concurrent_decisions_queue_once(self):
        worker = self.seed()
        barrier = threading.Barrier(3)
        results = []

        def decide():
            barrier.wait()
            results.append(self.request('scoutdecision', proposal=self.pid, decision='agreed', revision=1))
        threads = [threading.Thread(target=decide) for _ in range(2)]
        with mock.patch.object(worker, 'start_planner'), mock.patch.object(worker, 'save_planner', wraps=worker.save_planner) as save:
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(1)
                self.assertFalse(thread.is_alive())
            self.assertEqual(save.call_count, 1)
        self.assertEqual(sum('error' not in r for r in results), 1)
        self.assertEqual(next(r for r in results if 'error' in r)['current']['owner']['decision'], 'agreed')
        with open(os.path.join(worker.directory, 'planner.json')) as f:
            self.assertEqual(json.load(f)[self.pid]['status'], 'queued')
        self.assertEqual(self.request('scoutdetail', proposal=self.pid)['proposal']['planner']['status'], 'queued')
        self.assertEqual(self.request('scoutqueue')['proposals'][0]['planner']['status'], 'queued')
        self.assertIn('error', self.request('scoutdecision', proposal=self.pid, decision='agreed', revision=2))

    def test_stale_revision_returns_current(self):
        self.seed()
        reply = self.request('scoutdecision', proposal=self.pid, decision='dismissed', revision=0)
        self.assertEqual(reply['error'], 'Revision conflict')
        self.assertEqual(reply['current']['id'], self.pid)
        self.assertIsNone(reply['current']['owner']['decision'])
        self.assertNotIn('error', self.request('scoutdecision', proposal=self.pid, decision='dismissed', revision=1))

    def test_scoutdecision_dismissed_calls_proposer_inbox_dismiss(self):
        worker = self.seed()
        root = os.path.realpath(self.roots['A'])
        inbox = mock.Mock()
        with mock.patch.dict(b.sys.modules, {'proposer_inbox': inbox}):
            # decide() fails: no dismiss.
            self.assertIn('error', self.request('scoutdecision', proposal=self.pid, decision='dismissed', revision=0))
            inbox.dismiss.assert_not_called()
            reply = self.request('scoutdecision', proposal=self.pid, decision='dismissed', revision=1)
            inbox.dismiss.assert_called_once_with(root, self.pid)
            self.assertEqual(reply['revision'], 2)
            self.assertEqual(reply['proposal']['id'], self.pid)
            self.assertEqual(reply['proposal']['owner']['decision'], 'dismissed')
            # A dismiss that raises still yields the normal reply and is only logged.
            other = 'b' * 32
            self.seed(proposal_id=other)
            inbox.dismiss.reset_mock()
            inbox.dismiss.side_effect = RuntimeError('inbox broken')
            reply = self.request('scoutdecision', proposal=other, decision='dismissed', revision=2)
            inbox.dismiss.assert_called_once_with(root, other)
            self.assertEqual(sorted(reply), ['proposal', 'revision'])
            self.assertEqual(reply['revision'], 3)
            self.assertEqual(reply['proposal']['owner']['decision'], 'dismissed')
            self.assertTrue(any(row['id'] == other and 'inbox broken' in row['detail'] for row in worker.scout.rows))
            # Another decision never dismisses.
            third = 'c' * 32
            self.seed(proposal_id=third)
            inbox.dismiss.reset_mock()
            with mock.patch.object(worker, 'start_planner'):
                self.assertNotIn('error', self.request('scoutdecision', proposal=third, decision='agreed', revision=3))
            inbox.dismiss.assert_not_called()

    def test_tracked_step_runs_review_through_yield_lease(self):
        class PhaseScout(self.StubScout):
            def __init__(self, root):
                super().__init__(root)
                self.phases = []

            def step(self, phase=None):
                self.phases.append(phase)
                return dict(state='idle')

        scout_file = os.path.join(self.temp.name, 'code_scout.py')
        module = mock.Mock(Scout=PhaseScout)
        module.__file__ = scout_file
        root = self.roots['A']
        worker = b.ScoutWorker(root, module)
        worker.scout.items[self.pid] = dict(id=self.pid, status='candidate', owner=dict(decision=None))
        proc = mock.Mock(returncode=0)
        proc.communicate.return_value = ('noise\n{"state": "reviewed", "detail": "1 reviewed"}\n', '')
        with mock.patch.object(b.subprocess, 'Popen', return_value=proc) as popen:
            result = worker.scout.step()
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        for word in ('gpu', 'run', '--yield'):
            self.assertIn(word, argv)
        self.assertEqual(argv[argv.index('--phase') + 1], 'review')
        self.assertIn(scout_file, argv)
        self.assertEqual(popen.call_args.kwargs['cwd'], root)
        proc.communicate.assert_called_once_with(timeout=3600)
        self.assertEqual(result, dict(state='reviewed', detail='1 reviewed'))
        self.assertEqual(worker.scout.phases, ['scout'])
        self.assertIsNone(worker._review_proc)
        self.assertEqual(worker.last['state'], 'reviewed')
        # A failed child gives an error result; Stop terminates a running child.
        proc.returncode, proc.communicate.return_value = 3, ('', '\nboom\nmore\n')
        with mock.patch.object(b.subprocess, 'Popen', return_value=proc):
            self.assertEqual(worker.scout.step(), dict(state='error', detail='boom'))
        self.assertEqual(worker.scout.phases, ['scout', 'scout'])
        worker._review_proc = proc
        worker._stop_review_child()
        proc.terminate.assert_called_once_with()
        proc.wait.assert_called_once_with(timeout=10)
        worker._review_proc = None

    def test_restart_interrupted_and_bounded_plan(self):
        directory = Path(self.roots['A']) / '.claude/harness/state/code_scout'
        directory.mkdir(parents=True)
        (directory / 'planner.json').write_text(json.dumps({self.pid: dict(status='running', plan_path=None, error=None)}))
        worker = self.seed()
        self.assertIsNone(worker.thread)
        reply = self.request('scoutplan', proposal=self.pid)
        self.assertEqual(reply['status'], 'interrupted')
        self.assertNotIn('text', reply)
        (directory / 'plans').mkdir()
        (directory / 'plans' / (self.pid + '.json')).write_text('x' * 70000)
        self.assertEqual(len(self.request('scoutplan', proposal=self.pid)['text']), 65536)

    def wait_planner(self, worker):
        thread = worker.planner_thread
        if thread:
            thread.join(3)
            self.assertFalse(thread.is_alive())

    def agree(self, ident=None, revision=1):
        return self.request('scoutdecision', proposal=ident or self.pid, decision='agreed', revision=revision)

    def prepare_apply(self, checks=None):
        worker = self.seed()
        worker.scout.items[self.pid]['owner']['decision'] = 'agreed'
        plan = Path(worker.directory) / 'plan.json'
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(json.dumps({'plan': {'slices': []}}))
        worker.planner[self.pid] = dict(status='done', plan_path=str(plan))
        config = Path(worker.root) / '.claude/harness/config.json'
        config.write_text(json.dumps({'checks': checks or []}))
        return worker

    def test_token_usage_planner_retries(self):
        worker = self.seed()
        rec = dict(input=10, output=2, cache_read=30, cache_write=4, partial=False)
        launcher = mock.Mock()
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            for index, status in enumerate(('failed', 'done')):
                launcher.launch.return_value = dict(status=status, usage=rec)
                self.agree() if index == 0 else self.request('scoutreplan', proposal=self.pid)
                self.wait_planner(worker)
        self.assertEqual(worker.planner[self.pid]['usage'], b._scout_usage_sum(rec, rec))
        restored = b.ScoutWorker(worker.root, self.module)
        self.assertEqual(restored.planner[self.pid]['usage']['input'], 20)

    def test_token_usage_apply_retry_restart_and_total(self):
        worker = self.prepare_apply()
        rec = dict(input=5, output=3, cache_read=7, cache_write=0, partial=False)
        for index, code in enumerate((1, 0)):
            run_dir = Path(worker.directory) / ('run' + str(index))
            run_dir.mkdir()
            report = run_dir / 'report.json'
            report.write_text(json.dumps(dict(status='failed' if code else 'done', calls=[dict(fresh=5, out=3, cached=7)])))
            run = mock.Mock(returncode=code, stdout='report: ' + str(report), stderr='failed')
            with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False)), mock.patch.object(b.subprocess, 'run', return_value=run):
                self.request('scoutapply', proposal=self.pid)
                worker.apply_thread.join(3)
        self.assertEqual(worker.apply[self.pid]['usage'], b._scout_usage_sum(rec, rec))
        restored = b.ScoutWorker(worker.root, self.module)
        restored._count_apply_usage(self.pid, str(run_dir))
        self.assertEqual(restored.apply[self.pid]['usage']['input'], 10)
        restored._count_apply_usage(self.pid, str(run_dir / 'missing'))
        restored.save_apply()
        proposal = dict(worker.scout.detail(self.pid), usage=dict(scout=rec, review=rec))
        restored.planner[self.pid] = dict(usage=rec)
        payload = restored.proposal(proposal)['usage']
        self.assertEqual(set(payload['stages']), {'scout', 'review', 'planner', 'apply'})
        self.assertEqual(payload['total']['input'], 25)
        self.assertTrue(payload['total']['partial'])
        self.assertNotIn('usage', self.seed().proposal(dict(id='legacy')))

    def test_apply_runner_and_codes(self):
        for checks, code, expected in [(['one', 'two'], 0, 'ready'), ([], 0, 'failed'),
                                       ([], 5, 'failed'), ([], 1, 'failed'), ([], 3, 'failed'), ([], 4, 'failed')]:
            worker = self.prepare_apply(checks)
            worker.apply.clear()
            worker.guards.clear()
            patch = Path(worker.directory) / 'changes.patch'
            patch.write_text('diff')
            temporary = []

            def run(argv, **kw):
                self.assertEqual(argv[:4], [str(Path(worker.root) / 'hx'), 'route', 'run', self.pid])
                self.assertEqual(kw['cwd'], worker.root)
                self.assertEqual(argv[argv.index('--root') + 1], worker.root)
                self.assertNotIn('--apply', argv)
                self.assertEqual(kw['timeout'], 3600)
                self.assertIn('PATH', kw['env'])
                temp = argv[argv.index('--plan') + 1]
                temporary.append(temp)
                self.assertEqual(json.loads(Path(temp).read_text()), {'slices': []})
                if checks:
                    self.assertEqual(argv[-2:], ['--test', 'one && two'])
                else:
                    self.assertNotIn('--test', argv)
                report = Path(worker.directory) / 'report.json'
                report.write_text(json.dumps({'status': 'done' if code == 0 else 'failed', 'errors': []}))
                return mock.Mock(returncode=code, stdout='  report: ' + str(report) + '\n' + (('  patch: ' + str(patch) + ' (not applied)') if checks else ''), stderr='last error')
            with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False)), mock.patch.object(b.subprocess, 'run', side_effect=run):
                self.assertNotIn('error', self.request('scoutapply', proposal=self.pid))
                worker.apply_thread.join(3)
            self.assertEqual(worker.apply[self.pid]['status'], expected)
            self.assertFalse(Path(temporary[0]).exists())
            self.assertEqual(worker.blocked(self.pid), code == 0 and not checks)
            reason = worker.apply[self.pid]['reason']
            if code == 5:
                self.assertIn('needs fallback approval', reason)
            elif code == 1:
                self.assertEqual(reason, 'last error')
            elif code in (3, 4):
                self.assertEqual(reason, 'quota/spend pause')
            elif not checks:
                self.assertEqual(reason, 'no changes')

    def test_apply_and_merge_refuse_stale_proposal(self):
        worker = self.prepare_apply()
        guard = mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False))
        for check in (mock.Mock(return_value=None),):
            worker.apply.clear()
            with guard, mock.patch.object(worker.scout, '_review_payload', check, create=True), \
                    mock.patch.object(b.subprocess, 'run') as run:
                reply = self.request('scoutapply', proposal=self.pid)
                run.assert_not_called()
            self.assertEqual(reply['proposal']['apply']['status'], 'failed')
            self.assertTrue(worker.apply[self.pid]['reason'].startswith('stale: '))
            self.assertIsNone(worker.apply_thread)
            self.assertTrue(worker.apply_lock.acquire(blocking=False))
            worker.apply_lock.release()
        worker.apply[self.pid] = dict(status='ready', patch='/nonexistent.patch')
        def preflight(argv, **kw):
            return mock.Mock(returncode=0, stdout='0\t1\texample.txt\0' if '--numstat' in argv else '', stderr='')
        with mock.patch.object(worker.scout, '_review_payload', mock.Mock(return_value=None), create=True), \
                mock.patch.object(b.subprocess, 'run', side_effect=preflight) as run:
            self.request('scoutmerge', proposal=self.pid)
            self.assertEqual(run.call_count, 3)
        self.assertEqual(worker.apply[self.pid]['status'], 'failed')
        self.assertTrue(worker.apply[self.pid]['reason'].startswith('stale: '))
        worker.apply[self.pid] = dict(status='ready', patch='/nonexistent.patch')
        with mock.patch.object(worker.scout, '_review_payload', mock.Mock(return_value=None), create=True):
            self.request('scoutdiscard', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'discarded')

    def test_apply_refusals_and_restart(self):
        worker = self.prepare_apply()
        with mock.patch.object(b, '_load_planner_launch', side_effect=ValueError('broken')):
            self.assertIn('error', self.request('scoutapply', proposal=self.pid))
        with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: True)):
            self.assertIn('error', self.request('scoutapply', proposal=self.pid))
        for status in ('queued', 'running', 'ready'):
            worker.apply[self.pid] = dict(status=status)
            self.assertIn('error', self.request('scoutapply', proposal=self.pid))
        worker.apply[self.pid] = dict(status='running')
        worker.save_apply()
        restored = b.ScoutWorker(worker.root, self.module)
        self.assertEqual(restored.apply[self.pid]['reason'], 'interrupted; inspect the run dir')
        worker.apply.clear()
        worker.apply_lock.acquire()
        try:
            with mock.patch.object(b, '_load_planner_launch', return_value=mock.Mock(_spend_tripped=lambda root: False)):
                self.assertIn('error', self.request('scoutapply', proposal=self.pid))
        finally:
            worker.apply_lock.release()

    def test_apply_merge_and_discard(self):
        worker = self.prepare_apply()
        def git(*args):
            return b.subprocess.run(['git', *args], cwd=worker.root, capture_output=True, text=True, check=True)
        git('init')
        git('config', 'user.email', 'test@example.test')
        git('config', 'user.name', 'Test')
        target = Path(worker.root) / 'example.txt'
        target.write_text('before\n')
        git('add', 'example.txt')
        git('commit', '-m', 'initial')
        other = Path(worker.root) / 'other.txt'
        other.write_text('other WIP')
        git('add', 'other.txt')
        target.write_text('after\n')
        patch = Path(worker.directory) / 'change.patch'
        patch.write_text(git('diff').stdout)
        target.write_text('before\n')
        worker.apply[self.pid] = dict(status='ready', patch=str(patch))
        self.request('scoutmerge', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'applied')
        self.assertEqual(target.read_text(), 'after\n')
        worker.apply[self.pid]['status'] = 'ready'
        self.request('scoutmerge', proposal=self.pid)
        self.assertTrue(worker.apply[self.pid]['merge_refusal'].startswith('Merge refused:'))
        self.assertEqual(git('show', '--format=', '--name-only', 'HEAD').stdout.strip(), 'example.txt')
        self.assertEqual(git('rev-parse', 'HEAD').stdout.strip(), worker.apply[self.pid]['commit_sha'])
        self.assertIn('A  other.txt', git('status', '--porcelain').stdout)
        worker.apply[self.pid]['status'] = 'ready'
        self.request('scoutdiscard', proposal=self.pid)
        self.assertEqual(worker.apply[self.pid]['status'], 'discarded')

    def test_planner_done_and_plan(self):
        worker = self.seed()
        out = os.path.join(worker.directory, 'plans')
        path = os.path.join(out, self.pid + '.json')

        def launch(root, proposal, out_dir, env=None):
            # A console-started backend lacks ~/.local/bin; the planner must get it (owner 2026-11-23).
            self.assertIn(os.path.expanduser('~/.local/bin'), (env or {}).get('PATH', '').split(':'))
            self.assertEqual(root, self.roots['A'])
            self.assertEqual(proposal['id'], self.pid)
            self.assertEqual(out_dir, out)
            os.makedirs(out_dir)
            Path(path).write_text('{"plan": {}}')
            return dict(status='done', plan_path=path, error=None)
        launcher = mock.Mock(launch=mock.Mock(side_effect=launch))
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            self.assertNotIn('error', self.agree())
            self.wait_planner(worker)
        launcher.launch.assert_called_once()
        reply = self.request('scoutplan', proposal=self.pid)
        self.assertEqual(reply['status'], 'done')
        self.assertEqual(reply['plan_path'], path)
        self.assertEqual(reply['text'], '{"plan": {}}')
        self.assertEqual(self.request('scoutreplan', proposal=self.pid)['error'], 'planner not retryable')

    def test_planner_failures_and_retry(self):
        worker = self.seed()
        launcher = mock.Mock()
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            for index, outcome in enumerate(('failed', 'refused', 'exception', 'done')):
                launcher.launch.side_effect = RuntimeError('x' * 3000) if outcome == 'exception' else None
                launcher.launch.return_value = dict(status=outcome, plan_path=None, error='reason')
                reply = self.agree() if index == 0 else self.request('scoutresume' if index == 3 else 'scoutreplan', proposal=self.pid)
                self.assertNotIn('error', reply)
                self.wait_planner(worker)
                entry = worker.planner[self.pid]
                self.assertEqual(entry['status'], 'failed' if outcome == 'exception' else outcome)
                if outcome == 'exception':
                    self.assertEqual(len(entry['error']), 2000)
            self.assertEqual(launcher.launch.call_count, 4)

    def test_planner_refuses_stale_proposal(self):
        # Stale check before planning (owner 2026-11-23): no Fable call when the cited text changed.
        worker = self.seed()
        launcher = mock.Mock()
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher), \
                mock.patch.object(worker.scout, '_review_payload', mock.Mock(return_value=None), create=True):
            self.assertNotIn('error', self.agree())
            self.wait_planner(worker)
        launcher.launch.assert_not_called()
        self.assertEqual(worker.planner[self.pid]['status'], 'failed')
        self.assertTrue(worker.planner[self.pid]['error'].startswith('stale: '))

    def test_missing_planner_launcher(self):
        worker = self.seed()
        self.agree()
        self.wait_planner(worker)
        self.assertEqual(worker.planner[self.pid]['status'], 'failed')
        self.assertTrue(worker.planner[self.pid]['error'].startswith('planner launcher not installed: '))

    def test_planners_serialized_and_queue_retry_rejected(self):
        worker = self.seed()
        second = 'b' * 32
        worker.scout.items[second] = dict(id=second, owner=dict(decision=None), planner={})
        entered, release = threading.Event(), threading.Event()
        calls = []

        def launch(root, proposal, out_dir, env=None):
            # A console-started backend lacks ~/.local/bin; the planner must get it (owner 2026-11-23).
            self.assertIn(os.path.expanduser('~/.local/bin'), (env or {}).get('PATH', '').split(':'))
            calls.append(proposal['id'])
            if len(calls) == 1:
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test release timed out')
            return dict(status='done', plan_path=None, error=None)
        launcher = mock.Mock(launch=mock.Mock(side_effect=launch))
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            try:
                self.agree()
                self.assertTrue(entered.wait(1))
                self.agree(second, revision=2)
                self.assertEqual(self.request('scoutreplan', proposal=second)['error'], 'planner not retryable')
                self.assertEqual(calls, [self.pid])
                self.assertEqual(self.request('scoutdetail', proposal=self.pid)['proposal']['planner']['status'], 'running')
            finally:
                release.set()
                self.wait_planner(worker)
        self.assertEqual(calls, [self.pid, second])
        self.assertEqual(worker.planner[second]['status'], 'done')
        self.assertEqual(self.request('scoutreplan', proposal='c' * 32)['error'], 'Unknown proposal')
        self.assertEqual(self.request('scoutreplan', proposal='../bad')['error'], 'Invalid proposal id')

    def test_queued_restart_does_not_launch(self):
        directory = Path(self.roots['A']) / '.claude/harness/state/code_scout'
        directory.mkdir(parents=True)
        (directory / 'planner.json').write_text(json.dumps({self.pid: dict(status='queued')}))
        with mock.patch.object(b, '_load_planner_launch') as loader:
            worker = self.seed()
            self.assertEqual(worker.planner[self.pid]['status'], 'interrupted')
            self.assertIsNone(worker.planner_thread)
            loader.assert_not_called()

    def test_missing_module(self):
        with mock.patch.object(b, '_scout_module', None), mock.patch.object(b, '_doc_scout_module', None), \
                mock.patch.object(b, '_design_scout_module', None), \
                mock.patch.object(b.importlib.util, 'spec_from_file_location', side_effect=ImportError):
            for kind in b._SCOUT_REQUESTS:
                self.assertEqual(self.request(kind), dict(error='Proposer not installed'))
                self.assertEqual(self.request(kind, mode='consolidate'), dict(error='Proposer not installed'))
                self.assertEqual(self.request(kind, mode='design'), dict(error='Proposer not installed'))

    def test_lazy_sibling_import(self):
        with mock.patch.object(b, '_scout_module', None):
            module = b._load_code_scout()
            self.assertEqual(Path(module.__file__).parent, Path(b.__file__).parent)
            self.assertTrue(callable(module.Scout))
        with mock.patch.object(b, '_doc_scout_module', None):
            doc_module = b._load_doc_scout()
            self.assertEqual(Path(doc_module.__file__).parent, Path(b.__file__).parent)
            self.assertTrue(callable(doc_module.DocScout))
            worker = b.ScoutWorker(self.roots['A'], doc_module, 'consolidate')
            self.assertIsInstance(worker.scout, doc_module.DocScout)
            self.assertEqual(worker.directory, os.fspath(worker.scout.directory))
            self.assertTrue(worker.directory.endswith(os.path.join('.claude', 'harness', 'state', 'code_scout_consolidate')))
        with mock.patch.object(b, '_design_scout_module', None):
            design_module = b._load_design_scout()
            self.assertEqual(Path(design_module.__file__).parent, Path(b.__file__).parent)
            self.assertTrue(callable(design_module.DesignScout))
            worker = b.ScoutWorker(self.roots['A'], design_module, 'design')
            self.assertIsInstance(worker.scout, design_module.DesignScout)
            self.assertTrue(worker.directory.endswith(os.path.join('.claude', 'harness', 'state', 'code_scout_design')))

    def test_invalid_mode_rejected(self):
        for kind in b._SCOUT_REQUESTS:
            for bad in ('unknown', '', None, 42, ['bugfix']):
                self.assertEqual(self.request(kind, mode=bad), dict(error='Invalid mode'))
        self.assertEqual(b._scout_workers, {})

    def test_modes_separate_queues_and_planners(self):
        bugfix = self.seed()
        cid = 'b' * 32
        consolidate = self.seed(mode='consolidate', proposal_id=cid)
        root_a = os.path.realpath(self.roots['A'])
        self.assertEqual(set(b._scout_workers), {(root_a, 'bugfix'), (root_a, 'consolidate')})
        self.assertEqual(bugfix.directory, bugfix.scout.directory)
        self.assertEqual(consolidate.directory, consolidate.scout.directory)
        self.assertNotEqual(bugfix.directory, consolidate.directory)

        default_q = self.request('scoutqueue')
        bugfix_q = self.request('scoutqueue', mode='bugfix')
        consolidate_q = self.request('scoutqueue', mode='consolidate')
        self.assertEqual(default_q['mode'], 'bugfix')
        self.assertEqual(bugfix_q['mode'], 'bugfix')
        self.assertEqual(consolidate_q['mode'], 'consolidate')
        self.assertEqual([p['id'] for p in default_q['proposals']], [self.pid])
        self.assertEqual([p['id'] for p in bugfix_q['proposals']], [self.pid])
        self.assertEqual([p['id'] for p in consolidate_q['proposals']], [cid])
        self.assertEqual(self.request('scoutdetail', proposal=cid)['error'], 'Unknown proposal')
        self.assertEqual(self.request('scoutdetail', mode='consolidate', proposal=self.pid)['error'], 'Unknown proposal')

        with mock.patch.object(consolidate, 'start_planner'), mock.patch.object(bugfix, 'start_planner'):
            reply = self.request('scoutdecision', mode='consolidate', proposal=cid, decision='agreed', revision=1)
        self.assertNotIn('error', reply)
        self.assertEqual(reply['proposal']['planner']['status'], 'queued')
        consolidate_planner = os.path.join(consolidate.directory, 'planner.json')
        bugfix_planner = os.path.join(bugfix.directory, 'planner.json')
        self.assertTrue(os.path.exists(consolidate_planner))
        self.assertFalse(os.path.exists(bugfix_planner))
        with open(consolidate_planner, encoding='utf-8') as f:
            self.assertEqual(list(json.load(f)), [cid])
        self.assertEqual(bugfix.planner, {})

        with mock.patch.object(bugfix, 'start_planner'):
            self.assertNotIn('error', self.request('scoutdecision', proposal=self.pid, decision='agreed', revision=1))
        with open(bugfix_planner, encoding='utf-8') as f:
            self.assertEqual(list(json.load(f)), [self.pid])
        with open(consolidate_planner, encoding='utf-8') as f:
            self.assertEqual(list(json.load(f)), [cid])

    def block_stop(self, worker):
        """Make worker.scout.stop() wait on an Event the test releases; returns (entered, release)."""
        entered, release = threading.Event(), threading.Event()
        original = worker.scout.stop

        def blocking_stop(attempts=31):
            entered.set()
            release.wait(5)
            return original(attempts)
        worker.scout.stop = blocking_stop
        self.addCleanup(release.set)
        return entered, release

    def wait_for(self, predicate, timeout=3):
        end = time.time() + timeout
        while time.time() < end and not predicate():
            time.sleep(.005)
        return predicate()

    def test_scoutrun_stops_other_mode_on_same_root(self):
        bugfix_a = self.seed('A')
        consolidate_a = self.seed('A', mode='consolidate')
        self.assertEqual(self.request('scoutrun', 'A'), dict(running=True))
        first = bugfix_a.thread
        self.assertEqual(self.request('scoutrun', 'A', mode='consolidate'), dict(running=True))
        bugfix_a.stop_thread.join(3)
        self.assertEqual(bugfix_a.scout.stops, 1)
        self.assertFalse(first.is_alive())
        self.assertTrue(consolidate_a.running())
        self.assertFalse(consolidate_a.stop_event.is_set())

        self.assertEqual(self.request('scoutrun', 'A', mode='bugfix'), dict(running=True))
        consolidate_a.stop_thread.join(3)
        self.assertEqual(consolidate_a.scout.stops, 1)
        self.assertFalse(consolidate_a.thread.is_alive())
        self.assertTrue(bugfix_a.running())
        self.assertFalse(bugfix_a.stop_event.is_set())

    def test_scoutstop_saves_and_unloads(self):
        worker = self.seed()
        self.request('scoutrun')
        thread = worker.thread
        self.assertEqual(self.request('scoutstop'), dict(stopping=True))
        worker.stop_thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(worker.scout.stops, 1)
        self.assertEqual(worker.last['state'], 'stopped')
        self.assertIn('a.py:3', worker.last['detail'])
        self.assertIn('at', worker.last)

    def test_scoutstop_twice_calls_stop_once(self):
        worker = self.seed()
        entered, release = self.block_stop(worker)
        self.request('scoutrun')
        self.assertEqual(self.request('scoutstop'), dict(stopping=True))
        self.assertTrue(entered.wait(3))
        self.assertTrue(worker.stopping())
        self.assertEqual(self.request('scoutstop'), dict(stopping=True))
        release.set()
        worker.stop_thread.join(3)
        self.assertEqual(worker.scout.stops, 1)

    def test_scoutstop_error_sets_last_error(self):
        worker = self.seed()
        worker.scout.stop = mock.Mock(side_effect=RuntimeError('unload failed'))
        self.request('scoutrun')
        self.assertEqual(self.request('scoutstop'), dict(stopping=True))
        worker.stop_thread.join(3)
        self.assertEqual(worker.last['state'], 'error')
        self.assertIn('unload failed', worker.last['detail'])
        self.assertIn('at', worker.last)

    def test_scoutpause_never_calls_scout_stop(self):
        worker = self.seed()
        self.request('scoutrun')
        self.assertEqual(self.request('scoutpause'), dict(pausing=True, stopping=True))
        worker.thread.join(3)
        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(worker.scout.stops, 0)

    def test_scoutrun_one_loop_across_roots(self):
        worker_a = self.seed('A')
        worker_b = self.seed('B')
        self.assertEqual(self.request('scoutrun', 'A'), dict(running=True))
        thread_a = worker_a.thread
        self.assertEqual(self.request('scoutrun', 'B'), dict(running=True))
        worker_a.stop_thread.join(3)
        self.assertEqual(worker_a.scout.stops, 1)
        self.assertFalse(thread_a.is_alive())
        self.assertTrue(worker_b.running())

    def test_scoutrun_waits_for_stop_in_flight(self):
        worker = self.seed()
        entered, release = self.block_stop(worker)
        self.request('scoutrun')
        self.assertEqual(self.request('scoutstop'), dict(stopping=True))
        self.assertTrue(entered.wait(3))
        self.assertEqual(self.request('scoutrun'), dict(running=True))
        self.assertTrue(worker.running())
        steps = worker.scout.steps
        time.sleep(.05)
        self.assertEqual(worker.scout.steps, steps)
        release.set()
        self.assertTrue(self.wait_for(lambda: worker.scout.steps > steps))

    def test_restart_queued_behind_stop_is_cancelled_by_other_run(self):
        a, b = self.seed('A'), self.seed('B')
        entered, release = self.block_stop(a)
        self.request('scoutrun', 'A')
        self.request('scoutstop', 'A')
        self.assertTrue(entered.wait(3))
        self.assertEqual(self.request('scoutrun', 'A'), dict(running=True))   # restart queued behind the stop
        self.assertEqual(self.request('scoutrun', 'B'), dict(running=True))   # must cancel A's queued restart
        steps = a.scout.steps
        release.set()
        a.stop_thread.join(3)
        a.thread.join(3)
        self.assertFalse(a.thread.is_alive())
        self.assertEqual(a.scout.steps, steps)
        self.assertEqual(a.last['state'], 'stopped')
        self.assertTrue(self.wait_for(lambda: b.scout.steps > 0))
        self.assertTrue(b.running())

    def test_concurrent_scoutruns_leave_one_loop(self):
        workers = [self.seed('A'), self.seed('B')]
        barrier = threading.Barrier(2)

        def run(session):
            barrier.wait(3)
            self.request('scoutrun', session)
        threads = [threading.Thread(target=run, args=(s,)) for s in ('A', 'B')]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        for worker in workers:
            if worker.stop_thread is not None:
                worker.stop_thread.join(3)
        alive = [w for w in workers if w.thread is not None and w.thread.is_alive()]
        self.assertEqual(len(alive), 1)
        self.assertFalse(alive[0].stop_event.is_set())

    def test_scoutqueue_reports_stopping(self):
        worker = self.seed()
        worker_info = self.request('scoutqueue')['worker']
        self.assertIs(worker_info['stopping'], False)
        entered, release = self.block_stop(worker)
        self.request('scoutrun')
        self.request('scoutstop')
        self.assertTrue(entered.wait(3))
        worker_info = self.request('scoutqueue')['worker']
        self.assertIs(worker_info['stopping'], True)
        self.assertIs(worker_info['pausing'], False)
        release.set()
        worker.stop_thread.join(3)

    def kinds(self, worker, kind=None):
        return [r for r in worker.scout.rows if kind is None or r['kind'] == kind]

    def test_scoutlog_validation(self):
        self.seed()
        for bad in (0, 2001, '5', True, None, 1.5):
            self.assertEqual(self.request('scoutlog', limit=bad), dict(error='Invalid limit'))
        for good in (1, 2000):
            self.assertNotIn('error', self.request('scoutlog', limit=good))
        self.assertEqual(self.request('scoutlog', session=''), dict(error='Invalid session'))
        self.assertEqual(self.request('scoutlog', session='nope'), dict(error='Unknown project'))
        self.assertEqual(self.request('scoutlog', mode='bad'), dict(error='Invalid mode'))

    def test_scoutlog_rows_newest_first_and_limit(self):
        worker = self.seed()
        for index in range(5):
            worker._log('note', 'n%d' % index)
        reply = self.request('scoutlog')
        self.assertEqual(reply['mode'], 'bugfix')
        self.assertEqual([r['detail'] for r in reply['rows']], ['n4', 'n3', 'n2', 'n1', 'n0'])
        self.assertEqual([r['detail'] for r in self.request('scoutlog', limit=2)['rows']], ['n4', 'n3'])

    def test_scoutlog_project_and_mode_isolation(self):
        a = self.seed('A')
        self.seed('A', mode='consolidate')
        self.seed('B')
        a._log('note', 'only-a-bugfix')
        self.assertEqual([r['detail'] for r in self.request('scoutlog', 'A')['rows']], ['only-a-bugfix'])
        reply = self.request('scoutlog', 'A', mode='consolidate')
        self.assertEqual((reply['mode'], reply['rows']), ('consolidate', []))
        self.assertEqual(self.request('scoutlog', 'B')['rows'], [])

    def test_scoutlog_state_dedupe(self):
        results = [dict(state='idle', detail=' waiting '), dict(state='idle', detail='waiting'),
                   dict(state='idle', detail='waiting'), dict(state='idle', detail='other'),
                   dict(state='busy', detail='x'), dict(state=' busy ', detail='y')]
        with mock.patch.object(self.StubScout, 'step', lambda stub: results.pop(0)):
            worker = self.seed()
            for _ in range(6):
                worker.scout.step()
        rows = self.kinds(worker, 'state')
        self.assertEqual([(r['detail'], r['state']) for r in rows], [('waiting', 'idle'), ('other', 'idle')])
        self.assertEqual(len(self.kinds(worker)), 2)

    def test_scoutlog_lifecycle(self):
        worker = self.seed()
        self.request('scoutrun')
        self.assertEqual(len(self.kinds(worker, 'start')), 1)
        self.assertTrue(self.wait_for(lambda: self.kinds(worker, 'state')))
        self.request('scoutpause')
        self.assertEqual(len(self.kinds(worker, 'pause')), 1)
        worker.thread.join(3)
        self.assertTrue(self.wait_for(lambda: self.kinds(worker, 'paused')))
        self.request('scoutrun')
        self.assertEqual(len(self.kinds(worker, 'start')), 2)
        self.request('scoutstop')
        worker.stop_thread.join(3)
        stops = self.kinds(worker, 'stop')
        self.assertEqual(len(stops), 1)
        self.assertIn('a.py:3', stops[0]['detail'])
        worker.scout.stop = mock.Mock(side_effect=RuntimeError('unload failed'))
        self.request('scoutstop')
        worker.stop_thread.join(3)
        errors = self.kinds(worker, 'error')
        self.assertEqual([r['detail'] for r in errors], ['unload failed'])

    def test_scoutlog_planner_rows(self):
        worker = self.seed()
        outcomes = [dict(status='failed', plan_path=None, error='e' * 400),
                    dict(status='done', plan_path='/p/plan.json', error=None)]
        launcher = mock.Mock(launch=mock.Mock(side_effect=lambda *a: outcomes.pop(0)))
        with mock.patch.object(b, '_load_planner_launch', return_value=launcher):
            self.assertNotIn('error', self.agree())
            self.wait_planner(worker)
            self.assertEqual(worker.planner[self.pid]['status'], 'failed')
            self.assertNotIn('error', self.request('scoutreplan', proposal=self.pid))
            self.wait_planner(worker)
        rows = [(r['status'], r['id'], r['detail']) for r in self.kinds(worker, 'planner')]
        self.assertEqual(rows, [('queued', self.pid, ''), ('running', self.pid, ''),
                                ('failed', self.pid, 'e' * 300), ('queued', self.pid, ''),
                                ('running', self.pid, ''), ('done', self.pid, '/p/plan.json')])

    def test_planner_interrupted_entries_log_rows(self):
        directory = Path(self.roots['A']) / '.claude/harness/state/code_scout'
        directory.mkdir(parents=True)
        other = 'b' * 32
        (directory / 'planner.json').write_text(json.dumps(
            {self.pid: dict(status='queued'), other: dict(status='running')}))
        worker = self.seed()
        rows = self.kinds(worker, 'planner')
        self.assertEqual(sorted((r['id'], r['status']) for r in rows),
                         sorted([(self.pid, 'interrupted'), (other, 'interrupted')]))

    def test_scoutlog_scout_without_log_methods(self):
        def missing(stub):
            raise AttributeError('old install')

        class Bare(self.StubScout):
            log_event = property(missing)
            read_activity = property(missing)
        module = mock.Mock(Scout=Bare)
        with mock.patch.object(b, '_scout_module', module):
            worker = self.seed()
            self.assertFalse(hasattr(worker.scout, 'log_event'))
            self.assertEqual(self.request('scoutlog'), dict(mode='bugfix', rows=[]))
            worker._log('note', 'x')
            self.request('scoutrun')
            self.assertTrue(self.wait_for(lambda: worker.scout.steps > 0))
            self.assertEqual(self.request('scoutlog')['rows'], [])

    def test_scoutlog_real_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.roots['A'] = tmp
            with mock.patch.object(b, '_scout_module', None):
                self.assertEqual(self.request('scoutlog'), dict(mode='bugfix', rows=[]))
                worker = b._scout_workers[(os.path.realpath(tmp), 'bugfix')]
                worker._log('start')
                rows = self.request('scoutlog')['rows']
                self.assertEqual([r['kind'] for r in rows], ['start'])

    def test_shutdown_covers_all_modes(self):
        bugfix = self.seed('A')
        consolidate = self.seed('A', mode='consolidate')
        for worker in (bugfix, consolidate):
            worker.scout.unload_reviewer = mock.Mock()
            worker.scout.reviewing = True
        b.scout_shutdown()
        for worker in (bugfix, consolidate):
            self.assertTrue(worker.stop_event.is_set())
            worker.scout.unload_reviewer.assert_called_once_with(attempts=5)


class NewProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        config = mock.patch.object(b, 'console_config', return_value={})
        config.start()
        self.addCleanup(config.stop)
        self.manager = b.NewProjects(home=self.tmp.name, runner=self.runner, ready=lambda s: True,
                                     config_path=str(Path(self.tmp.name) / 'claude.json'))
        self.tmux = mock.patch.object(b, 'tmux', return_value=b'')
        self.tmux_mock = self.tmux.start()
        self.addCleanup(self.tmux.stop)
        for name, value in [('live_session_names', []), ('tmux_has_session', False),
                            ('launch_project', True), ('project_installer', '/fake/install.py')]:
            patch = mock.patch.object(b, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_roots_list_both_and_open_second(self):
        self.folder('first')
        projects = Path(self.tmp.name) / 'projects'
        projects.mkdir()
        self.folder('projects/second')
        listing = self.manager.listing()
        self.assertEqual([r['label'] for r in listing['roots']], ['~', '~/projects'])
        self.assertEqual([(f['name'], f['root_id']) for f in listing['folders']],
                         [('first', 'r0'), ('second', 'r1')])
        folder = listing['folders'][1]
        jid = self.manager.submit(dict(mode='open', scan_id=listing['scan_id'],
                                      folder_id=folder['id'], request_key='second'))['job_id']
        self.assertEqual(self.wait(jid)['state'], 'done')

    def test_new_second_root_created_once(self):
        projects = Path(self.tmp.name) / 'projects'
        self.assertFalse(self.manager.listing()['roots'][1]['exists'])
        self.assertFalse(projects.exists())
        original = os.mkdir
        with mock.patch.object(b.os, 'mkdir', wraps=original) as mkdir:
            for name in ('one', 'two'):
                jid = self.manager.submit(dict(mode='new', root_id='r1', name=name,
                                              request_key=name))['job_id']
                self.assertEqual(self.wait(jid)['state'], 'done')
                self.assertTrue((projects / name).is_dir())
            self.assertEqual(sum(call.args == (str(projects),) for call in mkdir.call_args_list), 1)

    def test_clone_second_root(self):
        def runner(argv, **kwargs):
            self.runner(argv, **kwargs)
            if argv[:2] == ['git', 'clone']:
                Path(argv[-1]).mkdir()
            return mock.Mock(returncode=0)
        self.manager.runner = runner
        jid = self.manager.submit(dict(mode='clone', root_id='r1', name='repo',
                                      url='https://example.test/repo', request_key='second'))['job_id']
        self.assertEqual(self.wait(jid)['state'], 'done')
        projects = str(Path(self.tmp.name) / 'projects')
        self.assertEqual(self.calls[0][0][-1], projects + '/repo')
        self.assertEqual(self.calls[0][1]['cwd'], projects)

    def test_unknown_root_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unknown project root_id'):
            self.manager.submit(dict(mode='new', root_id='missing', name='fresh', request_key='bad'))
        self.assertFalse((Path(self.tmp.name) / 'fresh').exists())

    def test_root_symlink_escape_and_duplicates_dropped(self):
        with tempfile.TemporaryDirectory() as outside:
            (Path(self.tmp.name) / 'escape').symlink_to(outside, target_is_directory=True)
            with mock.patch.object(b, 'console_config', return_value={
                    'project_roots': ['~', '~/escape', self.tmp.name]}):
                roots = self.manager.listing()['roots']
            self.assertEqual([r['id'] for r in roots], ['r0'])

    def test_name_collisions_are_per_root(self):
        self.folder('same')
        jid = self.manager.submit(dict(mode='new', root_id='r1', name='same', request_key='second'))['job_id']
        self.assertEqual(self.wait(jid)['state'], 'done')
        for root in ('r0', 'r1'):
            with self.assertRaisesRegex(ValueError, 'folder already exists'):
                self.manager.submit(dict(mode='new', root_id=root, name='same', request_key=root))

    def test_running_session_name_blocks_same_name_in_other_root(self):
        # ~/dup runs as tmux session 'dup'; ~/projects/dup would need the same session name.
        with mock.patch.object(b, 'tmux_has_session', return_value=True):
            with self.assertRaisesRegex(ValueError, 'a session named dup is already running'):
                self.manager.submit(dict(mode='new', root_id='r1', name='dup', request_key='dup'))
        self.assertFalse((Path(self.tmp.name) / 'projects' / 'dup').exists())
        with self.manager.lock:
            self.manager.busy.add('dup')
        with self.assertRaisesRegex(ValueError, 'project busy'):
            self.manager.submit(dict(mode='new', root_id='r1', name='dup', request_key='dup2'))

    def test_invalid_roots_fall_back_and_missing_parent_is_not_created(self):
        for value in (None, '', [], [123]):
            with mock.patch.object(b, 'console_config', return_value={'project_roots': value}):
                self.assertEqual([r['label'] for r in self.manager.roots()], ['~', '~/projects'])
        with mock.patch.object(b, 'console_config', return_value={'project_roots': ['~/missing/nested']}):
            jid = self.manager.submit(dict(mode='new', root_id='r0', name='fresh', request_key='nested'))['job_id']
            self.assertEqual(self.wait(jid)['state'], 'failed')
        self.assertFalse((Path(self.tmp.name) / 'missing').exists())

    def runner(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return mock.Mock(returncode=0)

    def folder(self, name='project'):
        path = Path(self.tmp.name) / name
        path.mkdir()
        (path / 'hx').write_text('#!/bin/sh\n')
        (path / 'hx').chmod(0o755)
        return path

    def wait(self, jid):
        import time
        for _ in range(200):
            result = self.manager.status(jid)
            if result['state'] != 'running':
                return result
            time.sleep(.005)
        self.fail('job did not finish')

    def open_request(self, **fields):
        scan = self.manager.listing()
        return dict(mode='open', scan_id=scan['scan_id'], folder_id=scan['folders'][0]['id'],
                    request_key='open', **fields)

    def test_listing_and_open_idempotency(self):
        self.folder()
        request = self.open_request(first_prompt='hello; $(literal)')
        jid = self.manager.submit(request)['job_id']
        self.assertEqual(self.manager.submit(request), dict(job_id=jid))
        result = self.wait(jid)
        self.assertEqual((result['state'], result['prompt'], result['session']), ('done', 'sent', 'project'))
        self.assertEqual(self.calls, [])
        self.assertIn(('send-keys', '-t', '=project:0.0', '-l', '--', 'hello; $(literal)'),
                      [call.args for call in self.tmux_mock.call_args_list])
        self.assertNotIn('_prompt', result)

    def test_new_and_clone_use_argv_and_noninteractive_environment(self):
        for mode in ('new', 'clone'):
            jid = self.manager.submit(dict(mode=mode, name=mode, url='https://example.test/repo',
                                           request_key=mode))['job_id']
            self.assertEqual(self.wait(jid)['state'], 'done')
        self.assertEqual(self.calls[0][0], ['git', 'init', '-q'])
        self.assertEqual(self.calls[2][0], ['git', 'clone', '--', 'https://example.test/repo',
                                           str(Path(self.tmp.name) / 'clone')])
        for url in ('http://example.test/repo', 'ssh://example.test/repo', 'file:///etc', '-oProxy=x'):
            with self.assertRaises(ValueError):
                self.manager.submit(dict(mode='clone', name='bad', url=url, request_key=url))
        for argv, options in self.calls:
            self.assertIsInstance(argv, list)
            self.assertEqual(options['env']['GIT_TERMINAL_PROMPT'], '0')
            self.assertEqual(options['timeout'], 600)
            self.assertNotIn('shell', options)

    def test_clone_existing_hx_updates(self):
        def runner(argv, **kwargs):
            self.runner(argv, **kwargs)
            if argv[:2] == ['git', 'clone']:
                Path(argv[-1]).mkdir()  # git creates the target folder
                hx = Path(argv[-1]) / 'hx'
                hx.write_text('#!/bin/sh\n')
                hx.chmod(0o755)
            return mock.Mock(returncode=0)
        self.manager.runner = runner
        jid = self.manager.submit(dict(mode='clone', name='repo', url='git@example.test:repo',
                                       request_key='clone'))['job_id']
        self.assertEqual(self.wait(jid)['state'], 'done')
        self.assertEqual(self.calls[1][0], ['./hx', 'update'])

    def test_safety_and_stale_scan(self):
        self.folder()
        for name in ('../escape', 'a.b', '-bad/name', '', 'with space'):
            with self.assertRaises(ValueError):
                self.manager.submit(dict(mode='new', name=name, request_key=name or 'empty'))
        with self.assertRaises(ValueError):
            self.manager.submit(dict(mode='new', name='project', request_key='exists'))
        request = self.open_request()
        path = Path(self.tmp.name) / 'project'
        path.rename(Path(self.tmp.name) / 'old')
        path.symlink_to(Path(self.tmp.name) / 'old')
        with self.assertRaises(ValueError):
            self.manager.submit(request)
        self.assertEqual([f['name'] for f in self.manager.listing()['folders']], ['old'])

    def test_failed_clone_is_retryable_and_redacts_error(self):
        self.manager.runner = lambda *a, **k: mock.Mock(
            returncode=128, stderr=b'Cloning...\nfatal: unable to access https://user:secret@example.test/repo\n')
        jid = self.manager.submit(dict(mode='clone', name='failed', request_key='fail',
                                       url='https://user:secret@example.test/repo'))['job_id']
        result = self.wait(jid)
        self.assertEqual(result['state'], 'failed')
        self.assertFalse((Path(self.tmp.name) / 'failed').exists())
        self.assertNotIn('secret', str(result))
        self.assertIn('clone failed: exit 128: fatal: unable to access https://***@example.test/repo', result['error'])
        self.assertTrue(result['retryable'])
        self.manager.runner = self.runner
        again = self.manager.submit(dict(mode='clone', name='failed', request_key='fail2', retry_job=jid,
                                         url='https://example.test/repo'))['job_id']
        self.assertEqual(self.wait(again)['state'], 'done')

    def test_failed_install_keeps_new_folder(self):
        self.manager.runner = lambda argv, **k: mock.Mock(returncode=1 if 'install' in str(argv) else 0, stderr=b'')
        result = self.wait(self.manager.submit(dict(mode='new', name='fresh', request_key='n'))['job_id'])
        self.assertEqual(result['error'], 'install failed: exit 1; folder ~/fresh kept')
        self.assertFalse(result['retryable'])
        self.assertTrue((Path(self.tmp.name) / 'fresh').is_dir())

    def test_readiness_timeout_and_manual_send_once(self):
        self.folder()
        ticks = iter([0, 121])
        self.manager.clock = lambda: next(ticks)
        self.manager.ready = lambda s: False
        jid = self.manager.submit(self.open_request(first_prompt='hello'))['job_id']
        result = self.wait(jid)
        self.assertEqual((result['state'], result['prompt']), ('done', 'not_sent'))
        self.assertFalse(any(c.args[0] == 'send-keys' for c in self.tmux_mock.call_args_list))
        self.manager.clock = lambda: 0
        self.manager.ready = lambda s: True
        self.manager.send(jid)
        import time
        for _ in range(100):
            if self.manager.status(jid)['prompt'] == 'sent':
                break
            time.sleep(.005)
        self.assertEqual(self.manager.status(jid)['prompt'], 'sent')
        with self.assertRaises(ValueError):
            self.manager.send(jid)

    def test_unknown_job_and_retention(self):
        self.assertEqual(self.manager.status('unknown')['error'], 'job lost, backend restarted')
        for i in range(22):
            jid = self.manager.submit(dict(mode='new', name='p%d' % i, request_key=str(i)))['job_id']
            self.wait(jid)
        self.assertEqual(len(self.manager.jobs), 20)
        self.assertEqual(len(self.manager.keys), 20)

    def test_trust_config_preserves_keys_and_retries(self):
        config = Path(self.manager.config_path)
        original = {'other': 7, 'projects': {str(Path(self.tmp.name) / 'fresh'): {'other': True}}}
        config.write_text(json.dumps(original))
        real_stat = b.os.stat
        changed = False
        def concurrent(path, *args, **kwargs):
            nonlocal changed
            if str(path) == str(config) and not changed:
                changed = True
                original['concurrent'] = 'kept'
                config.write_text(json.dumps(original))
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(b.os, 'stat', side_effect=concurrent):
            self.assertTrue(b.accept_folder_trust(str(config), str(Path(self.tmp.name) / 'fresh')))
        result = json.loads(config.read_text())
        self.assertEqual(result['concurrent'], 'kept')
        self.assertEqual(result['other'], 7)
        self.assertEqual(result['projects'][str(Path(self.tmp.name) / 'fresh')],
                         {'other': True, 'hasTrustDialogAccepted': True})

    def test_new_trust_before_launch_and_other_modes_never_write(self):
        config = Path(self.manager.config_path)
        config.write_text('{"projects": {}, "keep": 1}')
        writer = mock.Mock(wraps=b.accept_folder_trust)
        self.manager.trust_writer = writer
        def launch(name, path):
            self.assertTrue(json.loads(config.read_text())['projects'][path]['hasTrustDialogAccepted'])
            return True
        with mock.patch.object(b, 'launch_project', side_effect=launch):
            jid = self.manager.submit(dict(mode='new', name='fresh', request_key='trust'))['job_id']
            self.assertEqual(self.wait(jid)['state'], 'done')
        writer.assert_called_once_with(str(config), str(Path(self.tmp.name) / 'fresh'))
        writer.reset_mock()
        self.folder()
        self.wait(self.manager.submit(self.open_request())['job_id'])
        self.wait(self.manager.submit(dict(mode='clone', name='repo', url='https://example.test/repo',
                                          request_key='clone-trust'))['job_id'])
        writer.assert_not_called()

    def test_missing_and_invalid_trust_config_untouched(self):
        config = Path(self.manager.config_path)
        self.assertFalse(b.accept_folder_trust(str(config), self.tmp.name))
        self.assertFalse(config.exists())
        for content in ('invalid', '[]', '{"projects": null}', '{"projects": {"%s": null}}' % self.tmp.name):
            config.write_text(content)
            self.assertFalse(b.accept_folder_trust(str(config), self.tmp.name))
            self.assertEqual(config.read_text(), content)

    def test_config_path_environment_and_tmux(self):
        with mock.patch.dict(b.os.environ, {'CLAUDE_CONFIG_DIR': '/fake/config'}):
            self.assertEqual(b.claude_config_path(), '/fake/config/.claude.json')
        with mock.patch.dict(b.os.environ, {}, clear=True):
            with mock.patch.object(b, 'tmux', return_value=b'CLAUDE_CONFIG_DIR=/fake/tmux'):
                self.assertEqual(b.claude_config_path(), '/fake/tmux/.claude.json')
            with mock.patch.object(b, 'tmux', return_value=b''), \
                    mock.patch.object(b, 'HARNESS_DIR', self.tmp.name):
                self.assertEqual(b.claude_config_path(), b.os.path.expanduser('~/.claude.json'))

    def test_blocked_trust_resumes_and_has_ten_minute_bound(self):
        for clear in (True, False):
            with self.subTest(clear=clear):
                now = [0]
                self.manager.clock = lambda: now[0]
                self.manager.jobs['held'] = dict(session='project', prompt='pending', _sending=False,
                                                 _prompt='hello', blocked=None)
                def pane(*args):
                    return ('Claude Code\n❯ ' if clear and now[0] >= 180 else
                            'Quick safety check: Yes, I trust this folder').encode()
                def sleep(seconds):
                    self.assertEqual(self.manager.status('held')['blocked'], 'trust')
                    self.assertEqual(self.manager.status('held')['prompt'], 'pending')
                    now[0] += 60
                self.manager.sleep = sleep
                self.manager.ready = lambda session: True
                with mock.patch.object(b, 'tmux', side_effect=pane) as tmux:
                    self.manager.deliver('held')
                result = self.manager.status('held')
                self.assertEqual(result['prompt'], 'sent' if clear else 'not_sent')
                self.assertEqual(result['blocked'], None if clear else 'trust')
                self.assertEqual(now[0], 180 if clear else 600)
                sends = [c for c in tmux.call_args_list if c.args[0] == 'send-keys']
                self.assertEqual(len(sends), 2 if clear else 0)
        self.assertEqual(b.screen_kind('Please sign in'), 'login')
        self.assertEqual(b.screen_kind('Yes, I trust this folder'), 'trust')
        self.assertIsNone(b.screen_kind('Claude Code\n❯ '))

    def test_readiness_rejects_trust_and_login(self):
        for screen in ('Do you trust this folder?\n❯ ', 'Please log in\n❯ ', 'Do you want to proceed?\n❯ '):
            with mock.patch.object(b, 'tmux', side_effect=[b'claude', screen.encode()]):
                self.assertFalse(b.claude_ready('project'))
        with mock.patch.object(b, 'tmux', side_effect=[b'claude', 'Claude Code\n❯\u00a0\n⏵⏵ bypass permissions on'.encode()]):
            self.assertTrue(b.claude_ready('project'))
        with mock.patch.object(b, 'tmux', side_effect=[b'claude', 'Trust folder?\n❯ 1. Yes, proceed'.encode()]):
            self.assertFalse(b.claude_ready('project'))

    def test_readiness_accepts_placeholder_on_fresh_prompt(self):
        # A fresh Claude Code session shows a dim 'Try "..."' hint on the empty prompt line.
        screen = ('Claude Code v2.1.332\n⚠ Allow rule "Edit(*)" ...\n────\n'
                  '❯ Try "refactor <filepath>"\n────\n⏵⏵ accept edits on (shift+tab to cycle)')
        with mock.patch.object(b, 'tmux', side_effect=[b'claude', screen.encode()]):
            self.assertTrue(b.claude_ready('project'))
        # Text the owner typed is not an idle prompt.
        with mock.patch.object(b, 'tmux', side_effect=[b'claude', 'Claude Code\n❯ ok, wait\n'.encode()]):
            self.assertFalse(b.claude_ready('project'))

    def test_import_no_git_inits_installs_and_keeps_files(self):
        ext_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(ext_tmp.cleanup)
        ext = Path(ext_tmp.name) / 'My External App'
        ext.mkdir()
        (ext / 'README.md').write_text('keep me\n')
        # Foreign executable hx without .claude/harness/config.json must run install, not ./hx update.
        (ext / 'hx').write_text('#!/bin/sh\necho foreign\n')
        (ext / 'hx').chmod(0o755)
        real_ext = os.path.realpath(str(ext))

        harness_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(harness_tmp.cleanup)
        cfg_path = Path(harness_tmp.name) / 'config.json'
        cfg_path.write_text(json.dumps({'source': '/keep/source', 'console': {'other': 42}}))

        def runner(argv, **kwargs):
            self.calls.append((argv, kwargs))
            if argv[:2] == ['git', '-C'] and 'rev-parse' in argv:
                return mock.Mock(returncode=128, stderr=b'not a git repository\n')
            return mock.Mock(returncode=0)

        self.manager.runner = runner
        trust_writer = mock.Mock()
        self.manager.trust_writer = trust_writer

        with mock.patch.object(b, 'HARNESS_DIR', harness_tmp.name):
            jid = self.manager.submit(dict(mode='import', path=str(ext), name='my-app', request_key='imp1'))['job_id']
            result = self.wait(jid)
            self.assertEqual(result['state'], 'done')
            self.assertEqual(result['session'], 'my-app')
            self.assertEqual(result['path'], real_ext)
            self.assertEqual([(s['name'], s['state']) for s in result['steps']],
                             [('git init', 'done'), ('install', 'done'), ('launch', 'done')])
            self.assertEqual(self.calls[0][0], ['git', '-C', real_ext, 'rev-parse', '--is-inside-work-tree'])
            self.assertEqual(self.calls[1][0], ['git', 'init', '-q'])
            self.assertEqual(self.calls[2][0], [b.sys.executable, '/fake/install.py',
                                                '--project-dir', real_ext, '--name', 'my-app'])
            self.assertFalse(any('commit' in argv for argv, _ in self.calls))
            trust_writer.assert_called_once_with(self.manager.config_path, real_ext)
            self.assertEqual((ext / 'README.md').read_text(), 'keep me\n')
            self.assertEqual((ext / 'hx').read_text(), '#!/bin/sh\necho foreign\n')
            self.assertEqual(json.loads(cfg_path.read_text()),
                             {'source': '/keep/source', 'console': {'other': 42, 'imported_projects': [real_ext]}})

            # Re-importing adds the path to console.imported_projects only once.
            jid2 = self.manager.submit(dict(mode='import', path=str(ext), name='my-app', request_key='imp2'))['job_id']
            self.assertEqual(self.wait(jid2)['state'], 'done')
            self.assertEqual(json.loads(cfg_path.read_text())['console']['imported_projects'], [real_ext])

            # Failed import keeps the folder, ends with '; folder <absolute path> kept', and is retryable.
            def failing_runner(argv, **kwargs):
                if argv[:2] == ['git', '-C'] and 'rev-parse' in argv:
                    return mock.Mock(returncode=128, stderr=b'')
                if '/fake/install.py' in argv:
                    return mock.Mock(returncode=1, stderr=b'boom\n')
                return mock.Mock(returncode=0)

            self.manager.runner = failing_runner
            jid_fail = self.manager.submit(dict(mode='import', path=str(ext), name='my-app', request_key='imp-fail'))['job_id']
            failed = self.wait(jid_fail)
            self.assertEqual(failed['state'], 'failed')
            self.assertTrue(failed['error'].endswith('; folder %s kept' % real_ext), failed['error'])
            self.assertTrue(failed['retryable'])
            self.assertEqual((ext / 'README.md').read_text(), 'keep me\n')

        # Default remember writer never raises even when HARNESS_DIR is missing.
        with mock.patch.object(b, 'HARNESS_DIR', str(Path(harness_tmp.name) / 'no-such-dir')):
            self.manager.remember(real_ext)

    def test_import_inside_repo_skips_git_init(self):
        ext_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(ext_tmp.cleanup)
        sub = Path(ext_tmp.name) / 'repo' / 'sub'
        sub.mkdir(parents=True)
        managed = Path(ext_tmp.name) / 'repo' / 'managed'
        managed.mkdir(parents=True)
        (managed / 'hx').write_text('#!/bin/sh\n')
        (managed / 'hx').chmod(0o755)
        (managed / '.claude' / 'harness').mkdir(parents=True)
        (managed / '.claude' / 'harness' / 'config.json').write_text('{}')

        remember = mock.Mock()
        self.manager = b.NewProjects(home=self.tmp.name, runner=self.runner, ready=lambda s: True,
                                     config_path=str(Path(self.tmp.name) / 'claude.json'), remember=remember)

        real_sub = os.path.realpath(str(sub))
        jid1 = self.manager.submit(dict(mode='import', path=str(sub), name='sub', request_key='sub'))['job_id']
        res1 = self.wait(jid1)
        self.assertEqual(res1['state'], 'done')
        self.assertEqual([(s['name'], s['state']) for s in res1['steps']], [('install', 'done'), ('launch', 'done')])
        self.assertEqual(self.calls[0][0], ['git', '-C', real_sub, 'rev-parse', '--is-inside-work-tree'])
        self.assertEqual(self.calls[1][0], [b.sys.executable, '/fake/install.py',
                                            '--project-dir', real_sub, '--name', 'sub'])
        self.assertFalse(any(argv[:2] == ['git', 'init'] for argv, _ in self.calls))
        remember.assert_called_once_with(real_sub)

        self.calls.clear()
        real_managed = os.path.realpath(str(managed))
        jid2 = self.manager.submit(dict(mode='import', path=str(managed), name='managed', request_key='managed'))['job_id']
        res2 = self.wait(jid2)
        self.assertEqual(res2['state'], 'done')
        self.assertEqual([(s['name'], s['state']) for s in res2['steps']], [('update', 'done'), ('launch', 'done')])
        self.assertEqual(self.calls[0][0], ['git', '-C', real_managed, 'rev-parse', '--is-inside-work-tree'])
        self.assertEqual(self.calls[1][0], ['./hx', 'update'])
        remember.assert_any_call(real_managed)

    def test_import_windows_path_converted(self):
        with mock.patch.object(b.os.path, 'isdir', return_value=True):
            self.assertEqual(b.import_target(r'E:\Code\My App', self.manager.home, [self.manager.home], '/fake'),
                             '/mnt/e/Code/My App')
            self.assertEqual(b.import_target('X:/a/b', self.manager.home, [self.manager.home], '/fake'),
                             '/mnt/x/a/b')

            remember = mock.Mock()
            self.manager = b.NewProjects(home=self.tmp.name, runner=self.runner, ready=lambda s: True,
                                         config_path=str(Path(self.tmp.name) / 'claude.json'), remember=remember)
            jid = self.manager.submit(dict(mode='import', path=r'E:\Code\App', name='App', request_key='win'))['job_id']
            res = self.wait(jid)
            self.assertEqual(res['state'], 'done')
            self.assertEqual(res['path'], '/mnt/e/Code/App')
            self.assertEqual(self.calls[1][0], [b.sys.executable, '/fake/install.py',
                                                '--project-dir', '/mnt/e/Code/App', '--name', 'App'])
            remember.assert_called_once_with('/mnt/e/Code/App')

        tilde_dir = Path(self.tmp.name) / 'tilde_proj'
        tilde_dir.mkdir()
        self.assertEqual(b.import_target('~/tilde_proj', self.manager.home, [self.manager.home], '/fake'),
                         os.path.realpath(str(tilde_dir)))

    def test_import_refused_paths_name_the_rule(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        plain = Path(scratch.name) / 'plain.txt'
        plain.write_text('x')
        src = Path(scratch.name) / 'harness_src'
        src.mkdir()
        nested_root = Path(self.tmp.name) / 'work' / 'projects'
        nested_root.mkdir(parents=True)
        roots = [self.manager.home, str(nested_root)]

        cases = [
            (None, 'string'),
            (123, 'string'),
            ('', 'empty'),
            ('/tmp/bad\x00path', 'NUL'),
            ('relative/path', 'relative'),
            ('C:relative', 'relative'),
            (str(Path(scratch.name) / 'missing'), 'directory'),
            (str(plain), 'directory'),
            ('/', 'filesystem root'),
            (self.manager.home, 'home'),
            ('~', 'home'),
            ('/mnt/c', 'drive mount root'),
            ('C:\\', 'drive mount root'),
            ('D:/', 'drive mount root'),
            ('C:\\Windows', 'Windows'),
            ('c:\\windows\\System32', 'Windows'),
            ('C:\\Program Files', 'Windows'),
            ('/mnt/d/program files (x86)/Tool', 'Windows'),
            ('C:\\ProgramData\\Cache', 'Windows'),
            ('/proc', 'system directory /proc'),
            ('/proc/1', 'system directory /proc'),
            ('/sys', 'system directory /sys'),
            ('/dev', 'system directory /dev'),
            ('/etc', 'system directory /etc'),
            ('/usr/local', 'system directory /usr'),
            (str(nested_root), 'project root'),
            (str(nested_root.parent), 'project root'),
            (str(src), 'harness source'),
        ]
        for raw, pattern in cases:
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, pattern):
                    b.import_target(raw, self.manager.home, roots, str(src))

        good = Path(scratch.name) / 'good'
        good.mkdir()
        for bad_name in ('bad name', '../escape', '', None):
            with self.assertRaisesRegex(ValueError, 'invalid project name'):
                self.manager.submit(dict(mode='import', path=str(good), name=bad_name,
                                         request_key='bad-%r' % (bad_name,)))
        with mock.patch.object(b, 'tmux_has_session', return_value=True):
            with self.assertRaisesRegex(ValueError, 'a session named taken is already running'):
                self.manager.submit(dict(mode='import', path=str(good), name='taken', request_key='taken'))

    def test_import_does_not_loosen_new_clone_open(self):
        ext_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(ext_tmp.cleanup)
        ext = Path(ext_tmp.name) / 'My Ext.App'
        ext.mkdir()
        (ext / 'hx').write_text('#!/bin/sh\n')
        (ext / 'hx').chmod(0o755)
        missing = str(Path(ext_tmp.name) / 'gone')
        real_ext = os.path.realpath(str(ext))

        harness_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(harness_tmp.cleanup)
        cfg_path = Path(harness_tmp.name) / 'config.json'
        cfg_data = {'console': {'project_roots': ['~', str(ext_tmp.name)],
                                'imported_projects': [str(ext), missing]}}
        cfg_path.write_text(json.dumps(cfg_data))

        with mock.patch.object(b, 'console_config', side_effect=lambda: json.loads(cfg_path.read_text())['console']):
            with self.assertRaisesRegex(ValueError, 'unknown project root_id'):
                self.manager.submit(dict(mode='new', root_id='r1', name='fresh', request_key='new-out'))
            with self.assertRaisesRegex(ValueError, 'unknown project root_id'):
                self.manager.submit(dict(mode='clone', root_id='r1', name='fresh',
                                         url='https://example.test/repo', request_key='clone-out'))

            listing = self.manager.listing()
            self.assertEqual(listing['folders'], [])
            self.assertEqual(listing['imported'], [dict(name='My-Ext-App', path=real_ext, session=None)])
            self.assertNotIn('id', listing['imported'][0])
            # Missing imported path was skipped and config.json was not rewritten.
            self.assertEqual(json.loads(cfg_path.read_text()), cfg_data)

            with self.assertRaisesRegex(ValueError, 'folder scan expired'):
                self.manager.submit(dict(mode='open', scan_id=listing['scan_id'],
                                         folder_id='nonexistent', request_key='open-bad'))
            with self.assertRaisesRegex(ValueError, 'folder scan expired'):
                self.manager.submit(dict(mode='open', scan_id=listing['scan_id'],
                                         path=str(ext), request_key='open-no-id'))

        with mock.patch.object(b, 'console_config', return_value={'project_roots': [str(ext_tmp.name)]}):
            with self.assertRaisesRegex(ValueError, 'unknown project root_id'):
                self.manager.submit(dict(mode='new', name='fresh', request_key='new-only-out'))


class ProjectActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.root = self.home / 'projects'
        self.root.mkdir()
        self.path = self.root / 'demo'
        self.path.mkdir()
        (self.path / 'keep.txt').write_text('keep me')
        self.alive, self.cmd, self.tick = True, 'bash', 0
        self.calls, self.fail_kill, self.exit_shell = [], False, True
        projects = b.NewProjects(home=str(self.home))
        projects.roots = lambda: [dict(path=str(self.root))]
        self.actions = b.ProjectActions(projects, tmux_runner=self.tmux,
                                       clock=lambda: self.tick, sleep=self.sleep)
        patches = [mock.patch.object(b, 'session_project', return_value=str(self.path)),
                   mock.patch.object(b, 'project_installer', return_value=str(self.home / 'source' / 'install.py')),
                   mock.patch.object(b, 'OPEN_SESSIONS_FILE', str(self.home / 'state' / 'open.json')),
                   mock.patch.dict(os.environ, {'TMUX': ''}),
                   mock.patch.object(b, '_last_recorded_sessions', None)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def sleep(self, duration):
        self.tick += duration

    def tmux(self, *args):
        self.calls.append(args)
        if args[0] == 'has-session':
            if not self.alive:
                raise ValueError('no session')
            return b''
        if args[0] == 'kill-session':
            if self.fail_kill:
                raise ValueError('kill failed')
            self.alive = False
        if args[0] == 'display-message':
            if args[-1] == '#{session_name}':
                return b'console'
            return self.cmd.encode()
        if args[0] == 'capture-pane':
            return getattr(self, 'screen', '❯\n').encode()
        if args[0] == 'send-keys' and args[-1] == 'Enter' and self.exit_shell:
            self.cmd = 'bash'
        return b''

    def wait(self, response):
        for _ in range(500):
            status = self.actions.status(response['job_id'])
            if status['state'] != 'running':
                return status
            time.sleep(.002)
        self.fail('job did not complete')

    def test_exit_then_kill_and_restore_removed(self):
        os.makedirs(os.path.dirname(b.OPEN_SESSIONS_FILE))
        Path(b.OPEN_SESSIONS_FILE).write_text(json.dumps([dict(name='demo'), dict(name='other')]))
        self.cmd = 'claude'
        status = self.wait(self.actions.close('demo'))
        self.assertEqual(status['state'], 'done')
        sends = [c for c in self.calls if c[0] in ('send-keys', 'kill-session')]
        self.assertEqual([c[-1] for c in sends], ['/exit', 'Enter', '=demo'])
        self.assertEqual(b.read_open_sessions(), [dict(name='other')])

    def test_exit_timeout_still_kills(self):
        self.cmd, self.exit_shell = 'node', False
        self.assertEqual(self.wait(self.actions.close('demo'))['state'], 'done')
        self.assertEqual(self.tick, 15)
        self.assertFalse(self.alive)

    def test_busy_needs_force_and_trust_not_busy(self):
        self.cmd, self.screen = 'claude', 'Doing work'
        self.assertEqual(self.actions.close('demo'), dict(needs_confirm='busy'))
        self.screen = 'Trust folder?'
        self.assertFalse(self.actions.busy('demo'))
        self.screen = 'Doing work'
        self.assertEqual(self.wait(self.actions.close('demo', True))['state'], 'done')

    def test_own_source_and_tmux_refused(self):
        with mock.patch.object(b, 'project_installer', return_value=str(self.path / 'install.py')):
            with self.assertRaisesRegex(ValueError, 'own session'):
                self.actions.close('demo')
        with mock.patch.dict(os.environ, {'TMUX': 'server,123,0'}):
            with self.assertRaisesRegex(ValueError, 'own session'):
                self.actions.close('console')

    def test_preview_no_git_and_unsafe_paths(self):
        p = self.actions.preview('demo')
        self.assertEqual(p['warnings'], ['not a git repository'])
        link = self.root / 'link'
        link.symlink_to(self.path, target_is_directory=True)
        for path in [self.home, self.root, link, self.home / 'elsewhere']:
            with self.subTest(path=path), mock.patch.object(b, 'session_project', return_value=str(path)):
                with self.assertRaises(ValueError):
                    self.actions.preview('demo')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.path), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout

    def test_git_dirty_unpushed_stash(self):
        self.git('init')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('add', '.')
        self.git('commit', '-m', 'local commit')
        (self.path / 'keep.txt').write_text('stash content')
        self.git('stash', 'push', '-m', 'saved work')
        (self.path / 'dirty.txt').write_text('dirty')
        warnings = self.actions.preview('demo')['warnings']
        for text in ['dirty.txt', 'local commit', 'saved work']:
            self.assertTrue(any(text in line for line in warnings), warnings)
        # A local tracking ref exercises the upstream-specific query without networking.
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.git('config', 'remote.origin.url', '.')
        self.git('config', 'remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*')
        branch = self.git('branch', '--show-current').strip()
        self.git('config', 'branch.' + branch + '.remote', 'origin')
        self.git('config', 'branch.' + branch + '.merge', 'refs/heads/main')
        self.git('add', '.')
        self.git('commit', '-m', 'second local commit')
        self.assertTrue(any('second local commit' in line for line in self.actions.preview('demo')['warnings']))

    def test_wrong_name_expiry_and_single_use(self):
        p = self.actions.preview('demo')
        with self.assertRaisesRegex(ValueError, 'name does not match'):
            self.actions.delete(p['preview_id'], 'Demo')
        self.assertTrue(self.path.exists())
        self.tick = 600
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.actions.delete(p['preview_id'], 'demo')
        self.tick = 0
        self.assertEqual(self.wait(self.actions.delete(p['preview_id'], 'demo'))['state'], 'done')
        with self.assertRaisesRegex(ValueError, 'expired'):
            self.actions.delete(p['preview_id'], 'demo')

    def test_delete_moves_and_collision(self):
        destinations = []
        for _ in range(2):
            self.alive = True
            p = self.actions.preview('demo')
            with mock.patch.object(b.time, 'strftime', return_value='20260101-010101'):
                status = self.wait(self.actions.delete(p['preview_id'], 'demo'))
            self.assertEqual(status['state'], 'done', status)
            dest = Path(status['trash_path'])
            destinations.append(dest)
            self.assertEqual((dest / 'keep.txt').read_text(), 'keep me')
            self.assertFalse(self.path.exists())
            self.path.mkdir()
            (self.path / 'keep.txt').write_text('keep me')
        self.assertNotEqual(*destinations)
        self.assertEqual((self.home / '.harness-trash').stat().st_mode & 0o777, 0o700)

    def test_kill_failure_keeps_folder(self):
        p = self.actions.preview('demo')
        self.fail_kill = True
        self.assertEqual(self.wait(self.actions.delete(p['preview_id'], 'demo'))['state'], 'failed')
        self.assertEqual((self.path / 'keep.txt').read_text(), 'keep me')

    def test_changed_inode_rename_failure_and_symlink_trash(self):
        p = self.actions.preview('demo')
        self.path.rename(self.root / 'old')
        self.path.mkdir()
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.actions.delete(p['preview_id'], 'demo')
        p = self.actions.preview('demo')
        import errno
        with mock.patch.object(b.os, 'rename', side_effect=OSError(errno.EXDEV, 'different filesystem')):
            self.assertEqual(self.wait(self.actions.delete(p['preview_id'], 'demo'))['state'], 'failed')
        self.assertTrue(self.path.exists())
        self.alive = True
        (self.home / '.harness-trash').rmdir()
        (self.home / '.harness-trash').symlink_to(self.root, target_is_directory=True)
        p = self.actions.preview('demo')
        self.assertEqual(self.wait(self.actions.delete(p['preview_id'], 'demo'))['state'], 'failed')
        self.assertTrue(self.path.exists())

    def test_git_timeout_and_limit_are_warnings(self):
        def runner(args, **kwargs):
            if 'rev-parse' in args:
                return subprocess.CompletedProcess(args, 0, stdout='true\n')
            if 'status' in args:
                return subprocess.CompletedProcess(args, 0, stdout='?? file\n' * 23)
            raise subprocess.TimeoutExpired(args, 10)
        self.actions.runner = runner
        warnings = self.actions.warnings(str(self.path))
        self.assertIn('and 3 more', warnings)
        self.assertIn('Unpushed: git command failed', warnings)
        self.assertIn('Stash: git command failed', warnings)


class PermissionRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events = []
        self.path = os.path.join(self.tmp.name, 'perm.sock')
        self.registry = b.PermissionRegistry(lambda kind, **kw: self.events.append((kind, kw)), self.path)
        self.addCleanup(self.registry.close)

    def start(self):
        self.assertTrue(self.registry.start(), 'permission socket bind/lock failed')
        self.registry.ready()

    def submit(self, timeout=2, forever_ok=False):
        import socket
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(2)
        self.addCleanup(conn.close)
        conn.connect(self.path)
        conn.sendall(b.permission_transport.pack(dict(
            op='submit', tool='Bash', detail='private command', label='Bash(ls)',
            forever_ok=forever_ok, project_root='/different/project-A', project_name='project-A',
            session_id='session-A', timeout=timeout)))
        stream = conn.makefile('rb')
        self.addCleanup(stream.close)
        return conn, stream, b.permission_transport.read_line(stream)

    def wait_for(self, predicate):
        until = time.monotonic() + 2
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(0.005)
        self.fail('permission state did not settle')

    def test_cross_project_snapshot_and_first_decision(self):
        self.start()
        _, stream, queued = self.submit()
        self.assertEqual(queued, {'status': 'queued'})
        self.wait_for(lambda: len(self.events) == 1)
        entry = self.registry.snapshot()[0]
        self.assertEqual(entry['project_root'], '/different/project-A')
        self.assertEqual(self.events[0][0], 'permission')
        for capability, decision in [('forged', 'once'), (entry['capability'], 'forever')]:
            with self.assertRaises(ValueError):
                self.registry.decide(entry['permission'], capability, decision)
        self.registry.decide(entry['permission'], entry['capability'], 'deny')
        self.assertEqual(b.permission_transport.read_line(stream), {'decision': 'deny'})
        with self.assertRaises(ValueError):
            self.registry.decide(entry['permission'], entry['capability'], 'once')
        self.assertEqual(self.registry.snapshot(), [])
        self.assertEqual(self.events[-1], ('permissionresolved', dict(permission=entry['permission'], decision='deny')))

    def test_disconnect_cancels(self):
        self.start()
        conn, stream, _ = self.submit()
        self.wait_for(lambda: len(self.registry.snapshot()) == 1)
        stream.close()
        conn.close()
        self.wait_for(lambda: not self.registry.snapshot())
        self.assertEqual(self.events[-1][1]['decision'], 'cancelled')

    def test_two_prompts_independent(self):
        self.start()
        _, first, _ = self.submit(forever_ok=True)
        _, second, _ = self.submit()
        self.wait_for(lambda: len(self.registry.snapshot()) == 2)
        a, c = self.registry.snapshot()
        self.registry.decide(c['permission'], c['capability'], 'deny')
        self.registry.decide(a['permission'], a['capability'], 'forever')
        self.assertEqual(b.permission_transport.read_line(first)['decision'], 'forever')
        self.assertEqual(b.permission_transport.read_line(second)['decision'], 'deny')

    def test_expiry_and_late(self):
        self.start()
        _, stream, _ = self.submit(timeout=0.05)
        self.wait_for(lambda: bool(self.registry.snapshot()))
        entry = self.registry.snapshot()[0]
        self.assertEqual(b.permission_transport.read_line(stream), {'decision': 'timeout'})
        with self.assertRaises(ValueError):
            self.registry.decide(entry['permission'], entry['capability'], 'once')

    def test_heartbeat_expiry_and_overflow(self):
        self.start()
        self.registry.ready_at = time.monotonic() - 11
        _, _, status = self.submit()
        self.assertEqual(status, {'status': 'no_client'})
        self.registry.ready()
        self.registry.limit = 1
        _, _, status = self.submit()
        self.assertEqual(status, {'status': 'queued'})
        _, _, status = self.submit()
        self.assertEqual(status, {'status': 'no_client'})

    def test_second_owner_refused(self):
        self.start()
        other = b.PermissionRegistry(lambda *a, **k: None, self.path)
        self.addCleanup(other.close)
        self.assertFalse(other.start())
        _, _, status = self.submit()
        self.assertEqual(status, {'status': 'queued'})


class PermissionValidationTests(unittest.TestCase):
    """Exercise the decision boundary even in sandboxes that disallow bind()."""
    def setUp(self):
        self.events = []
        self.registry = b.PermissionRegistry(lambda kind, **kw: self.events.append((kind, kw)))
        self.conn = mock.Mock()
        self.entry = dict(permission='a', capability='secret', forever_ok=False, deadline=time.time()+10)
        self.registry.pending['a'] = dict(public=self.entry, until=time.monotonic()+10, conn=self.conn)

    def test_submit_without_listener(self):
        self.registry.pending.clear()
        self.registry.ready()
        message = dict(op='submit', tool='Bash', detail='ls', label='ls',
                       forever_ok=False, project_root='/project/A', project_name='A',
                       session_id='session-A', timeout=2)
        conn = mock.Mock()
        conn.makefile.return_value = io.BytesIO(b.permission_transport.pack(message))
        # The socket's only possible follow-up is cancellation, never a decision.
        with mock.patch.object(b.select, 'select', return_value=([conn], [], [])):
            self.registry.workers.acquire()
            self.registry._submit(conn)
        self.assertEqual(json.loads(conn.sendall.call_args_list[0].args[0]), {'status': 'queued'})
        self.assertEqual(self.events[0][0], 'permission')
        self.assertEqual(self.events[0][1]['project_root'], '/project/A')
        self.assertEqual(self.events[-1][1]['decision'], 'cancelled')
        self.assertEqual(self.registry.pending, {})

    def test_submit_queues_permission_notification(self):
        service = b.Service.__new__(b.Service)
        service.out = b.queue.Queue()
        service.generation = 1
        service.notify_off = []
        service.dropped = {}
        self.registry.emit = service.emit
        self.registry.pending.clear()
        self.registry.ready()
        message = dict(op='submit', tool='Bash', detail='PRIVATE_TOOL_DETAIL', label='Run command',
                       forever_ok=False, project_root='/project/A', project_name='A',
                       session_id='session-A', timeout=2)
        conn = mock.Mock()
        conn.makefile.return_value = io.BytesIO(b.permission_transport.pack(message))
        with mock.patch.object(b.select, 'select', return_value=([conn], [], [])):
            self.registry.workers.acquire()
            self.registry._submit(conn)
        frames = list(service.out.queue)
        notifications = [f for f in frames if f['type'] == 'notify']
        self.assertEqual(len(notifications), 1)
        toast = notifications[0]
        self.assertEqual(toast['kind'], 'permission')
        self.assertEqual(toast['title'], 'Claude wants to use Bash')
        self.assertEqual(toast['body'], 'A: Run command')
        self.assertNotIn('PRIVATE_TOOL_DETAIL', json.dumps(toast))
        self.assertNotIn('capability', toast)
        service.notify_off = ['permission']
        service.emit('permission', permission='muted', tool='Bash', project_name='A', label='Run')
        self.assertEqual(len([f for f in service.out.queue if f['type'] == 'notify']), 1)

    def test_submit_decides_through_web(self):
        self.registry.pending.clear()
        self.registry.ready()
        message = dict(op='submit', tool='Read', detail='/a', label='Read',
                       forever_ok=True, project_root='/project/A', project_name='A',
                       session_id='session-A', timeout=2)
        conn = mock.Mock()
        conn.makefile.return_value = io.BytesIO(b.permission_transport.pack(message))
        def emit(kind, **kw):
            self.events.append((kind, kw))
            if kind == 'permission':
                self.registry.decide(kw['permission'], kw['capability'], 'forever')
        self.registry.emit = emit
        self.registry.workers.acquire()
        self.registry._submit(conn)
        self.assertEqual([json.loads(c.args[0]) for c in conn.sendall.call_args_list],
                         [{'status': 'queued'}, {'decision': 'forever'}])
        self.assertEqual(self.registry.pending, {})

    def test_lock_excludes_second_owner_without_socket_bind(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'perm.sock')
            first = b.PermissionRegistry(lambda *a, **k: None, path)
            second = b.PermissionRegistry(lambda *a, **k: None, path)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            listener = mock.Mock()
            listener.bind.side_effect = lambda p: Path(p).touch(mode=0o600)
            with mock.patch.object(b.socket, 'socket', return_value=listener), \
                    mock.patch.object(first, '_accept'):
                self.assertTrue(first.start())
                self.assertFalse(second.start())
            self.assertIsNotNone(first.lock_fd)

    def test_forgery_replay_and_forever(self):
        for key, decision in [('forged', 'once'), ('secret', 'forever'), ('secret', 'invalid')]:
            with self.assertRaises(ValueError):
                self.registry.decide('a', key, decision)
        self.assertEqual(len(self.registry.snapshot()), 1)
        self.registry.decide('a', 'secret', 'once')
        self.conn.sendall.assert_called_once_with(b'{"decision": "once"}\n')
        with self.assertRaises(ValueError):
            self.registry.decide('a', 'secret', 'deny')
        self.assertEqual(len(self.events), 1)

    def test_late_rejected_without_change(self):
        self.registry.pending['a']['until'] = time.monotonic() - 1
        with self.assertRaises(ValueError):
            self.registry.decide('a', 'secret', 'once')
        self.assertIn('a', self.registry.pending)
        self.conn.sendall.assert_not_called()

    def test_concurrent_first_wins(self):
        answers = []
        def decide(decision):
            try:
                self.registry.decide('a', 'secret', decision)
                answers.append(decision)
            except ValueError:
                pass
        threads = [threading.Thread(target=decide, args=(d,)) for d in ('once', 'deny')]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(answers), 1)
        self.assertEqual(len(self.events), 1)

    def test_web_dispatch(self):
        service = b.Service.__new__(b.Service)
        service.generation = 1
        service.permissions = self.registry
        service.emit = lambda kind, **kw: self.events.append((kind, kw))
        def call(kind, **kw):
            # Web request ids are integers; the prompt id travels in 'permission'.
            service.handle(dict(v=b.VERSION, id=7, generation=1, session=None, pane=None, type=kind, **kw))
        call('permissionready')
        self.assertLess(time.monotonic() - self.registry.ready_at, 1)
        call('permissionsnapshot')
        self.assertEqual(self.events[-1][1]['permissions'][0]['permission'], 'a')
        call('permissiondecide', permission='a', capability='forged', decision='once')
        self.assertEqual(self.events[-1][0], 'error')
        call('permissiondecide', permission='a', capability='secret', decision='deny')
        self.assertEqual(self.events[-1][0], 'permissiondecide')
        self.assertEqual(self.events[-1][1]['request'], 7)
        self.assertEqual(self.events[-2], ('permissionresolved', dict(permission='a', decision='deny')))


class UnknownTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._reset_codex_cache)
        self._reset_codex_cache()

    def _reset_codex_cache(self):
        with b._CODEX_LIMITS_LOCK:
            b._CODEX_LIMITS.update(key=None, time=None, value=None)

    def _write_codex_log(self, home, record, name='rollout-1.jsonl', mtime=1000.0):
        day = os.path.join(home, 'sessions', '2026', '11', '23')
        os.makedirs(day, exist_ok=True)
        path = os.path.join(day, name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(json.dumps(record) + '\n')
        os.utime(path, (mtime, mtime))
        return path

    def _write_claude_cache(self, path, ts, pct=42):
        text = 'Claude Max\nCurrent session\n  %d%% used\n  Resets 3am (UTC)\n' % pct
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(dict(ts=ts, panel_text=text), f)

    def _write_session_status(self, root, tokens, ts, name='s1'):
        d = os.path.join(root, '.claude', 'harness', 'state', 'sessions')
        os.makedirs(d, exist_ok=True)
        rec = dict(v=1, session_id=name, pane='%1', tmux_socket='/sock',
                   tokens=tokens, zone='ok', model='claude-opus', busy='idle', time=ts)
        with open(os.path.join(d, name + '.json'), 'w', encoding='utf-8') as f:
            json.dump(rec, f)

    def _fake_system_open(self, stat_text, mem_text):
        import builtins
        real_open = builtins.open

        def fake_open(path, *args, **kwargs):
            if path == '/proc/stat':
                if isinstance(stat_text, BaseException):
                    raise stat_text
                return io.StringIO(stat_text)
            if path == '/proc/meminfo':
                if isinstance(mem_text, BaseException):
                    raise mem_text
                return io.StringIO(mem_text)
            return real_open(path, *args, **kwargs)

        return fake_open

    def test_unknown_absent_source_is_none(self):
        from types import SimpleNamespace
        for bad in (None, '5', True, False, float('nan'), float('inf'), float('-inf')):
            self.assertIsNone(b.finite_or_none(bad))
        self.assertIsNone(b.fresh_or_none(10, None, 60, 1000))
        self.assertIsNone(b.fresh_or_none(10, float('nan'), 60, 1000))
        self.assertIsNone(b.fresh_or_none(10, True, 60, 1000))
        self.assertIsNone(b.gemini_plan_reply(os.path.join(self.tmp.name, 'missing.tsv'), now=1000))
        with mock.patch.dict(os.environ, {'HARNESS_CLAUDE_QUOTA_CACHE': os.path.join(self.tmp.name, 'missing.json'),
                                          'CODEX_HOME': os.path.join(self.tmp.name, 'empty_codex')}):
            self.assertIsNone(b.claude_usage(now=1000))
            self.assertIsNone(b.codex_limits(now=1000))
        self.assertIsNone(b.session_status(self.tmp.name, {'%1'}, '/sock', now=1000))
        probe = SimpleNamespace(cpu_prev=None)
        fake_open = self._fake_system_open(FileNotFoundError('/proc/stat'), FileNotFoundError('/proc/meminfo'))
        with mock.patch('builtins.open', side_effect=fake_open), \
                mock.patch.object(b, 'command_text', return_value=''), \
                mock.patch.object(b, 'ai_entries', return_value=[]), \
                mock.patch.object(b, 'banners', return_value=[]), \
                mock.patch.object(b, 'agent_sources', return_value=[]):
            sys_reply = b.system_probe(probe, now=1000)
        self.assertIsNone(sys_reply['gpu'])
        self.assertIsNone(sys_reply['cpu'])
        self.assertIsNone(sys_reply['ram'])
        watch = b.ComfyWatch(SimpleNamespace(emit=lambda *a, **k: None), {})
        snap = watch.snapshot(now=1000)
        self.assertIsNone(snap['value'])
        self.assertIsNone(snap['max'])
        self.assertIsNone(snap['queue'])

    def test_codex_limits_read_windows_home_newest_wins(self):
        # Owner bug 2026-12-18: the Windows Codex logged 100% week; the console showed WSL's older 41%.
        wsl = os.path.expanduser('~/.codex')
        win_root = os.path.join(self.tmp.name, 'win_users')
        win_home = os.path.join(win_root, 'U', '.codex')
        self._reset_codex_cache()
        self._write_codex_log(win_home, {
            'timestamp': '2099-01-02T00:00:00Z',
            'payload': {'rate_limits': {'primary': {'used_percent': 100.0, 'window_minutes': 10080}}}
        }, mtime=4102531200.0)
        env = {k: v for k, v in os.environ.items() if k != 'CODEX_HOME'}
        env['HX_CODEX_WIN_GLOB'] = os.path.join(win_root, '*', '.codex')
        with mock.patch.dict(os.environ, env, clear=True):
            res = b.codex_limits(now=4102531200.0)
        self.assertIsNotNone(res, wsl)
        self.assertEqual(res['primary']['used_percent'], 100.0)
        self._reset_codex_cache()
        with mock.patch.dict(os.environ, {'CODEX_HOME': os.path.join(self.tmp.name, 'empty_cx'),
                                          'HX_CODEX_WIN_GLOB': os.path.join(win_root, '*', '.codex')}):
            self.assertIsNone(b.codex_limits(now=4102531200.0))  # CODEX_HOME set: Windows homes not read
        self._reset_codex_cache()

    def test_unknown_null_source_is_none(self):
        from types import SimpleNamespace
        ts_str = '2026-11-23T00:00:00Z'
        ts = b._parse_source_ts(ts_str)
        codex_home = os.path.join(self.tmp.name, 'codex_null')
        for i, bad in enumerate((None, 'bad', True)):
            self._reset_codex_cache()
            self._write_codex_log(codex_home, {
                'timestamp': ts_str,
                'payload': {'rate_limits': {'primary': {'used_percent': bad, 'window_minutes': 300, 'resets_at': ts + 600}}}
            }, mtime=1000.0 + i)
            with mock.patch.dict(os.environ, {'CODEX_HOME': codex_home}):
                res = b.codex_limits(now=ts)
            self.assertIsNotNone(res)
            self.assertIsNone(res['primary']['used_percent'])
        claude_path = os.path.join(self.tmp.name, 'claude_null.json')
        self._write_claude_cache(claude_path, ts=None, pct=25)
        with mock.patch.dict(os.environ, {'HARNESS_CLAUDE_QUOTA_CACHE': claude_path}):
            cu = b.claude_usage(now=1000)
        self.assertIsNotNone(cu)
        self.assertIsNone(cu['windows'][0]['used_percent'])
        proj = os.path.join(self.tmp.name, 'status_null')
        self._write_session_status(proj, tokens=None, ts=1000)
        with mock.patch.object(b, 'BOOT_ID_PATH', os.path.join(self.tmp.name, 'no_boot')):
            st = b.session_status(proj, {'%1'}, '/sock', now=1000)
        self.assertIsNotNone(st)
        self.assertIsNone(st['tokens'])
        watch = b.ComfyWatch(SimpleNamespace(emit=lambda *a, **k: None), {})
        watch.text(json.dumps({'type': 'progress', 'data': {'value': None, 'max': 'bad'}}), now=1000)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': None}}}}), now=1000)
        snap = watch.snapshot(now=1000)
        self.assertIsNone(snap['value'])
        self.assertIsNone(snap['max'])
        self.assertIsNone(snap['queue'])
        probe = SimpleNamespace(cpu_prev=None)
        fake_open = self._fake_system_open('cpu 100 0 100 800 0 0 0 0\n', 'MemTotal: 1024 kB\nMemAvailable: 512 kB\n')
        with mock.patch('builtins.open', side_effect=fake_open), \
                mock.patch.object(b, 'command_text', return_value='GPU, [N/A], 8192, NaN, 50'), \
                mock.patch.object(b, 'ai_entries', return_value=[]), \
                mock.patch.object(b, 'banners', return_value=[]), \
                mock.patch.object(b, 'agent_sources', return_value=[]):
            sys_reply = b.system_probe(probe, now=1000)
        self.assertIsNone(sys_reply['gpu']['used'])
        self.assertIsNone(sys_reply['gpu']['percent'])
        self.assertEqual(sys_reply['gpu']['total'], 8192.0 * 1024**2)
        self.assertEqual(sys_reply['gpu']['temperature'], 50.0)

    def test_unknown_error_invalidates_previous_value(self):
        from types import SimpleNamespace
        watch = b.ComfyWatch(SimpleNamespace(emit=lambda *a, **k: None), {})
        watch.base = 'http://127.0.0.1:8188'
        watch.text(json.dumps({'type': 'progress', 'data': {'value': 3, 'max': 10}}), now=1000)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': 2}}}}), now=1000)
        self.assertEqual((watch.snapshot(now=1005)['value'], watch.snapshot(now=1005)['max'], watch.snapshot(now=1005)['queue']),
                         (3, 10, 2))
        with mock.patch.object(b, 'http_json', side_effect=OSError('refused')):
            watch.text(json.dumps({'type': 'execution_start', 'data': {'prompt_id': 'p1'}}), now=1010)
        snap = watch.snapshot(now=1010)
        self.assertIsNone(snap['value'])
        self.assertIsNone(snap['max'])
        self.assertIsNone(snap['queue'])
        watch.text(json.dumps({'type': 'progress', 'data': {'value': 4, 'max': 10}}), now=1015)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': 1}}}}), now=1015)
        with mock.patch.object(b.socket, 'create_connection', side_effect=OSError('disconnected')):
            with self.assertRaises(OSError):
                watch.watch('127.0.0.1', 8188, 0)
        snap = watch.snapshot(now=1020)
        self.assertIsNone(snap['value'])
        self.assertIsNone(snap['max'])
        self.assertIsNone(snap['queue'])

        ts_str = '2026-11-23T00:00:00Z'
        ts = b._parse_source_ts(ts_str)
        codex_home = os.path.join(self.tmp.name, 'codex_err')
        self._write_codex_log(codex_home, {
            'timestamp': ts_str,
            'payload': {'rate_limits': {'primary': {'used_percent': 42, 'window_minutes': 300, 'resets_at': ts + 600}}}
        })
        with mock.patch.dict(os.environ, {'CODEX_HOME': codex_home}):
            self.assertEqual(b.codex_limits(now=ts)['primary']['used_percent'], 42)
            with mock.patch.object(b.glob, 'glob', side_effect=OSError('io error')):
                self.assertIsNone(b.codex_limits(now=ts + 1))
        self.assertIsNone(b._CODEX_LIMITS['value'])

        service = b.Service.__new__(b.Service)
        service.generation = 1
        service.out = b.queue.Queue()
        service.dropped = {}
        service.credit_lock = threading.Lock()
        service.init_replies()
        service.reply_waiting['status'] = [('$1', 'st1', '$1', '%1')]
        service.reply_running.add('status')
        with mock.patch.object(b, 'tmux_status', return_value=dict(fg='a', bg='b', segments=[])):
            service.reply_worker('status')
        self.assertIn(('status', '$1'), service.reply_last)
        service.reply_waiting['status'] = [('$1', 'st2', '$1', '%1')]
        service.reply_running.add('status')
        with mock.patch.object(b, 'tmux_status', side_effect=ValueError('boom')):
            service.reply_worker('status')
        self.assertNotIn(('status', '$1'), service.reply_last)

        probe = SimpleNamespace(cpu_prev=None)
        mem_ok = 'MemTotal: 1024 kB\nMemAvailable: 512 kB\n'
        with mock.patch.object(b, 'command_text', return_value=''), \
                mock.patch.object(b, 'ai_entries', return_value=[]), \
                mock.patch.object(b, 'banners', return_value=[]), \
                mock.patch.object(b, 'agent_sources', return_value=[]):
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 100 0 100 800 0 0 0 0\n', mem_ok)):
                b.system_probe(probe, now=1000)
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 150 0 150 900 0 0 0 0\n', mem_ok)):
                self.assertEqual(b.system_probe(probe, now=1005)['cpu'], 50.0)
            with mock.patch('builtins.open', side_effect=self._fake_system_open(OSError('stat err'), mem_ok)):
                errored = b.system_probe(probe, now=1010)
            self.assertIsNone(errored['cpu'])
            self.assertIsNone(probe.cpu_prev)
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 200 0 200 1000 0 0 0 0\n', mem_ok)):
                self.assertIsNone(b.system_probe(probe, now=1015)['cpu'])

    def test_unknown_stale_value_is_none(self):
        from types import SimpleNamespace
        self.assertGreater(b.MAX_AGE_S['gemini'], b.GEMINI_PLAN_STALE + 90)
        self.assertGreater(b.MAX_AGE_S['claude'], b.CLAUDE_QUOTA_STALE + 60)
        self.assertEqual(b.MAX_AGE_S, {'gemini': 600, 'claude': 900, 'codex': 60, 'status': 60, 'system': 60, 'comfy': 60})

        plan_path = os.path.join(self.tmp.name, 'plan.tsv')
        with open(plan_path, 'w', encoding='utf-8') as f:
            f.write('Gemini Models\tFive Hour Limit Remaining\t87%\t2026-11-27T13:11:54Z\n')
        os.utime(plan_path, (1000.0, 1000.0))
        self.assertEqual(b.gemini_plan_reply(plan_path, now=1300.0)['rows'][0]['used'], 13.0)
        self.assertIsNone(b.gemini_plan_reply(plan_path, now=1601.0)['rows'][0]['used'])
        self.assertEqual(b.gemini_plan_reply(plan_path, now=1390.0)['rows'][0]['used'], 13.0)  # mid-refresh: still shown

        claude_path = os.path.join(self.tmp.name, 'claude.json')
        self._write_claude_cache(claude_path, ts=1000.0, pct=42)
        with mock.patch.dict(os.environ, {'HARNESS_CLAUDE_QUOTA_CACHE': claude_path}):
            self.assertEqual(b.claude_usage(now=1900.0)['windows'][0]['used_percent'], 42)
            self.assertIsNone(b.claude_usage(now=1901.0)['windows'][0]['used_percent'])
            # A failed capture saves an empty panel over the good one: the last good reading stays shown,
            # still aged by its own as_of (Claude week shown black).
            with open(claude_path, 'w', encoding='utf-8') as f:
                json.dump(dict(ts=1800.0, panel_text=''), f)
            kept = b.claude_usage(now=1850.0)
            self.assertEqual((kept['as_of'], kept['windows'][0]['used_percent']), (1000.0, 42))
            self.assertIsNone(b.claude_usage(now=1901.0)['windows'][0]['used_percent'])
            # Past its reset (3am UTC = 10800) a window has started again: 0, not the pre-reset 100%.
            self._write_claude_cache(claude_path, ts=10500.0, pct=100)
            self.assertEqual(b.claude_usage(now=10799.0)['windows'][0]['used_percent'], 100)
            self.assertEqual(b.claude_usage(now=10800.0)['windows'][0]['used_percent'], 0)

        ts_str = '2026-11-23T00:00:00Z'
        ts = b._parse_source_ts(ts_str)
        codex_home = os.path.join(self.tmp.name, 'codex_stale')
        self._write_codex_log(codex_home, {
            'timestamp': ts_str,
            'payload': {'rate_limits': {'primary': {'used_percent': 55, 'window_minutes': 300, 'resets_at': ts + 600}}}
        })
        with mock.patch.dict(os.environ, {'CODEX_HOME': codex_home}):
            self.assertEqual(b.codex_limits(now=ts + 60)['primary']['used_percent'], 55)
            # Owner 2026-11-23: Codex limits are event-based; an hour-old value still shows.
            self.assertEqual(b.codex_limits(now=ts + 3600)['primary']['used_percent'], 55)

        proj = os.path.join(self.tmp.name, 'status_stale')
        self._write_session_status(proj, tokens=12345, ts=1000)
        with mock.patch.object(b, 'BOOT_ID_PATH', os.path.join(self.tmp.name, 'no_boot')):
            self.assertEqual(b.session_status(proj, {'%1'}, '/sock', now=1060)['tokens'], 12345)
            # Owner 2026-11-23: context tokens are event-based; an idle session keeps its value.
            self.assertEqual(b.session_status(proj, {'%1'}, '/sock', now=4600)['tokens'], 12345)

        probe = SimpleNamespace(cpu_prev=None)
        mem_ok = 'MemTotal: 1024 kB\nMemAvailable: 512 kB\n'
        with mock.patch.object(b, 'command_text', return_value='GPU, 1024, 8192, 25, 60'), \
                mock.patch.object(b, 'ai_entries', return_value=[]), \
                mock.patch.object(b, 'banners', return_value=[]), \
                mock.patch.object(b, 'agent_sources', return_value=[]):
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 100 0 100 800 0 0 0 0\n', mem_ok)):
                b.system_probe(probe, now=1000, source_ts=1000)
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 150 0 150 900 0 0 0 0\n', mem_ok)):
                fresh_sys = b.system_probe(probe, now=1060, source_ts=1000)
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 200 0 200 1000 0 0 0 0\n', mem_ok)):
                stale_sys = b.system_probe(probe, now=1061, source_ts=1000)
        self.assertEqual(fresh_sys['gpu']['percent'], 25.0)
        self.assertEqual(fresh_sys['ram']['used'], 512 * 1024)
        self.assertEqual(fresh_sys['cpu'], 50.0)
        for key in ('used', 'total', 'percent', 'temperature'):
            self.assertIsNone(stale_sys['gpu'][key])
        self.assertIsNone(stale_sys['ram']['total'])
        self.assertIsNone(stale_sys['ram']['used'])
        self.assertIsNone(stale_sys['cpu'])

        watch = b.ComfyWatch(SimpleNamespace(emit=lambda *a, **k: None), {})
        watch.text(json.dumps({'type': 'progress', 'data': {'value': 2, 'max': 5}}), now=1000)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': 1}}}}), now=1000)
        fresh_c = watch.snapshot(now=1060)
        stale_c = watch.snapshot(now=1061)
        self.assertEqual((fresh_c['value'], fresh_c['max'], fresh_c['queue']), (2, 5, 1))
        self.assertEqual((stale_c['value'], stale_c['max'], stale_c['queue']), (None, None, None))

    def test_unknown_explicit_zero_stays_zero(self):
        from types import SimpleNamespace
        self.assertEqual(b.finite_or_none(0), 0)
        self.assertIs(type(b.finite_or_none(0)), int)
        self.assertEqual(b.fresh_or_none(0, 1000, 60, 1060), 0)

        plan_path = os.path.join(self.tmp.name, 'plan_zero.tsv')
        with open(plan_path, 'w', encoding='utf-8') as f:
            f.write('Gemini Models\tFive Hour Limit Remaining\t100%\t2026-11-27T13:11:54Z\n')
        os.utime(plan_path, (1000.0, 1000.0))
        self.assertEqual(b.gemini_plan_reply(plan_path, now=1010.0)['rows'][0]['used'], 0.0)

        promo = os.path.join(self.tmp.name, 'claude_promo.json')
        panel = ('  Current session · 2x\n    \u258c      0% used\n\n  Current week (all models) · Up to 2x\n'
                 '    \u2588\u2588\u2588   22% used\n  Resets Dec 25, 4am (America/Los_Angeles) · day 5 of 7\n\n'
                 '  Current week (Fable)\n    \u2588   13% used\n  Resets Dec 25, 4am (America/Los_Angeles)\n')
        with open(promo, 'w', encoding='utf-8') as f:
            json.dump(dict(ts=1000.0, panel_text=panel), f)
        with mock.patch.dict(os.environ, {'HARNESS_CLAUDE_QUOTA_CACHE': promo}):
            rows = {w['name']: w for w in b.claude_usage(now=1010.0)['windows']}
        self.assertEqual(rows['Current session']['used_percent'], 0)
        self.assertEqual(rows['This week']['used_percent'], 22)
        self.assertEqual(rows['Fable']['used_percent'], 13)
        claude_path = os.path.join(self.tmp.name, 'claude_zero.json')
        self._write_claude_cache(claude_path, ts=1000.0, pct=0)
        with mock.patch.dict(os.environ, {'HARNESS_CLAUDE_QUOTA_CACHE': claude_path}):
            self.assertEqual(b.claude_usage(now=1010.0)['windows'][0]['used_percent'], 0)

        ts_str = '2026-11-23T00:00:00Z'
        ts = b._parse_source_ts(ts_str)
        codex_home = os.path.join(self.tmp.name, 'codex_zero')
        self._write_codex_log(codex_home, {
            'timestamp': ts_str,
            'payload': {'rate_limits': {'primary': {'used_percent': 0, 'window_minutes': 300, 'resets_at': ts + 600}}}
        })
        with mock.patch.dict(os.environ, {'CODEX_HOME': codex_home}):
            self.assertEqual(b.codex_limits(now=ts + 10)['primary']['used_percent'], 0)

        proj = os.path.join(self.tmp.name, 'status_zero')
        self._write_session_status(proj, tokens=0, ts=1000)
        with mock.patch.object(b, 'BOOT_ID_PATH', os.path.join(self.tmp.name, 'no_boot')):
            self.assertEqual(b.session_status(proj, {'%1'}, '/sock', now=1010)['tokens'], 0)

        probe = SimpleNamespace(cpu_prev=None)
        mem_zero = 'MemTotal: 1024 kB\nMemAvailable: 1024 kB\n'
        with mock.patch.object(b, 'command_text', return_value='GPU, 0, 8192, 0, 0'), \
                mock.patch.object(b, 'ai_entries', return_value=[]), \
                mock.patch.object(b, 'banners', return_value=[]), \
                mock.patch.object(b, 'agent_sources', return_value=[]):
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 100 0 100 800 0 0 0 0\n', mem_zero)):
                b.system_probe(probe, now=1000)
            with mock.patch('builtins.open', side_effect=self._fake_system_open('cpu 100 0 100 900 0 0 0 0\n', mem_zero)):
                zero_sys = b.system_probe(probe, now=1010)
        self.assertEqual(zero_sys['gpu']['used'], 0.0)
        self.assertEqual(zero_sys['gpu']['percent'], 0.0)
        self.assertEqual(zero_sys['gpu']['temperature'], 0.0)
        self.assertEqual(zero_sys['ram']['used'], 0)
        self.assertEqual(zero_sys['cpu'], 0.0)

        watch = b.ComfyWatch(SimpleNamespace(emit=lambda *a, **k: None), {})
        watch.text(json.dumps({'type': 'progress', 'data': {'value': 0, 'max': 0}}), now=1000)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': 0}}}}), now=1000)
        snap = watch.snapshot(now=1010)
        self.assertEqual((snap['value'], snap['max'], snap['queue']), (0, 0, 0))

        graph = b.CoreGraph()
        ev = b.core_events({'type': 'turn.completed', 'usage': {'input_tokens': 0, 'output_tokens': 0}},
                           'cx-1', 'codex', graph, self.tmp.name)
        self.assertEqual(ev[0]['tokenDelta'], 0)

    def test_unknown_partial_token_total_not_complete(self):
        from types import SimpleNamespace
        graph = b.CoreGraph()
        ok = b.core_events({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}},
                           'cx-1', 'codex', graph, self.tmp.name)
        self.assertEqual(ok[0]['tokenDelta'], 15)
        for bad_usage in (
            {'input_tokens': 10},
            {'input_tokens': 10, 'output_tokens': None},
            {'input_tokens': 10, 'output_tokens': '5'},
            {'input_tokens': True, 'output_tokens': 5},
        ):
            rec = {'message': {'content': [{'type': 'thinking'}], 'usage': bad_usage}}
            ev = b.core_events(rec, 'main', 'main', graph, self.tmp.name)
            self.assertEqual(len(ev), 1)
            self.assertIsNone(ev[0]['tokenDelta'])
            turn = b.core_events({'type': 'turn.completed', 'usage': bad_usage},
                                 'cx-1', 'codex', graph, self.tmp.name)
            self.assertEqual(turn, [])

        def run_tick(window_rows):
            pushes = []
            feed = b.CoreFeed(SimpleNamespace(emit=lambda kind, **fields: pushes.append(dict(type=kind, **fields))))
            feed.session, feed.epoch, feed.scanned, feed.last = '$1', 1, 10.5, 0.0
            g = feed.graphs.setdefault(None, b.CoreGraph())
            g.checked = 10.5
            feed.sent = g.revision
            feed.window = list(window_rows)
            feed.tick(10.5, '$1', 1)
            return pushes[-1]['window']

        complete_w = run_tick([(10.0, 1, 10), (10.1, 1, 5)])
        self.assertEqual(complete_w['tokens'], 15)
        self.assertFalse(complete_w.get('partial'))
        partial_w = run_tick([(10.0, 1, 10), (10.1, 1, None)])
        self.assertTrue(partial_w['tokens'] is None or partial_w.get('partial') is True)
        none_w = run_tick([(10.0, 1, None)])
        self.assertIsNone(none_w['tokens'])

        for extra_record, expect_merged, expect_partial in (
            ({'seq': 65, 'message': {'content': [{'type': 'thinking'}], 'usage': {'input_tokens': 3, 'output_tokens': None}}},
             None, True),
            ({'seq': 65, 'type': 'turn.completed', 'usage': {'input_tokens': 2, 'output_tokens': 3}},
             15, False),
        ):
            transcript = os.path.join(self.tmp.name, 'core_%s.jsonl' % expect_partial)
            open(transcript, 'w', encoding='utf-8').close()
            cursor = b.CoreCursor()
            cursor.poll(transcript)
            with open(transcript, 'a', encoding='utf-8') as f:
                for i in range(64):
                    f.write(json.dumps({'seq': i, 'type': 'turn.completed',
                                        'usage': {'input_tokens': 5, 'output_tokens': 5}}) + '\n')
                f.write(json.dumps(extra_record) + '\n')
            pushes = []
            feed = b.CoreFeed(SimpleNamespace(emit=lambda kind, **fields: pushes.append(dict(type=kind, **fields))))
            feed.session, feed.epoch, feed.scanned, feed.last = '$1', 1, 10.5, 0.0
            feed.root = self.tmp.name
            feed.sources = [(transcript, 'main', 'main')]
            feed.cursors[transcript] = cursor
            g = feed.graphs.setdefault(self.tmp.name, b.CoreGraph())
            g.checked = 10.5
            feed.sent = g.revision
            feed.tick(10.5, '$1', 1)
            msg = pushes[-1]
            self.assertEqual(len(msg['events']), 64)
            self.assertEqual(msg['events'][-1]['tokenDelta'], expect_merged)
            if expect_partial:
                self.assertTrue(msg['window']['tokens'] is None or msg['window'].get('partial') is True)
            else:
                self.assertEqual(msg['window']['tokens'], 645)
                self.assertFalse(msg['window'].get('partial'))

    def test_unknown_gemini_model_without_data_used_none(self):
        from types import SimpleNamespace
        harness = os.path.join(self.tmp.name, 'gemini_harness')
        d1 = os.path.join(self.tmp.name, 'state1')
        d2 = os.path.join(self.tmp.name, 'state2')
        os.makedirs(harness, exist_ok=True)
        os.makedirs(d1, exist_ok=True)
        os.makedirs(d2, exist_ok=True)
        route_path = os.path.join(harness, 'route.py')
        per_dir = {
            d1: {'reset': 2000, 'models': [
                {'model': 'gemini-no-data', 'used': None, 'limit': 20, 'limited': False},
                {'model': 'gemini-missing-key', 'limit': 20, 'limited': False},
                {'model': 'gemini-zero', 'used': 0, 'limit': 500, 'limited': False},
                {'model': 'gemini-active', 'used': None, 'limit': 100, 'limited': False},
            ]},
            d2: {'reset': 2000, 'models': [
                {'model': 'gemini-no-data', 'used': None, 'limit': 20, 'limited': False},
                {'model': 'gemini-missing-key', 'limit': 20, 'limited': False},
                {'model': 'gemini-zero', 'used': 0, 'limit': 500, 'limited': False},
                {'model': 'gemini-active', 'used': 4, 'limit': 100, 'limited': False},
            ]},
        }
        fake_route = SimpleNamespace(gemini_usage=lambda state, limits=None: per_dir[state])
        with mock.patch.object(b, 'HARNESS_DIR', harness), \
                mock.patch.dict(b._ROUTE, {route_path: fake_route}, clear=True), \
                mock.patch.object(b, 'gemini_state_dirs', return_value=[d1, d2]):
            reply = b.gemini_usage_reply()
        rows = {m['model']: m for m in reply['models']}
        self.assertIsNone(rows['gemini-no-data']['used'])
        self.assertIsNone(rows['gemini-missing-key']['used'])
        self.assertEqual(rows['gemini-zero']['used'], 0)
        self.assertEqual(rows['gemini-active']['used'], 4)

    def test_unknown_comfy_progress_queue_none(self):
        from types import SimpleNamespace
        frames = []
        watch = b.ComfyWatch(SimpleNamespace(emit=lambda kind, **fields: frames.append(fields)), {})
        watch.base = 'http://127.0.0.1:8188'
        init = watch.snapshot(now=1000)
        self.assertIsNone(init['value'])
        self.assertIsNone(init['max'])
        self.assertIsNone(init['queue'])
        watch.text(json.dumps({'type': 'progress', 'data': {'value': 3, 'max': 8}}), now=1000)
        watch.text(json.dumps({'type': 'status', 'data': {'status': {'exec_info': {'queue_remaining': 2}}}}), now=1000)
        mid = watch.snapshot(now=1005)
        self.assertEqual((mid['value'], mid['max'], mid['queue']), (3, 8, 2))
        frames.clear()
        with mock.patch.object(b, 'http_json', return_value={'queue_running': [], 'queue_pending': []}):
            watch.text(json.dumps({'type': 'execution_start', 'data': {'prompt_id': 'p1'}}), now=1010)
        self.assertTrue(frames)
        self.assertIsNone(frames[0]['value'])
        self.assertIsNone(frames[0]['max'])
        after_start = watch.snapshot(now=1010)
        self.assertIsNone(after_start['value'])
        self.assertIsNone(after_start['max'])
        self.assertEqual(after_start['queue'], 0)
        watch.text(json.dumps({'type': 'progress', 'data': {}}), now=1015)
        watch.text(json.dumps({'type': 'status', 'data': {}}), now=1015)
        missing = watch.snapshot(now=1015)
        self.assertIsNone(missing['value'])
        self.assertIsNone(missing['max'])
        self.assertIsNone(missing['queue'])


class SizeCapTests(unittest.TestCase):
    def test_review_lists_truncate_complete_wire_envelope(self):
        for kind, key in [('review_images', 'images'), ('review_comments', 'comments')]:
            with self.subTest(kind=kind), mock.patch.object(b, 'MAX_FRAME', 1024):
                rows = [{'path': str(i), 'text': '界' * 100} for i in range(20)]
                message = dict(type=kind, id=42, generation=1, session='$1', **{key: rows})
                frame = b.encode(message)
                result = json.loads(frame[4:])
                self.assertLessEqual(len(frame) - 4, b.MAX_FRAME)
                self.assertEqual(result['id'], 42)
                self.assertTrue(result['truncated'])
                self.assertGreater(len(result[key]), 0)
                self.assertEqual(result[key], rows[:len(result[key])])
                self.assertEqual(len(message[key]), 20)
                # A single record larger than the limit must also return normally.
                result = json.loads(b.encode(dict(message, **{key: [{'text': 'x' * 3000}]}))[4:])
                self.assertEqual(result[key], [])
                self.assertTrue(result['truncated'])

    def test_cap_oversized_unicode_string(self):
        reply = {'text': '界🙂' * b.MAX_STATUS_BYTES, 'required': None}
        b.cap_reply(reply, b.MAX_STATUS_BYTES, [])
        self.assertLessEqual(b.json_size(reply), b.MAX_STATUS_BYTES)
        self.assertTrue(reply['text'].endswith('…'))
        self.assertEqual(reply['text'].encode().decode(), reply['text'])
        self.assertIn('required', reply)
        self.assertTrue(reply['truncated'])

    def test_cap_rows_per_kind(self):
        for kind, key, cap, marker in (
            ('limits', 'rows', b.MAX_LIMITS_ROWS_PER_PROVIDER, 'truncated_rows'),
            ('system', 'ai', b.MAX_SYSTEM_ROWS_PER_COLLECTION, 'truncated_rows'),
            ('core_activity', 'events', b.MAX_ACTIVITY_EVENTS, 'truncated_events'),
            ('status', 'statuses', b.MAX_STATUS_COUNT, 'truncated_rows'),
        ):
            with self.subTest(kind=kind):
                rows = [{'time': i} for i in range(cap + 5)]
                source = {key: rows}
                result = b.telemetry_reply(kind, source)
                self.assertEqual(result[key], rows[-cap:])
                self.assertEqual(result[marker], {'kept': cap, 'total': cap + 5})
                self.assertIs(result['truncated'], True)
                self.assertEqual(len(source[key]), cap + 5)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log'
            path.write_bytes(b'first\nsecond\nthird\n')
            self.assertEqual(b.read_tail_bounded(path, len(b'second\nthird\n')), (b'second\nthird\n', False))
            self.assertEqual(b.read_tail_bounded(path, len(b'econd\nthird\n')), (b'third\n', False))

    def test_comfy_image_still_capped_8mib(self):
        watch = b.ComfyWatch(mock.Mock(), {})
        watch.image(b'x' * (b.MAX_COMFY_IMAGE_B64_BYTES * 3 // 4 + 1), 'image/png')
        self.assertNotIn('image', watch.snapshot())
        self.assertEqual(watch.snapshot()['error'], 'Image exceeds 8 MB base64 limit')
        watch.image(b'abc', 'image/png')
        watch.update(prompt='界' * b.MAX_COMFY_META_BYTES)
        result = watch.snapshot()
        self.assertEqual(result.pop('image'), 'YWJj')
        self.assertLessEqual(b.json_size(result), b.MAX_COMFY_META_BYTES)
        self.assertTrue(result['prompt'].endswith('…'))

    def test_graph_no_dangling_edges_after_node_cut(self):
        count = b.MAX_GRAPH_NODES + 10
        nodes = [dict(id=i, name=str(i), files=[]) for i in range(count)]
        links = [[i, j, 1] for i in range(count) for j in range(i + 1, min(count, i + 5))]
        result = b.telemetry_reply('core_graph', dict(status='ready', clusters=nodes, links=links))
        self.assertEqual(len(result['clusters']), b.MAX_GRAPH_NODES)
        ids = {node['id'] for node in result['clusters']}
        self.assertTrue(all(a in ids and c in ids for a, c, _ in result['links']))
        self.assertLessEqual(len(result['links']), b.MAX_GRAPH_EDGES)
        self.assertIn('truncated_nodes', result)
        self.assertIn('truncated_edges', result)
        nodes = [dict(id=i, name='界' * b.MAX_GRAPH_BYTES, files=[]) for i in range(3)]
        result = b.telemetry_reply('core_graph', dict(clusters=nodes, links=[[0, 1, 1], [1, 2, 1]]))
        ids = {node['id'] for node in result['clusters']}
        self.assertTrue(all(a in ids and c in ids for a, c, _ in result['links']))
        self.assertLessEqual(b.json_size(result), b.MAX_GRAPH_BYTES)

    def test_aggregate_null_after_cut(self):
        events = [dict(tokenDelta=i) for i in range(b.MAX_ACTIVITY_EVENTS + 5)]
        full = sum(row['tokenDelta'] for row in events)
        result = b.telemetry_reply('core_activity', dict(events=events, window=dict(tokens=full)))
        self.assertEqual(result['window']['tokens'], full)
        self.assertNotEqual(result['window']['tokens'], sum(row['tokenDelta'] for row in result['events']))
        cursor = b.CoreCursor()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'activity.jsonl'
            path.write_bytes(b'')
            cursor.poll(path)
            with path.open('ab') as stream:
                stream.write(b' ' * b.MAX_LOG_TAIL_BYTES + b'\n{}\n')
            self.assertEqual(cursor.poll(path), [{}])
            self.assertFalse(cursor.complete)

    def test_over_bound_file_read_gives_null_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for cap in (b.MAX_STATUS_FILE_BYTES, b.MAX_GRAPH_FILE_BYTES):
                path = root / str(cap)
                with path.open('wb') as stream:
                    stream.truncate(cap + 1)
                self.assertIsNone(b.read_bounded(path, cap))
            sessions = root / '.claude/harness/state/sessions'
            sessions.mkdir(parents=True)
            with (sessions / 'large.json').open('wb') as stream:
                stream.truncate(b.MAX_STATUS_FILE_BYTES + 1)
            self.assertIsNone(b.session_status(str(root), set(), 'test'))
            graph_dir = root / 'graphify-out'
            graph_dir.mkdir()
            with (graph_dir / 'graph.json').open('wb') as stream:
                stream.truncate(b.MAX_GRAPH_FILE_BYTES + 1)
            graph = b.CoreGraph()
            graph.refresh(str(root), 1)
            self.assertEqual(graph.value, dict(status='missing', clusters=[], links=[]))

    def test_under_cap_reply_unchanged(self):
        fixtures = {
            'limits': dict(codex=dict(primary=dict(used_percent=0), secondary=None)),
            'status': dict(tokens=0, zone='green', model='test', busy='idle', time=1),
            'system': dict(cpu=None, ram=None, gpu=None, ai=[], agents=[], banners=[]),
            'comfy': dict(value=0, max=1, queue=None, prompt='', image='YWJj'),
            'core_activity': dict(events=[dict(toolDelta=1)], window=dict(tokens=None)),
            'core_graph': dict(status='ready', clusters=[dict(id=1, files=[])], links=[]),
        }
        for kind, expected in fixtures.items():
            with self.subTest(kind=kind):
                actual = b.telemetry_reply(kind, expected)
                self.assertEqual(actual, expected)
                self.assertNotIn('truncated', actual)
                self.assertIs(b.cap_reply(expected, b.MAX_GRAPH_BYTES, []), expected)


class BugRefsSource(unittest.TestCase):
    def test_bug_refs_read_the_harness_source_inbox(self):
        # The #bug picker must find the harness repo from HARNESS_SOURCE / config source,
        # not from one account dir name.
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, 'install.py'), 'w').close()
            os.makedirs(os.path.join(d, 'docs', 'inbox'))
            with open(os.path.join(d, 'docs', 'inbox', 'ticket-one.md'), 'w') as f:
                f.write('# Picker test ticket\nstatus: open\n')
            service = b.Service.__new__(b.Service)
            with mock.patch.dict(os.environ, {'HARNESS_SOURCE': d}):
                refs = service.augmented_refs({'prefix': '#bug', 'query': ''})
            self.assertIn('ticket-one', json.dumps(refs))


class HarnessVersionTests(unittest.TestCase):
    def test_version_follows_config_json_changes(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'console'))
            config = os.path.join(d, 'config.json')
            fake = os.path.join(d, 'console', 'backend.py')
            with open(config, 'w') as f:
                json.dump({'harness_version': '1.0.1'}, f)
            os.utime(config, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
            with mock.patch.object(b, '__file__', fake):
                self.assertEqual(b.harness_version(), '1.0.1')
                self.assertEqual(b.harness_version(), '1.0.1')
                with open(config, 'w') as f:
                    json.dump({'harness_version': '1.0.2'}, f)
                os.utime(config, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
                self.assertEqual(b.harness_version(), '1.0.2')
                self.assertEqual(b.harness_version(), '1.0.2')
                os.remove(config)
                self.assertEqual(b.harness_version(), '')


class LastCheckpointLatestTests(unittest.TestCase):
    def checkpoint(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'RESUME.md')
            with open(path, 'w') as f:
                f.write(text)
            return b.last_checkpoint(path)

    def test_latest_is_last_dash_line(self):
        cp = self.checkpoint('## CP1 old (2026-11-01 10:00)\n- old\n\n## CP2 new (2026-11-02 10:00)\nbody text\n- first\n- second  \n\n')
        self.assertEqual(cp['latest'], 'second')
        self.assertEqual(cp['title'], 'CP2 new (2026-11-02 10:00)')

    def test_latest_none_without_dash_line(self):
        cp = self.checkpoint('## CP3 title\njust some body text\nmore text\n')
        self.assertIsNone(cp['latest'])
        self.assertEqual(cp['title'], 'CP3 title')

    def test_latest_none_for_header_only(self):
        cp = self.checkpoint('## CP4 only header\n')
        self.assertIsNone(cp['latest'])
        self.assertEqual(cp['title'], 'CP4 only header')

    def test_latest_truncated_to_160(self):
        cp = self.checkpoint('## CP5 long\n- ' + 'x' * 300 + '\n')
        self.assertEqual(len(cp['latest']), 160)
        self.assertEqual(cp['title'], 'CP5 long')


class RouteRunsReplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.runs = os.path.join(self.root, '.claude', 'harness', 'state', 'route', 'runs')
        patch = mock.patch.object(b, 'PROJECT', self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, name, report=None, raw=None):
        d = os.path.join(self.runs, name)
        os.makedirs(d)
        if raw is not None:
            with open(os.path.join(d, 'report.json'), 'wb') as f:
                f.write(raw)
        elif report is not None:
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump(report, f)
        return d

    @staticmethod
    def started_of(name):
        return int(time.mktime(time.strptime('-'.join(name.split('-')[:2]), '%Y%m%d-%H%M%S')))

    def row(self, name, report=None, raw=None):
        self.make(name, report, raw)
        [row] = b.routeruns_reply()['runs']
        return row

    def test_missing_directory_gives_empty_runs(self):
        self.assertEqual(b.routeruns_reply(), {'runs': []})

    def test_thirty_newest_first_with_variable_suffix(self):
        for i in range(33):
            self.make('20261001-1200%02d-1' % i, {'status': 'ok'})
        self.make('20261101-120000-9', {'status': 'ok'})
        self.make('20261101-120000-35', {'status': 'ok'})
        rows = b.routeruns_reply()['runs']
        expected = ['20261101-120000-35', '20261101-120000-9'] + ['20261001-1200%02d-1' % i for i in range(32, 4, -1)]
        self.assertEqual(len(rows), 30)
        self.assertEqual([r['run'] for r in rows], expected)
        self.assertLess([r['run'] for r in rows].index('20261101-120000-35'), [r['run'] for r in rows].index('20261101-120000-9'))

    def test_non_matching_names_and_files_skipped(self):
        self.make('20261101-120000-1', {'status': 'ok'})
        self.make('notarun', {'status': 'ok'})
        self.make('20261101-120000-x', {'status': 'ok'})
        self.make('20261101-120000-1.bak', {'status': 'ok'})
        with open(os.path.join(self.runs, '20261102-120000-1'), 'w') as f:
            f.write('{}')
        self.assertEqual([r['run'] for r in b.routeruns_reply()['runs']], ['20261101-120000-1'])

    def test_unreadable_rows(self):
        default = dict(status='unreadable', live=False, request=None, applied=None, lane=None, tag=None, slices=0, attempts=0, tokens=0, error=None,
                       started=self.started_of('20261101-120000-1'), ended=None)
        self.make('20261101-120000-1', raw=b'{not json')
        self.make('20261101-120000-2', raw=b'[1, 2]')
        self.make('20261101-120000-3')
        self.make('20261101-120000-4', raw=b'{"status": "ok\xff"}')
        rows = b.routeruns_reply()['runs']
        self.assertEqual([r['run'] for r in rows], ['20261101-120000-4', '20261101-120000-3', '20261101-120000-2', '20261101-120000-1'])
        for r in rows:
            self.assertEqual(r, dict(default, run=r['run']))

    def test_full_row_and_key_set(self):
        r = self.row('20261101-120000-1', {
            'status': 'done', 'request': 'x' * 5000, 'applied': True,
            'decision': {'lane': 'fast', 'tag': 'edit'},
            'slices': [{'attempts': 2}, {'attempts': 3}, 'junk'], 'report': {'tokens_by_provider': {'a': 10, 'b': 5}}})
        self.assertEqual(set(r), {'run', 'status', 'live', 'request', 'applied', 'lane', 'tag', 'slices', 'attempts', 'tokens', 'error', 'started', 'ended'})
        self.assertIs(r['live'], False)
        self.assertEqual(len(r['request']), 160)
        self.assertEqual((r['status'], r['applied'], r['lane'], r['tag']), ('done', True, 'fast', 'edit'))
        self.assertEqual((r['slices'], r['attempts'], r['tokens'], r['error']), (3, 5, 15, None))

    def test_wrong_types_give_defaults(self):
        r = self.row('20261101-120000-1', {
            'status': 5, 'request': ['x'], 'applied': 1, 'decision': 'fast', 'slices': {'a': 1},
            'report': {'tokens_by_provider': [1, 2]}, 'error': 7, 'errors': 'oops'})
        self.assertEqual(r, dict(run='20261101-120000-1', status=None, live=False, request=None, applied=None, lane=None, tag=None,
                                 slices=0, attempts=0, tokens=0, error=None, started=self.started_of('20261101-120000-1'),
                                 ended=int(os.path.getmtime(os.path.join(self.runs, '20261101-120000-1', 'report.json')))))
        shutil.rmtree(self.runs)
        r = self.row('20261101-120000-1', {'decision': {'lane': 1, 'tag': None}, 'slices': [{'attempts': '3'}, None],
                                           'report': 'x', 'applied': False})
        self.assertEqual((r['lane'], r['tag'], r['slices'], r['attempts'], r['tokens'], r['applied']), (None, None, 2, 0, 0, False))

    def test_providers_sharing_prefix_and_bools_count(self):
        shared = 'p' * 300
        r = self.row('20261101-120000-1', {
            'slices': [{'attempts': True}, {'attempts': 4}],
            'report': {'tokens_by_provider': {shared + 'a': 7, shared + 'b': 11, 'flag': True}}})
        self.assertEqual(r['tokens'], 18)
        self.assertEqual(r['attempts'], 4)

    def test_errors_list_gives_first_str_cut_to_200(self):
        r = self.row('20261101-120000-1', {'errors': [None, 3, 'e' * 500, 'second']})
        self.assertEqual(r['error'], 'e' * 200)
        shutil.rmtree(self.runs)
        r = self.row('20261101-120000-1', {'error': 'single', 'errors': ['other']})
        self.assertEqual(r['error'], 'single')

    def test_only_report_json_is_read(self):
        d = self.make('20261101-120000-1', {'status': 'ok'})
        for name in ('final.patch', 'other.txt'):
            with open(os.path.join(d, name), 'w') as f:
                f.write('MARKER-PATCH-BODY')
        opened = []
        real_open = open

        def spy(path, *a, **k):
            opened.append(os.fspath(path))
            return real_open(path, *a, **k)

        with mock.patch('builtins.open', spy):
            reply = b.routeruns_reply()
        self.assertNotIn('MARKER-PATCH-BODY', json.dumps(reply))
        self.assertEqual([os.path.basename(p) for p in opened], ['report.json'])

    def test_feed_reply_and_allowlist(self):
        self.make('20261101-120000-1', {'status': 'ok'})
        self.assertEqual(b.feed_reply('routeruns', {}), b.routeruns_reply())
        self.assertEqual(b.feed_reply('routeruns', {})['runs'][0]['run'], '20261101-120000-1')
        src = (Path(__file__).resolve().parents[2] / 'templates/console/backend.py').read_text()
        [line] = [l for l in src.splitlines() if 'kind in _SCOUT_REQUESTS + (' in l]
        self.assertIn("'routeruns'", line)
        self.assertNotIn("'routerun'", line)
        self.assertLess(line.index("'branches'"), line.index("'routeruns'"))

    routerun_keys = {'run', 'status', 'live', 'request_text', 'applied', 'error', 'decision', 'plan_slices',
                     'slices', 'calls', 'verdicts', 'tokens_by_provider', 'fallback', 'picks', 'evidence', 'started', 'ended',
                     'events'}

    def test_routerun_detail_and_evidence(self):
        run = '20261101-120000-1'
        prefix = 'p' * 300
        providers = {prefix + 'a' * 100: 7, prefix + 'b' * 100: 11}
        details = {str(i): i for i in range(49)}
        details['items'] = list(range(60))
        d = self.make(run, {
            'status': 'done', 'request': 'x' * 5000,
            'slices': [{'slice_id': 'first', 'id': 'ignored'}, {'id': 'second'}],
            'report': {'calls': [{'tokens': True}] + [{'tokens': i} for i in range(59)],
                       'tokens_by_provider': providers},
            'fallback': {'details': details},
        })
        marker = 'MARKER-ROUTERUN-PATCH-BODY'
        with open(os.path.join(d, 'final.patch'), 'w') as f:
            f.write(marker)

        with mock.patch('builtins.open', wraps=open) as opened:
            reply = b.routerun_reply(run)
        self.assertEqual([call.args[0] for call in opened.call_args_list], [os.path.join(d, 'report.json')])
        self.assertEqual(set(reply), self.routerun_keys)
        self.assertEqual(reply['run'], run)
        self.assertEqual(reply['request_text'], 'x' * 300)
        self.assertNotIn('request', reply)   # emit(kind, request=id, **fields) would collide
        self.assertEqual(len(reply['calls']), 40)
        self.assertIsNone(reply['calls'][0]['tokens'])
        self.assertEqual([row['id'] for row in reply['slices']], ['first', 'second'])
        self.assertEqual(reply['tokens_by_provider'], providers)
        self.assertEqual(reply['fallback'], {'details': dict(details, items=list(range(40)))})
        self.assertEqual(reply['evidence'], ['final.patch', 'report.json'])
        self.assertNotIn(marker, json.dumps(reply))

    def test_routerun_rejects_invalid_and_unknown_runs(self):
        with_newline = '20261101-120000-1\n'
        self.make(with_newline)
        for run in ('../x', None, '20260101-000000-1', with_newline):
            with self.subTest(run=run), self.assertRaises(ValueError):
                b.routerun_reply(run)

    def test_routerun_unreadable_report(self):
        for i, raw in enumerate((None, b'{not json', b'[]'), start=1):
            run = '20261101-120000-%d' % i
            with self.subTest(raw=raw):
                self.make(run, raw=raw)
                reply = b.routerun_reply(run)
                self.assertEqual(set(reply), self.routerun_keys)
                self.assertEqual(reply['status'], 'unreadable')
                self.assertEqual(reply['evidence'], ['report.json'] if raw is not None else [])

    def test_routerun_feed_reply(self):
        run = '20261101-120000-1'
        self.make(run, {'status': 'done'})
        expected = b.routerun_reply(run)
        self.assertEqual(b.feed_reply('routerun', {'run': run}), expected)

    def test_routerun_reply_events_tail(self):
        run = '20261101-120000-1'
        with tempfile.TemporaryDirectory() as scratch:
            root = os.path.realpath(scratch)
            d = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', run)
            os.makedirs(d)
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump({'status': 'done'}, f)
            with open(os.path.join(d, 'events.jsonl'), 'w', encoding='utf-8') as f:
                for seq in range(1, 251):
                    f.write(json.dumps({'v': 1, 'seq': seq, 'ts': 1700000000.5 + seq, 'run': run, 'type': 'attempt'}) + '\n')
            with mock.patch.object(b, 'PROJECT', root):
                reply = b.routerun_reply(run)
        self.assertEqual(len(reply['events']), 200)
        self.assertEqual([e['seq'] for e in reply['events']], list(range(51, 251)))
        self.assertEqual(reply['events'][0], {'v': 1, 'seq': 51, 'ts': 1700000051.5, 'run': run, 'type': 'attempt'})

    def test_routerun_reply_events_missing_file(self):
        run = '20261101-120000-1'
        with tempfile.TemporaryDirectory() as scratch:
            root = os.path.realpath(scratch)
            d = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', run)
            os.makedirs(d)
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump({'status': 'done'}, f)
            self.assertFalse(os.path.exists(os.path.join(d, 'events.jsonl')))
            with mock.patch.object(b, 'PROJECT', root):
                reply = b.routerun_reply(run)
        self.assertEqual(reply['events'], [])

    def test_routerun_reply_events_bad_lines_skipped(self):
        run = '20261101-120000-1'
        with tempfile.TemporaryDirectory() as scratch:
            root = os.path.realpath(scratch)
            d = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', run)
            os.makedirs(d)
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump({'status': 'done'}, f)
            lines = [
                json.dumps({'v': 1, 'seq': 1, 'ts': 1.5, 'run': run, 'type': 'start', 'ok': True}),
                '{not json',
                json.dumps([1, 2, 3]),
                '',
                json.dumps({'v': 1, 'seq': 2, 'ts': True, 'run': run, 'type': 'diag', 'text': 'x' * 5000}),
            ]
            with open(os.path.join(d, 'events.jsonl'), 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines) + '\n')
            with mock.patch.object(b, 'PROJECT', root):
                reply = b.routerun_reply(run)
        self.assertEqual([e['seq'] for e in reply['events']], [1, 2])
        self.assertEqual(reply['events'][0], {'v': 1, 'seq': 1, 'ts': 1.5, 'run': run, 'type': 'start', 'ok': True})
        self.assertEqual(reply['events'][1]['text'], 'x' * 300)
        self.assertNotIn('ts', reply['events'][1])
        self.assertEqual(reply['events'][1]['type'], 'diag')

    def test_routerun_reply_events_unicode_separator(self):
        run = '20261101-120000-1'
        with tempfile.TemporaryDirectory() as scratch:
            root = os.path.realpath(scratch)
            d = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', run)
            os.makedirs(d)
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump({'status': 'done'}, f)
            rec = {'v': 1, 'seq': 1, 'ts': 2.5, 'run': run, 'type': 'diag', 'msg': 'before\u2028after'}
            with open(os.path.join(d, 'events.jsonl'), 'w', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
            with mock.patch.object(b, 'PROJECT', root):
                reply = b.routerun_reply(run)
        self.assertEqual(len(reply['events']), 1)
        self.assertEqual(reply['events'][0], rec)

    def test_routerun_reply_events_window_boundary(self):
        run = '20261101-120000-1'
        orig_window = b.ROUTERUN_EVENTS_WINDOW
        with tempfile.TemporaryDirectory() as scratch:
            root = os.path.realpath(scratch)
            d = os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs', run)
            os.makedirs(d)
            with open(os.path.join(d, 'report.json'), 'w') as f:
                json.dump({'status': 'done'}, f)
            rec1 = (json.dumps({'v': 1, 'seq': 1, 'ts': 1.0, 'run': run, 'type': 'start', 'pad': 'a' * 40}) + '\n').encode('utf-8')
            rec2 = (json.dumps({'v': 1, 'seq': 2, 'ts': 2.0, 'run': run, 'type': 'attempt', 'pad': 'b' * 40}) + '\n').encode('utf-8')
            rec3 = (json.dumps({'v': 1, 'seq': 3, 'ts': 3.0, 'run': run, 'type': 'done', 'pad': 'c' * 40}) + '\n').encode('utf-8')
            with open(os.path.join(d, 'events.jsonl'), 'wb') as f:
                f.write(rec1 + rec2 + rec3)
            exact_window = len(rec2) + len(rec3)
            mid_window = len(rec3) + len(rec2) // 2
            with mock.patch.object(b, 'PROJECT', root):
                with mock.patch.object(b, 'ROUTERUN_EVENTS_WINDOW', exact_window):
                    exact_reply = b.routerun_reply(run)
                with mock.patch.object(b, 'ROUTERUN_EVENTS_WINDOW', mid_window):
                    mid_reply = b.routerun_reply(run)
        self.assertEqual(b.ROUTERUN_EVENTS_WINDOW, orig_window)
        self.assertEqual([e['seq'] for e in exact_reply['events']], [2, 3])
        self.assertEqual([e['seq'] for e in mid_reply['events']], [3])

    def test_live_state_in_routeruns_and_routerun(self):
        done_run = '20261101-120001-101'
        running_run = '20261101-120002-102'
        missing_run = '20261101-120003-103'
        self.make(done_run, {'status': 'done'})
        self.make(running_run, {'status': 'running', 'request': 'go'})
        self.make(missing_run)
        real_alive = b._route_run_alive

        for alive in (True, False):
            calls = []

            def stub(name, _alive=alive, _calls=calls):
                _calls.append(name)
                return _alive

            with self.subTest(alive=alive), mock.patch.object(b, '_route_run_alive', stub):
                rows = {r['run']: r for r in b.routeruns_reply()['runs']}
                self.assertNotIn(done_run, calls)
                self.assertEqual(set(calls), {running_run, missing_run})
                self.assertEqual((rows[done_run]['status'], rows[done_run]['live']), ('done', False))
                self.assertIs(rows[done_run]['live'], False)
                self.assertEqual(rows[running_run]['status'], 'running' if alive else 'stopped')
                self.assertIs(rows[running_run]['live'], alive)
                self.assertEqual(rows[missing_run], dict(
                    run=missing_run, status='starting' if alive else 'unreadable', live=alive,
                    request=None, applied=None, lane=None, tag=None, slices=0, attempts=0, tokens=0, error=None,
                    started=self.started_of(missing_run), ended=None))

                calls.clear()
                done_detail = b.routerun_reply(done_run)
                self.assertEqual(set(done_detail), self.routerun_keys)
                self.assertEqual(done_detail['status'], 'done')
                self.assertIs(done_detail['live'], False)
                self.assertEqual(calls, [])

                calls.clear()
                running_detail = b.routerun_reply(running_run)
                self.assertEqual(set(running_detail), self.routerun_keys)
                self.assertEqual(running_detail['status'], 'running' if alive else 'stopped')
                self.assertIs(running_detail['live'], alive)
                self.assertEqual(calls, [running_run])

                calls.clear()
                missing_detail = b.routerun_reply(missing_run)
                self.assertEqual(set(missing_detail), self.routerun_keys)
                self.assertEqual(missing_detail['status'], 'starting' if alive else 'unreadable')
                self.assertIs(missing_detail['live'], alive)
                self.assertEqual(calls, [missing_run])

            self.assertIs(b._route_run_alive, real_alive)

    def test_routerun_carries_picks_and_bounds_size(self):
        run1 = '20261101-120004-104'
        picks = {
            'applied': [{'step': 'planner', 'agent': 'planner', 'model': 'sol', 'effort': 'high'}],
            'dropped': [{'step': 'worker', 'agent': 'worker', 'model': 'sonnet', 'effort': 'high', 'reason': 'sonnet_ban'}],
            'typed': True,
        }
        self.make(run1, {'status': 'done', 'picks': picks})
        reply1 = b.routerun_reply(run1)
        self.assertEqual(set(reply1), self.routerun_keys)
        self.assertEqual(reply1['picks'], picks)

        run2 = '20261101-120005-105'
        self.make(run2, {'status': 'done', 'picks': 'not-a-dict'})
        self.assertIsNone(b.routerun_reply(run2)['picks'])

        run3 = '20261101-120006-106'
        big_picks = {
            'applied': [{'step': 'worker', 'detail': 'a' * 500, 'i': i} for i in range(60)],
            'dropped': [{'step': 'judge', 'detail': 'd' * 500, 'i': i} for i in range(60)],
            'typed': False,
        }
        for i in range(30):
            big_picks['extra_%d' % i] = 'x' * 500
        self.make(run3, {'status': 'done', 'picks': big_picks})
        reply3 = b.routerun_reply(run3)
        self.assertIsInstance(reply3['picks'], dict)
        self.assertLessEqual(len(reply3['picks']), 20)
        self.assertLessEqual(len(reply3['picks']['applied']), 40)
        self.assertLessEqual(len(json.dumps(reply3['picks']).encode('utf-8')), 8192)

    def test_started_ended_finished_run(self):
        run = '20261101-093015-7'
        d = self.make(run, {'status': 'done'})
        report = os.path.join(d, 'report.json')
        os.utime(report, (1700000000, 1700000123))
        expected_started = int(time.mktime(time.strptime('20261101-093015', '%Y%m%d-%H%M%S')))
        [r] = b.routeruns_reply()['runs']
        self.assertEqual(r['started'], expected_started)
        self.assertEqual(r['ended'], int(os.path.getmtime(report)))
        self.assertEqual(r['ended'], 1700000123)

    def test_started_ended_live_and_running_or_starting(self):
        live_run = '20261101-120001-201'
        starting_run = '20261101-120002-202'
        self.make(live_run, {'status': 'running'})
        self.make(starting_run)
        with mock.patch.object(b, '_route_run_alive', lambda name: True):
            rows = {r['run']: r for r in b.routeruns_reply()['runs']}
        self.assertIs(rows[live_run]['live'], True)
        self.assertEqual(rows[live_run]['status'], 'running')
        self.assertEqual(rows[starting_run]['status'], 'starting')
        for run in (live_run, starting_run):
            self.assertIsNone(rows[run]['ended'])
            self.assertIsInstance(rows[run]['started'], int)
            self.assertEqual(rows[run]['started'], self.started_of(run))
        for status in ('running', 'starting'):
            started, ended = b._run_times(live_run, os.path.join(self.runs, live_run, 'report.json'), False, status)
            self.assertIsNone(ended)
            self.assertEqual(started, self.started_of(live_run))

    def test_started_ended_unreadable_report(self):
        for i, raw in enumerate((b'{not json', b'[1]', b'{"status": "ok\xff"}'), start=1):
            run = '20261101-120000-%d' % i
            with self.subTest(raw=raw):
                d = self.make(run, raw=raw)
                os.utime(os.path.join(d, 'report.json'), (1700000000, 1700000000))
                rows = {r['run']: r for r in b.routeruns_reply()['runs']}
                self.assertEqual(rows[run]['status'], 'unreadable')
                self.assertIsNone(rows[run]['ended'])
                self.assertEqual(rows[run]['started'], self.started_of(run))
                detail = b.routerun_reply(run)
                self.assertIsNone(detail['ended'])

    def test_routerun_started_ended_finished_run(self):
        run = '20261102-235959-3'
        d = self.make(run, {'status': 'done'})
        report = os.path.join(d, 'report.json')
        os.utime(report, (1700000000, 1700000456))
        reply = b.routerun_reply(run)
        self.assertEqual(reply['started'], int(time.mktime(time.strptime('20261102-235959', '%Y%m%d-%H%M%S'))))
        self.assertEqual(reply['ended'], int(os.path.getmtime(report)))
        [row] = b.routeruns_reply()['runs']
        self.assertEqual((reply['started'], reply['ended']), (row['started'], row['ended']))

    def test_route_run_alive_direct(self):
        pid = os.getpid()
        try:
            with open('/proc/%d/cmdline' % pid, 'rb') as f:
                cmdline = f.read()
        except OSError:
            cmdline = b''
        self.assertIs(b._route_run_alive('20261101-120000-%d' % pid), b'route_run' in cmdline)
        self.assertIs(b._route_run_alive('20261101-120000-0'), False)


class RoutePickReplyTests(unittest.TestCase):
    def test_routepick_relays_options_and_pending(self):
        opts = {'rows': ['edit', 'ui'], 'planner': {'models': ['fable']}, 'worker': {'models': ['sonnet']}, 'judge': {'models': ['sol']}}
        pending = {'v': 1, 'at': 100, 'typed': '', 'row': 'edit', 'steps': {'planner': {'model': 'fable', 'effort': 'medium'}}}
        calls = []

        def fake(args, stdin=None):
            calls.append((list(args), stdin))
            if args[0] == 'options':
                return 0, json.dumps(opts)
            if args == ['show']:
                return 0, json.dumps(pending)
            raise AssertionError(args)

        reply = b.routepick_reply(row='edit', run=fake)
        self.assertEqual(reply, {'options': opts, 'pending': pending})
        self.assertEqual(calls, [(['options', '--row', 'edit'], None), (['show'], None)])

        calls.clear()

        def fake_empty(args, stdin=None):
            calls.append((list(args), stdin))
            return (0, json.dumps(opts)) if args == ['options'] else (0, 'null')

        self.assertEqual(b.routepick_reply(run=fake_empty), {'options': opts, 'pending': None})
        self.assertEqual(calls, [(['options'], None), (['show'], None)])

    def test_routepickset_passes_typed_and_steps_unchanged(self):
        calls = []
        steps = {'planner': {'model': 'neon', 'effort': 'high'}, 'worker': {'1': {'model': 'opus', 'effort': 'medium'}}}
        stored = {'v': 1, 'at': 123, 'typed': 'fallback', 'row': 'edit', 'steps': steps}

        def fake(args, stdin=None):
            calls.append((list(args), stdin))
            return 0, json.dumps(stored)

        msg = {'type': 'routepickset', 'id': 'req-1', 'row': 'edit', 'steps': steps, 'typed': ' fallback '}
        reply = b.routepickset_reply(msg, run=fake)
        self.assertEqual(reply, {'ok': True, 'pending': stored})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ['set'])
        self.assertEqual(json.loads(calls[0][1]), {'row': 'edit', 'steps': steps, 'typed': ' fallback '})

    def test_routepickclear_relays_ok(self):
        calls = []

        def fake(args, stdin=None):
            calls.append((list(args), stdin))
            return 0, json.dumps({'ok': True})

        self.assertEqual(b.routepickclear_reply(run=fake), {'ok': True})
        self.assertEqual(calls, [(['clear'], None)])

    def test_cli_exit_2_becomes_error_reply(self):
        err_msg = 'off-table pick requires typed fallback'
        fail = lambda args, stdin=None: (2, err_msg + '\n')

        self.assertEqual(b.routepick_reply(row='edit', run=fail), {'type': 'error', 'reason': err_msg})
        self.assertEqual(b.routepickset_reply({'row': 'edit', 'steps': {}, 'typed': ''}, run=fail),
                         {'type': 'error', 'reason': err_msg})
        self.assertEqual(b.routepickclear_reply(run=fail), {'type': 'error', 'reason': err_msg})

        def fail_show(args, stdin=None):
            return (0, '{"rows":[]}') if args[0] == 'options' else (2, 'show failed')

        self.assertEqual(b.routepick_reply(run=fail_show), {'type': 'error', 'reason': 'show failed'})

    def test_malformed_messages_refused_without_calling_runner(self):
        def boom(args, stdin=None):
            raise AssertionError('runner should not be called: %r' % (args,))

        for bad_row in (123, ['edit'], '--row', 'r' * 33, 'edit ui', 'edit\n'):
            with self.subTest(kind='routepick', row=bad_row):
                res = b.routepick_reply(row=bad_row, run=boom)
                self.assertEqual(res['type'], 'error')
                self.assertTrue(res['reason'])

        bad_msgs = [
            None,
            'not a dict',
            {'row': 42, 'steps': {}, 'typed': ''},
            {'row': '--bad', 'steps': {}, 'typed': ''},
            {'row': 'x' * 33, 'steps': {}, 'typed': ''},
            {'row': 'edit', 'steps': None, 'typed': ''},
            {'row': 'edit', 'steps': [], 'typed': ''},
            {'row': 'edit', 'steps': {}, 'typed': None},
            {'row': 'edit', 'steps': {}, 'typed': 123},
            {'row': 'edit', 'steps': {}, 'typed': True},
            {'row': 'edit', 'steps': {}, 'typed': 'a' * 17},
            {'row': 'edit', 'steps': {'big': 'x' * 4100}, 'typed': ''},
        ]
        for msg in bad_msgs:
            with self.subTest(kind='routepickset', msg=msg):
                res = b.routepickset_reply(msg, run=boom)
                self.assertEqual(res['type'], 'error')
                self.assertTrue(res['reason'])

    def test_feed_reply_whitelist_and_feed_probe_error(self):
        opts = {'rows': ['edit'], 'planner': {}, 'worker': {}, 'judge': {}}
        stored = {'v': 1, 'at': 1, 'typed': '', 'row': 'edit', 'steps': {}}

        def fake(args, stdin=None):
            if args[0] == 'options':
                return 0, json.dumps(opts)
            if args == ['show']:
                return 0, 'null'
            if args == ['set']:
                return 0, json.dumps(stored)
            if args == ['clear']:
                return 0, '{"ok": true}'
            return 2, 'bad'

        with mock.patch.object(b, '_pick_cli', fake):
            self.assertEqual(b.feed_reply('routepick', {'row': 'edit'}), {'options': opts, 'pending': None})
            self.assertEqual(b.feed_reply('routepickset', {'row': 'edit', 'steps': {}, 'typed': ''}),
                             {'ok': True, 'pending': stored})
            self.assertEqual(b.feed_reply('routepickclear', {}), {'ok': True})

        src = (Path(__file__).resolve().parents[2] / 'templates/console/backend.py').read_text()
        for kind in ("'routepick'", "'routepickset'", "'routepickclear'"):
            self.assertIn(kind, src)

        svc = b.Service.__new__(b.Service)
        svc.feed_lock = threading.Lock()
        svc.feed_busy = {'routepickset'}
        emitted = []
        svc.emit = lambda kind, **kw: emitted.append((kind, kw))
        with mock.patch.object(b, '_pick_cli', lambda args, stdin=None: (2, 'needs fallback')):
            svc.feed_probe('routepickset', {'id': 'req-9', 'row': 'edit', 'steps': {}, 'typed': ''})
        self.assertEqual(emitted, [('error', {'request': 'req-9', 'reason': 'needs fallback', 'message': 'needs fallback'})])
        self.assertNotIn('routepickset', svc.feed_busy)

    def test_pick_cli_invokes_route_run_with_timeout(self):
        proc = mock.Mock(returncode=0, stdout='{"ok":true}\n', stderr='')
        with mock.patch.object(b, 'PROJECT', '/tmp/proj'), \
             mock.patch.object(b.subprocess, 'run', return_value=proc) as run_mock:
            code, out = b._pick_cli(['set'], '{"row":null}')
        self.assertEqual((code, out), (0, '{"ok":true}\n'))
        argv = run_mock.call_args.args[0]
        self.assertEqual(argv, [b.sys.executable, '/tmp/proj/.claude/harness/route_run.py', 'pick', 'set'])
        self.assertEqual(run_mock.call_args.kwargs['input'], '{"row":null}')
        self.assertEqual(run_mock.call_args.kwargs['timeout'], 10)
        self.assertTrue(run_mock.call_args.kwargs['text'])

        with mock.patch.object(b.subprocess, 'run', side_effect=subprocess.TimeoutExpired('pick', 10)):
            code, out = b._pick_cli(['show'])
        self.assertNotEqual(code, 0)
        self.assertIn('timed out', out)


class Route_ProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = os.path.realpath(self.tmp.name)
        self.proj_a = os.path.join(root, 'proj_a')
        self.proj_b = os.path.join(root, 'proj_b')
        self.run_a = '20261101-120000-1'
        self.run_b = '20261102-120000-2'
        for proj, run_id, req in ((self.proj_a, self.run_a, 'from-a'), (self.proj_b, self.run_b, 'from-b')):
            run_dir = os.path.join(proj, '.claude', 'harness', 'state', 'route', 'runs', run_id)
            os.makedirs(run_dir)
            with open(os.path.join(run_dir, 'report.json'), 'w', encoding='utf-8') as f:
                json.dump({'status': 'done', 'request': req}, f)
        p_proj = mock.patch.object(b, 'PROJECT', self.proj_a)
        p_sess = mock.patch.object(
            b, 'session_project',
            side_effect=lambda session, fallback=True: self.proj_b if session == 'b' else None,
        )
        p_proj.start()
        p_sess.start()
        self.addCleanup(p_sess.stop)
        self.addCleanup(p_proj.stop)

    def test_routeruns_reply_session_project_lists_only_session_runs(self):
        runs = [r['run'] for r in b.routeruns_reply(session='b')['runs']]
        self.assertEqual(runs, [self.run_b])

    def test_routeruns_reply_falls_back_to_project(self):
        self.assertEqual([r['run'] for r in b.routeruns_reply()['runs']], [self.run_a])
        self.assertEqual([r['run'] for r in b.routeruns_reply(session='zz')['runs']], [self.run_a])

    def test_routerun_reply_session_project_finds_run(self):
        reply = b.routerun_reply(run=self.run_b, session='b')
        self.assertEqual(reply['run'], self.run_b)
        self.assertEqual(reply['request_text'], 'from-b')

    def test_route_project_falls_back_when_session_project_raises(self):
        with mock.patch.object(b, 'session_project', side_effect=RuntimeError('tmux down')):
            self.assertEqual(b._route_project('b'), self.proj_a)

    def test_routepick_session_project_default_runner_uses_session_route_run(self):
        route_run = os.path.join(self.proj_b, '.claude', 'harness', 'route_run.py')
        os.makedirs(os.path.dirname(route_run), exist_ok=True)
        with open(route_run, 'w', encoding='utf-8') as f:
            f.write('')
        procs = [
            mock.Mock(returncode=0, stdout='{"rows":["edit"]}', stderr=''),
            mock.Mock(returncode=0, stdout='null', stderr=''),
        ]
        with mock.patch.object(b.subprocess, 'run', side_effect=procs) as run_mock:
            reply = b.routepick_reply(session='b')
        self.assertEqual(reply, {'options': {'rows': ['edit']}, 'pending': None})
        self.assertEqual(run_mock.call_count, 2)
        for call in run_mock.call_args_list:
            self.assertIn(route_run, call.args[0])
            self.assertEqual(call.kwargs['cwd'], self.proj_b)


class JarvisIsolateEnvTests(unittest.TestCase):
    def env_with(self, cfg, base=None):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'config.json'), 'w') as f:
                json.dump(cfg, f)
            return b.voice_env(dict(base or {}, CLAUDE_CONFIG_DIR='/x'), harness_dir=d, home=d)

    def test_off_without_key(self):
        self.assertNotIn('JARVIS_ISOLATE', self.env_with({}))

    def test_offline_cuda_from_config(self):
        env = self.env_with({'jarvis_isolate': {'mode': 'offline', 'device': 'cuda'}})
        self.assertEqual((env['JARVIS_ISOLATE'], env['JARVIS_ISOLATE_MODE'], env['JARVIS_ISOLATE_DEVICE']),
                         ('1', 'offline', 'cuda'))

    def test_true_uses_defaults_and_env_wins(self):
        env = self.env_with({'jarvis_isolate': True})
        self.assertEqual(env['JARVIS_ISOLATE'], '1')
        self.assertNotIn('JARVIS_ISOLATE_MODE', env)
        env = self.env_with({'jarvis_isolate': {'mode': 'offline'}}, {'JARVIS_ISOLATE': '0'})
        self.assertEqual(env['JARVIS_ISOLATE'], '0')
        self.assertNotIn('JARVIS_ISOLATE_MODE', env)


class InventoryParkedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, 'project')
        os.makedirs(os.path.join(self.root, '.claude', 'harness', 'state'))

    def park(self, text):
        Path(self.root, '.claude', 'harness', 'state', 'parked').write_text(text)

    def row(self):
        line = ('$4 alpha ' + shlex.quote(self.root) + '\n').encode()
        with mock.patch.object(b, 'tmux', return_value=line), \
                mock.patch.object(b, 'record_open_sessions'), \
                mock.patch.object(b, 'session_status', return_value=None), \
                mock.patch.object(b, 'project_info', return_value=dict(ceiling=None, cp_time=None)), \
                mock.patch.object(b, 'project_models', return_value=[]):
            rows = b.inventory()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['path'], self.root)
        return rows[0]

    def test_inventory_parked_owner(self):
        self.park('1234 owner\n')
        self.assertEqual(self.row()['parked'], {'owner': True, 'until': 1234})

    def test_inventory_parked_timed_future(self):
        epoch = int(time.time()) + 3600
        self.park('%d\n' % epoch)
        self.assertEqual(self.row()['parked'], {'owner': False, 'until': epoch})

    def test_inventory_parked_timed_past_is_none(self):
        self.park('%d\n' % (int(time.time()) - 3600))
        self.assertIsNone(self.row()['parked'])
        self.park('1000\n')
        self.assertIsNone(b._read_parked(self.root, now=2000))
        self.assertIsNone(b._read_parked(self.root, now=1000))
        self.assertEqual(b._read_parked(self.root, now=999), {'owner': False, 'until': 1000})

    def test_inventory_parked_untimed_zero(self):
        self.park('0\n')
        self.assertEqual(self.row()['parked'], {'owner': False, 'until': 0})

    def test_inventory_parked_garbage_or_missing_is_none(self):
        self.assertIsNone(self.row()['parked'])
        self.assertIsNone(b._read_parked(os.path.join(self.tmp.name, 'absent')))
        for text in ('garbage text\n', '', '   \n', 'soon owner\n', '\xff\xfe'):
            self.park(text)
            self.assertIsNone(self.row()['parked'], text)
        Path(self.root, '.claude', 'harness', 'state', 'parked').write_bytes(b'\xff\xfe\x00')
        self.assertIsNone(self.row()['parked'])

    def test_inventory_route_run(self):
        def project(*runs):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            os.makedirs(os.path.join(tmp.name, '.claude', 'harness', 'state'))
            for name in runs:
                os.makedirs(os.path.join(tmp.name, '.claude', 'harness', 'state', 'route', 'runs', name))
            return tmp.name

        def route_run(root, live):
            self.root = root  # row() lists one session at this project path
            with mock.patch.object(b, '_route_run_alive', side_effect=lambda name: name in live) as alive:
                return self.row()['route_run'], alive.call_count

        # No runs directory: '' and the liveness check is not called.
        self.assertEqual(route_run(project(), ()), ('', 0))
        # One dead run.
        dead = '20261101-120000-200'
        self.assertEqual(route_run(project(dead), ())[0], '')
        # One live run, next to a newer dead run and a name that is not a run id.
        live = '20261101-120000-201'
        root = project(live, '20261101-120009-300', 'zz-not-a-run')
        self.assertEqual(route_run(root, (live, 'zz-not-a-run'))[0], live)
        # Two live runs with one start stamp: the suffix is compared as a number (10 > 9).
        older, newest = '20261101-120005-9', '20261101-120005-10'
        self.assertEqual(route_run(project(older, newest), (older, newest))[0], newest)
        # Two live runs with different stamps: the stamp is compared before the suffix.
        older, newest = '20261101-120005-900', '20261101-120006-1'
        self.assertEqual(route_run(project(older, newest), (older, newest))[0], newest)


class ArchivedFeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, 'announce')
        os.makedirs(self.dir)
        self.path = os.path.join(self.dir, 'archived.json')
        env = mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': self.dir})
        env.start()
        self.addCleanup(env.stop)

    def test_archivedset_writes_archived_json(self):
        reply = b.feed_reply('archivedset', {'names': ['alpha', 'beta']})
        self.assertEqual(reply, {'ok': True, 'names': ['alpha', 'beta']})
        with open(self.path) as f:
            self.assertEqual(json.load(f), ['alpha', 'beta'])

    def test_archived_reply_reads_file_and_missing_file(self):
        self.assertEqual(b.feed_reply('archived', {}), {'names': [], 'exists': False})
        Path(self.path).write_text(json.dumps(['alpha', 'gamma']))
        self.assertEqual(b.feed_reply('archived', {}), {'names': ['alpha', 'gamma'], 'exists': True})

    def test_archivedset_rejects_bad_names(self):
        bad = ['alpha', ['alpha', 3], ['alpha', ''], ['a/b'], ['a\nb']]
        for names in bad:
            reply = b.feed_reply('archivedset', {'names': names})
            self.assertEqual(reply.get('type'), 'error', names)
            self.assertFalse(os.path.exists(self.path), names)
        Path(self.path).write_text('["keep"]')
        for names in bad:
            reply = b.feed_reply('archivedset', {'names': names})
            self.assertEqual(reply.get('type'), 'error', names)
            self.assertEqual(Path(self.path).read_text(), '["keep"]', names)

    def test_inventory_archived_flag(self):
        Path(self.path).write_text(json.dumps(['alpha']))
        root = os.path.join(self.tmp.name, 'project')
        os.makedirs(root)
        lines = ('$4 alpha ' + shlex.quote(root) + '\n$5 beta ' + shlex.quote(root) + '\n').encode()
        with mock.patch.object(b, 'tmux', return_value=lines), \
                mock.patch.object(b, 'record_open_sessions'):
            rows = b.inventory()
        self.assertEqual({r['name']: r['archived'] for r in rows}, {'alpha': True, 'beta': False})
        self.assertIsNone(rows[0]['parked'])


class JobQueueReplyTests(unittest.TestCase):
    def test_jobqueue_reply_gpu_ok_cpu_fails(self):
        gpu = {'holders': [{'id': 'a', 'pid': 1}], 'queue': [{'id': 'b'}], 'last_watchdog_stop': 'x' * 400}
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'gpu_lease.py').write_text('import json\nprint(json.dumps(%r))\n' % (gpu,))
            Path(d, 'cpu_lease.py').write_text('import sys\nprint("{}")\nsys.exit(1)\n')
            old = b.HARNESS_DIR
            b.HARNESS_DIR = d
            try:
                reply = b.jobqueue_reply()
            finally:
                b.HARNESS_DIR = old
        expected = dict(gpu, last_watchdog_stop='x' * 300)
        self.assertEqual(reply['gpu'], expected)
        self.assertIsNone(reply['cpu'])
        self.assertEqual(len(reply['errors']), 1)
        self.assertEqual(set(reply), {'gpu', 'cpu', 'errors'})

    def test_jobqueue_reply_no_scripts(self):
        with tempfile.TemporaryDirectory() as d:
            old = b.HARNESS_DIR
            b.HARNESS_DIR = d
            try:
                reply = b.jobqueue_reply()
            finally:
                b.HARNESS_DIR = old
        self.assertIsNone(reply['gpu'])
        self.assertIsNone(reply['cpu'])
        self.assertEqual(len(reply['errors']), 2)


class ConsoleViewTests(unittest.TestCase):
    def write_stamp(self, d, view, n):
        Path(d, 'console_view').write_text(json.dumps({'view': view, 'n': n}))

    def frames(self, service):
        frames = []
        while not service.out.empty():
            frames.append(service.out.get_nowait())
        return [f for f in frames if f['type'] == 'ui']

    def test_console_view_emits_ui_frame(self):
        with tempfile.TemporaryDirectory() as d:
            check = b.ConsoleViewCheck(os.path.join(d, 'console_view'))
            service = OutputRecoveryTests().service()
            self.assertIsNone(check.emit_if_changed(service, now=0.0))
            self.write_stamp(d, 'ops', 1)
            self.assertEqual(check.emit_if_changed(service, now=10.0), 'ops')
            ui = self.frames(service)
            self.assertEqual(len(ui), 1)
            self.assertEqual(ui[0]['type'], 'ui')
            self.assertEqual(ui[0]['view'], 'ops')
            # Same n again: no frame.
            self.assertIsNone(check.emit_if_changed(service, now=20.0))
            self.assertEqual(self.frames(service), [])
            # Bad JSON: ignored.
            Path(d, 'console_view').write_text('{not json')
            self.assertIsNone(check.emit_if_changed(service, now=30.0))
            self.assertEqual(self.frames(service), [])
            # A new n emits one more frame.
            self.write_stamp(d, 'route', 2)
            self.assertEqual(check.emit_if_changed(service, now=40.0), 'route')
            self.assertEqual([f['view'] for f in self.frames(service)], ['route'])

    def test_console_view_ignores_stamp_present_at_start(self):
        with tempfile.TemporaryDirectory() as d:
            self.write_stamp(d, 'night', 5)
            check = b.ConsoleViewCheck(os.path.join(d, 'console_view'))
            service = OutputRecoveryTests().service()
            self.assertIsNone(check.emit_if_changed(service, now=0.0))
            self.assertIsNone(check.emit_if_changed(service, now=10.0))
            self.assertEqual(self.frames(service), [])
            self.write_stamp(d, 'voice', 6)
            self.assertEqual(check.emit_if_changed(service, now=20.0), 'voice')
            self.assertEqual([f['view'] for f in self.frames(service)], ['voice'])


class ModelAndProviderControlTests(unittest.TestCase):
    def project(self, d, on_fallback=()):
        os.makedirs(os.path.join(d, '.claude', 'harness'))
        Path(d, '.claude', 'harness', 'config.json').write_text(json.dumps({'models': {'on_fallback': list(on_fallback)}}))
        return d

    def runner(self, returncode=0, stderr=b''):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return mock.Mock(returncode=returncode, stdout=b'', stderr=stderr)
        return run, calls

    def test_build_models_set_argv_exact(self):
        self.assertEqual(b.build_models_set_argv('worker', 'opus', 'high'),
                         ['./hx', 'models', 'set', 'worker', '--model', 'opus', '--effort', 'high'])
        self.assertEqual(b.build_models_set_argv('main', 'fable', 'none'),
                         ['./hx', 'models', 'set', 'main', '--model', 'fable', '--effort', 'none'])
        with tempfile.TemporaryDirectory() as d:
            root = self.project(d)
            run, calls = self.runner()
            body = dict(project=root, role='worker', model='opus', effort='high')
            self.assertEqual(b.api_request('POST', '/api/models/set', body, run), {'ok': True})
            self.assertEqual(calls[0][0], ['./hx', 'models', 'set', 'worker', '--model', 'opus', '--effort', 'high'])
            self.assertEqual(calls[0][1]['cwd'], root)
            self.assertIs(calls[0][1]['shell'], False)
            self.assertTrue(calls[0][1]['timeout'] > 0)
            run, calls = self.runner(1, b'hx models: nope\n')
            self.assertEqual(b.api_request('POST', '/api/models/set', body, run),
                             {'ok': False, 'error': 'hx models: nope'})

    def test_build_models_fallback_argv_exact(self):
        self.assertEqual(b.build_models_fallback_argv('planner', True), ['./hx', 'models', 'fallback', 'on', 'planner'])
        self.assertEqual(b.build_models_fallback_argv('planner', False), ['./hx', 'models', 'fallback', 'off', 'planner'])
        for bad in ('on', 1, 0, None):
            with self.assertRaises(ValueError):
                b.build_models_fallback_argv('planner', bad)
        with tempfile.TemporaryDirectory() as d:
            root = self.project(d, ['tester'])
            run, calls = self.runner()
            self.assertEqual(b.api_request('POST', '/api/models/fallback', dict(project=root, role='tester', on=False), run),
                             {'ok': True})
            self.assertEqual(calls, [(['./hx', 'models', 'fallback', 'off', 'tester'], mock.ANY)])
            self.assertEqual(calls[0][1]['cwd'], root)
            state = b.api_request('GET', '/api/models/state?project=' + b.urllib.parse.quote(root))
            self.assertEqual(sorted(state), ['efforts', 'fallback', 'models', 'roles'])
            self.assertEqual(state['roles'], ['main', 'planner', 'explorer', 'worker', 'tester'])
            self.assertEqual(state['fallback'], dict(main=False, planner=False, explorer=False, worker=False, tester=True))

    def test_models_rejects_bad_role_model_effort(self):
        for role in ('route', '', 'worker; rm -rf /', '--model', '-worker', None, ['worker']):
            with self.assertRaises(ValueError):
                b.build_models_set_argv(role, 'opus', 'high')
            with self.assertRaises(ValueError):
                b.build_models_fallback_argv(role, True)
        for model in ('gpt-5', '', 'opus; id', '$(id)', '--fallback', '-opus', 'opus high', None):
            with self.assertRaises(ValueError):
                b.build_models_set_argv('worker', model, 'high')
        for effort in ('extreme', '', 'high|cat', '`id`', '--model', '-high', None):
            with self.assertRaises(ValueError):
                b.build_models_set_argv('worker', 'opus', effort)
        with self.assertRaises(ValueError):
            b.build_models_set_argv('main', 'inherit', 'high')
        with tempfile.TemporaryDirectory() as d:
            root = self.project(d)
            run, calls = self.runner()
            for body in (dict(project=root, role='worker; id', model='opus', effort='high'),
                         dict(project=root, role='worker', model='-opus', effort='high'),
                         dict(project=root, role='worker', model='opus', effort='$(id)'),
                         dict(project=os.path.join(root, 'missing'), role='worker', model='opus', effort='high')):
                reply = b.api_request('POST', '/api/models/set', body, run)
                self.assertIs(reply['ok'], False)
                self.assertTrue(reply['error'])
            self.assertEqual(calls, [])

    def test_build_provider_switch_argv_exact(self):
        self.assertEqual(b.build_provider_switch_argv('codex', False), ['./hx', 'provider', 'off', 'codex'])
        self.assertEqual(b.build_provider_switch_argv('gemini_free', True), ['./hx', 'provider', 'on', 'gemini_free'])
        run, calls = self.runner()
        self.assertEqual(b.api_request('POST', '/api/provider/switch', dict(name='gemini', on=False), run), {'ok': True})
        self.assertEqual(calls[0][0], ['./hx', 'provider', 'off', 'gemini'])
        self.assertIs(calls[0][1]['shell'], False)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'off.json')
            with mock.patch.dict(os.environ, {'HARNESS_PROVIDERS_FILE': path}):
                self.assertEqual(b.api_request('GET', '/api/providers/switches'),
                                 {'codex': {'on': True}, 'gemini': {'on': True}, 'gemini_free': {'on': True}})
                self.assertFalse(os.path.exists(path))
                Path(path).write_text(json.dumps({'codex': {'since': 1}, 'proposer': {}}))
                self.assertEqual(b.api_request('GET', '/api/providers/switches'),
                                 {'codex': {'on': False}, 'gemini': {'on': True}, 'gemini_free': {'on': True}})

    def test_provider_switch_rejects_bad_provider(self):
        for name in ('claude', 'openai', 'proposer', '', 'codex; id', '-codex', None):
            with self.assertRaises(ValueError):
                b.build_provider_switch_argv(name, True)
        for on in ('on', 'off', 1, 0, None):
            with self.assertRaises(ValueError):
                b.build_provider_switch_argv('codex', on)
        run, calls = self.runner()
        for body in (dict(name='claude', on=False), dict(name='codex', on='off'), None):
            reply = b.api_request('POST', '/api/provider/switch', body, run)
            self.assertIs(reply['ok'], False)
            self.assertTrue(reply['error'])
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
