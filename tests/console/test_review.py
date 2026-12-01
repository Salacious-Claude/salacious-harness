import concurrent.futures
import hashlib
import json
import os
import stat
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import importlib.util

spec = importlib.util.spec_from_file_location('review_store', Path(__file__).resolve().parents[2] / 'templates/console/review_store.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
ReviewStore = module.ReviewStore
PNG = b"\x89PNG\r\n\x1a\n"

CONFIG = {'review': {'roots': ['captures/**/*.png', 'assetfactory/qa/*/_sheet.jpg',
                              'assetfactory/characters/qa/**/*'],
                     'reports_json': [{'glob': 'assetfactory/reports/*.json', 'key': 'renders',
                                       'allowed_dirs': ['assetfactory/qa']}]}}



class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / 'captures/level/test.png'
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(PNG + b'image one')
        self.store = ReviewStore(self.root, CONFIG)
        self.data = dict(id=str(uuid.uuid4()), image='captures/level/test.png',
                         x=0.3, y=0.6, text='Fix this')

    def mixed_store(self):
        (self.root / 'voice.wav').write_bytes(b'RIFF0000WAVEaudio')
        (self.root / 'notes.txt').write_text('hello')
        return ReviewStore(self.root, {'review': {'roots': {
            'image': ['captures/**/*.png'], 'audio': ['voice.wav'], 'text': ['notes.txt']}}})

    def test_read_asset_kinds_and_single_read(self):
        store = self.mixed_store()
        for row in store.assets():
            with self.subTest(kind=row['kind']), patch.object(
                    store, '_asset_data', wraps=store._asset_data) as read:
                data, mime, kind = store.read_asset(row['path'])
                self.assertEqual(data, (self.root / row['path']).read_bytes())
                self.assertEqual(kind, row['kind'])
                self.assertEqual(mime, {'image': 'image/png', 'audio': 'audio/wav',
                                       'text': 'text/plain; charset=utf-8'}[kind])
                read.assert_called_once()
        for suffix, mime in [('md', 'text/plain; charset=utf-8'),
                             ('json', 'application/json'), ('yaml', 'application/yaml')]:
            path = self.root / ('note.' + suffix)
            path.write_text('{}')
            configured = ReviewStore(self.root, {'review': {'roots': {'text': [path.name]}}})
            self.assertEqual(configured.read_asset(path.name)[1], mime)

    def test_unreadable_comments_block_approval(self):
        row = self.store.assets()[0]
        self.store.directory.mkdir(parents=True)
        path = self.store.directory / (str(uuid.uuid4()) + '.json')
        for invalid in ('{', '[]', '{}', '[' * 100000):
            path.write_text(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.approve(row['path'], row['sha256'])
            self.assertEqual(self.store.comments(), [])
            self.assertEqual(self.store.queue(), [dict(row, open=0)])
        path.unlink()
        path.symlink_to(self.root / 'missing.json')
        with self.assertRaises(ValueError):
            self.store.approve(row['path'], row['sha256'])
        self.assertEqual(self.store.comments(), [])
        self.assertEqual(self.store.queue(), [dict(row, open=0)])

    def test_corrupt_stored_comment_fields_raise_value_error(self):
        saved = self.store.save(self.data)
        path = self.store.comment_path(saved['id'])
        record = json.loads(path.read_text())
        for key in ('status', 'sha256', 'text'):
            broken = dict(record)
            del broken[key]
            path.write_text(json.dumps(broken))
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    self.store.save(self.data)
                with self.assertRaises(ValueError):
                    self.store.set_status(saved['id'], 'done')

    def test_invalid_approvals_are_absent_and_replaceable(self):
        row = self.store.assets()[0]
        valid = self.store.approve(row['path'], row['sha256'])
        path = self.store._approval_path(row['path'])
        bad = ['{', '[]', 'null', '{}', '[' * 100000]
        for key in valid:
            missing = dict(valid)
            del missing[key]
            bad.append(json.dumps(missing))
            for value in (None, [], {}, True, 7):
                bad.append(json.dumps(dict(valid, **{key: value})))
        for raw in bad:
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertEqual(self.store.queue(), [dict(row, open=0)])
                self.assertEqual(self.store.completed(), [])
                approval = self.store.approve(row['path'], row['sha256'])
                self.assertEqual(json.loads(path.read_text()), approval)

    def test_noncanonical_asset_paths(self):
        row = self.store.assets()[0]
        self.store.approve(row['path'], row['sha256'])
        for asset in ('./' + row['path'], 'captures//level/test.png',
                      'captures/../captures/level/test.png',
                      row['path'].replace('/', '\\'), str(self.image)):
            for action in (lambda: self.store.approve(asset, row['sha256']),
                           lambda: self.store.reopen(asset),
                           lambda: self.store.comments(asset=asset),
                           lambda: self.store.comments(image=asset),
                           lambda: self.store.save(dict(self.data, image=asset)),
                           lambda: self.store.save(dict(id=str(uuid.uuid4()), asset=asset,
                                                        anchor={'x': 0, 'y': 0}, text='test'))):
                with self.subTest(asset=asset), self.assertRaises(ValueError):
                    action()
        self.assertEqual(len(self.store.completed()), 1)
        self.store.reopen(row['path'])
        self.assertEqual(self.store.completed(), [])

    def test_malformed_save_raises_value_error(self):
        modern = dict(id=str(uuid.uuid4()), asset=self.data['image'],
                      anchor={'x': 0, 'y': 0}, text='test')
        invalid = [None, [], 'record', 7]
        for record in (self.data, modern):
            for key in record:
                missing = dict(record)
                del missing[key]
                invalid.append(missing)
        invalid.extend(dict(modern, anchor=value) for value in (None, [], 'anchor', 7))
        invalid.extend(dict(self.data, id=value) for value in (None, [], {}, 7))
        for record in invalid:
            with self.subTest(record=record), self.assertRaises(ValueError):
                self.store.save(record)
        self.store.save(modern)
        with self.assertRaises(ValueError):
            self.store.save(dict(modern, anchor=None))

    def test_duplicate_save_normalizes_v1(self):
        self.store.directory.mkdir(parents=True)
        legacy = dict(self.data, version=1, status='open', created_at='2020-01-01',
                      sha256=self.store.assets()[0]['sha256'])
        path = self.store.comment_path(legacy['id'])
        path.write_text(json.dumps(legacy))
        before = path.read_bytes()
        expected = self.store.comments()[0]
        expected.pop('stale')
        self.assertEqual(self.store.save(self.data), expected)
        self.assertEqual(path.read_bytes(), before)

    def test_completed_counts_late_current_comments(self):
        row = self.store.assets()[0]
        approval = self.store.approve(row['path'], row['sha256'])
        saved = self.store.save(self.data)
        for status, count in (('open', 1), ('claimed', 1), ('done', 0)):
            self.store.set_status(saved['id'], status)
            self.assertEqual(self.store.completed(),
                             [dict(row, open=count, approved_at=approval['approved_at'])])
            self.assertEqual(self.store.queue(), [])
        path = self.store.comment_path(saved['id'])
        path.write_text(json.dumps(dict(saved, sha256='stale')))
        self.assertEqual(self.store.completed()[0]['open'], 0)

    def test_disk_text_anchor_defaults_end(self):
        store = self.mixed_store()
        saved = store.save(dict(id=str(uuid.uuid4()), asset='notes.txt',
                                anchor={'line': 2}, text='test'))
        path = store.comment_path(saved['id'])
        saved['anchor'].pop('end')
        path.write_text(json.dumps(saved))
        before = path.read_bytes()
        self.assertEqual(store.comments(asset='notes.txt')[0]['anchor'], {'line': 2, 'end': 2})
        self.assertEqual(path.read_bytes(), before)

    def test_v2_kinds_and_anchors(self):
        store = self.mixed_store()
        for asset, kind, anchor, expected in (
            (self.data['image'], 'image', {'x': 0, 'y': 1}, {'x': 0, 'y': 1}),
            ('voice.wav', 'audio', {'t': 2.5}, {'t': 2.5}),
            ('notes.txt', 'text', {'line': 2}, {'line': 2, 'end': 2}),
            ('notes.txt', 'text', {'line': 2, 'end': 4}, {'line': 2, 'end': 4}),
        ):
            record = store.save(dict(id=str(uuid.uuid4()), asset=asset, anchor=anchor, text='test'))
            self.assertEqual((record['version'], record['kind'], record['anchor']), (2, kind, expected))
            self.assertIn(record, [{k: v for k, v in c.items() if k != 'stale'}
                                   for c in store.comments(asset=asset)])
        for asset, anchors in (
            (self.data['image'], [{'t': 0}, {'x': 0, 'y': 0, 'z': 0}, {'x': True, 'y': 0},
                                 {'x': float('nan'), 'y': 0}, {'x': 0, 'y': float('inf')},
                                 {'x': -1, 'y': 0}, {'x': 0, 'y': 2}]),
            ('voice.wav', [{'x': 0, 'y': 0}, {'t': 0, 'end': 1}, {'t': True},
                           {'t': float('nan')}, {'t': float('inf')}, {'t': -1}]),
            ('notes.txt', [{'t': 0}, {'line': 1, 'extra': 0}, {'line': True},
                           {'line': 0}, {'line': 2, 'end': 1}, {'line': 1.0},
                           {'line': 1, 'end': False}, {'line': float('nan')}]),
        ):
            for anchor in anchors:
                with self.subTest(asset=asset, anchor=anchor), self.assertRaises(ValueError):
                    store.save(dict(id=str(uuid.uuid4()), asset=asset, anchor=anchor, text='test'))
        for changes in ({'kind': 'audio'}, {'sha256': 'old'}, {'asset': 'private.txt'}):
            with self.assertRaises(ValueError):
                store.save(dict(dict(id=str(uuid.uuid4()), asset=self.data['image'],
                                     anchor={'x': 0, 'y': 0}, text='test'), **changes))

    def test_v1_disk_preserved_and_status(self):
        self.store.directory.mkdir(parents=True)
        legacy = dict(self.data, version=1, status='open', created_at='2020-01-01',
                      sha256=self.store.assets()[0]['sha256'])
        path = self.store.comment_path(legacy['id'])
        path.write_text(json.dumps(legacy, indent=2))
        before = path.read_bytes()
        row = self.store.comments(image=self.data['image'])[0]
        self.assertEqual(row, dict(legacy, asset=legacy['image'], kind='image',
                                  anchor={'x': legacy['x'], 'y': legacy['y']}, stale=False))
        self.assertEqual(path.read_bytes(), before)
        self.store.set_status(legacy['id'], 'done')
        self.assertEqual(json.loads(path.read_text()), dict(legacy, status='done'))
        path.unlink()
        self.assertEqual(self.store.save(self.data)['version'], 2)
        self.assertEqual(json.loads(path.read_text())['version'], 2)

    def test_approval_lifecycle_all_kinds(self):
        store = self.mixed_store()
        for row in store.assets():
            asset, digest = row['path'], row['sha256']
            with self.assertRaisesRegex(ValueError, 'asset changed; reload'):
                store.approve(asset, 'old')
            anchor = {'image': {'x': 0, 'y': 0}, 'audio': {'t': 0}, 'text': {'line': 1}}[row['kind']]
            record = store.save(dict(id=str(uuid.uuid4()), asset=asset, anchor=anchor, text='fix'))
            for status in ('open', 'claimed'):
                store.set_status(record['id'], status)
                self.assertEqual(next(r for r in store.queue() if r['path'] == asset)['open'], 1)
                with self.assertRaises(ValueError):
                    store.approve(asset, digest)
            store.set_status(record['id'], 'done')
            self.assertNotIn(asset, [r['path'] for r in store.completed()])
            approval = store.approve(asset, digest)
            path = store.approvals / (hashlib.sha256(asset.encode()).hexdigest() + '.json')
            self.assertEqual(json.loads(path.read_text()), approval)
            self.assertNotIn(asset, [r['path'] for r in store.queue()])
            self.assertIn(asset, [r['path'] for r in store.completed()])
            self.assertEqual(len(store.comments(asset=asset)), 1)
            store.reopen(asset)
            store.reopen(asset)
            self.assertIn(asset, [r['path'] for r in store.queue()])
            store.approve(asset, digest)
            with (self.root / asset).open('ab') as stream:
                stream.write(b'changed')
            self.assertIn(asset, [r['path'] for r in store.queue()])
            self.assertNotIn(asset, [r['path'] for r in store.completed()])
            store.set_status(record['id'], 'open')
            store.approve(asset, next(r['sha256'] for r in store.assets() if r['path'] == asset))
        self.assertEqual([r['path'] for r in store.completed()],
                         list(reversed([r['path'] for r in store.assets()])))
        with self.assertRaises(ValueError):
            store.approve('private.txt', 'hash')

    def test_approval_storage_redirects(self):
        digest = self.store.assets()[0]['sha256']
        other = self.root / 'other'
        other.mkdir()
        self.store.approvals.parent.mkdir(parents=True)
        self.store.approvals.symlink_to(other, target_is_directory=True)
        for action in (lambda: self.store.approve(self.data['image'], digest),
                       lambda: self.store.reopen(self.data['image']), self.store.queue,
                       self.store.completed):
            with self.assertRaises(ValueError):
                action()
        self.store.approvals.unlink()
        self.store.approvals.mkdir()
        path = self.store._approval_path(self.data['image'])
        path.symlink_to(other / 'record.json')
        with self.assertRaises(ValueError):
            self.store.approve(self.data['image'], digest)

    def test_concurrent_approval_and_comment(self):
        import threading
        barrier = threading.Barrier(2)
        digest = self.store.assets()[0]['sha256']
        second = ReviewStore(self.root, CONFIG)
        def approve():
            barrier.wait()
            try:
                return second.approve(self.data['image'], digest)
            except ValueError:
                return None
        def comment():
            barrier.wait()
            return self.store.save(self.data)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            a, c = pool.submit(approve), pool.submit(comment)
            approval, saved = a.result(), c.result()
        self.assertEqual(json.loads(self.store.comment_path(saved['id']).read_text()), saved)
        if approval:
            self.assertEqual(json.loads(self.store._approval_path(self.data['image']).read_text()), approval)
        else:
            self.assertEqual(self.store.queue()[0]['open'], 1)

    def test_missing_asset_comment_is_kept(self):
        store = self.mixed_store()
        saved = store.save(dict(id=str(uuid.uuid4()), asset='notes.txt',
                                anchor={'line': 1}, text='keep history'))
        (self.root / 'notes.txt').unlink()
        self.assertEqual(store.comments(asset='notes.txt'), [dict(saved, stale=True)])

    def test_approvals_survive_restart(self):
        row = self.store.assets()[0]
        approval = self.store.approve(row['path'], row['sha256'])
        fresh = ReviewStore(self.root, CONFIG)
        self.assertEqual(fresh.queue(), [])
        self.assertEqual(fresh.completed(), [dict(row, open=0, approved_at=approval['approved_at'])])
        fresh.reopen(row['path'])
        self.assertEqual(self.store.completed(), [])

    def test_none_config_and_cache_rewrite_eviction(self):
        self.assertEqual(ReviewStore(self.root, {'review': None}).assets(), [])
        before = self.store.assets()[0]['sha256']
        info = self.image.stat()
        self.image.write_bytes(PNG + b'image two')
        os.utime(self.image, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertNotEqual(self.store.assets()[0]['sha256'], before)
        self.image.unlink()
        self.assertEqual(self.store.assets(), [])
        self.assertEqual(self.store._hashes, {})

    def test_inventory_shared_cache_and_streaming(self):
        for kind, suffix, data in (
            ('image', '.png', PNG + b'x' * (2 * 1024 * 1024)),
            ('audio', '.ogg', b'OggS' + b'x' * (2 * 1024 * 1024)),
            ('text', '.txt', b'x' * (1024 * 1024 - 1) + 'é'.encode() + b'x'),
        ):
            with self.subTest(kind=kind):
                path = self.root / ('asset' + suffix)
                path.write_bytes(data)
                store = ReviewStore(self.root, {'review': {'roots': {kind: ['asset' + suffix]}}})
                original = os.fdopen
                reads = []

                def opened(*args, **kwargs):
                    stream = original(*args, **kwargs)
                    read = stream.read
                    def counted(size=-1):
                        reads.append(size)
                        return read(size)
                    stream.read = counted
                    return stream

                with patch.object(module.os, 'fdopen', side_effect=opened):
                    first = store.assets()[0]
                    self.assertEqual(first['sha256'], hashlib.sha256(data).hexdigest())
                    self.assertTrue(reads)
                    self.assertTrue(all(0 < size <= 1024 * 1024 for size in reads))
                    reads.clear()
                    self.assertEqual(store.assets()[0], first)
                    if kind == 'image':
                        self.assertEqual(store.images()[0]['sha256'], first['sha256'])
                    self.assertEqual(reads, [])
                    info = path.stat()
                    changed = data[:-1] + b'y'
                    path.write_bytes(changed)
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000))
                    self.assertEqual(store.assets()[0]['sha256'], hashlib.sha256(changed).hexdigest())
                    self.assertTrue(reads)

    def test_read_image_opens_asset_once(self):
        with patch.object(module.os, 'open', wraps=os.open) as opened:
            self.assertEqual(self.store.read_image(self.data['image']),
                             (PNG + b'image one', 'image/png'))
        self.assertEqual(opened.call_count, 1)

    def test_images_deduplicate_resolved_alias(self):
        alias = self.image.with_name('alias.png')
        alias.symlink_to(self.image)
        rows = self.store.images()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['path'], self.data['image'])
        self.assertEqual(self.store.read_image(rows[0]['path'])[0], PNG + b'image one')
        alias_store = ReviewStore(self.root, {'review': {'roots': ['captures/level/alias.png']}})
        # The existing exact-file anchor requires the resolved target to be allowed.
        self.assertEqual(alias_store.images(), [])

    def test_malformed_source_config(self):
        malformed = [
            {'roots': value} for value in (None, 1, 'captures/*.png', {'image': 'x'},
                                          {'image': None}, {'image': [1]}, {'image': [[]]},
                                          {'image': {}}, {'unknown': []})
        ]
        malformed += [{'reports_json': value} for value in (None, 1, {}, 'x')]
        malformed += [{'reports_json': [entry]} for entry in (
            None, [], 'x', {}, {'glob': 1, 'allowed_dirs': []},
            {'glob': 'x', 'allowed_dirs': 'x'}, {'glob': 'x', 'allowed_dirs': [1]},
            {'glob': 'x', 'allowed_dirs': None},
            {'glob': 'x', 'allowed_dirs': [], 'kind': []},
            {'glob': 'x', 'allowed_dirs': [], 'kind': 'unknown'},
            {'glob': 'x', 'allowed_dirs': [], 'key': 1},
        )]
        for review in malformed:
            with self.subTest(review=review), self.assertRaises(ValueError):
                ReviewStore(self.root, {'review': review})

    def test_asset_formats_and_signatures(self):
        formats = {
            'image': {'.png': PNG, '.jpg': b'\xff\xd8\xff', '.jpeg': b'\xff\xd8\xff'},
            'audio': {'.wav': b'RIFF\x00\x00\x00\x00WAVE', '.ogg': b'OggS',
                      '.mp3': b'ID3'},
            'text': {suffix: 'dialog café'.encode() for suffix in
                     ('.json', '.yaml', '.yml', '.txt', '.md')},
        }
        for kind, formats_for_kind in formats.items():
            for suffix, data in formats_for_kind.items():
                with self.subTest(kind=kind, suffix=suffix):
                    path = self.root / ('asset' + suffix)
                    path.write_bytes(data)
                    store = ReviewStore(self.root, {'review': {'roots': {kind: [path.name]}}})
                    self.assertEqual(store.assets(), [dict(path=path.name, kind=kind,
                        size=len(data), sha256=hashlib.sha256(data).hexdigest())])
                    path.write_bytes(b'\xffinvalid' if kind == 'text' else b'wrong signature')
                    self.assertEqual(store.assets(), [])
        # The extension and signature must agree even within the same kind.
        path = self.root / 'wrong.png'
        path.write_bytes(b'\xff\xd8\xff')
        self.assertEqual(ReviewStore(self.root, {'review': {'roots': ['wrong.png']}}).assets(), [])
        path = self.root / 'unsupported.webp'
        path.write_bytes(b'RIFF0000WEBP')
        self.assertEqual(ReviewStore(self.root, {'review': {'roots': ['*.webp']}}).assets(), [])

    def test_asset_caps_and_escapes(self):
        for kind, suffix, header, cap in (
                ('image', '.png', PNG, module.MAX_IMAGE_SIZE),
                ('audio', '.wav', b'RIFF0000WAVE', module.MAX_AUDIO_SIZE),
                ('text', '.txt', b'text', module.MAX_TEXT_SIZE)):
            with self.subTest(kind=kind):
                directory = self.root / kind
                directory.mkdir()
                path = directory / ('asset' + suffix)
                store = ReviewStore(self.root, {'review': {'roots': {kind: [kind + '/*']}}})
                with path.open('wb') as stream:
                    stream.write(header)
                    stream.truncate(cap)
                self.assertEqual(store.assets()[0]['size'], cap)
                with path.open('ab') as stream:
                    stream.write(b'x')
                self.assertEqual(store.assets(), [])
                path.unlink()
                with tempfile.TemporaryDirectory() as outside:
                    external = Path(outside) / path.name
                    external.write_bytes(header)
                    path.symlink_to(external)
                    self.assertEqual(store.assets(), [])
                with self.assertRaises(ValueError):
                    ReviewStore(self.root, {'review': {'roots': {kind: ['../*']}}})
                # A report cannot authorize traversal or an internal symlink
                # leading outside its allowed directory.
                other = self.root / ('other' + suffix)
                other.write_bytes(header)
                path.unlink()
                path.symlink_to(other)
                report = self.root / 'report.json'
                report.write_text(json.dumps({'renders': ['../' + other.name,
                                                          path.relative_to(self.root).as_posix(),
                                                          other.name]}))
                reports = ReviewStore(self.root, {'review': {'reports_json': [
                    {'glob': 'report.json', 'kind': kind, 'allowed_dirs': [kind]}]}})
                self.assertEqual(reports.assets(), [])

    def test_asset_regular_files_and_open_races(self):
        for kind, suffix, data in (('image', '.png', PNG),
                                  ('audio', '.ogg', b'OggS'), ('text', '.txt', b'hello')):
            with self.subTest(kind=kind):
                path = self.root / ('race' + suffix)
                store = ReviewStore(self.root, {'review': {'roots': {kind: [path.name]}}})
                os.mkfifo(path)
                self.assertEqual(store.assets(), [])
                path.unlink()
                path.write_bytes(data)
                original_open = os.open
                with tempfile.TemporaryDirectory() as outside:
                    external = Path(outside) / path.name
                    external.write_bytes(data)
                    def redirected_open(target, flags, *args, **kwargs):
                        if Path(target) == path:
                            path.unlink()
                            path.symlink_to(external)
                        return original_open(target, flags, *args, **kwargs)
                    with patch.object(module.os, 'open', side_effect=redirected_open):
                        self.assertEqual(store.assets(), [])
                path.unlink()
                path.write_bytes(data)
                # Simulate a parent-directory swap after resolution: the opened
                # inode's real path must still match the validated path.
                with tempfile.TemporaryDirectory() as outside:
                    external = Path(outside) / path.name
                    external.write_bytes(data)
                    def foreign_open(target, flags, *args, **kwargs):
                        return original_open(external if Path(target) == path else target,
                                             flags, *args, **kwargs)
                    with patch.object(module.os, 'open', side_effect=foreign_open):
                        self.assertEqual(store.assets(), [])

    def test_report_only_kinds_and_duplicate_nomination(self):
        for kind, suffix, data in (('image', '.png', PNG),
                                  ('audio', '.mp3', b'ID3'), ('text', '.md', b'hello')):
            with self.subTest(kind=kind):
                path = self.root / ('asset' + suffix)
                path.write_bytes(data)
                report = self.root / 'report.json'
                report.write_text(json.dumps({'files': [path.name, path.name]}))
                config = {'review': {'reports_json': [{'glob': 'report.json',
                    'kind': kind, 'key': 'files', 'allowed_dirs': ['.']}]}}
                store = ReviewStore(self.root, config)
                self.assertEqual([a['path'] for a in store.assets()], [path.name])
                config['review']['roots'] = {kind: [path.name, '*' + suffix]}
                self.assertEqual(len(ReviewStore(self.root, config).assets()), 1)
        legacy = self.store.images()[0]
        self.assertEqual(set(legacy), {'path', 'source', 'mtime', 'size', 'sha256'})
        self.assertEqual(self.store.assets()[0]['kind'], 'image')
        self.assertEqual(len(self.store.images()), 1)
        self.assertEqual(ReviewStore(self.root, {}).assets(), [])

    def test_directory_fsync_failure_preserves_save(self):
        original = os.fsync
        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('directory fsync unavailable')
            return original(fd)
        with patch.object(module.os, 'fsync', side_effect=fsync):
            record = self.store.save(self.data)
        self.assertEqual(self.store.comments()[0], dict(record, stale=False))
        with patch.object(module.os, 'fsync', side_effect=OSError('file fsync failed')):
            with self.assertRaises(OSError):
                self.store.save(dict(self.data, id=str(uuid.uuid4())))

    def test_oversized_comment_skipped(self):
        record = self.store.save(self.data)
        path = self.store.comment_path(record['id'])
        path.write_bytes(b' ' * (module.MAX_TEXT_SIZE + 1))
        self.assertEqual(self.store.comments(), [])

    def test_opened_without_proc(self):
        exists = os.path.exists
        with patch.object(module.os.path, 'exists', side_effect=lambda path:
                          False if str(path).startswith('/proc/self/fd/') else exists(path)):
            with self.store._opened(self.image) as stream:
                self.assertEqual(stream.read(), self.image.read_bytes())
            with patch.object(module.os.path, 'samestat', return_value=False):
                with self.assertRaisesRegex(ValueError, 'opened file changed'):
                    with self.store._opened(self.image):
                        pass

    def test_round_trip(self):
        record = self.store.save(self.data)
        self.assertEqual(record['sha256'], hashlib.sha256(self.image.read_bytes()).hexdigest())
        self.assertEqual(record['version'], 2)
        self.assertEqual(ReviewStore(self.root, CONFIG).comments(self.data['image'])[0]['id'], record['id'])
        self.store.set_status(record['id'], 'claimed')
        self.assertEqual(self.store.comments()[0]['status'], 'claimed')
        self.assertEqual(self.store.comments()[0]['status'], 'claimed')

    def test_duplicate(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(lambda _: self.store.save(self.data), range(16)))
        self.assertTrue(all(r == records[0] for r in records))
        self.assertEqual(len(list(self.store.directory.glob('*.json'))), 1)

    def test_concurrent_status_never_torn(self):
        self.store.save(self.data)
        target = self.store.comment_path(self.data['id'])
        def update(i):
            self.store.set_status(self.data['id'], ('open', 'claimed', 'done')[i % 3])
            self.assertIn(json.loads(target.read_text())['status'], self.store.statuses)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(update, range(90)))
        self.store.set_status(self.data['id'], 'done')
        self.assertEqual(json.loads(target.read_text())['status'], 'done')
        self.assertEqual(len(list(self.store.directory.iterdir())), 2)

    def test_traversal_and_symlink_rejection(self):
        outside = self.root / 'private.png'
        outside.write_bytes(PNG + b'private')
        (self.image.parent / 'escape.png').symlink_to(outside)
        for name in ('captures/../private.png', '/etc/passwd', 'captures/level/escape.png'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.save(dict(self.data, image=name))
        self.assertNotIn('captures/level/escape.png', [r['path'] for r in self.store.images()])

    def test_extra_record_fields_ignored(self):
        # Extra metadata cannot widen store access; stdio has no Origin.
        with self.assertRaises(ValueError):
            self.store.save(dict(self.data, image='private.png', origin='http://localhost'))
        self.assertEqual(self.store.comments(), [])
        self.assertEqual(self.store.save(dict(self.data, origin='http://foreign.example'))['id'],
                         self.data['id'])

    def test_stale_after_change(self):
        record = self.store.save(self.data)
        self.assertFalse(self.store.comments()[0]['stale'])
        self.image.write_bytes(PNG + b'image two')
        self.assertTrue(self.store.comments()[0]['stale'])
        self.assertEqual(self.store.comments()[0]['sha256'], record['sha256'])
        self.image.unlink()
        self.assertTrue(self.store.comments()[0]['stale'])

    def test_allowlisted_sources(self):
        for name in ('assetfactory/qa/thing/_sheet.jpg', 'assetfactory/qa/thing/front.png',
                     'assetfactory/qa/thing/unlisted.png', 'assetfactory/characters/qa/person/front.png'):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((b'\xff\xd8\xff' if path.suffix == '.jpg' else PNG) + b'picture')
        reports = self.root / 'assetfactory/reports'
        reports.mkdir()
        (reports / 'thing.json').write_text(json.dumps({'renders': {'front': 'assetfactory/qa/thing/front.png',
                                                                 'bad': 'private.png'}}))
        images = {r['path'] for r in self.store.images()}
        self.assertIn('assetfactory/qa/thing/front.png', images)
        self.assertIn('assetfactory/qa/thing/_sheet.jpg', images)
        self.assertNotIn('assetfactory/qa/thing/unlisted.png', images)
        self.assertIn('assetfactory/characters/qa/person/front.png', images)

    def test_validation(self):
        for value in (-1, 2, float('nan'), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.save(dict(self.data, x=value))
        with self.assertRaises(ValueError):
            self.store.save(dict(self.data, sha256='old'))
        with self.assertRaises(ValueError):
            self.store.set_status(self.data['id'], 'invalid')

    def test_project_isolation(self):
        other = self.root / 'other'
        image = other / self.data['image']
        image.parent.mkdir(parents=True)
        image.write_bytes(PNG + b'other')
        second = ReviewStore(other, CONFIG)
        first = self.store.save(self.data)
        self.assertEqual(second.comments(), [])
        saved = second.save(self.data)
        self.assertNotEqual(saved['sha256'], first['sha256'])
        second.set_status(saved['id'], 'done')
        self.assertEqual(self.store.comments()[0]['status'], 'open')

    def test_report_path_escape(self):
        reports = self.root / 'reports'
        reports.mkdir()
        (self.root / 'private.png').write_bytes(PNG + b'private')
        config = {'review': {'reports_json': [{'glob': 'reports/*.json', 'key': 'renders',
                                               'allowed_dirs': ['captures']}]}}
        store = ReviewStore(self.root, config)
        for name in ('private.png', '../private.png', str(self.image),
                     'captures/../private.png'):
            (reports / 'one.json').write_text(json.dumps({'renders': [name]}))
            self.assertEqual(store.images(), [])
            with self.assertRaises(ValueError):
                store.read_image(name)
        (reports / 'one.json').write_text(json.dumps({'renders': [self.data['image']]}))
        self.assertEqual(store.images()[0]['path'], self.data['image'])

    def test_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'secret.png'
            target.write_bytes(PNG + b'secret')
            (self.image.parent / 'external.png').symlink_to(target)
            with self.assertRaises(ValueError):
                self.store.read_image('captures/level/external.png')
            self.assertEqual(len(self.store.images()), 1)
            review = self.root / '.tools/review'
            review.mkdir(parents=True)
            (review / 'comments').symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                self.store.save(self.data)
            with self.assertRaises(ValueError):
                self.store.comments()
            self.assertEqual(list(Path(outside).iterdir()), [target])

    def test_malformed_record_skipped(self):
        saved = self.store.save(self.data)
        for value in ('{', '[]', '{}', '{"version": 1}',
                      json.dumps(dict(saved, status='broken'))):
            (self.store.directory / (str(uuid.uuid4()) + '.json')).write_text(value)
        self.assertEqual([r['id'] for r in self.store.comments()], [saved['id']])

    def test_hash_invalidation(self):
        import os
        first = self.store.images()[0]['sha256']
        stat = self.image.stat()
        self.image.write_bytes(PNG + b'image two')
        os.utime(self.image, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
        self.assertNotEqual(self.store.images()[0]['sha256'], first)
        with patch.object(Path, 'open', side_effect=AssertionError('cache miss')):
            self.assertEqual(self.store.digest(self.image.resolve()),
                             hashlib.sha256(PNG + b'image two').hexdigest())

    def test_size_cap_and_read_image(self):
        self.assertEqual(self.store.read_image(self.data['image']), (PNG + b'image one', 'image/png'))
        with self.image.open('wb') as stream:
            stream.write(PNG)
            stream.truncate(module.MAX_IMAGE_SIZE)
        self.assertEqual(len(self.store.read_image(self.data['image'])[0]), module.MAX_IMAGE_SIZE)
        with self.image.open('ab') as stream:
            stream.write(b'x')
        self.assertEqual(self.store.images(), [])
        with self.assertRaises(ValueError):
            self.store.read_image(self.data['image'])
        with self.assertRaises(ValueError):
            self.store.save(self.data)

    def test_magic_nul_and_symlink_loop(self):
        self.image.write_bytes(b'not an image')
        self.assertEqual(self.store.images(), [])
        for name in (self.data['image'], 'captures/\x00.png'):
            with self.assertRaises(ValueError):
                self.store.read_image(name)
        loop = self.root / 'captures/loop.png'
        loop.symlink_to(loop.name)
        with self.assertRaises(ValueError):
            self.store._safe('captures/loop.png')

    def test_report_project_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside)
            (external / 'image.png').write_bytes(PNG)
            (external / 'report.json').write_text(json.dumps({'renders': [self.data['image']]}))
            (self.root / 'report.json').symlink_to(external / 'report.json')
            store = ReviewStore(self.root, {'review': {'reports_json': [
                {'glob': 'report.json', 'allowed_dirs': ['captures']}]}})
            self.assertEqual(store.images(), [])
            # This allowed directory includes the symlink lexically; only the project check rejects it.
            (self.root / 'captures/outside').symlink_to(external, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'outside project'):
                store._safe('captures/outside/image.png', ['captures'])

    def test_report_size_cap_and_overlapping_sources(self):
        report = self.root / 'report.json'
        report.write_bytes(b' ' * (module.MAX_TEXT_SIZE + 1))
        store = ReviewStore(self.root, {'review': {'reports_json': [
            {'glob': 'report.json', 'allowed_dirs': ['captures']}]}})
        self.assertEqual(store.images(), [])
        report.write_text(json.dumps({'renders': [self.data['image']]}))
        store.reports.insert(0, {'glob': 'report.json', 'allowed_dirs': ['elsewhere']})
        self.assertEqual(len(store.images()), 1)
        self.assertEqual(store.read_image(self.data['image'])[0], self.image.read_bytes())

    def test_empty_roots_and_non_images(self):
        self.assertEqual(ReviewStore(self.root, {}).images(), [])
        path = self.image.with_suffix('.txt')
        path.write_text('text')
        store = ReviewStore(self.root, {'review': {'roots': ['captures/**/*']}})
        with self.assertRaises(ValueError):
            store.read_image(path.relative_to(self.root).as_posix())

    def test_instances_share_write_lock(self):
        stores = [ReviewStore(self.root, CONFIG) for _ in range(8)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(lambda store: store.save(self.data), stores))
        self.assertTrue(all(record == records[0] for record in records))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda store: store.set_status(self.data['id'], 'claimed'), stores))
        stores[-1].set_status(self.data['id'], 'done')
        self.assertEqual(self.store.comments()[0]['status'], 'done')

    def test_process_writers(self):
        import multiprocessing
        context = multiprocessing.get_context('fork')
        def writer():
            store = ReviewStore(self.root, CONFIG)
            for _ in range(15):
                store.save(self.data)
                store.set_status(self.data['id'], 'claimed')
        processes = [context.Process(target=writer) for _ in range(4)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join()
                self.fail('writer did not finish')
            self.assertEqual(process.exitcode, 0)
        self.store.set_status(self.data['id'], 'done')
        self.assertEqual(len(self.store.comments()), 1)
        self.assertEqual(self.store.comments()[0]['status'], 'done')
        self.assertEqual(len(list(self.store.directory.glob('*.json'))), 1)

    def test_existing_record_unchanged(self):
        saved = self.store.save(self.data)
        target = self.store.comment_path(saved['id'])
        saved['created_at'] = '2020-01-01T00:00:00+00:00'
        saved['text'] = ' legacy whitespace '
        target.write_text(json.dumps(saved, indent=2))
        before = target.read_bytes()
        loaded = ReviewStore(self.root, CONFIG)
        self.assertEqual(loaded.save(dict(self.data, text='replacement')), saved)
        self.assertEqual(loaded.comments()[0], dict(saved, stale=False))
        self.assertEqual(target.read_bytes(), before)

    def test_grouping_and_newest_first(self):
        import os
        newer = self.image.with_name('newer.png')
        newer.write_bytes(PNG + b'new')
        os.utime(newer, ns=(self.image.stat().st_atime_ns,
                            self.image.stat().st_mtime_ns + 1000000000))
        jpeg = self.root / 'other/photo.JPEG'
        jpeg.parent.mkdir()
        jpeg.write_bytes(b'\xff\xd8\xffjpeg')
        store = ReviewStore(self.root, {'review': {'roots': ['other/*', 'captures/**/*.png']}})
        rows = store.images()
        self.assertEqual([row['path'] for row in rows],
                         ['captures/level/newer.png', self.data['image'], 'other/photo.JPEG'])
        self.assertEqual(set(rows[0]), {'path', 'source', 'mtime', 'size', 'sha256'})
        self.assertEqual(store.read_image('other/photo.JPEG'), (b'\xff\xd8\xffjpeg', 'image/jpeg'))


if __name__ == '__main__':
    unittest.main()
